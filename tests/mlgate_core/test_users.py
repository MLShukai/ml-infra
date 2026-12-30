"""Tests for ``mlgate_core.usecases.users``."""

from datetime import timedelta

import pytest

from mlgate_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    TailscaleInvitePendingError,
    ValidationError,
)
from mlgate_core.ports import Registry
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.config_ops import list_config
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.status import get_status_detail, get_status_list
from mlgate_core.usecases.users import (
    delete_user,
    process_due_deletions,
    register,
    restore_user,
)
from mlgate_core.usecases.vms import (
    clone_vm,
    desktop_control,
    destroy_vm,
    extend_vm,
    rename_vm,
    request_vm,
    restart_vm,
    shutdown_vm,
    start_vm,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeKeyInspector,
    FakeMetricsClient,
    FakeNotifier,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
    seed_machines_config,
)


class TestUsersUseCases:
    async def test_register_new_and_update_email_and_pending_deletion_rejection(
        self,
        registry: Registry,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        admin_actor = Actor("d-alice", has_user_role=True, has_admin_role=True)
        notifier.dm_allowed["d-alice"] = False

        res1 = await register(
            admin_actor,
            "alice",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey laptop",
            "alice@old.example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.is_update is False
        assert res1.user.uid == 20000
        assert res1.user.is_admin is True
        assert res1.dm_ok is False
        assert res1.ts_invite_sent is True
        assert smb.users["alice"].uid == 20000
        assert [i.email for i in tailscale.invites] == ["alice@old.example.com"]
        assert tailscale.acl_syncs[-1]["admin_emails"] == ["alice@old.example.com"]
        assert any(
            n.destination == "channel:admin" and n.kind == "user_registered"
            for n in notifier.sent
        )

        # Username change on 2nd call raises ValidationError
        with pytest.raises(ValidationError):
            await register(
                admin_actor,
                "alice2",
                "",
                "alice@new.example.com",
                registry=registry,
                key_inspector=key_inspector,
                smb=smb,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # 2nd call updates ts_email, sends new invite, and resyncs ACL
        res2 = await register(
            admin_actor,
            "alice",
            "",
            "alice@new.example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.is_update is True
        assert res2.ts_email_changed is True
        assert res2.ts_invite_sent is True
        assert res2.user.ts_email == "alice@new.example.com"
        assert [i.email for i in tailscale.invites] == [
            "alice@old.example.com",
            "alice@new.example.com",
        ]
        assert tailscale.acl_syncs[-1]["admin_emails"] == ["alice@new.example.com"]

        # Pending deletion blocks re-registration
        registry.schedule_user_deletion(res1.user.id, clock.now() + timedelta(days=3))
        with pytest.raises(PermissionDeniedError):
            await register(
                admin_actor,
                "alice",
                "",
                "alice@new2.example.com",
                registry=registry,
                key_inspector=key_inspector,
                smb=smb,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

    async def test_register_handles_existing_member_and_manual_invite_fallback(
        self,
        registry: Registry,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        tailscale.existing_members.add("owner@example.com")
        tailscale.manual_invite_only = True

        res_member = await register(
            Actor("d-owner", has_user_role=True, has_admin_role=True),
            "owner",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIownerKey laptop",
            "owner@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_member.ts_already_member is True
        assert res_member.ts_invite_sent is False
        assert res_member.ts_manual_invite_required is False

        res_ext = await register(
            Actor("d-bob", has_user_role=True, has_admin_role=False),
            "bob",
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIbobKey laptop",
            "bob@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_ext.ts_already_member is False
        assert res_ext.ts_invite_sent is False
        assert res_ext.ts_manual_invite_required is True
        admin_notes = [
            n
            for n in notifier.sent
            if n.destination == "channel:admin" and n.kind == "user_registered"
        ]
        assert "Invite external users" in admin_notes[-1].message.content
        assert "bob@example.com" in admin_notes[-1].message.content

    async def test_register_requires_role_and_valid_key(
        self,
        registry: Registry,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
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
                smb=smb,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
            )

        user_actor = Actor("d-bob", has_user_role=True, has_admin_role=False)
        with pytest.raises(ValidationError):
            await register(
                user_actor,
                "bob",
                "ssh-rsa AAAAB3Nza1024weak",
                "bob@example.com",
                registry=registry,
                key_inspector=key_inspector,
                smb=smb,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
            )

    async def test_delete_restore_and_due_purge_lifecycle(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 1}))

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )

        reg_a = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await register(
            bob,
            "bob",
            "ssh-ed25519 AAAAC3NzaBobKey",
            "bob@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Alice gets the only 4090 on gpu-01; Bob enters create_queued
        vm_alice_run = await request_vm(
            alice,
            "4090-1",
            name="run",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert vm_alice_run.status == "running"

        vm_bob_q = await request_vm(
            bob,
            "4090-1",
            name="bobq",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert vm_bob_q.status == "create_queued"

        # Alice also has a start_queued and a create_queued VM
        vm_alice_cq = registry.create_vm(
            name="alice-cq",
            user_id=reg_a.user.id,
            node=None,
            vmid=None,
            ip="192.168.249.50",
            flavor="4090-1",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=clock.now() + timedelta(seconds=10),
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )
        vm_alice_sq = registry.create_vm(
            name="alice-sq",
            user_id=reg_a.user.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.51",
            flavor="4090-1",
            image="default",
            state="start_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=clock.now() + timedelta(seconds=11),
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )

        # grace_days < 1 rejected
        with pytest.raises(ValidationError):
            await delete_user(
                admin,
                "alice",
                grace_days=0,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        notifier.sent.clear()
        del_res = await delete_user(
            admin,
            "alice",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert del_res.delete_at == clock.now() + timedelta(days=30)
        assert del_res.stopped_vms == ("alice-run",)
        assert set(del_res.cancelled_queues) == {"alice-cq", "alice-sq"}
        assert del_res.smb_disabled is True
        assert "alice" in smb.disabled
        assert registry.get_vm_by_id(vm_alice_run.vm.id).state == "stopped"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_alice_cq.id).state == "destroyed"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_alice_sq.id).state == "stopped"  # type: ignore[union-attr]
        # Freed GPU dispatches Bob's queued VM!
        assert registry.get_vm_by_id(vm_bob_q.vm.id).state == "running"  # type: ignore[union-attr]
        assert any(
            n.destination == "channel:activity" and n.kind == "vms_stopped_for_delete"
            for n in notifier.sent
        )
        assert any(
            n.destination == "channel:admin" and n.kind == "delete_scheduled"
            for n in notifier.sent
        )

        # Duplicate delete raises ConflictError
        with pytest.raises(ConflictError):
            await delete_user(
                admin,
                "alice",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Restore re-enables SMB, keeps stopped VMs stopped
        rest_res = await restore_user(
            admin,
            "alice",
            registry=registry,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rest_res.user.delete_at is None
        assert rest_res.smb_enabled is True
        assert "alice" not in smb.disabled
        assert registry.get_vm_by_id(vm_alice_run.vm.id).state == "stopped"  # type: ignore[union-attr]

        # Non-pending restore raises StateError
        with pytest.raises(StateError):
            await restore_user(
                admin,
                "alice",
                registry=registry,
                smb=smb,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Schedule with 2 days grace and purge after deadline
        await delete_user(
            admin,
            "alice",
            grace_days=2,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        clock.advance(timedelta(days=2, minutes=1))

        due_res = await process_due_deletions(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert len(due_res.processed) == 1
        summary = due_res.processed[0]
        assert summary.user.deleted is True
        assert summary.smb_deleted is True
        assert "alice" not in smb.users
        assert set(summary.destroyed_vms) == {"alice-run", "alice-sq"}
        assert registry.list_ssh_keys(reg_a.user.id) == []
        assert any(
            n.destination == "channel:admin" and n.kind == "user_purged"
            for n in notifier.sent
        )

        # Re-registering same username allocates a new UID (never reused; bob got 20001 -> 20002)
        reg_again = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey2",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert reg_again.user.uid == 20002

        with pytest.raises(NotFoundError):
            await delete_user(
                admin,
                "nonexistent",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )


class TestTailscaleInviteGuard:
    async def test_pending_invite_blocks_all_non_register_commands_and_notifies_alerts(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 1}))
        tailscale.strict_membership = True

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        reg = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey alice@pc",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert reg.ts_already_member is False
        notifier.sent.clear()

        invocations = [
            (
                "/key add",
                lambda: add_keys(
                    alice,
                    "ssh-ed25519 AAAAC3NzaSecondKey alice@pc2",
                    registry=registry,
                    key_inspector=key_inspector,
                    hypervisor=hypervisor,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/key remove",
                lambda: remove_key(
                    alice,
                    "1",
                    registry=registry,
                    hypervisor=hypervisor,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/key list",
                lambda: list_keys(
                    alice,
                    registry=registry,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/request",
                lambda: request_vm(
                    alice,
                    "4090-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    smb=smb,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                ),
            ),
            (
                "/shutdown",
                lambda: shutdown_vm(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    smb=smb,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                ),
            ),
            (
                "/restart",
                lambda: restart_vm(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    smb=smb,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                ),
            ),
            (
                "/start",
                lambda: start_vm(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    smb=smb,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                ),
            ),
            (
                "/extend",
                lambda: extend_vm(
                    alice,
                    "alice-1",
                    "1h",
                    registry=registry,
                    notifier=notifier,
                    clock=clock,
                    tailscale=tailscale,
                    config=core_config,
                ),
            ),
            (
                "/clone",
                lambda: clone_vm(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/rename",
                lambda: rename_vm(
                    alice,
                    "alice-1",
                    "new",
                    registry=registry,
                    hypervisor=hypervisor,
                    metrics=metrics,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/destroy",
                lambda: destroy_vm(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    smb=smb,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                ),
            ),
            (
                "/desktop",
                lambda: desktop_control(
                    alice,
                    "alice-1",
                    registry=registry,
                    hypervisor=hypervisor,
                    notifier=notifier,
                    tailscale=tailscale,
                    config=core_config,
                ),
            ),
            (
                "/status",
                lambda: get_status_list(
                    alice,
                    "all",
                    registry=registry,
                    metrics=metrics,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/status mine",
                lambda: get_status_list(
                    alice,
                    "mine",
                    registry=registry,
                    metrics=metrics,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
            (
                "/status detail",
                lambda: get_status_detail(
                    alice,
                    "gpu-01",
                    registry=registry,
                    metrics=metrics,
                    clock=clock,
                    tailscale=tailscale,
                    notifier=notifier,
                    config=core_config,
                ),
            ),
        ]

        for expected_cmd, invoke in invocations:
            notifier.sent.clear()
            with pytest.raises(TailscaleInvitePendingError) as exc_info:
                await invoke()
            err = exc_info.value
            assert err.username == "alice"
            assert err.discord_id == "d-alice"
            assert err.ts_email == "alice@example.com"
            assert err.alert_notified is True
            assert "Tailscale" in str(err)
            assert "alice@example.com" in str(err)
            assert "/register" in str(err)

            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts"
                and n.kind == "tailscale_invite_pending"
            ]
            assert len(alerts) == 1, f"Missing alert for {expected_cmd}"
            assert "`@alice`" in alerts[0].message.content
            assert "`alice@example.com`" in alerts[0].message.content
            assert alerts[0].message.suppress_mentions is True

        # /register remains allowed while pending (e.g. to fix email typo)
        upd = await register(
            alice,
            "alice",
            "",
            "alice-fixed@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert upd.is_update is True
        assert upd.user.ts_email == "alice-fixed@example.com"

    async def test_membership_confirmation_unlocks_caches_and_resets_on_email_change(
        self,
        registry: Registry,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 1}))
        tailscale.strict_membership = True

        # Existing member on /register is confirmed immediately (zero is_member calls)
        tailscale.existing_members.add("existing@example.com")
        existing_actor = Actor("d-ex", has_user_role=True, has_admin_role=False)
        await register(
            existing_actor,
            "existing",
            "ssh-ed25519 AAAAC3NzaExistingKey",
            "existing@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        res_keys = await list_keys(
            existing_actor,
            registry=registry,
            tailscale=tailscale,
            notifier=notifier,
            config=core_config,
        )
        assert len(res_keys.keys) == 1
        assert tailscale.member_checks == []

        # Pending user becomes a member -> first command checks API, caches, 2nd skips API
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        with pytest.raises(TailscaleInvitePendingError):
            await list_keys(
                alice,
                registry=registry,
                tailscale=tailscale,
                notifier=notifier,
                config=core_config,
            )
        assert tailscale.member_checks == ["alice@example.com"]

        tailscale.existing_members.add("alice@example.com")
        keys_1 = await list_keys(
            alice,
            registry=registry,
            tailscale=tailscale,
            notifier=notifier,
            config=core_config,
        )
        assert len(keys_1.keys) == 1
        assert tailscale.member_checks == ["alice@example.com", "alice@example.com"]

        # Second call uses cached confirmation (no extra Tailscale API call)
        keys_2 = await list_keys(
            alice,
            registry=registry,
            tailscale=tailscale,
            notifier=notifier,
            config=core_config,
        )
        assert len(keys_2.keys) == 1
        assert tailscale.member_checks == ["alice@example.com", "alice@example.com"]

        # Updating email to a non-member clears cache and blocks again
        await register(
            alice,
            "alice",
            "",
            "alice2@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        with pytest.raises(TailscaleInvitePendingError) as exc_info:
            await list_keys(
                alice,
                registry=registry,
                tailscale=tailscale,
                notifier=notifier,
                config=core_config,
            )
        assert exc_info.value.ts_email == "alice2@example.com"
        assert tailscale.member_checks[-1] == "alice2@example.com"

        # Admin-only operations are not blocked even for unregistered/unconfirmed admin
        admin = Actor("d-admin", has_user_role=True, has_admin_role=True)
        cfg_res = await list_config(admin, None, registry=registry)
        assert cfg_res.items
        status_admin = await get_status_list(
            admin,
            "all",
            registry=registry,
            metrics=metrics,
            clock=clock,
            tailscale=tailscale,
            notifier=notifier,
            config=core_config,
        )
        assert status_admin.mode == "cluster"

    async def test_alert_send_failure_still_raises_invite_pending_error(
        self,
        registry: Registry,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
        monkeypatch: pytest.MonkeyPatch,
    ):
        tailscale.strict_membership = True
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        async def _boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("alerts channel down")

        monkeypatch.setattr(notifier, "send", _boom)
        with pytest.raises(TailscaleInvitePendingError) as exc_info:
            await list_keys(
                alice,
                registry=registry,
                tailscale=tailscale,
                notifier=notifier,
                config=core_config,
            )
        assert exc_info.value.alert_notified is False
