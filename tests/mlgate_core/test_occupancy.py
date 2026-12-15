"""Tests for occupancy: request, release, wipe, desktop, maintenance, role strip."""

from datetime import timedelta

import pytest

from mlgate_core.errors import PermissionDeniedError, ValidationError
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.occupancy import (
    desktop_control,
    maintenance_control,
    release_machines,
    request_machines,
    wipe_machines,
)
from mlgate_core.usecases.periodic import poll_events_1m
from mlgate_core.usecases.users import register
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeNasManager,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestOccupancyUseCases:
    async def _register_user(
        self,
        discord_id: str,
        username: str,
        *,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        is_admin: bool = False,
    ):
        actor = Actor(discord_id, has_user_role=True, has_admin_role=is_admin)
        return await register(
            actor,
            username,
            f"ssh-ed25519 AAAAC3Nza{username}Key {username}",
            f"{username}@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )

    async def test_request_desktop_tag_check_and_tailscale_invite_and_inline_dedup(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(make_machine("gpu-a", tags=("nvidia", "debian")))
        registry.upsert_machine(
            make_machine(
                "gpu-rd",
                ts_device_id="dev-rd",
                tags=("nvidia", "debian", "remote-desktop"),
                sort_order=2,
            )
        )
        await self._register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        await self._register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)

        # desktop=True on non-remote-desktop machine rejects per-machine
        bad_res = await request_machines(
            alice,
            "gpu-a, gpu-rd",
            "2d",
            desktop=True,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert bad_res.outcomes[0].ok is False
        assert "remote-desktop" in (bad_res.outcomes[0].error or "")
        assert bad_res.outcomes[1].ok is True
        assert bad_res.outcomes[1].status == "acquired"
        assert bad_res.outcomes[1].first_time_machine is True
        assert bad_res.outcomes[1].desktop_credentials is not None
        assert any(n.kind == "tailscale_invite" for n in notifier.sent)
        assert any(n.kind == "desktop_credentials" for n in notifier.sent)
        assert any(
            n.kind == "acquired" and n.destination == "channel:activity"
            for n in notifier.sent
        )

        # Simulate leftover on gpu-a before bob requests it
        machine_agent.leftovers["gpu-a"] = ["alice"]
        notifier.sent.clear()
        bob_res = await request_machines(
            bob,
            "gpu-a, gpu-rd",
            "1d",
            desktop=False,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert bob_res.outcomes[0].status == "acquired"
        assert bob_res.outcomes[1].status == "queued"
        assert bob_res.outcomes[1].position == 1
        # Inline leftover_killed DM + booked DM + activity
        assert any(
            n.kind == "leftover_killed" and n.destination == "dm:d-alice"
            for n in notifier.sent
        )
        assert any(
            n.kind == "booked" and n.destination == "dm:d-alice" for n in notifier.sent
        )

        # poll_events_1m MUST NOT double-notify inline events
        notifier.sent.clear()
        poll_res = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert poll_res.events_processed == 0
        assert notifier.sent == []

        # Handover on alice's release of gpu-rd
        rel_res = await release_machines(
            alice,
            "gpu-rd",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rel_res.outcomes[0].status == "handover"
        assert rel_res.outcomes[0].new_holder == "bob"
        assert any(
            n.kind == "handover" and n.destination == "dm:d-bob" for n in notifier.sent
        )
        assert any(
            n.kind == "handover" and n.destination == "dm:d-alice"
            for n in notifier.sent
        )

    async def test_stripped_role_keeps_active_occupancy_until_expiry(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
    ):
        m = make_machine("gpu-a")
        registry.upsert_machine(m)
        await self._register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        await request_machines(
            alice,
            "gpu-a",
            "1d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
        )
        assert machine_agent.holders["gpu-a"][0] == "alice"

        # Strip ml-user role
        stripped = Actor("d-alice", has_user_role=False, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await release_machines(
                stripped,
                "gpu-a",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )
        # Machine-side holder stays intact until normal expiry
        assert machine_agent.holders["gpu-a"][0] == "alice"

    async def test_wipe_desktop_and_maintenance(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(
            make_machine("gpu-rd", tags=("nvidia", "debian", "remote-desktop"))
        )
        await self._register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )

        await request_machines(
            alice,
            "gpu-rd",
            "1d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        desk_on = await desktop_control(
            alice,
            "gpu-rd",
            "on",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert desk_on.outcomes[0].ok is True
        assert desk_on.outcomes[0].credentials is not None

        desk_off = await desktop_control(
            alice,
            "gpu-rd",
            "off",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert desk_off.outcomes[0].state == "off"

        notifier.sent.clear()
        wipe_res = await wipe_machines(
            alice,
            "gpu-rd",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert wipe_res.outcomes[0].account_purged is True
        assert wipe_res.outcomes[0].ts_invite_deleted is True
        assert wipe_res.outcomes[0].manual_revoke_required is True
        assert any(
            n.kind == "tailscale_revoke" and n.destination == "channel:admin"
            for n in notifier.sent
        )
        assert any(
            n.kind == "released" and n.destination == "channel:activity"
            for n in notifier.sent
        )

        maint_res = await maintenance_control(
            admin,
            "gpu-rd",
            True,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert maint_res.outcomes[0].maintenance is True
        assert machine_agent.maintenance_flags["gpu-rd"] is True
        clock.advance(timedelta(minutes=1))

        # Wipe triggering handover with desktop=True sends expires + desktop_credentials DM
        await maintenance_control(
            admin,
            "gpu-rd",
            False,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await self._register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        await request_machines(
            alice,
            "gpu-rd",
            "1d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await request_machines(
            bob,
            "gpu-rd",
            "2d",
            desktop=True,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        notifier.sent.clear()
        await wipe_machines(
            alice,
            "gpu-rd",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert any(
            n.kind == "handover"
            and n.destination == "dm:d-bob"
            and "期限不明" not in n.message.content
            for n in notifier.sent
        )
        assert any(
            n.kind == "desktop_credentials" and n.destination == "dm:d-bob"
            for n in notifier.sent
        )

    async def test_request_minute_duration_when_min_duration_lowered(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(make_machine("gpu-fast"))
        registry.upsert_machine(make_machine("gpu-std", sort_order=2))
        await self._register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)

        # Default 1h minimum rejects minute durations
        with pytest.raises(ValidationError):
            await request_machines(
                alice,
                "gpu-fast",
                "5m",
                registry=registry,
                machine_agent=machine_agent,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Lowering request.min_duration on gpu-fast enables minute durations
        registry.set_setting(
            key="request.min_duration",
            scope="gpu-fast",
            value="5m",
            updated_by=None,
            updated_at=clock.now(),
        )
        ok_res = await request_machines(
            alice,
            "gpu-fast, gpu-std",
            "10m",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ok_res.duration_s == 600
        assert ok_res.outcomes[0].ok is True
        assert ok_res.outcomes[0].status == "acquired"
        assert ok_res.outcomes[1].ok is False
        assert "1h〜336h" in (ok_res.outcomes[1].error or "")

        # Below lowered minute min_duration formats min bound in minutes
        too_short = await request_machines(
            alice,
            "gpu-fast",
            "1m",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert too_short.outcomes[0].ok is False
        assert "5m〜336h" in (too_short.outcomes[0].error or "")

    async def test_dm_blocked_request_and_desktop_report_ephemerally_without_public_fallback(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(
            make_machine("gpu-rd", tags=("nvidia", "remote-desktop"))
        )
        await self._register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        notifier.dm_allowed["d-alice"] = False
        notifier.sent.clear()

        req_res = await request_machines(
            alice,
            "gpu-rd",
            "2h",
            desktop=True,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_res.outcomes[0].ok is True
        assert req_res.outcomes[0].dm_blocked is True
        assert not any(n.destination == "channel:general" for n in notifier.sent)

        notifier.sent.clear()
        desk_res = await desktop_control(
            alice,
            "gpu-rd",
            "on",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert desk_res.outcomes[0].ok is True
        assert desk_res.outcomes[0].dm_blocked is True
        assert not any(n.destination == "channel:general" for n in notifier.sent)

        # When admin turns on desktop for another user whose DM is blocked,
        # fallback to channel:general IS emitted since the target user has no interaction.
        admin = Actor("d-admin", has_user_role=True, has_admin_role=True)
        notifier.sent.clear()
        admin_desk_res = await desktop_control(
            admin,
            "gpu-rd",
            "on",
            admin=True,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert admin_desk_res.outcomes[0].ok is True
        assert admin_desk_res.outcomes[0].dm_blocked is False
        assert any(
            n.destination == "channel:general" and n.kind == "dm_blocked_fallback"
            for n in notifier.sent
        )

        # Self /release triggering handover suppresses public fallback for actor's own DM
        await self._register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        await request_machines(
            bob,
            "gpu-rd",
            "2h",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        notifier.sent.clear()
        rel_res = await release_machines(
            alice,
            "gpu-rd",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rel_res.outcomes[0].ok is True
        assert rel_res.outcomes[0].status == "handover"
        assert rel_res.outcomes[0].dm_blocked is True
        assert not any(n.destination == "channel:general" for n in notifier.sent)

        # Even if machine_agent.request rejects (res.ok=False) after a blocked invite DM,
        # dm_blocked is preserved on the outcome.
        registry.upsert_machine(make_machine("gpu-maint", ts_device_id="dev-maint"))
        machine_agent.maintenance_flags["gpu-maint"] = True
        notifier.sent.clear()
        maint_req = await request_machines(
            alice,
            "gpu-maint",
            "2h",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert maint_req.outcomes[0].ok is False
        assert maint_req.outcomes[0].ts_invite_sent is True
        assert maint_req.outcomes[0].dm_blocked is True
        assert not any(n.destination == "channel:general" for n in notifier.sent)
