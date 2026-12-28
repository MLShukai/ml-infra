"""Unit and contract tests for ``HttpxTailscaleClient``."""

import json
from collections.abc import Callable
from typing import cast

import httpx
import pytest

from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.errors import ExternalServiceError, ValidationError
from mlgate_core.ports import TailscaleClient


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _build_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    clock: _FakeClock | None = None,
) -> HttpxTailscaleClient:
    transport = httpx.MockTransport(handler)
    return HttpxTailscaleClient(
        tailnet="test.ts.net",
        client_id="ts-client-id",
        client_secret="ts-client-secret",
        transport=transport,
        monotonic_clock=clock,
    )


class TestHttpxTailscaleClient:
    async def test_oauth_token_is_fetched_cached_and_refreshed_on_expiry(self):
        clock = _FakeClock(100.0)
        token_calls = 0
        seen_auth_headers: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal token_calls
            if request.url.path == "/api/v2/oauth/token":
                token_calls += 1
                return httpx.Response(
                    200,
                    json={"access_token": f"tok-{token_calls}", "expires_in": 300},
                )
            seen_auth_headers.append(request.headers.get("Authorization", ""))
            if request.method == "GET" and request.url.path.endswith("/users"):
                return httpx.Response(200, json={"users": []})
            return httpx.Response(
                200,
                json=[{"id": "inv-1", "email": "alice@example.com"}],
            )

        async with _build_client(handler, clock=clock) as client:
            ts: TailscaleClient = client
            await ts.invite_user("alice@example.com")
            clock.advance(100.0)
            await ts.invite_user("bob@example.com")
            assert token_calls == 1
            assert set(seen_auth_headers) == {"Bearer tok-1"}

            # Advance past expiry window (300 - 30 = 270s)
            clock.advance(200.0)
            await ts.invite_user("carol@example.com")
            assert token_calls == 2
            assert seen_auth_headers[-1] == "Bearer tok-2"

    async def test_invite_user_success_and_idempotent_responses(self):
        mode = "created"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if request.method == "GET" and request.url.path.endswith("/users"):
                return httpx.Response(200, json={"users": []})
            assert request.url.path == "/api/v2/tailnet/test.ts.net/user-invites"
            body = cast(list[dict[str, object]], json.loads(request.content))
            assert body[0]["email"] == "alice@example.com"
            if mode == "created":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "inv-42",
                            "email": "alice@example.com",
                            "inviteUrl": "https://login.tailscale.com/invite/inv-42",
                        }
                    ],
                )
            if mode == "already_invited":
                return httpx.Response(
                    409,
                    json={"message": "User is already invited to this tailnet"},
                )
            if mode == "already_member":
                return httpx.Response(
                    400,
                    json={"message": "User is already a member of this tailnet"},
                )
            return httpx.Response(500, json={"message": "internal error"})

        async with _build_client(handler) as client:
            res_created = await client.invite_user("alice@example.com")
            assert res_created.id == "inv-42"
            assert res_created.email == "alice@example.com"
            assert res_created.invite_url == "https://login.tailscale.com/invite/inv-42"
            assert res_created.accepted is False
            assert res_created.manual_invite_required is False

            mode = "already_invited"
            res_invited = await client.invite_user("alice@example.com")
            assert res_invited.email == "alice@example.com"
            assert res_invited.accepted is False
            assert res_invited.manual_invite_required is False

            mode = "already_member"
            res_member = await client.invite_user("alice@example.com")
            assert res_member.email == "alice@example.com"
            assert res_member.accepted is True
            assert res_member.manual_invite_required is False

            mode = "server_error"
            with pytest.raises(ExternalServiceError) as exc_info:
                await client.invite_user("alice@example.com")
            assert "500" in str(exc_info.value)

            with pytest.raises(ValidationError):
                await client.invite_user("not-an-email")

    async def test_invite_user_returns_accepted_when_already_in_tailnet_users(self):
        seen_paths: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            seen_paths.append((request.method, request.url.path))
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/test.ts.net/users"
            ):
                return httpx.Response(
                    200,
                    json={
                        "users": [
                            {
                                "id": "u123CNTRL",
                                "loginName": "Alice@Example.com",
                                "status": "active",
                            }
                        ]
                    },
                )
            raise AssertionError(
                f"Unexpected request: {request.method} {request.url.path}"
            )

        async with _build_client(handler) as client:
            res = await client.invite_user("alice@example.com")
            assert res.id == "u123CNTRL"
            assert res.email == "alice@example.com"
            assert res.invite_url is None
            assert res.accepted is True
            assert res.manual_invite_required is False
            assert seen_paths == [("GET", "/api/v2/tailnet/test.ts.net/users")]

    @pytest.mark.parametrize("invite_status", [404, 403])
    async def test_invite_user_falls_back_to_manual_invite_on_404_and_403(
        self, invite_status: int
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/test.ts.net/users"
            ):
                return httpx.Response(200, json={"users": []})
            if (
                request.method == "POST"
                and request.url.path == "/api/v2/tailnet/test.ts.net/user-invites"
            ):
                return httpx.Response(invite_status, json={"message": "not found"})
            return httpx.Response(500)

        async with _build_client(handler) as client:
            res = await client.invite_user("newuser@example.com")
            assert res.id == ""
            assert res.email == "newuser@example.com"
            assert res.invite_url is None
            assert res.accepted is False
            assert res.manual_invite_required is True

    @pytest.mark.parametrize("login_name", ["myxyy@github", "alice@passkey"])
    async def test_invite_user_skips_email_invite_api_for_non_email_idp_login(
        self, login_name: str
    ):
        seen_paths: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            seen_paths.append((request.method, request.url.path))
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/test.ts.net/users"
            ):
                return httpx.Response(200, json={"users": []})
            raise AssertionError(
                f"Unexpected request: {request.method} {request.url.path}"
            )

        async with _build_client(handler) as client:
            res = await client.invite_user(login_name)
            assert res.id == ""
            assert res.email == login_name
            assert res.invite_url is None
            assert res.accepted is False
            assert res.manual_invite_required is True
            assert seen_paths == [("GET", "/api/v2/tailnet/test.ts.net/users")]

    async def test_github_login_is_matched_for_membership_and_acl_sync(self):
        posted_policies: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if request.method == "GET" and request.url.path.endswith("/users"):
                return httpx.Response(
                    200,
                    json={
                        "users": [
                            {
                                "id": "u-gh",
                                "loginName": "myxyy@github",
                                "status": "active",
                            }
                        ]
                    },
                )
            if request.method == "GET" and request.url.path.endswith("/acl"):
                return httpx.Response(
                    200,
                    json={
                        "groups": {},
                        "acls": [
                            {
                                "action": "accept",
                                "src": ["stale@github"],
                                "dst": ["192.168.249.9:*"],
                            }
                        ],
                    },
                    headers={"ETag": '"etag-gh"'},
                )
            if request.method == "POST" and request.url.path.endswith("/acl"):
                posted_policies.append(
                    cast(dict[str, object], json.loads(request.content))
                )
                return httpx.Response(200, json={})
            raise AssertionError(
                f"Unexpected request: {request.method} {request.url.path}"
            )

        async with _build_client(handler) as client:
            assert await client.is_member("MyXyy@GitHub") is True
            inv = await client.invite_user("myxyy@github")
            assert inv.accepted is True
            assert inv.manual_invite_required is False

            await client.sync_acl(
                ["admin@github"],
                {"myxyy@github": ["192.168.249.12"]},
                vm_subnet_cidr="192.168.248.0/22",
                infra_cidr="192.168.248.0/22",
            )

        assert posted_policies[-1]["groups"] == {
            "group:mlgate-admins": ["admin@github"]
        }
        assert posted_policies[-1]["acls"] == [
            {
                "action": "accept",
                "src": ["group:mlgate-admins"],
                "dst": ["192.168.248.0/22:*"],
            },
            {
                "action": "accept",
                "src": ["myxyy@github"],
                "dst": ["192.168.249.12:*"],
            },
        ]

    @pytest.mark.parametrize(
        ("users_payload", "expected"),
        [
            (
                [{"id": "u1", "loginName": "Alice@Example.com", "status": "active"}],
                True,
            ),
            (
                [{"id": "u1", "loginName": "alice@example.com", "status": "idle"}],
                True,
            ),
            (
                [
                    {
                        "id": "u1",
                        "loginName": "alice@example.com",
                        "status": "needs-approval",
                    }
                ],
                False,
            ),
            (
                [{"id": "u1", "loginName": "alice@example.com", "status": "suspended"}],
                False,
            ),
            (
                [
                    {
                        "id": "u1",
                        "loginName": "alice@example.com",
                        "status": "over-billing-limit",
                    }
                ],
                False,
            ),
            (
                [{"id": "u1", "loginName": "alice@example.com", "status": "deleted"}],
                False,
            ),
            ([], False),
        ],
    )
    async def test_is_member_checks_active_and_idle_status_only(
        self, users_payload: list[dict[str, object]], expected: bool
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            assert request.method == "GET"
            assert request.url.path == "/api/v2/tailnet/test.ts.net/users"
            return httpx.Response(200, json={"users": users_payload})

        async with _build_client(handler) as client:
            assert await client.is_member("alice@example.com") is expected
            assert await client.is_member("Alice@Example.COM") is expected

    async def test_is_member_raises_external_service_error_on_api_failure(self):
        mode = "http_500"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if mode == "http_500":
                return httpx.Response(500, json={"message": "upstream failure"})
            if mode == "bad_json":
                return httpx.Response(200, content=b"not-json")
            return httpx.Response(200, json={"users": "not-a-list"})

        async with _build_client(handler) as client:
            with pytest.raises(ExternalServiceError) as exc_info:
                await client.is_member("alice@example.com")
            assert "500" in str(exc_info.value)

            mode = "bad_json"
            with pytest.raises(ExternalServiceError):
                await client.is_member("alice@example.com")

            mode = "bad_shape"
            with pytest.raises(ExternalServiceError):
                await client.is_member("alice@example.com")

            with pytest.raises(ValidationError):
                await client.is_member("invalid-email")

    async def test_invite_user_does_not_treat_needs_approval_as_accepted_member(self):
        seen_paths: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            seen_paths.append((request.method, request.url.path))
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "users": [
                            {
                                "id": "u-pending",
                                "loginName": "alice@example.com",
                                "status": "needs-approval",
                            }
                        ]
                    },
                )
            return httpx.Response(404, json={"message": "not found"})

        async with _build_client(handler) as client:
            res = await client.invite_user("alice@example.com")
            assert res.accepted is False
            assert res.manual_invite_required is True
            assert seen_paths == [
                ("GET", "/api/v2/tailnet/test.ts.net/users"),
                ("POST", "/api/v2/tailnet/test.ts.net/user-invites"),
            ]

    async def test_sync_acl_preserves_unmanaged_sections_and_replaces_managed_rules(
        self,
    ):
        initial_policy: dict[str, object] = {
            "tagOwners": {"tag:subnet-router": ["group:ops"]},
            "autoApprovers": {
                "routes": {
                    "192.168.249.0/24": ["tag:subnet-router"],
                    "192.168.250.0/24": ["tag:subnet-router"],
                    "192.168.251.0/24": ["tag:subnet-router"],
                }
            },
            "hosts": {"router": "192.168.250.2"},
            "ssh": [
                {
                    "action": "accept",
                    "src": ["group:ops"],
                    "dst": ["tag:subnet-router"],
                    "users": ["autogroup:nonroot"],
                }
            ],
            "nodeAttrs": [{"target": ["*"], "attr": ["funnel"]}],
            "tests": [{"src": "group:ops", "accept": ["tag:subnet-router:22"]}],
            "groups": {
                "group:ops": ["ops@example.com"],
                "group:mlgate-admins": ["stale-admin@example.com"],
            },
            "acls": [
                {
                    "action": "accept",
                    "src": ["group:ops"],
                    "dst": ["tag:subnet-router:*"],
                },
                {
                    "action": "accept",
                    "src": ["alice@example.com"],
                    "dst": ["tag:shared:*"],
                },
                {
                    "action": "accept",
                    "src": ["group:mlgate-admins"],
                    "dst": ["192.168.248.0/22:*"],
                },
                {
                    "action": "accept",
                    "src": ["stale-user@example.com"],
                    "dst": ["192.168.249.5:*"],
                },
            ],
        }
        posted_policies: list[dict[str, object]] = []
        posted_if_match: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            assert request.url.path == "/api/v2/tailnet/test.ts.net/acl"
            if request.method == "GET":
                assert request.headers.get("Accept") == "application/json"
                return httpx.Response(
                    200,
                    json=initial_policy,
                    headers={"ETag": '"etag-v1"'},
                )
            if request.method == "POST":
                posted_if_match.append(request.headers.get("If-Match"))
                posted_policies.append(
                    cast(dict[str, object], json.loads(request.content))
                )
                return httpx.Response(200, json={})
            return httpx.Response(405)

        async with _build_client(handler) as client:
            await client.sync_acl(
                ["admin@example.com"],
                {
                    "alice@example.com": ["192.168.249.10", "192.168.249.2"],
                    "idle@example.com": [],
                },
                vm_subnet_cidr="192.168.248.0/22",
                infra_cidr="192.168.248.0/22",
            )

        assert posted_if_match == ['"etag-v1"']
        assert len(posted_policies) == 1
        result = posted_policies[0]

        # Non-managed sections are completely preserved.
        assert result["tagOwners"] == initial_policy["tagOwners"]
        assert result["autoApprovers"] == initial_policy["autoApprovers"]
        assert result["hosts"] == initial_policy["hosts"]
        assert result["ssh"] == initial_policy["ssh"]
        assert result["nodeAttrs"] == initial_policy["nodeAttrs"]
        assert result["tests"] == initial_policy["tests"]

        # Groups preserve group:ops and update group:mlgate-admins.
        assert result["groups"] == {
            "group:ops": ["ops@example.com"],
            "group:mlgate-admins": ["admin@example.com"],
        }

        # Non-managed ACLs remain, stale managed ACLs replaced/removed.
        assert result["acls"] == [
            {
                "action": "accept",
                "src": ["group:ops"],
                "dst": ["tag:subnet-router:*"],
            },
            {
                "action": "accept",
                "src": ["alice@example.com"],
                "dst": ["tag:shared:*"],
            },
            {
                "action": "accept",
                "src": ["group:mlgate-admins"],
                "dst": ["192.168.248.0/22:*"],
            },
            {
                "action": "accept",
                "src": ["alice@example.com"],
                "dst": ["192.168.249.10:*", "192.168.249.2:*"],
            },
        ]

    @pytest.mark.parametrize("conflicts_before_success", [1, 2, 3])
    async def test_sync_acl_retries_on_412_up_to_3_times(
        self, conflicts_before_success: int
    ):
        get_count = 0
        post_count = 0
        seen_if_match: list[str | None] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal get_count, post_count
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if request.method == "GET":
                get_count += 1
                return httpx.Response(
                    200,
                    json={"groups": {}, "acls": []},
                    headers={"ETag": f'"etag-{get_count}"'},
                )
            if request.method == "POST":
                post_count += 1
                seen_if_match.append(request.headers.get("If-Match"))
                if post_count <= conflicts_before_success:
                    return httpx.Response(412, json={"message": "etag mismatch"})
                return httpx.Response(200, json={})
            return httpx.Response(405)

        async with _build_client(handler) as client:
            await client.sync_acl(
                ["admin@example.com"],
                {},
                vm_subnet_cidr="192.168.248.0/22",
                infra_cidr="192.168.248.0/22",
            )

        assert get_count == conflicts_before_success + 1
        assert post_count == conflicts_before_success + 1
        assert seen_if_match == [
            f'"etag-{idx}"' for idx in range(1, conflicts_before_success + 2)
        ]

    async def test_sync_acl_fails_on_4th_412(self):
        get_count = 0
        post_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal get_count, post_count
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200, json={"access_token": "tok", "expires_in": 3600}
                )
            if request.method == "GET":
                get_count += 1
                return httpx.Response(
                    200,
                    json={"groups": {}, "acls": []},
                    headers={"ETag": f'"etag-{get_count}"'},
                )
            if request.method == "POST":
                post_count += 1
                return httpx.Response(412, json={"message": "etag mismatch"})
            return httpx.Response(405)

        async with _build_client(handler) as client:
            with pytest.raises(ExternalServiceError) as exc_info:
                await client.sync_acl(
                    ["admin@example.com"],
                    {},
                    vm_subnet_cidr="192.168.248.0/22",
                    infra_cidr="192.168.248.0/22",
                )

        assert "412" in str(exc_info.value)
        assert get_count == 4
        assert post_count == 4
