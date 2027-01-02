"""Tests for ``mlgate_core.usecases.vms``."""

import asyncio
from datetime import timedelta

import pytest

from mlgate_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    ValidationError,
)
from mlgate_core.machines import parse_machines_data
from mlgate_core.ports import Registry
from mlgate_core.types import Actor, CoreConfig, NodeGpuInfo
from mlgate_core.usecases.periodic import run_1m_tasks
from mlgate_core.usecases.users import register
from mlgate_core.usecases.vms import (
    change_vm,
    clone_vm,
    desktop_control,
    destroy_vm,
    dispatch_queue,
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


async def _register_user(
    discord_id: str,
    username: str,
    *,
    registry: Registry,
    key_inspector: FakeKeyInspector,
    smb: FakeSmbGateway,
    tailscale: FakeTailscaleClient,
    notifier: FakeNotifier,
    clock: FakeClock,
    core_config: CoreConfig,
    is_admin: bool = False,
) -> Actor:
    actor = Actor(discord_id, has_user_role=True, has_admin_role=is_admin)
    await register(
        actor,
        username,
        f"ssh-ed25519 AAAAC3Nza{username}Key {username}@pc",
        f"{username}@example.com",
        registry=registry,
        key_inspector=key_inspector,
        smb=smb,
        tailscale=tailscale,
        notifier=notifier,
        clock=clock,
        config=core_config,
    )
    return actor


class TestRequestAndRollback:
    async def test_request_best_fit_default_desktop_dm_block_and_rejects_raw(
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
        cfg = seed_machines_config(registry)
        # Seed gpu_types default power limit and node-specific override on gpu-01
        cfg_with_limits = cfg.to_dict()
        gpu_types_dict = cfg_with_limits["gpu_types"]
        assert isinstance(gpu_types_dict, dict)
        gpu_types_dict["rtx4090"]["power_limit_watts"] = 350
        seed_machines_config(registry, parse_machines_data(cfg_with_limits))

        # gpu-01 has 2x4090 with node override 300W, gpu-02 has 4x4090 -> Best-Fit picks gpu-01 for 4090-1
        registry.upsert_node(
            make_node(
                "gpu-01",
                gpus={"rtx4090": 2},
                power_limit_watts={"rtx4090": 300},
            )
        )
        registry.upsert_node(
            make_node("gpu-02", gpus={"rtx4090": 4}, cpu_cores=64, ram_gb=256)
        )

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        notifier.dm_allowed["d-alice"] = False
        notifier.sent.clear()

        # First request with desktop image and DM blocked -> ephemeral fallback, NO #general post
        res1 = await request_vm(
            alice,
            "4090-1",
            duration="2h",
            image="desktop",
            name="work",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.status == "running"
        assert res1.vm.node == "gpu-01"
        assert res1.vm.name == "alice-work"
        assert res1.is_first_request is True
        assert res1.dm_blocked is True
        assert res1.desktop_credentials is not None
        assert res1.user_guide_url == core_config.user_guide_url
        assert not any(n.destination == "channel:general" for n in notifier.sent)
        first_cfg_call = [
            c
            for c in hypervisor.calls
            if c[0] == "configure_guest" and c[2]["vmid"] == res1.vm.vmid
        ][-1]
        assert first_cfg_call[2]["gpu_power_limits"] == {"rtx4090": 300}

        # Second request with default image -> configures SMB + power limits, no desktop
        res2 = await request_vm(
            alice,
            "4090-1",
            image="default",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.status == "running"
        assert res2.is_first_request is False
        assert res2.vm.name == "alice-1"
        default_cfg_call = [
            c
            for c in hypervisor.calls
            if c[0] == "configure_guest" and c[2]["vmid"] == res2.vm.vmid
        ][-1]
        assert default_cfg_call[2]["image"] == "default"
        assert default_cfg_call[2]["smb_secret"] is not None
        assert default_cfg_call[2]["gpu_power_limits"] == {"rtx4090": 300}
        assert not any(
            c[0] == "setup_desktop" and c[2]["vmid"] == res2.vm.vmid
            for c in hypervisor.calls
        )

        # raw image is removed and must be rejected
        with pytest.raises(ValidationError) as exc_raw:
            await request_vm(
                alice,
                "4090-1",
                image="raw",  # type: ignore[arg-type]
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "default / desktop" in str(exc_raw.value)

    async def test_request_vm_max_per_user_queue_fallback_and_no_capable_node(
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
        registry.set_setting(
            key="vm.max_per_user",
            scope="*",
            value="2",
            updated_by=None,
            updated_at=clock.now(),
        )

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        r1 = await request_vm(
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
        )
        assert r1.status == "running"

        # 2nd request queues when gpu-01 is full
        r2 = await request_vm(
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
        )
        assert r2.status == "create_queued"
        assert r2.queue_position == 1

        # 3rd request hits vm.max_per_user = 2
        with pytest.raises(ValidationError) as exc_max:
            await request_vm(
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
            )
        assert "上限" in str(exc_max.value)

        # Flavor with no capable node in cluster raises StateError
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        with pytest.raises(StateError):
            await request_vm(
                bob,
                "radeon-set",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

    async def test_request_vm_partial_failure_rolls_back_proxmox_ip_and_acl(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        tailscale.acl_syncs.clear()
        hypervisor.fail_methods.add(("configure_guest", "gpu-01"))

        with pytest.raises(RuntimeError, match="configure_guest"):
            await request_vm(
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
            )

        assert registry.list_vms(include_destroyed=True) == []
        assert registry.list_live_vm_ips() == set()
        assert any(c[0] == "destroy_vm" for c in hypervisor.calls)
        assert tailscale.acl_syncs == []


class TestVmLifecycleStartExtendCloneDestroy:
    async def test_shutdown_start_with_flavor_change_identity_regen_and_guards(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        admin = await _register_user(
            "d-admin",
            "gopadmin",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
            is_admin=True,
        )

        req = await request_vm(
            alice,
            "4090-1",
            name="train",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Another non-admin user cannot shutdown/start/extend/clone/destroy Alice's VM
        bob_other = await _register_user(
            "d-bob2",
            "bobother",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        with pytest.raises(PermissionDeniedError):
            await shutdown_vm(
                bob_other,
                "alice-train",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Admin shutdown of alice's VM logs to #admin
        notifier.sent.clear()
        sd = await shutdown_vm(
            admin,
            "alice-train",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert sd.previous_state == "running"
        assert sd.vm.state == "stopped"
        assert sd.vm.assigned_gpus is None
        assert any(
            n.destination == "channel:admin" and n.kind == "admin_vm_stopped"
            for n in notifier.sent
        )

        # Maintenance rejects /start without queueing
        registry.set_node_maintenance("gpu-01", True)
        with pytest.raises(StateError):
            await start_vm(
                alice,
                "alice-train",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert registry.get_vm_by_id(req.vm.id).state == "stopped"  # type: ignore[union-attr]

        registry.set_node_maintenance("gpu-01", False)
        # Mark needs_identity_regen=True and start with in-node flavor change 4090-1 -> 4090-2
        registry.update_vm(req.vm.id, needs_identity_regen=True)
        st = await start_vm(
            alice,
            "alice-train",
            flavor_name="4090-2",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert st.status == "running"
        assert st.flavor_changed is True
        assert st.vm.flavor == "4090-2"
        assert len(st.vm.assigned_gpus or ()) == 2
        assert st.vm.needs_identity_regen is False
        cfg_call = [
            c
            for c in hypervisor.calls
            if c[0] == "configure_guest" and c[2]["vmid"] == req.vm.vmid
        ][-1]
        assert cfg_call[2]["regenerate_identity"] is True

        # Non-active node state rejects /start
        await shutdown_vm(
            alice,
            "alice-train",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        registry.update_node_state("gpu-01", "retiring")
        with pytest.raises(StateError):
            await start_vm(
                alice,
                "alice-train",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

    async def test_start_queued_cancel_via_shutdown_and_extend_conflicts(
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Alice creates & stops a VM, then Bob occupies the single GPU
        a_vm = (
            await request_vm(
                alice,
                "4090-1",
                name="a1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        await shutdown_vm(
            alice,
            a_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        b_vm = (
            await request_vm(
                bob,
                "4090-1",
                name="b1",
                duration="1d",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm

        # Bob can extend while no queue exists, up to max_duration (14d)
        ext = await extend_vm(
            bob,
            b_vm.name,
            "2d",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ext.new_expires_at == clock.now() + timedelta(days=3)

        with pytest.raises(ValidationError):
            await extend_vm(
                bob,
                b_vm.name,
                "2w",
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Alice requests start -> enters start_queued
        st_q = await start_vm(
            alice,
            a_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert st_q.status == "start_queued"

        # Bob cannot extend while Alice's start_queued conflicts on gpu-01
        with pytest.raises(ConflictError):
            await extend_vm(
                bob,
                b_vm.name,
                "1h",
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Alice cancels start_queued via shutdown_vm
        cancel = await shutdown_vm(
            alice,
            a_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert cancel.previous_state == "start_queued"
        assert cancel.vm.state == "stopped"

    async def test_clone_destroy_and_desktop_control(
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Desktop VM: desktop_control issues credentials and handles DM block
        desk_vm = (
            await request_vm(
                alice,
                "4090-1",
                image="desktop",
                name="desk",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        notifier.dm_allowed["d-alice"] = False
        d_info = await desktop_control(
            alice,
            desk_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            config=core_config,
        )
        assert d_info.dm_blocked is True
        assert d_info.credentials.username == "alice"

        # Bob queues behind Alice
        bob_q = (
            await request_vm(
                bob,
                "4090-1",
                name="bq",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm

        # Destroying create_queued skips Hypervisor.destroy_vm
        calls_before = len(hypervisor.calls)
        des_q = await destroy_vm(
            bob,
            bob_q.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert des_q.previous_state == "create_queued"
        assert des_q.ip_released == bob_q.ip
        assert not any(c[0] == "destroy_vm" for c in hypervisor.calls[calls_before:])

        # Shutdown Alice's VM and clone it
        await shutdown_vm(
            alice,
            desk_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        cloned = await clone_vm(
            alice,
            desk_vm.name,
            new_name="desk2",
            registry=registry,
            hypervisor=hypervisor,
            clock=clock,
            config=core_config,
        )
        assert cloned.cloned_vm.name == "alice-desk2"
        assert cloned.cloned_vm.state == "stopped"
        assert cloned.cloned_vm.needs_identity_regen is True
        assert cloned.cloned_vm.ip != desk_vm.ip

        # Retire rejects clone
        registry.update_node_state("gpu-01", "retiring")
        with pytest.raises(StateError):
            await clone_vm(
                alice,
                desk_vm.name,
                new_name="desk3",
                registry=registry,
                hypervisor=hypervisor,
                clock=clock,
                config=core_config,
            )
        registry.update_node_state("gpu-01", "active")

        # Destroy running VM dispatches queued VM
        await start_vm(
            alice,
            desk_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        bob_q2 = (
            await request_vm(
                bob,
                "4090-1",
                name="bq2",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        des_run = await destroy_vm(
            alice,
            desk_vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert des_run.previous_state == "running"
        assert [v.name for v in des_run.dispatched] == [bob_q2.name]
        assert registry.get_vm_by_id(bob_q2.id).state == "running"  # type: ignore[union-attr]

        with pytest.raises(NotFoundError):
            await destroy_vm(
                alice,
                "alice-nonexistent",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )


class TestDispatchQueueRollback:
    async def test_dispatch_queue_rolls_back_failed_item_and_continues_other_nodes(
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
        registry.upsert_node(
            make_node(
                "amd-set",
                gpus={"radeon-pro": 1, "mi100": 1},
                allow_flavors=("radeon-set",),
            )
        )
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        user_a = registry.get_user_by_discord_id("d-alice")
        assert user_a is not None
        now = clock.now()

        q_4090 = registry.create_vm(
            name="alice-failq",
            user_id=user_a.id,
            node=None,
            vmid=None,
            ip="192.168.249.10",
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
        q_amd = registry.create_vm(
            name="alice-amdq",
            user_id=user_a.id,
            node=None,
            vmid=None,
            ip="192.168.249.11",
            flavor="radeon-set",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now + timedelta(seconds=1),
            started_at=None,
            expires_at=None,
            created_at=now,
        )
        # Also a start_queued VM on a node that fails start_vm
        registry.upsert_node(make_node("gpu-02", gpus={"rtx3090": 1}))
        q_sq = registry.create_vm(
            name="alice-sqfail",
            user_id=user_a.id,
            node="gpu-02",
            vmid=200,
            ip="192.168.249.12",
            flavor="3090-1",
            image="default",
            state="start_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now + timedelta(seconds=2),
            started_at=None,
            expires_at=None,
            created_at=now,
        )

        hypervisor.fail_methods.add(("create_vm", "gpu-01"))
        hypervisor.fail_methods.add(("start_vm", "gpu-02"))
        notifier.sent.clear()

        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in dispatched] == ["alice-amdq"]

        rolled_cq = registry.get_vm_by_id(q_4090.id)
        assert rolled_cq is not None and rolled_cq.state == "create_queued"
        assert rolled_cq.node is None and rolled_cq.vmid is None

        rolled_sq = registry.get_vm_by_id(q_sq.id)
        assert rolled_sq is not None and rolled_sq.state == "stopped"
        assert rolled_sq.assigned_gpus is None

        assert registry.get_vm_by_id(q_amd.id).state == "running"  # type: ignore[union-attr]
        assert sum(1 for n in notifier.sent if n.kind == "queue_dispatch_failed") == 2
        assert alice.discord_id == "d-alice"


class TestPartialFailureRollbackRegressions:
    async def test_start_vm_configure_guest_failure_shuts_down_vm_and_detaches_gpus(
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
        node = make_node("gpu-01", gpus={"rtx4090": 1})
        registry.upsert_node(node)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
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
        )
        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req.vm.vmid is not None

        hypervisor.fail_methods.add(("configure_guest", "gpu-01"))
        with pytest.raises(RuntimeError, match="configure_guest"):
            await start_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        assert hypervisor.vm_statuses[("gpu-01", req.vm.vmid)] == "stopped"
        assert hypervisor.vms[("gpu-01", req.vm.vmid)]["gpus"] == []
        stored = registry.get_vm_by_id(req.vm.id)
        assert stored is not None and stored.state == "stopped"
        assert stored.assigned_gpus is None

    async def test_dispatch_queue_start_queued_configure_guest_failure_shuts_down_vm(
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
        await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        user_a = registry.get_user_by_discord_id("d-alice")
        assert user_a is not None
        now = clock.now()
        q_sq = registry.create_vm(
            name="alice-sq",
            user_id=user_a.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.10",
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
        hypervisor.vms[("gpu-01", 101)] = {"name": "alice-sq", "gpus": []}
        hypervisor.vm_statuses[("gpu-01", 101)] = "stopped"
        hypervisor.fail_methods.add(("configure_guest", "gpu-01"))

        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert dispatched == []
        assert hypervisor.vm_statuses[("gpu-01", 101)] == "stopped"
        assert hypervisor.vms[("gpu-01", 101)]["gpus"] == []
        stored = registry.get_vm_by_id(q_sq.id)
        assert stored is not None and stored.state == "stopped"

    async def test_clone_vm_partial_failure_cleans_up_orphaned_proxmox_vm(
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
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
        )
        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Simulate Proxmox clone creating VMID 101 before failing on config/firewall.
        orig_clone_vm = hypervisor.clone_vm

        async def _partial_fail_clone(*args, **kwargs):
            await orig_clone_vm(*args, **kwargs)
            raise RuntimeError("simulated post-clone firewall failure")

        hypervisor.clone_vm = _partial_fail_clone  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="firewall failure"):
            await clone_vm(
                alice,
                req.vm.name,
                new_name="broken",
                registry=registry,
                hypervisor=hypervisor,
                clock=clock,
                config=core_config,
            )

        assert ("gpu-01", 101) not in hypervisor.vms
        assert registry.get_vm_by_name("alice-broken") is None


class TestDesktopDisplayGpuUseCases:
    async def test_aux_igpu_attached_only_on_desktop_and_preserved_across_start_and_desktop_cmd(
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
        igpu = NodeGpuInfo("display-0", "amd-igpu", "0000:c6:00.0", 25, 0)
        registry.upsert_node(
            make_node(
                "gpu-01",
                gpus={"rtx4090": 1},
                desktop_display_pci="0000:c6:00.0",
                desktop_display_gpu=igpu,
            )
        )
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # 1. default image: only compute dGPU attached, no iGPU
        req_def = await request_vm(
            alice,
            "4090-1",
            image="default",
            name="cli",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        create_def = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_def[2]["assigned_pci"] == ["0000:01:00.0"]
        assert req_def.vm.assigned_gpus == ("gpu-0",)
        await shutdown_vm(
            alice,
            req_def.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # 2. desktop image: compute dGPU first, iGPU appended last, display_gpu_index=1
        req_desk = await request_vm(
            alice,
            "4090-1",
            image="desktop",
            name="gui",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        create_desk = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_desk[2]["assigned_pci"] == ["0000:01:00.0", "0000:c6:00.0"]
        setup_desk = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert setup_desk[2]["display_gpu_index"] == 1
        # Registry tracks only compute GPU IDs for occupancy accounting
        assert req_desk.vm.assigned_gpus == ("gpu-0",)

        # 3. /desktop re-issue preserves display_gpu_index=1
        await desktop_control(
            alice,
            req_desk.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            config=core_config,
        )
        reissue_desk = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert reissue_desk[2]["display_gpu_index"] == 1

        # 4. /shutdown -> /start re-attaches [dGPU, iGPU] and passes display_gpu_index=1
        await shutdown_vm(
            alice,
            req_desk.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await start_vm(
            alice,
            req_desk.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        start_call = [c for c in hypervisor.calls if c[0] == "start_vm"][-1]
        assert start_call[2]["assigned_pci"] == ["0000:01:00.0", "0000:c6:00.0"]
        start_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert start_setup[2]["display_gpu_index"] == 1

        # 5. Queued desktop VM dispatched via dispatch_queue receives [dGPU, iGPU] and index=1
        queued_req = await request_vm(
            alice,
            "4090-1",
            image="desktop",
            name="queued-gui",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert queued_req.status == "create_queued"
        sd = await shutdown_vm(
            alice,
            req_desk.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in sd.dispatched] == [queued_req.vm.name]
        q_create = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert q_create[2]["assigned_pci"] == ["0000:01:00.0", "0000:c6:00.0"]
        q_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert q_setup[2]["display_gpu_index"] == 1

    async def test_dual_gpu_node_reorders_display_pci_last_for_default_and_desktop(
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
        # Dual GPU node where gpu-0 (0000:01:00.0) is PCIe x4 display GPU
        # and gpu-1 (0000:02:00.0) is faster compute GPU.
        registry.upsert_node(
            make_node(
                "gpu-dual",
                gpus={"rtx4090": 2},
                allow_flavors=("4090-2",),
                desktop_display_pci="0000:01:00.0",
                desktop_display_gpu=NodeGpuInfo(
                    "gpu-0", "rtx4090", "0000:01:00.0", 10, 24
                ),
            )
        )
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # default image also places faster GPU first (cuda:0) and display PCI last
        req_def = await request_vm(
            alice,
            "4090-2",
            image="default",
            name="dual-cli",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        create_def = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_def[2]["assigned_pci"] == ["0000:02:00.0", "0000:01:00.0"]
        await shutdown_vm(
            alice,
            req_def.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        req = await request_vm(
            alice,
            "4090-2",
            image="desktop",
            name="dual",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        create_call = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_call[2]["assigned_pci"] == ["0000:02:00.0", "0000:01:00.0"]
        setup_call = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert setup_call[2]["display_gpu_index"] == 1

        await desktop_control(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            config=core_config,
        )
        reissue_call = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert reissue_call[2]["display_gpu_index"] == 1

    async def test_desktop_password_issued_only_on_create_and_desktop_control_preserved_on_start(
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # 1. Initial creation via request_vm issues an initial password and DMs it
        notifier.sent.clear()
        req = await request_vm(
            alice,
            "4090-1",
            image="desktop",
            name="desk",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req.desktop_credentials is not None
        assert req.desktop_credentials.password
        create_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert create_setup[2]["reset_password"] is True
        assert any(n.kind == "desktop_credentials" for n in notifier.sent)

        # 2. Shutdown -> immediate start_vm preserves existing password and sends no password DM
        await shutdown_vm(
            alice,
            req.vm.name,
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
        notifier.dm_allowed["d-alice"] = False
        started = await start_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert started.status == "running"
        assert started.dm_blocked is False
        assert started.desktop_credentials is not None
        assert started.desktop_credentials.password == ""
        start_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert start_setup[2]["reset_password"] is False
        assert not any(n.kind == "desktop_credentials" for n in notifier.sent)

        # 3. Queued start (start_queued -> dispatch_queue) preserves existing password
        notifier.dm_allowed["d-alice"] = True
        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        blocker = (
            await request_vm(
                alice,
                "4090-1",
                image="default",
                name="blocker",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        queued_start = await start_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert queued_start.status == "start_queued"

        notifier.sent.clear()
        await shutdown_vm(
            alice,
            blocker.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        q_start_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert q_start_setup[2]["reset_password"] is False
        q_start_dm = next(n for n in notifier.sent if n.kind == "queued_started")
        assert "変更なし" in q_start_dm.message.content
        assert f"pw-alice-{req.vm.vmid}" not in q_start_dm.message.content

        # 4. Queued creation (create_queued -> dispatch_queue) issues initial password
        queued_create = await request_vm(
            alice,
            "4090-1",
            image="desktop",
            name="desk-new",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert queued_create.status == "create_queued"

        notifier.sent.clear()
        sd_desk = await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in sd_desk.dispatched] == [queued_create.vm.name]
        q_create_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert q_create_setup[2]["reset_password"] is True
        q_create_dm = next(n for n in notifier.sent if n.kind == "queued_started")
        new_vm = registry.get_vm_by_name(queued_create.vm.name)
        assert new_vm is not None and new_vm.vmid is not None
        assert f"pw-alice-{new_vm.vmid}" in q_create_dm.message.content

        # 5. Explicit /desktop re-issues password and DMs it
        notifier.sent.clear()
        reissued = await desktop_control(
            alice,
            queued_create.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            config=core_config,
        )
        assert reissued.credentials.password == f"pw-alice-{new_vm.vmid}"
        reissue_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert reissue_setup[2]["reset_password"] is True
        assert any(n.kind == "desktop_credentials" for n in notifier.sent)


class TestRenameVm:
    async def test_rename_running_stopped_start_queued_and_create_queued_vms(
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

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # 1. running VM -> Proxmox rename_vm + SQLite + Prometheus sync + event, no channel notifications
        req_run = await request_vm(
            alice,
            "4090-1",
            name="work",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_run.status == "running"
        assert req_run.vm.name == "alice-work"

        # 2. create_queued VM while gpu-01 is full
        req_q = await request_vm(
            alice,
            "4090-1",
            name="queued-old",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_q.status == "create_queued"
        assert req_q.vm.name == "alice-queued-old"

        hypervisor.calls.clear()
        metrics.synced_targets.clear()
        notifier.sent.clear()

        # Rename running VM using slug (auto-prefixed)
        res_run = await rename_vm(
            alice,
            "alice-work",
            "train-v2",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert res_run.old_name == "alice-work"
        assert res_run.new_name == "alice-train-v2"
        assert res_run.vm.name == "alice-train-v2"
        assert res_run.vm.id == req_run.vm.id
        assert res_run.vm.ip == req_run.vm.ip
        assert registry.get_vm_by_name("alice-work") is None
        assert registry.get_vm_by_name("alice-train-v2") == res_run.vm
        assert [c for c in hypervisor.calls if c[0] == "rename_vm"] == [
            (
                "rename_vm",
                "gpu-01",
                {"vmid": req_run.vm.vmid, "new_name": "alice-train-v2"},
            )
        ]
        assert hypervisor.vms[("gpu-01", req_run.vm.vmid or 0)]["name"] == (
            "alice-train-v2"
        )
        assert len(metrics.synced_targets) == 1
        assert metrics.synced_targets[-1][1] == ["alice-train-v2"]
        assert notifier.sent == []
        ev = registry.list_events(limit=1)[0]
        assert ev.kind == "vm_renamed"
        assert ev.vm_id == res_run.vm.id
        assert ev.payload == {
            "old_name": "alice-work",
            "new_name": "alice-train-v2",
        }

        # Rename create_queued VM using full prefixed name -> no hypervisor or metrics call
        hypervisor.calls.clear()
        metrics.synced_targets.clear()
        res_q = await rename_vm(
            alice,
            "alice-queued-old",
            "alice-queued-new",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert res_q.old_name == "alice-queued-old"
        assert res_q.new_name == "alice-queued-new"
        assert [c for c in hypervisor.calls if c[0] == "rename_vm"] == []
        assert metrics.synced_targets == []

        # Shutdown running VM (dispatches queued VM with its new name!)
        shut_res = await shutdown_vm(
            alice,
            "alice-train-v2",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in shut_res.dispatched] == ["alice-queued-new"]
        create_calls = [c for c in hypervisor.calls if c[0] == "create_vm"]
        assert create_calls[-1][2]["name"] == "alice-queued-new"

        # Rename stopped VM -> calls hypervisor.rename_vm, does NOT call sync_targets
        hypervisor.calls.clear()
        metrics.synced_targets.clear()
        res_stopped = await rename_vm(
            alice,
            "alice-train-v2",
            "archive",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert res_stopped.new_name == "alice-archive"
        assert len([c for c in hypervisor.calls if c[0] == "rename_vm"]) == 1
        assert metrics.synced_targets == []

        # Queue stopped VM for start -> start_queued -> rename still works without sync_targets
        start_q = await start_vm(
            alice,
            "alice-archive",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert start_q.status == "start_queued"

        hypervisor.calls.clear()
        metrics.synced_targets.clear()
        res_sq = await rename_vm(
            alice,
            "alice-archive",
            "next-run",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert res_sq.new_name == "alice-next-run"
        assert res_sq.vm.state == "start_queued"
        assert len([c for c in hypervisor.calls if c[0] == "rename_vm"]) == 1
        assert metrics.synced_targets == []

    async def test_rename_validation_permissions_conflicts_and_failure_rollback(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        admin = await _register_user(
            "d-admin",
            "ops",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
            is_admin=True,
        )

        vm1 = (
            await request_vm(
                alice,
                "4090-1",
                name="one",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        vm2 = (
            await request_vm(
                alice,
                "4090-1",
                name="two",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm

        # NotFound for missing or destroyed VM
        with pytest.raises(NotFoundError):
            await rename_vm(
                alice,
                "alice-missing",
                "other",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        await destroy_vm(
            alice,
            vm2.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        with pytest.raises(NotFoundError):
            await rename_vm(
                alice,
                vm2.name,
                "revived",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        # Destroyed VM name can be reused
        reused = await rename_vm(
            alice,
            vm1.name,
            "two",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert reused.new_name == "alice-two"

        # Other user AND admin cannot rename alice's VM
        for other_actor in (bob, admin):
            with pytest.raises(PermissionDeniedError):
                await rename_vm(
                    other_actor,
                    "alice-two",
                    "hijack",
                    registry=registry,
                    hypervisor=hypervisor,
                    metrics=metrics,
                    clock=clock,
                )

        # Empty / invalid / identical name rejected with ValidationError (covered by parametrized test below)
        # Conflict with own live VM and another user's live VM
        vm3 = (
            await request_vm(
                alice,
                "4090-1",
                name="three",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert vm3.name == "alice-three"
        with pytest.raises(ConflictError):
            await rename_vm(
                alice,
                "alice-two",
                "three",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        # Cross-user name collision (alice-bob's VM "alice-bob-1" vs alice renaming to "bob-1")
        alice_bob = await _register_user(
            "d-alice-bob",
            "alice-bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        other_vm = (
            await request_vm(
                alice_bob,
                "4090-1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert other_vm.name == "alice-bob-1"
        with pytest.raises(ConflictError):
            await rename_vm(
                alice,
                "alice-two",
                "bob-1",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        # Hypervisor failure keeps SQLite unchanged
        hypervisor.fail_methods.add(("rename_vm", "gpu-01"))
        try:
            with pytest.raises(RuntimeError, match="Simulated rename_vm failure"):
                await rename_vm(
                    alice,
                    "alice-two",
                    "fail-name",
                    registry=registry,
                    hypervisor=hypervisor,
                    metrics=metrics,
                    clock=clock,
                )
        finally:
            hypervisor.fail_methods.discard(("rename_vm", "gpu-01"))

        assert registry.get_vm_by_name("alice-two") is not None
        assert registry.get_vm_by_name("alice-fail-name") is None

    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            "   ",
            "-bad",
            "bad-",
            "my exp",
            "a" * 58,
            "alice-two",
            "two",
            "TWO",
        ],
    )
    async def test_rename_rejects_invalid_and_identical_names(
        self,
        bad_name: str,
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        await request_vm(
            alice,
            "4090-1",
            name="two",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        with pytest.raises(ValidationError):
            await rename_vm(
                alice,
                "alice-two",
                bad_name,
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

    async def test_rename_rolls_back_hypervisor_on_db_failure_and_checks_node_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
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
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        user = registry.get_user_by_username("alice")
        assert user is not None

        # 1. Materialized VM missing node/vmid or unknown node -> StateError
        registry.create_vm(
            name="alice-unplaced",
            user_id=user.id,
            node=None,
            vmid=None,
            ip="192.168.249.50",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )
        with pytest.raises(StateError, match="配置ノードが未設定"):
            await rename_vm(
                alice,
                "alice-unplaced",
                "fixed",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        registry.create_vm(
            name="alice-orphan",
            user_id=user.id,
            node="ghost-node",
            vmid=150,
            ip="192.168.249.51",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )
        with pytest.raises(StateError, match="ghost-node"):
            await rename_vm(
                alice,
                "alice-orphan",
                "fixed",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )

        # 2. DB update failure rolls Proxmox VM name back to old_name
        vm = (
            await request_vm(
                alice,
                "4090-1",
                name="primary",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert vm.vmid is not None

        def _failing_update_vm(*args: object, **kwargs: object) -> object:
            _ = (args, kwargs)
            raise RuntimeError("Simulated DB write failure")

        monkeypatch.setattr(registry, "update_vm", _failing_update_vm)

        hypervisor.calls.clear()
        with pytest.raises(RuntimeError, match="Simulated DB write failure"):
            await rename_vm(
                alice,
                "alice-primary",
                "db-fail",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )
        rename_calls = [c for c in hypervisor.calls if c[0] == "rename_vm"]
        assert rename_calls == [
            ("rename_vm", "gpu-01", {"vmid": vm.vmid, "new_name": "alice-db-fail"}),
            ("rename_vm", "gpu-01", {"vmid": vm.vmid, "new_name": "alice-primary"}),
        ]
        assert hypervisor.vms[("gpu-01", vm.vmid)]["name"] == "alice-primary"

        # 3. Even if rollback itself fails on Proxmox, the original DB error propagates
        orig_rename = hypervisor.rename_vm
        call_count = 0

        async def _fail_second_rename(node, *, vmid: int, new_name: str) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("Rollback Proxmox error")
            await orig_rename(node, vmid=vmid, new_name=new_name)

        monkeypatch.setattr(hypervisor, "rename_vm", _fail_second_rename)
        with pytest.raises(RuntimeError, match="Simulated DB write failure"):
            await rename_vm(
                alice,
                "alice-primary",
                "db-fail-2",
                registry=registry,
                hypervisor=hypervisor,
                metrics=metrics,
                clock=clock,
            )
        assert call_count == 2


class TestUnderscoreUsernameVmLifecycle:
    async def test_underscore_user_can_request_clone_rename_and_avoid_collisions(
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
        registry.upsert_node(
            make_node("gpu-01", gpus={"rtx4090": 4}, cpu_cores=64, ram_gb=256)
        )

        underscore_user = await _register_user(
            "d-singup-u",
            "singup_009",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        hyphen_user = await _register_user(
            "d-singup-h",
            "singup-009",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # 1. Request with explicit slug -> VM name uses hyphen prefix while guest/SMB username stays 'singup_009'
        req_named = await request_vm(
            underscore_user,
            "4090-1",
            "1h",
            "default",
            "singup-001",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_named.vm.name == "singup-009-singup-001"
        assert req_named.vm.vmid is not None
        create_calls = [c for c in hypervisor.calls if c[0] == "create_vm"]
        assert create_calls[-1][2]["name"] == "singup-009-singup-001"
        assert create_calls[-1][2]["username"] == "singup_009"
        guest_init_calls = [c for c in hypervisor.calls if c[0] == "configure_guest"]
        assert guest_init_calls[-1][2]["username"] == "singup_009"

        # 2. Auto-numbered request collides safely with hyphen user's existing 'singup-009-1'
        req_hyphen = await request_vm(
            hyphen_user,
            "4090-1",
            "1h",
            "default",
            None,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_hyphen.vm.name == "singup-009-1"

        req_auto = await request_vm(
            underscore_user,
            "4090-1",
            "1h",
            "default",
            None,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_auto.vm.name == "singup-009-2"

        # Explicit name colliding with hyphen user's VM is rejected with ConflictError
        with pytest.raises(ConflictError):
            await request_vm(
                underscore_user,
                "4090-1",
                "1h",
                "default",
                "1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # 3. Shutdown, clone (with raw username prefix), and rename
        await shutdown_vm(
            underscore_user,
            req_named.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        cloned = await clone_vm(
            underscore_user,
            req_named.vm.name,
            "singup_009-copy",
            registry=registry,
            hypervisor=hypervisor,
            clock=clock,
            config=core_config,
        )
        assert cloned.cloned_vm.name == "singup-009-copy"
        clone_calls = [c for c in hypervisor.calls if c[0] == "clone_vm"]
        assert clone_calls[-1][2]["new_name"] == "singup-009-copy"
        assert clone_calls[-1][2]["username"] == "singup_009"

        renamed = await rename_vm(
            underscore_user,
            cloned.cloned_vm.name,
            "singup_009-renamed",
            registry=registry,
            hypervisor=hypervisor,
            metrics=metrics,
            clock=clock,
        )
        assert renamed.vm.name == "singup-009-renamed"

        # 4. Slug containing underscores (e.g. 'g_s_n') normalizes cleanly and minute-based /extend works
        req_slug_underscore = await request_vm(
            underscore_user,
            "4090-1",
            "1H",
            "default",
            "g_s_n",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_slug_underscore.vm.name == "singup-009-g-s-n"
        extended = await extend_vm(
            underscore_user,
            req_slug_underscore.vm.name,
            "30m",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_slug_underscore.vm.expires_at is not None
        assert extended.new_expires_at == req_slug_underscore.vm.expires_at + timedelta(
            minutes=30
        )


class TestRestartVm:
    async def test_restart_preserves_lease_gpus_and_does_not_yield_to_queue(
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

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        req_a = await request_vm(
            alice,
            "4090-1",
            "2h",
            "default",
            "main",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        # Bob queues for the same GPU while Alice is running
        req_b = await request_vm(
            bob,
            "4090-1",
            "1h",
            "default",
            "wait",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req_b.status == "create_queued"

        clock.advance(timedelta(minutes=15))
        hypervisor.calls.clear()
        notifier.sent.clear()

        res = await restart_vm(
            alice,
            req_a.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        assert res.vm.state == "running"
        assert res.vm.node == req_a.vm.node
        assert res.vm.ip == req_a.vm.ip
        assert res.vm.flavor == req_a.vm.flavor
        assert res.vm.assigned_gpus == req_a.vm.assigned_gpus
        assert res.vm.expires_at == req_a.vm.expires_at
        assert res.desktop_credentials is None
        assert res.dm_blocked is False

        # Cold restart order: shutdown -> start -> configure_guest
        op_names = [op for op, _, _ in hypervisor.calls]
        assert op_names == ["shutdown_vm", "start_vm", "configure_guest"]
        start_call = hypervisor.calls[1][2]
        assert start_call["assigned_gpus"] == ["gpu-0"]
        assert start_call["assigned_pci"] == ["0000:01:00.0"]
        cfg_call = hypervisor.calls[2][2]
        assert cfg_call["regenerate_identity"] is False

        # Queued Bob must NOT have stolen Alice's GPU
        bob_vm = registry.get_vm_by_id(req_b.vm.id)
        assert bob_vm is not None and bob_vm.state == "create_queued"

        assert any(
            n.destination == "channel:activity" and n.kind == "vm_restarted"
            for n in notifier.sent
        )
        assert not any(n.destination == "channel:admin" for n in notifier.sent)
        events = registry.list_events(limit=5)
        assert any(e.kind == "vm_restarted" and e.vm_id == res.vm.id for e in events)

    async def test_restart_desktop_dm_fallback_and_admin_proxy_hides_credentials(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        admin = await _register_user(
            "d-admin",
            "ops",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
            is_admin=True,
        )

        req = await request_vm(
            alice,
            "4090-1",
            "1h",
            "desktop",
            "gui",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Owner restarts desktop VM -> password preserved (reset_password=False),
        # no password DM sent even if DM is blocked, connection info returned without password
        notifier.dm_allowed["d-alice"] = False
        notifier.sent.clear()
        res_owner = await restart_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        owner_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert owner_setup[2]["reset_password"] is False
        assert res_owner.dm_blocked is False
        assert res_owner.desktop_credentials is not None
        assert res_owner.desktop_credentials.password == ""
        assert not any(n.kind == "desktop_credentials" for n in notifier.sent)

        # Admin restarts owner's desktop VM -> password preserved, #admin audited,
        # no desktop credentials returned to admin and no password DM sent
        notifier.sent.clear()
        res_admin = await restart_vm(
            admin,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        admin_setup = [c for c in hypervisor.calls if c[0] == "setup_desktop"][-1]
        assert admin_setup[2]["reset_password"] is False
        assert res_admin.dm_blocked is False
        assert res_admin.desktop_credentials is None
        assert not any(n.kind == "desktop_credentials" for n in notifier.sent)
        assert any(
            n.destination == "channel:admin" and n.kind == "admin_vm_restarted"
            for n in notifier.sent
        )

    async def test_restart_rejects_unauthorized_non_running_and_maintenance_without_stopping(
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
        node = make_node("gpu-01", gpus={"rtx4090": 2})
        registry.upsert_node(node)

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        req = await request_vm(
            alice,
            "4090-1",
            "1h",
            "default",
            "run",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        hypervisor.calls.clear()
        with pytest.raises(PermissionDeniedError):
            await restart_vm(
                bob,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert hypervisor.calls == []

        with pytest.raises(NotFoundError):
            await restart_vm(
                alice,
                "alice-missing",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Maintenance node blocks restart without calling shutdown_vm
        registry.set_node_maintenance("gpu-01", True)
        with pytest.raises(StateError, match="メンテナンス"):
            await restart_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert hypervisor.calls == []
        registry.set_node_maintenance("gpu-01", False)

        # Stopped VM is rejected with StateError suggesting /start
        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        hypervisor.calls.clear()
        with pytest.raises(StateError, match="/start"):
            await restart_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert hypervisor.calls == []

    async def test_restart_failure_after_shutdown_rolls_back_to_stopped_and_syncs_acl(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
            alice,
            "4090-1",
            "1h",
            "default",
            "fragile",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Fail configure_guest after shutdown + start succeeds
        hypervisor.fail_methods.add(("configure_guest", "gpu-01"))
        hypervisor.calls.clear()

        with pytest.raises(RuntimeError, match="Simulated configure_guest failure"):
            await restart_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Hypervisor shut down VM again on rollback, and registry reflects stopped state
        op_names = [op for op, _, _ in hypervisor.calls]
        assert op_names == [
            "shutdown_vm",
            "start_vm",
            "configure_guest",
            "shutdown_vm",
        ]
        vm_after = registry.get_vm_by_id(req.vm.id)
        assert vm_after is not None
        assert vm_after.state == "stopped"
        assert vm_after.assigned_gpus is None
        assert vm_after.expires_at is None
        # Tailscale ACL no longer allows the stopped VM IP
        assert tailscale.acl_syncs
        last_user_ips = tailscale.acl_syncs[-1]["user_vm_ips"]
        assert isinstance(last_user_ips, dict)
        assert req.vm.ip not in last_user_ips.get("alice@example.com", [])

    async def test_restart_and_start_qga_timeout_in_start_vm_rolls_back_via_shutdown(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
            alice,
            "4090-1",
            "2h",
            "default",
            "qga-timeout",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req.vm.vmid is not None

        # Simulate start_vm booting the VM on Proxmox and then timing out on QGA ping
        orig_start_vm = hypervisor.start_vm

        async def _boot_then_qga_timeout(
            node, *, vmid, flavor, assigned_gpus, firewall_rules=None
        ):
            await orig_start_vm(
                node,
                vmid=vmid,
                flavor=flavor,
                assigned_gpus=assigned_gpus,
                firewall_rules=firewall_rules,
            )
            raise RuntimeError(
                f"QEMU Guest Agent ping timed out for VM {vmid} on {node.name}"
            )

        hypervisor.start_vm = _boot_then_qga_timeout  # type: ignore[method-assign]
        hypervisor.calls.clear()

        # 1. /restart fails in start_vm (QGA timeout) -> MUST rollback via shutdown_vm
        with pytest.raises(RuntimeError, match="QEMU Guest Agent ping timed out"):
            await restart_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        assert [op for op, _, _ in hypervisor.calls] == [
            "shutdown_vm",
            "start_vm",
            "shutdown_vm",
        ]
        assert hypervisor.vm_statuses[("gpu-01", req.vm.vmid)] == "stopped"
        vm_after_restart = registry.get_vm_by_id(req.vm.id)
        assert vm_after_restart is not None and vm_after_restart.state == "stopped"

        # 2. /start fails in start_vm (QGA timeout) -> MUST also rollback via shutdown_vm
        hypervisor.calls.clear()
        with pytest.raises(RuntimeError, match="QEMU Guest Agent ping timed out"):
            await start_vm(
                alice,
                req.vm.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        assert [op for op, _, _ in hypervisor.calls] == ["start_vm", "shutdown_vm"]
        assert hypervisor.vm_statuses[("gpu-01", req.vm.vmid)] == "stopped"

        # 3. Queued start dispatch failing in start_vm -> MUST also rollback via shutdown_vm
        registry.update_vm(
            req.vm.id,
            state="start_queued",
            queued_at=clock.now(),
        )
        hypervisor.calls.clear()
        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert dispatched == []
        assert [op for op, _, _ in hypervisor.calls] == ["start_vm", "shutdown_vm"]
        assert hypervisor.vm_statuses[("gpu-01", req.vm.vmid)] == "stopped"

    async def test_manual_restart_after_node_reboot_prevents_false_auto_restart_on_poweroff(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
            alice,
            "4090-1",
            "4h",
            "default",
            "manual-reboot",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req.vm.vmid is not None

        # 30m later the node reboots (uptime=60s), then user manually runs /restart
        clock.advance(timedelta(minutes=30))
        await restart_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # 5m later on the same node boot (uptime=360s), user runs `sudo poweroff`
        clock.advance(timedelta(minutes=5))
        hypervisor.vm_statuses[("gpu-01", req.vm.vmid)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 360

        res = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.node_reboot_restarted == 0
        assert res.poweroff_synced == 1
        vm_after = registry.get_vm_by_id(req.vm.id)
        assert vm_after is not None
        assert vm_after.state == "stopped"


class TestVmProvisioningConcurrency:
    async def test_request_and_start_overlap_smb_with_hypervisor_and_post_sync(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Verify ensure_smb_secret and create_vm overlap concurrently during request_vm
        smb_entered = asyncio.Event()
        create_entered = asyncio.Event()
        orig_get_secret = smb.get_user_secret
        orig_create_vm = hypervisor.create_vm

        async def synced_get_secret(username: str) -> str | None:
            smb_entered.set()
            await asyncio.wait_for(create_entered.wait(), timeout=1.0)
            return await orig_get_secret(username)

        async def synced_create_vm(*args: object, **kwargs: object) -> None:
            create_entered.set()
            await asyncio.wait_for(smb_entered.wait(), timeout=1.0)
            await orig_create_vm(*args, **kwargs)  # type: ignore[arg-type]

        # Verify rebuild_tailscale_acl and sync_prometheus_targets overlap concurrently
        acl_entered = asyncio.Event()
        metrics_entered = asyncio.Event()
        orig_sync_acl = tailscale.sync_acl
        orig_sync_targets = metrics.sync_targets

        async def synced_acl(*args: object, **kwargs: object) -> None:
            acl_entered.set()
            await asyncio.wait_for(metrics_entered.wait(), timeout=1.0)
            await orig_sync_acl(*args, **kwargs)  # type: ignore[arg-type]

        async def synced_targets(*args: object, **kwargs: object) -> None:
            metrics_entered.set()
            await asyncio.wait_for(acl_entered.wait(), timeout=1.0)
            await orig_sync_targets(*args, **kwargs)  # type: ignore[arg-type]

        smb.get_user_secret = synced_get_secret  # type: ignore[method-assign]
        hypervisor.create_vm = synced_create_vm  # type: ignore[method-assign]
        tailscale.sync_acl = synced_acl  # type: ignore[method-assign]
        metrics.sync_targets = synced_targets  # type: ignore[method-assign]

        res = await request_vm(
            alice,
            "4090-1",
            name="parallel-req",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.status == "running"
        assert smb_entered.is_set() and create_entered.is_set()
        assert acl_entered.is_set() and metrics_entered.is_set()

        # Verify rollback waits for in-flight create_vm when ensure_smb_secret fails
        create_finished = asyncio.Event()

        async def failing_get_secret(_username: str) -> str | None:
            raise RuntimeError("smb outage")

        async def slow_create_vm(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(0.02)
            await orig_create_vm(*args, **kwargs)  # type: ignore[arg-type]
            create_finished.set()

        smb.get_user_secret = failing_get_secret  # type: ignore[method-assign]
        hypervisor.create_vm = slow_create_vm  # type: ignore[method-assign]
        tailscale.sync_acl = orig_sync_acl  # type: ignore[method-assign]
        metrics.sync_targets = orig_sync_targets  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="smb outage"):
            await request_vm(
                alice,
                "4090-1",
                name="parallel-fail",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert create_finished.is_set()
        assert any(
            c[0] == "destroy_vm" and c[2]["vmid"] != res.vm.vmid
            for c in hypervisor.calls
        )


def _allowed_peer_ips(
    rules: list[dict[str, object]],
) -> tuple[set[str], set[str]]:
    """Extract same-user peer IPs allowed in OUT and IN firewall rules."""
    out_peers = {
        str(r["dest"])
        for r in rules
        if r.get("type") == "out"
        and r.get("action") == "ACCEPT"
        and r.get("comment") == "Allow same-user VM peer"
    }
    in_peers = {
        str(r["source"])
        for r in rules
        if r.get("type") == "in"
        and r.get("action") == "ACCEPT"
        and r.get("comment") == "Allow same-user VM peer"
    }
    return out_peers, in_peers


class TestSameUserVmFirewallSync:
    async def test_request_shutdown_start_destroy_sync_same_user_peers_and_isolate_other_users(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "6101",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "6102",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # 1. Alice's first VM has no peers
        a1 = (
            await request_vm(
                alice,
                "4090-1",
                name="a1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert a1.node is not None and a1.vmid is not None
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            set(),
            set(),
        )

        # 2. Bob's VM must remain isolated from Alice's VM
        b1 = (
            await request_vm(
                bob,
                "4090-1",
                name="b1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert b1.node is not None and b1.vmid is not None
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(b1.node, b1.vmid)]) == (
            set(),
            set(),
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            set(),
            set(),
        )

        # 3. Alice's second VM (on another node) mutually allows a1 <-> a2, still excluding b1
        a2 = (
            await request_vm(
                alice,
                "4090-1",
                name="a2",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert a2.node is not None and a2.vmid is not None
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            {a2.ip},
            {a2.ip},
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a2.node, a2.vmid)]) == (
            {a1.ip},
            {a1.ip},
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(b1.node, b1.vmid)]) == (
            set(),
            set(),
        )

        # 4. Shutting down a2 removes a2.ip from a1's firewall
        await shutdown_vm(
            alice,
            a2.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            set(),
            set(),
        )

        # 5. Starting a2 again restores mutual peer rules (and refreshes a2 before boot)
        await start_vm(
            alice,
            a2.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            {a2.ip},
            {a2.ip},
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a2.node, a2.vmid)]) == (
            {a1.ip},
            {a1.ip},
        )

        # 6. Destroying running a1 removes a1.ip from a2's firewall
        await destroy_vm(
            alice,
            a1.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a2.node, a2.vmid)]) == (
            set(),
            set(),
        )

    async def test_failed_start_does_not_mutate_existing_peer_firewall_and_failed_restart_removes_peer(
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
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))

        alice = await _register_user(
            "6103",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        a1 = (
            await request_vm(
                alice,
                "4090-1",
                name="a1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        a2 = (
            await request_vm(
                alice,
                "4090-1",
                name="a2",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert a1.node is not None and a1.vmid is not None
        assert a2.node is not None and a2.vmid is not None

        # Failed restart of a2 rolls back a2 to stopped and removes a2.ip from a1
        hypervisor.fail_vmids.add(("start_vm", a2.node, a2.vmid))
        with pytest.raises(RuntimeError, match="Simulated start_vm failure"):
            await restart_vm(
                alice,
                a2.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            set(),
            set(),
        )

        # Failed start of stopped a2 must leave a1's peer set unchanged (empty)
        with pytest.raises(RuntimeError, match="Simulated start_vm failure"):
            await start_vm(
                alice,
                a2.name,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            set(),
            set(),
        )

    async def test_dispatch_queue_syncs_multiple_same_user_vms_and_isolates_peer_sync_failure(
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

        alice = await _register_user(
            "6104",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # a1 running on gpu-01; a2 & a3 queued
        a1 = (
            await request_vm(
                alice,
                "4090-1",
                name="a1",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        a2_req = await request_vm(
            alice,
            "4090-1",
            name="a2",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        a3_req = await request_vm(
            alice,
            "4090-1",
            name="a3",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert a2_req.status == "create_queued"
        assert a3_req.status == "create_queued"

        # Add a 2-GPU node so both a2 and a3 dispatch in the same batch
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 2}))
        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert len(dispatched) == 2
        a2, a3 = dispatched
        assert a1.node is not None and a1.vmid is not None
        assert a2.node is not None and a2.vmid is not None
        assert a3.node is not None and a3.vmid is not None

        # All three VMs must mutually allow the other two
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            {a2.ip, a3.ip},
            {a2.ip, a3.ip},
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a2.node, a2.vmid)]) == (
            {a1.ip, a3.ip},
            {a1.ip, a3.ip},
        )
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a3.node, a3.vmid)]) == (
            {a1.ip, a2.ip},
            {a1.ip, a2.ip},
        )

        # Peer sync failure on gpu-01 must NOT roll back a new VM creation on gpu-03
        registry.upsert_node(make_node("gpu-03", gpus={"rtx4090": 1}))
        hypervisor.fail_methods.add(("sync_firewall_rules", "gpu-01"))
        a4 = (
            await request_vm(
                alice,
                "4090-1",
                name="a4",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).vm
        assert a4.state == "running"
        assert a4.node is not None and a4.vmid is not None
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a4.node, a4.vmid)]) == (
            {a1.ip, a2.ip, a3.ip},
            {a1.ip, a2.ip, a3.ip},
        )
        # Healthy node gpu-02 still received a4's IP even though gpu-01 failed
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a2.node, a2.vmid)]) == (
            {a1.ip, a3.ip, a4.ip},
            {a1.ip, a3.ip, a4.ip},
        )
        # gpu-01 still has stale rules (will be healed by periodic 1m task)
        assert _allowed_peer_ips(hypervisor.vm_firewalls[(a1.node, a1.vmid)]) == (
            {a2.ip, a3.ip},
            {a2.ip, a3.ip},
        )


def _seed_custom_cluster(registry: Registry) -> None:
    cfg = parse_machines_data(
        {
            "gpu_types": {
                "rtx-3070": {"vendor": "nvidia", "vram_gb": 8},
                "rtx-4060": {"vendor": "nvidia", "vram_gb": 8},
            },
            "flavors": {
                "3070-2": {
                    "gpus": {"rtx-3070": 2},
                    "vcpus": 16,
                    "ram_gb": 12,
                    "disk_gb": 120,
                },
                "3070-4": {
                    "gpus": {"rtx-3070": 4},
                    "vcpus": 32,
                    "ram_gb": 24,
                    "disk_gb": 120,
                },
                "3070-8": {
                    "gpus": {"rtx-3070": 8},
                    "vcpus": 60,
                    "ram_gb": 52,
                    "disk_gb": 120,
                },
                "4060-2": {
                    "gpus": {"rtx-4060": 2},
                    "vcpus": 32,
                    "ram_gb": 52,
                    "disk_gb": 120,
                },
                "cpu-4": {
                    "gpus": {},
                    "vcpus": 4,
                    "ram_gb": 8,
                    "disk_gb": 120,
                },
                "cpu-8": {
                    "gpus": {},
                    "vcpus": 8,
                    "ram_gb": 16,
                    "disk_gb": 120,
                },
            },
            "nodes": {
                "pve-3070": {
                    "ip": "192.168.250.31",
                    "mac": "aa:bb:cc:dd:ee:31",
                    "install_disk": "/dev/nvme0n1",
                    "gpus": {"rtx-3070": 8},
                },
                "pve-4060-dual": {
                    "ip": "192.168.250.32",
                    "mac": "aa:bb:cc:dd:ee:32",
                    "install_disk": "/dev/nvme0n1",
                    "gpus": {"rtx-4060": 2},
                    "allow_flavors": ["4060-2"],
                },
            },
        }
    )
    seed_machines_config(registry, cfg)
    registry.upsert_node(
        make_node(
            "pve-3070",
            ip="192.168.250.31",
            gpus={"rtx-3070": 8},
            cpu_cores=64,
            ram_gb=64,
        )
    )
    registry.upsert_node(
        make_node(
            "pve-4060-dual",
            ip="192.168.250.32",
            gpus={"rtx-4060": 2},
            cpu_cores=32,
            ram_gb=64,
            allow_flavors=("4060-2",),
        )
    )


class TestCpuOnlyCustomResourcesAndChangeVm:
    async def test_custom_gpu_vm_shares_surplus_cpu_ram_with_cpu_only_vm_and_enforces_limits(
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
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Alice requests 8x 3070 with custom 16 vCPU and 26 GB RAM (half memory)
        r_gpu = await request_vm(
            alice,
            "3070-8",
            name="train",
            vcpus=16,
            ram_gb=26,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_gpu.status == "running"
        assert r_gpu.vm.node == "pve-3070"
        assert r_gpu.vm.vcpus == 16 and r_gpu.vm.ram_gb == 26
        assert len(r_gpu.vm.assigned_gpus or ()) == 8
        create_gpu = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_gpu[2]["vcpus"] == 16 and create_gpu[2]["ram_gb"] == 26

        # Bob requests a GPU-less preprocessing VM using the surplus CPU/RAM on pve-3070
        r_cpu = await request_vm(
            bob,
            "cpu-4",
            name="prep",
            vcpus=32,
            ram_gb=24,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_cpu.status == "running"
        assert r_cpu.vm.node == "pve-3070"
        assert r_cpu.vm.assigned_gpus == ()
        assert r_cpu.vm.vcpus == 32 and r_cpu.vm.ram_gb == 24
        create_cpu = [c for c in hypervisor.calls if c[0] == "create_vm"][-1]
        assert create_cpu[2]["assigned_gpus"] == []
        assert create_cpu[2]["template_vmid"] == 9001
        assert create_cpu[2]["vcpus"] == 32 and create_cpu[2]["ram_gb"] == 24

        # CPU-only VM rejects image="desktop"
        with pytest.raises(ValidationError) as exc_desk:
            await request_vm(
                bob,
                "cpu-4",
                image="desktop",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "desktop" in str(exc_desk.value)

        # Invalid vcpus / ram_gb (< 1) rejected
        with pytest.raises(ValidationError):
            await request_vm(
                bob,
                "cpu-4",
                vcpus=0,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        with pytest.raises(ValidationError):
            await request_vm(
                bob,
                "cpu-4",
                ram_gb=-4,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Scoped config limits (vm.max_vcpus / vm.max_ram_gb) block excess requests
        registry.set_setting(
            key="vm.max_vcpus",
            scope="flavor:cpu-4",
            value="16",
            updated_by=None,
            updated_at=clock.now(),
        )
        with pytest.raises(ValidationError) as exc_lim:
            await request_vm(
                bob,
                "cpu-4",
                vcpus=20,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "上限" in str(exc_lim.value)

        # Clone preserves custom vcpus/ram_gb on stopped VM
        await shutdown_vm(
            bob,
            "bob-prep",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        cloned = await clone_vm(
            bob,
            "bob-prep",
            "prep-copy",
            registry=registry,
            hypervisor=hypervisor,
            clock=clock,
            tailscale=tailscale,
            notifier=notifier,
            config=core_config,
        )
        assert cloned.cloned_vm.vcpus == 32 and cloned.cloned_vm.ram_gb == 24

    async def test_start_vm_custom_vcpu_ram_and_flavor_reset_semantics(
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
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
            alice,
            "3070-4",
            name="exp",
            vcpus=12,
            ram_gb=20,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # 1. Omitting flavor/vcpus/ram_gb keeps previous custom overrides
        s1 = await start_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert s1.vm.vcpus == 12 and s1.vm.ram_gb == 20 and s1.flavor_changed is False

        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # 2. Specifying only vcpus updates vcpus while keeping flavor & ram_gb
        s2 = await start_vm(
            alice,
            req.vm.name,
            vcpus=8,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert s2.vm.flavor == "3070-4"
        assert s2.vm.vcpus == 8 and s2.vm.ram_gb == 20
        assert s2.flavor_changed is True

        await shutdown_vm(
            alice,
            req.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # 3. Switching flavor to CPU-only without vcpus/ram_gb resets custom overrides to flavor defaults
        s3 = await start_vm(
            alice,
            req.vm.name,
            flavor_name="cpu-8",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert s3.vm.flavor == "cpu-8"
        assert s3.vm.vcpus is None and s3.vm.ram_gb is None
        assert s3.vm.assigned_gpus == ()
        start_call = [c for c in hypervisor.calls if c[0] == "start_vm"][-1]
        assert start_call[2]["vcpus"] == 8 and start_call[2]["ram_gb"] == 16
        assert start_call[2]["assigned_gpus"] == []

    async def test_change_vm_across_stopped_running_and_queued_states(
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
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Alice launches 3070-8 (default 60 vCPU / 52 GB -> uses almost full pve-3070)
        r_alice = await request_vm(
            alice,
            "3070-8",
            duration="4h",
            name="train",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        orig_expires = r_alice.vm.expires_at
        assert r_alice.status == "running"

        # Bob requests cpu-8 (8 vCPU / 16 GB) -> queued because pve-3070 only has 4 vCPU / 8 GB left
        r_bob = await request_vm(
            bob,
            "cpu-8",
            name="prep",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_bob.status == "create_queued"

        # Extend on Alice's VM is blocked because Bob's CPU-only queue waits on pve-3070 compute
        with pytest.raises(ConflictError):
            await extend_vm(
                alice,
                "alice-train",
                "1h",
                registry=registry,
                notifier=notifier,
                clock=clock,
                tailscale=tailscale,
                config=core_config,
            )

        # Alice uses /change while running to shrink vCPU/RAM -> cold-restarts in place,
        # preserves GPUs & expires_at, AND immediately dispatches Bob's queued CPU-only VM!
        ch_shrink = await change_vm(
            alice,
            "alice-train",
            vcpus=16,
            ram_gb=26,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ch_shrink.restarted is True
        assert ch_shrink.vm.state == "running"
        assert ch_shrink.vm.vcpus == 16 and ch_shrink.vm.ram_gb == 26
        assert ch_shrink.vm.expires_at == orig_expires
        assert ch_shrink.vm.assigned_gpus == r_alice.vm.assigned_gpus
        assert [v.name for v in ch_shrink.dispatched] == ["bob-prep"]
        bob_after = registry.get_vm_by_name("bob-prep")
        assert bob_after is not None and bob_after.state == "running"
        assert bob_after.node == "pve-3070"

        # Alice cannot change to 60 vCPU while Bob is consuming 8 vCPU (total 68 > 64)
        # Running VM must remain untouched (no shutdown!)
        calls_before = len(hypervisor.calls)
        with pytest.raises(ConflictError):
            await change_vm(
                alice,
                "alice-train",
                flavor_name="3070-8",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert len(hypervisor.calls) == calls_before
        assert registry.get_vm_by_name("alice-train").state == "running"  # type: ignore[union-attr]

        # Alice shrinks flavor from 3070-8 to 3070-4 while running -> keeps 4 of existing GPUs
        ch_flavor = await change_vm(
            alice,
            "alice-train",
            flavor_name="3070-4",
            vcpus=16,
            ram_gb=20,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ch_flavor.vm.flavor == "3070-4"
        assert len(ch_flavor.vm.assigned_gpus or ()) == 4

        # Stopped VM /change updates registry without touching hypervisor
        await shutdown_vm(
            alice,
            "alice-train",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        calls_before_stopped = len(hypervisor.calls)
        ch_stopped = await change_vm(
            alice,
            "alice-train",
            flavor_name="cpu-4",
            vcpus=12,
            ram_gb=16,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ch_stopped.restarted is False
        assert ch_stopped.vm.state == "stopped"
        assert ch_stopped.vm.flavor == "cpu-4"
        assert ch_stopped.vm.vcpus == 12 and ch_stopped.vm.ram_gb == 16
        assert len(hypervisor.calls) == calls_before_stopped

        # Guards: no-op change, no arguments, other user's VM
        with pytest.raises(ValidationError):
            await change_vm(
                alice,
                "alice-train",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        with pytest.raises(ValidationError):
            await change_vm(
                alice,
                "alice-train",
                vcpus=12,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        with pytest.raises(PermissionDeniedError):
            await change_vm(
                bob,
                "alice-train",
                vcpus=4,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Queued VM /change shrinking requirements immediately dispatches when space fits
        r_q = await request_vm(
            bob,
            "cpu-8",
            name="bigq",
            vcpus=60,
            ram_gb=20,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_q.status == "create_queued"
        ch_q = await change_vm(
            bob,
            "bob-bigq",
            vcpus=8,
            ram_gb=12,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in ch_q.dispatched] == ["bob-bigq"]
        assert ch_q.vm.state == "running"
        assert ch_q.vm.vcpus == 8 and ch_q.vm.ram_gb == 12

    async def test_change_vm_running_rollback_on_start_failure(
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
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        req = await request_vm(
            alice,
            "3070-4",
            name="rb",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        hypervisor.fail_methods.add(("start_vm", "pve-3070"))
        with pytest.raises(RuntimeError, match="start_vm"):
            await change_vm(
                alice,
                req.vm.name,
                vcpus=16,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        after = registry.get_vm_by_name(req.vm.name)
        assert after is not None
        assert after.state == "stopped"
        assert after.assigned_gpus is None

    async def test_queue_dispatch_respects_node_scoped_vcpu_limit(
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
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        # Queue a 32-vCPU CPU-only VM by temporarily occupying pve-3070
        r_hold = await request_vm(
            alice,
            "3070-8",
            name="hold",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        r_q = await request_vm(
            alice,
            "cpu-8",
            name="queued-big",
            vcpus=32,
            ram_gb=16,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_q.status == "create_queued"

        # Admin caps pve-3070 at 16 vCPUs before r_hold shuts down
        registry.set_setting(
            key="vm.max_vcpus",
            scope="node:pve-3070",
            value="16",
            updated_by=None,
            updated_at=clock.now(),
        )
        shut = await shutdown_vm(
            alice,
            r_hold.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert shut.dispatched == ()
        still_q = registry.get_vm_by_name("alice-queued-big")
        assert still_q is not None and still_q.state == "create_queued"

    async def test_custom_resource_limit_errors_include_allocatable_maximum_and_free(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        key_inspector: FakeKeyInspector,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        _seed_custom_cluster(registry)
        alice = await _register_user(
            "d-alice",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "d-bob",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # /request exceeding hardware ceiling tells user the max allocatable vCPU & RAM
        with pytest.raises(StateError) as exc_req:
            await request_vm(
                alice,
                "3070-8",
                vcpus=128,
                ram_gb=128,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "最大 64 vCPU / 60 GB RAM" in str(exc_req.value)

        # Launch two VMs on pve-3070 so Alice hits node-bound errors on /change & /start
        r_alice = await request_vm(
            alice,
            "3070-8",
            name="train",
            vcpus=16,
            ram_gb=26,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await request_vm(
            bob,
            "cpu-8",
            name="prep",
            vcpus=8,
            ram_gb=16,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Running /change exceeding node hardware ceiling shows node max
        with pytest.raises(ValidationError) as exc_ch_hw:
            await change_vm(
                alice,
                r_alice.vm.name,
                vcpus=80,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "最大 64 vCPU / 60 GB RAM" in str(exc_ch_hw.value)

        # Running /change exceeding currently free compute (Bob holds 8c/16GB -> 56c/44GB left) shows current free
        with pytest.raises(ConflictError) as exc_ch_free:
            await change_vm(
                alice,
                r_alice.vm.name,
                vcpus=60,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "56 vCPU / 44 GB RAM" in str(exc_ch_free.value)

        # Stopped /start exceeding node hardware ceiling shows node max
        await shutdown_vm(
            alice,
            r_alice.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        with pytest.raises(ValidationError) as exc_start_hw:
            await start_vm(
                alice,
                r_alice.vm.name,
                ram_gb=64,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "最大 64 vCPU / 60 GB RAM" in str(exc_start_hw.value)


class TestRequestTargetNode:
    async def test_request_vm_with_node_pins_immediate_placement_and_node_queue(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        key_inspector: FakeKeyInspector,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        cfg = parse_machines_data(
            {
                "gpu_types": {
                    "rtx-4060": {"vendor": "nvidia", "vram_gb": 8},
                    "rtx-5070ti": {"vendor": "nvidia", "vram_gb": 16},
                },
                "flavors": {
                    "4060-1": {
                        "gpus": {"rtx-4060": 1},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                    "5070ti-1": {
                        "gpus": {"rtx-5070ti": 1},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                    "cpu-8": {
                        "gpus": {},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                },
                "nodes": {
                    "pve-a": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                    "pve-b": {
                        "ip": "192.168.250.22",
                        "mac": "aa:bb:cc:dd:ee:02",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                    "pve-c": {
                        "ip": "192.168.250.23",
                        "mac": "aa:bb:cc:dd:ee:03",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-5070ti": 1},
                        "allow_flavors": ["5070ti-1"],
                    },
                },
            }
        )
        seed_machines_config(registry, cfg)
        # pve-a has fewer resources (Best-Fit would pick pve-a by default); pve-b has more
        registry.upsert_node(
            make_node(
                "pve-a",
                ip="192.168.250.21",
                gpus={"rtx-4060": 1},
                cpu_cores=8,
                ram_gb=20,
            )
        )
        registry.upsert_node(
            make_node(
                "pve-b",
                ip="192.168.250.22",
                gpus={"rtx-4060": 1},
                cpu_cores=16,
                ram_gb=36,
            )
        )
        registry.upsert_node(
            make_node(
                "pve-c",
                ip="192.168.250.23",
                gpus={"rtx-5070ti": 1},
                cpu_cores=16,
                ram_gb=36,
                allow_flavors=("5070ti-1",),
            )
        )
        alice = await _register_user(
            "101",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )
        bob = await _register_user(
            "102",
            "bob",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Explicitly target pve-b for a CPU-only VM even though Best-Fit prefers pve-a
        r1 = await request_vm(
            alice,
            "cpu-8",
            name="onb",
            node_name="pve-b",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.status == "running"
        assert r1.vm.node == "pve-b"
        assert r1.vm.requested_node == "pve-b"

        # Fill pve-a completely with a GPU VM
        r_fill = await request_vm(
            alice,
            "4060-1",
            name="filla",
            node_name="pve-a",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_fill.status == "running"
        assert r_fill.vm.node == "pve-a"

        # Bob requests 4060-1 pinned to pve-a -> queues specifically for pve-a even though pve-b is free
        r_q = await request_vm(
            bob,
            "4060-1",
            name="waita",
            node_name="pve-a",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_q.status == "create_queued"
        assert r_q.vm.node is None
        assert r_q.vm.requested_node == "pve-a"

        # /change on pinned create_queued validates against pve-a limits (16 vCPU > pve-a's 8)
        with pytest.raises(StateError) as exc_chg:
            await change_vm(
                bob,
                r_q.vm.name,
                vcpus=16,
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "pve-a" in str(exc_chg.value)

        # Dispatch failure on pve-a preserves requested_node on rollback, then succeeds on retry
        hypervisor.fail_methods.add(("create_vm", "pve-a"))
        await shutdown_vm(
            alice,
            r_fill.vm.name,
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        rolled_back = registry.get_vm_by_name(r_q.vm.name)
        assert rolled_back is not None
        assert rolled_back.state == "create_queued"
        assert rolled_back.node is None
        assert rolled_back.requested_node == "pve-a"

        hypervisor.fail_methods.discard(("create_vm", "pve-a"))
        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [v.name for v in dispatched] == [r_q.vm.name]
        bob_vm = registry.get_vm_by_name(r_q.vm.name)
        assert bob_vm is not None
        assert bob_vm.state == "running"
        assert bob_vm.node == "pve-a"
        assert bob_vm.requested_node == "pve-a"

        # Retiring a node cancels pinned create_queued VMs targeting that node and frees their IPs
        from mlgate_core.usecases.nodes import retire_node

        r_q2 = await request_vm(
            bob,
            "4060-1",
            name="waita2",
            node_name="pve-a",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_q2.status == "create_queued"
        q2_ip = r_q2.vm.ip
        assert q2_ip in registry.list_live_vm_ips()

        await retire_node(
            "pve-a",
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        cancelled_q2 = registry.get_vm_by_id(r_q2.vm.id)
        assert cancelled_q2 is not None
        assert cancelled_q2.state == "destroyed"
        assert q2_ip not in registry.list_live_vm_ips()
        assert any(
            n.kind == "node_retiring_queue_cancelled"
            and "pve-a" in n.message.content
            and r_q2.vm.name in n.message.content
            for n in notifier.sent
        )
        # Same owner also holds a running VM on pve-a and must still receive the data evacuation DM
        assert any(
            n.kind == "node_retiring" and "pve-a" in n.message.content
            for n in notifier.sent
        )

    async def test_request_vm_with_node_validation_errors(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        key_inspector: FakeKeyInspector,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        cfg = parse_machines_data(
            {
                "gpu_types": {
                    "rtx-4060": {"vendor": "nvidia", "vram_gb": 8},
                    "rtx-5070ti": {"vendor": "nvidia", "vram_gb": 16},
                },
                "flavors": {
                    "4060-1": {
                        "gpus": {"rtx-4060": 1},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                    "cpu-8": {
                        "gpus": {},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                },
                "nodes": {
                    "pve-a": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                    "pve-maint": {
                        "ip": "192.168.250.22",
                        "mac": "aa:bb:cc:dd:ee:02",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                    "pve-only": {
                        "ip": "192.168.250.23",
                        "mac": "aa:bb:cc:dd:ee:03",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-5070ti": 1},
                        "allow_flavors": ["4060-1"],
                    },
                },
            }
        )
        seed_machines_config(registry, cfg)
        registry.upsert_node(
            make_node(
                "pve-a",
                ip="192.168.250.21",
                gpus={"rtx-4060": 1},
                cpu_cores=8,
                ram_gb=20,
            )
        )
        registry.upsert_node(
            make_node(
                "pve-maint", ip="192.168.250.22", gpus={"rtx-4060": 1}, maintenance=True
            )
        )
        registry.upsert_node(
            make_node(
                "pve-only",
                ip="192.168.250.23",
                gpus={"rtx-5070ti": 1},
                allow_flavors=("4060-1",),
            )
        )
        registry.set_setting(
            key="vm.max_vcpus",
            scope="node:pve-a",
            value="6",
            updated_by=None,
            updated_at=clock.now(),
        )
        alice = await _register_user(
            "101",
            "alice",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            core_config=core_config,
        )

        # Unknown node
        with pytest.raises(NotFoundError):
            await request_vm(
                alice,
                "cpu-8",
                node_name="no-such-node",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Maintenance node
        with pytest.raises(StateError) as exc_maint:
            await request_vm(
                alice,
                "cpu-8",
                node_name="pve-maint",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "メンテナンス" in str(exc_maint.value)

        # Incompatible flavor (allow_flavors / GPU mismatch)
        with pytest.raises(StateError) as exc_incompat:
            await request_vm(
                alice,
                "cpu-8",
                node_name="pve-only",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "pve-only" in str(exc_incompat.value)

        # Node-scoped vm.max_vcpus limit enforced for target node
        with pytest.raises(ValidationError) as exc_cap:
            await request_vm(
                alice,
                "cpu-8",
                node_name="pve-a",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "上限" in str(exc_cap.value)

        # Node-scoped duration bounds apply to explicit node requests
        registry.set_setting(
            key="request.max_duration",
            scope="node:pve-a",
            value="4h",
            updated_by=None,
            updated_at=clock.now(),
        )
        with pytest.raises(ValidationError) as exc_dur:
            await request_vm(
                alice,
                "cpu-8",
                duration="6h",
                vcpus=4,
                node_name="pve-a",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "利用期間" in str(exc_dur.value)

        # Non-active node (retiring) rejected
        registry.update_node_state("pve-a", "retiring")
        with pytest.raises(StateError) as exc_state:
            await request_vm(
                alice,
                "cpu-8",
                vcpus=4,
                node_name="pve-a",
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "retiring" in str(exc_state.value)
