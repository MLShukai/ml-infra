"""Tests for ``mlgate_core.usecases.keys``."""

from datetime import timedelta

import pytest

from mlgate_core.errors import NotFoundError, PermissionDeniedError, ValidationError
from mlgate_core.ports import Registry
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.users import register
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeKeyInspector,
    FakeNotifier,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
)


class TestKeysUseCases:
    async def test_add_list_remove_keys_syncs_running_and_stopped_vms(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_node(make_node("gpu-01"))
        actor = Actor("d-alice", has_user_role=True, has_admin_role=False)

        reg = await register(
            actor,
            "alice",
            "ssh-ed25519 AAAAC3NzaInitialKey1 initial",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # User has one running, one stopped, one start_queued, one create_queued, one destroyed VM
        now = clock.now()
        registry.create_vm(
            name="alice-run",
            user_id=reg.user.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.1",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(hours=1),
            created_at=now,
        )
        registry.create_vm(
            name="alice-stop",
            user_id=reg.user.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.2",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=now,
        )
        registry.create_vm(
            name="alice-sq",
            user_id=reg.user.id,
            node="gpu-01",
            vmid=102,
            ip="192.168.249.3",
            flavor="4090-1",
            image="default",
            state="start_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now,
            started_at=None,
            expires_at=None,
            created_at=now,
        )
        registry.create_vm(
            name="alice-cq",
            user_id=reg.user.id,
            node=None,
            vmid=None,
            ip="192.168.249.4",
            flavor="4090-1",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now,
            started_at=None,
            expires_at=None,
            created_at=now,
        )

        # Cannot remove last key
        with pytest.raises(ValidationError) as exc:
            await remove_key(
                actor,
                "initial",
                registry=registry,
                hypervisor=hypervisor,
                clock=clock,
            )
        assert "最後の 1 本" in str(exc.value)

        # Simulate failure on vmid 101 while 100 and 102 succeed
        hypervisor.fail_vmids.add(("sync_ssh_keys", "gpu-01", 101))

        add_res = await add_keys(
            actor,
            (
                "ssh-ed25519 AAAAC3NzaInitialKey1 dup\n"
                "ssh-ed25519 AAAAC3NzaSecondKey22 second\n"
                'from="10.0.0.1" ssh-ed25519 AAAAC3bad\n'
            ),
            registry=registry,
            key_inspector=key_inspector,
            hypervisor=hypervisor,
            clock=clock,
        )
        assert add_res.added_count == 1
        assert add_res.key_results[0].ok is False
        assert "すでに" in (add_res.key_results[0].error or "")
        assert add_res.key_results[1].ok is True
        assert add_res.key_results[2].ok is False

        vm_map = {name: (ok, err) for name, ok, err in add_res.vm_results}
        assert set(vm_map.keys()) == {"alice-run", "alice-stop", "alice-sq"}
        assert vm_map["alice-run"] == (True, None)
        assert vm_map["alice-stop"][0] is False
        assert vm_map["alice-sq"] == (True, None)

        sync_calls = [c[2] for c in hypervisor.calls if c[0] == "sync_ssh_keys"]
        by_vmid = {c["vmid"]: c for c in sync_calls}
        assert by_vmid[100]["is_running"] is True
        assert by_vmid[101]["is_running"] is False
        assert by_vmid[102]["is_running"] is False

        listed = await list_keys(actor, registry=registry)
        assert len(listed.keys) == 2

        hypervisor.fail_vmids.clear()
        rem_res = await remove_key(
            actor,
            "second",
            registry=registry,
            hypervisor=hypervisor,
            clock=clock,
        )
        assert rem_res.removed_key.comment == "second"
        assert len((await list_keys(actor, registry=registry)).keys) == 1

        with pytest.raises(NotFoundError):
            await remove_key(
                actor,
                "missing-key",
                registry=registry,
                hypervisor=hypervisor,
                clock=clock,
            )

    async def test_pending_deletion_user_cannot_manage_keys(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        key_inspector: FakeKeyInspector,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        notifier: FakeNotifier,
        clock: FakeClock,
    ):
        actor = Actor("d-alice", has_user_role=True, has_admin_role=False)
        reg = await register(
            actor,
            "alice",
            "ssh-ed25519 AAAAC3NzaInitialKey1 initial",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
        )
        registry.schedule_user_deletion(reg.user.id, clock.now() + timedelta(days=1))

        with pytest.raises(PermissionDeniedError):
            await list_keys(actor, registry=registry)
        with pytest.raises(PermissionDeniedError):
            await add_keys(
                actor,
                "ssh-ed25519 AAAAC3NzaSecondKey22 second",
                registry=registry,
                key_inspector=key_inspector,
                hypervisor=hypervisor,
                clock=clock,
            )
        with pytest.raises(PermissionDeniedError):
            await remove_key(
                actor,
                "initial",
                registry=registry,
                hypervisor=hypervisor,
                clock=clock,
            )
