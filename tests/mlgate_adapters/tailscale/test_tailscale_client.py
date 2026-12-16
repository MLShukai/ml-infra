"""Tests for ``HttpxTailscaleClient`` using ``httpx.MockTransport``."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.ports import TailscaleClient


class _AdvanceableClock:
    def __init__(self, initial: datetime) -> None:
        self._now = initial

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta


class TestHttpxTailscaleClient:
    async def test_token_caching_refresh_and_invite_lifecycle(self):
        clock = _AdvanceableClock(datetime(2026, 12, 14, 12, 0, tzinfo=UTC))
        oauth_calls = 0
        seen_requests: list[tuple[str, str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal oauth_calls
            path = request.url.path
            if path == "/api/v2/oauth/token":
                oauth_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": f"tok-{oauth_calls}",
                        "expires_in": 300,
                    },
                )

            assert request.headers.get("Authorization") == f"Bearer tok-{oauth_calls}"
            body = (
                json.loads(request.content.decode("utf-8")) if request.content else None
            )
            seen_requests.append((request.method, path, body))

            if (
                request.method == "GET"
                and path == "/api/v2/device/dev-1/device-invites"
            ):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "inv-1",
                            "email": "alice@example.com",
                            "inviteUrl": "https://login.tailscale.com/admin/invite/inv-1",
                            "accepted": False,
                        }
                    ],
                )
            if (
                request.method == "POST"
                and path == "/api/v2/device/dev-1/device-invites"
            ):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "inv-2",
                            "email": "bob@example.com",
                            "inviteUrl": "https://login.tailscale.com/admin/invite/inv-2",
                            "accepted": False,
                        }
                    ],
                )
            if (
                request.method == "POST"
                and path == "/api/v2/device-invites/inv-1/resend"
            ):
                return httpx.Response(
                    200,
                    json={
                        "id": "inv-1",
                        "email": "alice@example.com",
                        "inviteUrl": "https://login.tailscale.com/admin/invite/inv-1",
                        "accepted": False,
                    },
                )
            if request.method == "DELETE" and path == "/api/v2/device-invites/inv-1":
                return httpx.Response(204)
            if request.method == "POST" and path == "/api/v2/device/dev-1/key":
                return httpx.Response(200, json={})
            if request.method == "DELETE" and path == "/api/v2/device/dev-1":
                return httpx.Response(200, json={})
            return httpx.Response(404)

        client: TailscaleClient = HttpxTailscaleClient(
            tailnet="test.ts.net",
            client_id="cid",
            client_secret="csec",
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        invites = await client.list_device_invites("dev-1")
        assert len(invites) == 1
        assert invites[0].id == "inv-1"
        assert invites[0].invite_url == "https://login.tailscale.com/admin/invite/inv-1"

        created = await client.create_device_invite("dev-1", "bob@example.com")
        assert created.id == "inv-2"
        assert created.email == "bob@example.com"
        assert seen_requests[-1][2] == [
            {"multiUse": False, "allowExitNode": False, "email": "bob@example.com"}
        ]

        resent = await client.resend_device_invite("inv-1")
        assert resent.id == "inv-1"

        await client.delete_device_invite("inv-1")
        await client.disable_key_expiry("dev-1")
        assert seen_requests[-1][2] == {"keyExpiryDisabled": True}

        await client.delete_device("dev-1")
        # All 6 calls reused the first OAuth token
        assert oauth_calls == 1

        # Advancing past expiry triggers a fresh OAuth token request
        clock.advance(timedelta(minutes=5))
        await client.disable_key_expiry("dev-1")
        assert oauth_calls == 2

    async def test_retries_once_on_401_and_raises_on_http_error(self):
        oauth_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal oauth_calls
            if request.url.path == "/api/v2/oauth/token":
                oauth_calls += 1
                return httpx.Response(
                    200,
                    json={"access_token": f"tok-{oauth_calls}", "expires_in": 3600},
                )
            if request.url.path == "/api/v2/device/dev-ok/key":
                if request.headers.get("Authorization") == "Bearer tok-1":
                    return httpx.Response(401)
                return httpx.Response(200, json={})
            return httpx.Response(500, json={"message": "server error"})

        client = HttpxTailscaleClient(
            tailnet="test.ts.net",
            client_id="cid",
            client_secret="csec",
            transport=httpx.MockTransport(handler),
        )

        await client.disable_key_expiry("dev-ok")
        assert oauth_calls == 2

        with pytest.raises(httpx.HTTPStatusError):
            await client.delete_device("dev-err")

    @pytest.mark.parametrize(
        "response_factory",
        [
            lambda: httpx.Response(200, content=b"null"),
            lambda: httpx.Response(200, content=b""),
            lambda: httpx.Response(200, json={"invites": None}),
            lambda: httpx.Response(200, json={"deviceInvites": None}),
        ],
    )
    async def test_list_device_invites_handles_null_and_empty_responses(
        self, response_factory
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok-1", "expires_in": 3600}
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/device/dev-empty/device-invites"
            ):
                return response_factory()
            return httpx.Response(404)

        client = HttpxTailscaleClient(
            tailnet="test.ts.net",
            client_id="cid",
            client_secret="csec",
            transport=httpx.MockTransport(handler),
        )
        try:
            assert await client.list_device_invites("dev-empty") == []
        finally:
            await client.aclose()

    async def test_check_connectivity_verifies_oauth_devices_and_untagged_invites(self):
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(f"{request.method} {request.url.path}")
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "secret-token-value",
                        "expires_in": 3600,
                        "scope": "devices:core device_invites",
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/tailf96df.ts.net/devices"
            ):
                return httpx.Response(
                    200,
                    json={
                        "devices": [
                            {
                                "id": "dev-tagged",
                                "hostname": "ml-gpu-01",
                                "tags": ["tag:ml"],
                            },
                            {
                                "id": "dev-untagged",
                                "hostname": "user-macbook",
                                "tags": [],
                            },
                        ]
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/device/dev-untagged/device-invites"
            ):
                return httpx.Response(200, content=b"null")
            return httpx.Response(404)

        client = HttpxTailscaleClient(
            tailnet="tailf96df.ts.net",
            client_id="secret-client-id",
            client_secret="secret-client-secret",
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.check_connectivity()
        finally:
            await client.aclose()

        assert result.tailnet == "tailf96df.ts.net"
        assert result.oauth_ok is True
        assert result.granted_scopes == ("devices:core", "device_invites")
        assert result.total_devices == 2
        assert result.untagged_devices == 1
        assert result.tagged_devices == 1
        assert result.device_invites_ok is True
        assert result.checked_device_hostname == "user-macbook"
        for secret in (
            "secret-token-value",
            "secret-client-id",
            "secret-client-secret",
        ):
            assert secret not in repr(result)
        assert seen_paths == [
            "POST /api/v2/oauth/token",
            "GET /api/v2/tailnet/tailf96df.ts.net/devices",
            "GET /api/v2/device/dev-untagged/device-invites",
        ]

    @pytest.mark.parametrize(
        ("scope", "devices", "expected_invites_ok", "expected_hostname"),
        [
            (
                "devices:core device_invites:read",
                [{"id": "dev-u", "hostname": "user-box", "tags": []}],
                False,
                "user-box",
            ),
            (
                "devices:core device_invites:read",
                [{"id": "dev-t", "hostname": "ml-01", "tags": ["tag:ml"]}],
                False,
                None,
            ),
            (
                "all",
                [{"id": "dev-t", "hostname": "ml-01", "tags": ["tag:ml"]}],
                True,
                None,
            ),
            (
                "all:write",
                [{"id": "dev-t", "hostname": "ml-01", "tags": ["tag:ml"]}],
                True,
                None,
            ),
        ],
    )
    async def test_check_connectivity_scope_permissions(
        self,
        scope: str,
        devices: list[dict[str, object]],
        expected_invites_ok: bool,
        expected_hostname: str | None,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "tok",
                        "expires_in": 3600,
                        "scope": scope,
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/test.ts.net/devices"
            ):
                return httpx.Response(200, json={"devices": devices})
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/device/dev-u/device-invites"
            ):
                return httpx.Response(200, content=b"null")
            return httpx.Response(404)

        client = HttpxTailscaleClient(
            tailnet="test.ts.net",
            client_id="cid",
            client_secret="csec",
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.check_connectivity()
        finally:
            await client.aclose()

        assert result.device_invites_ok is expected_invites_ok
        assert result.checked_device_hostname == expected_hostname

    async def test_check_connectivity_handles_null_devices_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "tok",
                        "expires_in": 3600,
                        "scope": "devices:core device_invites",
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/test.ts.net/devices"
            ):
                return httpx.Response(200, content=b"null")
            return httpx.Response(404)

        client = HttpxTailscaleClient(
            tailnet="test.ts.net",
            client_id="cid",
            client_secret="csec",
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await client.check_connectivity()
        finally:
            await client.aclose()

        assert result.total_devices == 0
        assert result.untagged_devices == 0
        assert result.tagged_devices == 0
        assert result.device_invites_ok is True
        assert result.checked_device_hostname is None
