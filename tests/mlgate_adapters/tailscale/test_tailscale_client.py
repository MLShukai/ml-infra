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
