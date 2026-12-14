"""Tailscale HTTP API v2 client implementing ``mlgate_core.ports.TailscaleClient``."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx

from mlgate_core.ports import Clock
from mlgate_core.types import TailscaleInvite


class HttpxTailscaleClient:
    """Async Tailscale API v2 client with OAuth2 client-credentials caching."""

    def __init__(
        self,
        *,
        tailnet: str,
        api_base_url: str = "https://api.tailscale.com",
        client_id: str,
        client_secret: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._tailnet = tailnet
        self._api_base_url = api_base_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=self._api_base_url,
            transport=transport,
            timeout=timeout_s,
        )
        self._token_lock = asyncio.Lock()
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock.now()
        return datetime.now(UTC)

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            now = self._now()
            if (
                not force_refresh
                and self._access_token is not None
                and self._token_expires_at is not None
                and now < self._token_expires_at
            ):
                return self._access_token

            resp = await self._client.post(
                "/api/v2/oauth/token",
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "grant_type": "client_credentials",
                },
            )
            resp.raise_for_status()
            payload_obj: object = resp.json()
            if not isinstance(payload_obj, dict):
                raise RuntimeError("Unexpected Tailscale OAuth token response")
            payload = cast(dict[str, object], payload_obj)
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise RuntimeError("Missing access_token in Tailscale OAuth response")

            raw_expires = payload.get("expires_in", 3600)
            expires_in = (
                int(raw_expires)
                if isinstance(raw_expires, int | float)
                and not isinstance(raw_expires, bool)
                and raw_expires > 0
                else 3600
            )
            skew = min(30, max(1, expires_in // 10)) if expires_in > 2 else 0
            self._access_token = token
            self._token_expires_at = now + timedelta(seconds=max(1, expires_in - skew))
            return token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: object = None,
    ) -> httpx.Response:
        token = await self._get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        resp = await self._client.request(method, path, headers=headers, json=json_body)
        if resp.status_code == 401:
            token = await self._get_access_token(force_refresh=True)
            headers = {"Authorization": f"Bearer {token}"}
            resp = await self._client.request(
                method, path, headers=headers, json=json_body
            )
        resp.raise_for_status()
        return resp

    async def list_device_invites(self, device_id: str) -> list[TailscaleInvite]:
        """List device sharing invites for ``device_id``."""
        resp = await self._request("GET", f"/api/v2/device/{device_id}/device-invites")
        data: object = resp.json()
        raw_items: list[object]
        if isinstance(data, list):
            raw_items = list(cast(list[object], data))
        elif isinstance(data, dict):
            mapping = cast(dict[str, object], data)
            invites_val = mapping.get("invites", mapping.get("deviceInvites", []))
            if not isinstance(invites_val, list):
                raise RuntimeError("Invalid device-invites list in Tailscale response")
            raw_items = list(cast(list[object], invites_val))
        else:
            raise RuntimeError("Unexpected Tailscale device-invites response")

        return [
            _parse_invite(cast(dict[str, object], item))
            for item in raw_items
            if isinstance(item, dict)
        ]

    async def create_device_invite(self, device_id: str, email: str) -> TailscaleInvite:
        """Create a single-use non-exit-node device invite for ``email``."""
        resp = await self._request(
            "POST",
            f"/api/v2/device/{device_id}/device-invites",
            json_body=[
                {
                    "multiUse": False,
                    "allowExitNode": False,
                    "email": email,
                }
            ],
        )
        data: object = resp.json()
        invite_dict = _extract_single_invite(data)
        return _parse_invite(invite_dict, fallback_email=email)

    async def resend_device_invite(self, invite_id: str) -> TailscaleInvite:
        """Resend an existing unaccepted device invite by ``invite_id``."""
        resp = await self._request(
            "POST",
            f"/api/v2/device-invites/{invite_id}/resend",
        )
        if not resp.content:
            return TailscaleInvite(
                id=invite_id,
                email="",
                invite_url=None,
                accepted=False,
            )
        data: object = resp.json()
        invite_dict = _extract_single_invite(data)
        return _parse_invite(invite_dict, fallback_id=invite_id)

    async def delete_device_invite(self, invite_id: str) -> None:
        """Delete a device sharing invite."""
        await self._request("DELETE", f"/api/v2/device-invites/{invite_id}")

    async def disable_key_expiry(self, device_id: str) -> None:
        """Disable node key expiry on ``device_id``."""
        await self._request(
            "POST",
            f"/api/v2/device/{device_id}/key",
            json_body={"keyExpiryDisabled": True},
        )

    async def delete_device(self, device_id: str) -> None:
        """Remove ``device_id`` from the tailnet."""
        await self._request("DELETE", f"/api/v2/device/{device_id}")


def _extract_single_invite(data: object) -> dict[str, object]:
    if isinstance(data, dict):
        mapping = cast(dict[str, object], data)
        if "id" in mapping or "inviteUrl" in mapping or "invite_url" in mapping:
            return mapping
        nested = mapping.get("invites") or mapping.get("deviceInvites")
        if isinstance(nested, list) and nested and isinstance(nested[0], dict):
            return cast(dict[str, object], nested[0])
    elif isinstance(data, list) and data and isinstance(data[0], dict):
        return cast(dict[str, object], data[0])
    raise RuntimeError("Unexpected Tailscale invite payload")


def _parse_invite(
    mapping: dict[str, object],
    *,
    fallback_id: str | None = None,
    fallback_email: str | None = None,
) -> TailscaleInvite:
    raw_id = mapping.get("id", fallback_id)
    if not isinstance(raw_id, str) or not raw_id:
        raise RuntimeError(f"Missing invite id in Tailscale response: {mapping!r}")
    raw_email = mapping.get("email", fallback_email or "")
    email = raw_email if isinstance(raw_email, str) else (fallback_email or "")
    raw_url = mapping.get("inviteUrl", mapping.get("invite_url"))
    invite_url = raw_url if isinstance(raw_url, str) and raw_url else None
    accepted = bool(mapping.get("accepted", False))
    return TailscaleInvite(
        id=raw_id,
        email=email,
        invite_url=invite_url,
        accepted=accepted,
    )
