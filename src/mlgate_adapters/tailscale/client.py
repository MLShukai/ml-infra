"""Async ``httpx`` implementation of ``mlgate_core.ports.TailscaleClient``."""

import asyncio
import ipaddress
import time
from collections.abc import Callable, Mapping, Sequence
from types import TracebackType
from typing import Self, cast
from urllib.parse import quote

import httpx

from mlgate_core.errors import ExternalServiceError, ValidationError
from mlgate_core.types import TailscaleInvite
from mlgate_core.validation import is_tailscale_idp_login, validate_ts_email

_ADMIN_GROUP = "group:mlgate-admins"
_ACL_MAX_RETRIES = 3
_MANAGED_MARKER = "#ml-gate-managed"
_ACTIVE_MEMBER_STATUSES: frozenset[str] = frozenset({"active", "idle"})


type _IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_network(cidr: str) -> _IpNetwork:
    try:
        return ipaddress.ip_network(cidr, strict=False)
    except ValueError as exc:
        raise ValidationError(f"Invalid CIDR {cidr!r}: {exc}") from exc


def _is_host_in_subnet(dst_entry: object, subnet: _IpNetwork) -> bool:
    if not isinstance(dst_entry, str):
        return False
    host, sep, port = dst_entry.partition(":")
    if sep != ":" or port != "*":
        return False
    if "/" in host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr in subnet


def _is_managed_acl_rule(rule: object, *, vm_subnet: _IpNetwork) -> bool:
    if not isinstance(rule, dict):
        return False
    rule_map = cast(dict[object, object], rule)
    if _MANAGED_MARKER in rule_map:
        return True
    comment = rule_map.get("comment")
    if isinstance(comment, str) and "ml-gate-managed" in comment:
        return True
    if rule_map.get("action") != "accept":
        return False

    src = rule_map.get("src")
    dst = rule_map.get("dst")
    if not isinstance(src, list) or not isinstance(dst, list):
        return False

    src_list = cast(list[object], src)
    dst_list = cast(list[object], dst)

    if src_list == [_ADMIN_GROUP]:
        return True

    if (
        len(src_list) == 1
        and isinstance(src_list[0], str)
        and "@" in src_list[0]
        and len(dst_list) >= 1
        and all(_is_host_in_subnet(item, vm_subnet) for item in dst_list)
    ):
        return True
    return False


def _build_updated_policy(
    existing: dict[str, object],
    *,
    admin_emails: Sequence[str],
    user_vm_ips: Mapping[str, Sequence[str]],
    vm_subnet: _IpNetwork,
    infra_cidr: str,
) -> dict[str, object]:
    updated: dict[str, object] = dict(existing)

    raw_groups = existing.get("groups")
    groups: dict[str, object] = (
        dict(cast(Mapping[str, object], raw_groups))
        if isinstance(raw_groups, Mapping)
        else {}
    )
    cleaned_admins = sorted({email.strip() for email in admin_emails if email.strip()})
    groups[_ADMIN_GROUP] = cleaned_admins
    updated["groups"] = groups

    raw_acls = existing.get("acls")
    preserved_acls: list[object] = []
    if isinstance(raw_acls, list):
        for entry in cast(list[object], raw_acls):
            if not _is_managed_acl_rule(entry, vm_subnet=vm_subnet):
                preserved_acls.append(entry)

    managed_acls: list[dict[str, object]] = []
    if cleaned_admins:
        managed_acls.append(
            {
                "action": "accept",
                "src": [_ADMIN_GROUP],
                "dst": [f"{infra_cidr}:*"],
            }
        )

    for email, ips in sorted(user_vm_ips.items()):
        cleaned_email = email.strip()
        if not cleaned_email:
            continue
        cleaned_ips = sorted({ip.strip() for ip in ips if ip.strip()})
        if not cleaned_ips:
            continue
        managed_acls.append(
            {
                "action": "accept",
                "src": [cleaned_email],
                "dst": [f"{ip}:*" for ip in cleaned_ips],
            }
        )

    updated["acls"] = [*preserved_acls, *managed_acls]
    return updated


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = cast(object, response.json())
    except ValueError:
        return response.text.strip() or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        msg = cast(dict[object, object], payload).get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return response.text.strip() or f"HTTP {response.status_code}"


class HttpxTailscaleClient:
    """Tailscale REST API v2 client using OAuth2 ``client_credentials`` and ETag CAS."""

    def __init__(
        self,
        tailnet: str,
        client_id: str,
        client_secret: str,
        *,
        api_base_url: str = "https://api.tailscale.com",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 30.0,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._tailnet = tailnet
        self._encoded_tailnet = quote(tailnet, safe="")
        self._client_id = client_id
        self._client_secret = client_secret
        self._client = httpx.AsyncClient(
            base_url=api_base_url.rstrip("/"),
            transport=transport,
            timeout=timeout_s,
        )
        self._clock = monotonic_clock if monotonic_clock is not None else time.monotonic
        self._token_lock = asyncio.Lock()
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying ``httpx.AsyncClient``."""
        await self._client.aclose()

    async def _find_existing_member_id(
        self, cleaned_email: str, *, strict: bool = False
    ) -> str | None:
        path = f"/api/v2/tailnet/{self._encoded_tailnet}/users"
        response = await self._request_with_auth(
            "GET",
            path,
            headers={"Accept": "application/json"},
        )
        if not (200 <= response.status_code < 300):
            if strict:
                raise ExternalServiceError(
                    f"Tailscale users list failed ({response.status_code}): "
                    f"{_extract_error_message(response)}"
                )
            return None
        try:
            payload = cast(object, response.json())
        except ValueError as exc:
            if strict:
                raise ExternalServiceError(
                    f"Tailscale users response is not valid JSON: {exc}"
                ) from exc
            return None
        if not isinstance(payload, dict):
            if strict:
                raise ExternalServiceError(
                    "Tailscale users response must be a JSON object"
                )
            return None
        raw_users = cast(dict[object, object], payload).get("users")
        if not isinstance(raw_users, list):
            if strict:
                raise ExternalServiceError(
                    "Tailscale users response missing 'users' list"
                )
            return None
        target_email = cleaned_email.lower()
        for entry in cast(list[object], raw_users):
            if not isinstance(entry, dict):
                continue
            user_map = cast(dict[object, object], entry)
            login_name = user_map.get("loginName")
            status = user_map.get("status")
            if (
                isinstance(login_name, str)
                and login_name.strip().lower() == target_email
                and isinstance(status, str)
                and status.strip().lower() in _ACTIVE_MEMBER_STATUSES
            ):
                user_id = user_map.get("id")
                return user_id if isinstance(user_id, str) else ""
        return None

    async def is_member(self, email: str) -> bool:
        """Return whether ``email`` is an active/idle member of the tailnet."""
        cleaned_email = validate_ts_email(email)
        return (
            await self._find_existing_member_id(cleaned_email, strict=True) is not None
        )

    async def invite_user(self, email: str) -> TailscaleInvite:
        """Invite ``email`` as a tailnet member idempotently."""
        cleaned_email = validate_ts_email(email)
        existing_id = await self._find_existing_member_id(cleaned_email)
        if existing_id is not None:
            return TailscaleInvite(
                id=existing_id,
                email=cleaned_email,
                invite_url=None,
                accepted=True,
                manual_invite_required=False,
            )

        if is_tailscale_idp_login(cleaned_email):
            return TailscaleInvite(
                id="",
                email=cleaned_email,
                invite_url=None,
                accepted=False,
                manual_invite_required=True,
            )

        path = f"/api/v2/tailnet/{self._encoded_tailnet}/user-invites"
        response = await self._request_with_auth(
            "POST",
            path,
            json=[{"email": cleaned_email, "role": "member"}],
            headers={"Accept": "application/json"},
        )

        if 200 <= response.status_code < 300:
            item = self._parse_invite_response(response)
            invite_id = item.get("id")
            resp_email = item.get("email")
            invite_url = item.get("inviteUrl")
            if not isinstance(invite_url, str):
                invite_url = item.get("invite_url")
            accepted = item.get("accepted")
            return TailscaleInvite(
                id=invite_id if isinstance(invite_id, str) else "",
                email=resp_email if isinstance(resp_email, str) else cleaned_email,
                invite_url=invite_url if isinstance(invite_url, str) else None,
                accepted=bool(accepted) if isinstance(accepted, bool) else False,
                manual_invite_required=False,
            )

        if response.status_code in {400, 409, 422}:
            detail = _extract_error_message(response)
            lowered = detail.lower()
            if "already" in lowered:
                accepted = "member" in lowered or "already exists" in lowered
                return TailscaleInvite(
                    id="",
                    email=cleaned_email,
                    invite_url=None,
                    accepted=accepted,
                    manual_invite_required=False,
                )

        if response.status_code in {403, 404}:
            return TailscaleInvite(
                id="",
                email=cleaned_email,
                invite_url=None,
                accepted=False,
                manual_invite_required=True,
            )

        raise ExternalServiceError(
            f"Tailscale user invite failed ({response.status_code}): "
            f"{_extract_error_message(response)}"
        )

    async def sync_acl(
        self,
        admin_emails: Sequence[str],
        user_vm_ips: Mapping[str, Sequence[str]],
        *,
        vm_subnet_cidr: str,
        infra_cidr: str,
    ) -> None:
        """Fetch tailnet ACL policy, update managed sections, and POST with ETag CAS."""
        vm_subnet = _parse_network(vm_subnet_cidr)
        _parse_network(infra_cidr)
        path = f"/api/v2/tailnet/{self._encoded_tailnet}/acl"

        for attempt in range(_ACL_MAX_RETRIES + 1):
            get_resp = await self._request_with_auth(
                "GET",
                path,
                headers={"Accept": "application/json"},
            )
            if not (200 <= get_resp.status_code < 300):
                raise ExternalServiceError(
                    f"Tailscale ACL fetch failed ({get_resp.status_code}): "
                    f"{_extract_error_message(get_resp)}"
                )

            etag = get_resp.headers.get("etag")
            policy = self._parse_policy_json(get_resp)
            updated_policy = _build_updated_policy(
                policy,
                admin_emails=admin_emails,
                user_vm_ips=user_vm_ips,
                vm_subnet=vm_subnet,
                infra_cidr=infra_cidr,
            )

            post_headers: dict[str, str] = {"Accept": "application/json"}
            if etag:
                post_headers["If-Match"] = etag

            post_resp = await self._request_with_auth(
                "POST",
                path,
                json=updated_policy,
                headers=post_headers,
            )
            if 200 <= post_resp.status_code < 300:
                return
            if post_resp.status_code == 412:
                if attempt < _ACL_MAX_RETRIES:
                    continue
                raise ExternalServiceError(
                    "Tailscale ACL update failed with 412 Precondition Failed "
                    f"after {_ACL_MAX_RETRIES} retries"
                )
            raise ExternalServiceError(
                f"Tailscale ACL update failed ({post_resp.status_code}): "
                f"{_extract_error_message(post_resp)}"
            )

    async def _get_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_token is not None
                and now < self._token_expires_at
            ):
                return self._cached_token

            try:
                resp = await self._client.post(
                    "/api/v2/oauth/token",
                    data={
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "grant_type": "client_credentials",
                    },
                )
            except httpx.HTTPError as exc:
                raise ExternalServiceError(
                    f"Tailscale OAuth token request failed: {exc}"
                ) from exc

            if not (200 <= resp.status_code < 300):
                raise ExternalServiceError(
                    f"Tailscale OAuth token request failed ({resp.status_code}): "
                    f"{_extract_error_message(resp)}"
                )

            try:
                payload = cast(object, resp.json())
            except ValueError as exc:
                raise ExternalServiceError(
                    f"Tailscale OAuth token response is not valid JSON: {exc}"
                ) from exc

            if not isinstance(payload, dict):
                raise ExternalServiceError(
                    "Tailscale OAuth token response must be a JSON object"
                )
            payload_map = cast(dict[object, object], payload)
            token = payload_map.get("access_token")
            if not isinstance(token, str) or not token:
                raise ExternalServiceError(
                    "Tailscale OAuth token response missing access_token"
                )

            raw_expires = payload_map.get("expires_in", 3600)
            expires_in = (
                float(raw_expires)
                if isinstance(raw_expires, int | float)
                and not isinstance(raw_expires, bool)
                else 3600.0
            )
            margin = min(60.0, max(0.0, expires_in * 0.1))
            self._cached_token = token
            self._token_expires_at = self._clock() + max(0.0, expires_in - margin)
            return token

    async def _request_with_auth(
        self,
        method: str,
        path: str,
        *,
        json: object | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        token = await self._get_token()
        req_headers = dict(headers) if headers is not None else {}
        req_headers["Authorization"] = f"Bearer {token}"
        try:
            resp = await self._client.request(
                method, path, json=json, headers=req_headers
            )
            if resp.status_code == 401:
                token = await self._get_token(force_refresh=True)
                req_headers["Authorization"] = f"Bearer {token}"
                resp = await self._client.request(
                    method, path, json=json, headers=req_headers
                )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Tailscale API request {method} {path} failed: {exc}"
            ) from exc
        return resp

    def _parse_policy_json(self, response: httpx.Response) -> dict[str, object]:
        try:
            payload = cast(object, response.json())
        except ValueError as exc:
            raise ExternalServiceError(
                f"Tailscale ACL response is not valid JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise ExternalServiceError("Tailscale ACL response must be a JSON object")
        return cast(dict[str, object], payload)

    def _parse_invite_response(self, response: httpx.Response) -> dict[object, object]:
        try:
            payload = cast(object, response.json())
        except ValueError:
            return {}
        if isinstance(payload, list):
            items = cast(list[object], payload)
            if items and isinstance(items[0], dict):
                return cast(dict[object, object], items[0])
            return {}
        if isinstance(payload, dict):
            return cast(dict[object, object], payload)
        return {}
