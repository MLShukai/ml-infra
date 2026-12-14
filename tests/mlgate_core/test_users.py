"""Tests for user registration, deletion lifecycle, restore, and due purge."""

from datetime import timedelta

import pytest

from mlgate_core.errors import ConflictError, PermissionDeniedError, ValidationError
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.periodic import run_1m_tasks
from mlgate_core.usecases.users import (
    delete_user,
    process_due_deletions,
    register,
    restore_user,
)
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestUsersUseCases:
    async def test_first_register_and_reregister_email_update(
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
        registry.upsert_machine(make_machine("gpu-a"))
        actor = Actor("d-alice", has_user_role=True, has_admin_role=False)
        notifier.dm_allowed["d-alice"] = False

        res1 = await register(
            actor,
            "alice",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey laptop",
            "alice@old.example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.is_update is False
        assert res1.user.uid == 20000
        assert res1.dm_ok is False
        assert nas.dirs["alice"] == 20000
        assert any(n.destination == "channel:admin" for n in notifier.sent)
        assert registry.get_bot_state("next_backup_due_at") is not None

        # Simulate existing account with pending invite
        inv = await tailscale.create_device_invite("dev-1", "alice@old.example.com")
        registry.upsert_account(
            user_id=res1.user.id,
            machine="gpu-a",
            state="active",
            keys_synced=True,
            ts_invite_id=inv.id,
            created_at=clock.now(),
        )

        # Reject username change on re-registration
        with pytest.raises(ValidationError):
            await register(
                actor,
                "alice2",
                "",
                "alice@new.example.com",
                registry=registry,
                key_inspector=key_inspector,
                nas=nas,
                tailscale=tailscale,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        res2 = await register(
            actor,
            "alice",
            "",
            "alice@new.example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.is_update is True
        assert res2.ts_email_changed is True
        assert res2.invites_cleared == 1
        assert inv.id in tailscale.deleted_invites
        assert registry.get_account(res1.user.id, "gpu-a").ts_invite_id is None  # type: ignore[union-attr]

    async def test_register_requires_role_and_valid_key(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
    ):
        no_role = Actor("d-norole", has_user_role=False, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await register(
                no_role,
                "bob",
                "ssh-ed25519 AAAAC3valid",
                "bob@example.com",
                registry=registry,
                key_inspector=key_inspector,
                nas=nas,
                tailscale=tailscale,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )

        user_actor = Actor("d-bob", has_user_role=True, has_admin_role=False)
        with pytest.raises(ValidationError):
            await register(
                user_actor,
                "bob",
                "ssh-rsa AAAAB3Nza2048weak",
                "bob@example.com",
                registry=registry,
                key_inspector=key_inspector,
                nas=nas,
                tailscale=tailscale,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )

    async def test_delete_restore_and_due_purge_lifecycle(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        backup: FakeBackupRunner,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        m = make_machine("gpu-a")
        registry.upsert_machine(m)
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )

        reg = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        inv = await tailscale.create_device_invite("dev-1", "alice@example.com")
        registry.upsert_account(
            user_id=reg.user.id,
            machine="gpu-a",
            state="active",
            keys_synced=True,
            ts_invite_id=inv.id,
            created_at=clock.now(),
        )
        await machine_agent.account_create(
            m, "alice", reg.user.uid, ["ssh-ed25519 AAAAC3NzaAliceKey"]
        )
        await machine_agent.request(m, "alice", 3600)

        notifier.sent.clear()
        del_res = await delete_user(
            admin,
            "alice",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert del_res.delete_at == clock.now() + timedelta(days=30)
        # No DM to deleted user
        assert not any(n.destination == "dm:d-alice" for n in notifier.sent)
        assert any(
            n.destination == "channel:admin" and n.kind == "delete_scheduled"
            for n in notifier.sent
        )
        assert any(
            n.destination == "channel:activity" and n.kind == "released"
            for n in notifier.sent
        )
        # Key removed from machine
        assert ("gpu-a", "alice") not in machine_agent.machine_keys
        # Duplicate delete raises ConflictError
        with pytest.raises(ConflictError):
            await delete_user(
                admin,
                "alice",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )

        # Restore restores keyfile
        rest_res = await restore_user(
            admin,
            "alice",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rest_res.user.delete_at is None
        assert ("gpu-a", "alice") in machine_agent.machine_keys

        # Schedule deletion with 2 days grace and advance clock
        await delete_user(
            admin,
            "alice",
            grace_days=2,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        clock.advance(timedelta(days=2, minutes=1))

        due_res = await process_due_deletions(
            registry=registry,
            machine_agent=machine_agent,
            nas=nas,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert len(due_res.processed) == 1
        assert due_res.processed[0].nas_removed is True
        assert "alice" not in nas.dirs
        assert registry.list_ssh_keys(reg.user.id) == []
        assert inv.id in tailscale.deleted_invites
        assert any(n.kind == "tailscale_revoke" for n in notifier.sent)

        # Re-registering same username after purge allocates new UID
        reg_again = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey2",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert reg_again.user.uid == 20001

        # Verify inline released was posted to #ml-activity on delete_user above
        # and verify inline handover with expires + desktop_credentials DM on delete_user
        bob_actor = Actor("d-bob", has_user_role=True, has_admin_role=False)
        await register(
            bob_actor,
            "bob",
            "ssh-ed25519 AAAAC3NzaBobKey",
            "bob@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        m_rd = make_machine("gpu-rd", tags=("nvidia", "debian", "remote-desktop"))
        registry.upsert_machine(m_rd)
        await machine_agent.request(m_rd, "alice", 3600)
        await machine_agent.request(m_rd, "bob", 7200, desktop=True)
        notifier.sent.clear()

        await delete_user(
            admin,
            "alice",
            registry=registry,
            machine_agent=machine_agent,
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
        assert any(
            n.kind == "handover" and n.destination == "channel:activity"
            for n in notifier.sent
        )

        # 5m debounced backup runs once due
        assert backup.runs == 0
        clock.advance(timedelta(minutes=5))
        m1 = await run_1m_tasks(
            registry=registry,
            machine_agent=machine_agent,
            metrics=metrics,
            notifier=notifier,
            backup=backup,
            clock=clock,
            config=core_config,
        )
        assert m1.backup_ran is True
        assert backup.runs == 1
