"""Tests for ``mlgate_core.usecases.periodic``."""

import threading
from datetime import timedelta
from typing import override

from mlgate_core.machines import parse_machines_data
from mlgate_core.ports import Registry
from mlgate_core.types import (
    Actor,
    AlertRuleFile,
    BackupResult,
    CoreConfig,
    GitSyncState,
    GpuPowerLimitCheckResult,
    GpuPowerLimitEntry,
    NodeStorageMetric,
    StatusMessageRecord,
    UpdateResult,
)
from mlgate_core.usecases._common import record_vm_power_limit_target
from mlgate_core.usecases.periodic import (
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_template_rebuild_tasks,
)
from mlgate_core.usecases.users import register
from mlgate_core.usecases.vms import request_vm
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeGitSource,
    FakeHypervisor,
    FakeKeyInspector,
    FakeMetricsClient,
    FakeNodeProvisioner,
    FakeNotifier,
    FakeSelfUpdater,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
    sample_machines_config,
    seed_machines_config,
)


class TestPeriodic1mTasks:
    async def test_1m_per_node_error_isolation_missing_poweroff_expiry_and_dm_fallback(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()

        # Three active nodes: gpu-01 (healthy), gpu-02 (unreachable), amd-set (healthy)
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 2}))
        registry.upsert_node(
            make_node(
                "amd-set",
                gpus={"radeon-pro": 1, "mi100": 1},
                allow_flavors=("radeon-set",),
            )
        )

        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        bob = registry.create_user(
            discord_id="d-bob",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=now,
        )
        # Bob blocks DMs -> background notifications must fall back to #general with no IP/secret
        notifier.dm_allowed["d-bob"] = False

        # VM1 on gpu-01: expired -> auto-shutdown
        vm_expired = registry.create_vm(
            name="bob-exp",
            user_id=bob.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now - timedelta(hours=2),
            expires_at=now - timedelta(minutes=1),
            created_at=now - timedelta(hours=2),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "running"

        # VM2 on gpu-01: expiring in 30m (< 1h default) -> expiring DM
        vm_expiring = registry.create_vm(
            name="alice-expiring",
            user_id=alice.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.11",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-1",),
            requested_duration_s=7200,
            queued_at=None,
            started_at=now - timedelta(minutes=90),
            expires_at=now + timedelta(minutes=30),
            created_at=now - timedelta(minutes=90),
        )
        hypervisor.vm_statuses[("gpu-01", 101)] = "running"

        # VM3 on amd-set: disappeared from Proxmox -> "missing" sync
        vm_missing = registry.create_vm(
            name="alice-missing",
            user_id=alice.id,
            node="amd-set",
            vmid=102,
            ip="192.168.249.12",
            flavor="radeon-set",
            image="default",
            state="running",
            assigned_gpus=("gpu-0", "gpu-1"),
            requested_duration_s=10800,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=10),
        )
        # Intentionally not in hypervisor.vm_statuses -> returns "missing"

        # VM4 on gpu-02: gpu-02 throws error -> MUST remain running!
        vm_unreachable = registry.create_vm(
            name="alice-unreach",
            user_id=alice.id,
            node="gpu-02",
            vmid=103,
            ip="192.168.249.13",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=10800,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.fail_methods.add(("get_vm_status", "gpu-02"))
        hypervisor.fail_methods.add(("get_node_storage", "gpu-02"))

        # VM5 on gpu-01: guest sudo poweroff -> status == "stopped"
        vm_poweroff = registry.create_vm(
            name="alice-off",
            user_id=alice.id,
            node="gpu-01",
            vmid=104,
            ip="192.168.249.14",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=(),
            requested_duration_s=10800,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.vm_statuses[("gpu-01", 104)] = "stopped"

        # Storage on gpu-01 succeeds despite gpu-02 failing
        hypervisor.node_storage["gpu-01"] = (
            NodeStorageMetric("gpu-01", "fast", 10 * 1024**3, 100 * 1024**3),
        )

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

        assert res.expiring_notified == 1
        assert res.expired_shutdown == 1
        assert res.missing_synced == 1
        assert res.poweroff_synced == 1
        assert res.storage_published == 1
        assert any(node == "gpu-02" for node, _ in res.errors)

        assert registry.get_vm_by_id(vm_expired.id).state == "stopped"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_expiring.id).expiring_notified is True  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_missing.id).state == "stopped"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_poweroff.id).state == "stopped"  # type: ignore[union-attr]
        # Unreachable node's VM must NOT be falsely stopped!
        assert registry.get_vm_by_id(vm_unreachable.id).state == "running"  # type: ignore[union-attr]

        assert any(
            n.destination == "channel:admin" and n.kind == "vm_missing"
            for n in notifier.sent
        )
        # Bob's expired DM requests #general fallback on DM block
        assert any(
            n.destination == "dm:d-bob"
            and n.kind == "expired_shutdown"
            and n.fallback_on_dm_block is True
            and n.fallback_discord_id == "d-bob"
            for n in notifier.blocked_dms
        )

    async def test_1m_gpu_power_limit_enforcement_reset_and_alerts(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        raw_cfg = sample_machines_config().to_dict()
        gpu_types = raw_cfg["gpu_types"]
        assert isinstance(gpu_types, dict)
        gpu_types["rtx4090"]["power_limit_watts"] = 350
        seed_machines_config(registry, parse_machines_data(raw_cfg))

        now = clock.now()
        registry.upsert_node(
            make_node("gpu-01", gpus={"rtx4090": 2}, power_limit_watts={"rtx4090": 300})
        )
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 2}))
        registry.upsert_node(make_node("amd-set", gpus={"radeon-pro": 1, "mi100": 1}))

        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )

        # VM1 on gpu-01: power limit changed (450W -> reset to 300W) -> warning + DM + event
        vm_changed = registry.create_vm(
            name="alice-changed",
            user_id=alice.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.11",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=7200,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=2),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.vm_statuses[("gpu-01", 101)] = "running"
        record_vm_power_limit_target(registry, vm_changed.id, {"rtx4090": 300})
        hypervisor.power_limit_results[("gpu-01", 101)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(
                    index=0,
                    name="NVIDIA GeForce RTX 4090",
                    target_watts=300,
                    previous_watts=450.0,
                    applied_watts=300.0,
                    changed=True,
                    reset_ok=True,
                ),
            ),
            config_tampered=False,
        )

        # VM2 on gpu-02: QGA failure -> alert once, dedup on next tick, re-alert after recovery
        vm_qga_fail = registry.create_vm(
            name="alice-qga-fail",
            user_id=alice.id,
            node="gpu-02",
            vmid=102,
            ip="192.168.249.12",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=7200,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=2),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.vm_statuses[("gpu-02", 102)] = "running"
        hypervisor.fail_vmids.add(("enforce_gpu_power_limits", "gpu-02", 102))

        # VM3 on amd-set: no power limits configured -> enforcement skipped
        registry.create_vm(
            name="alice-unlimited",
            user_id=alice.id,
            node="amd-set",
            vmid=103,
            ip="192.168.249.13",
            flavor="radeon-set",
            image="default",
            state="running",
            assigned_gpus=("gpu-0", "gpu-1"),
            requested_duration_s=7200,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=2),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.vm_statuses[("amd-set", 103)] = "running"

        res1 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        assert res1.power_limits_checked == 2
        assert res1.power_limits_reset == 1
        assert res1.power_limit_warnings == 2

        enforce_calls = [
            c for c in hypervisor.calls if c[0] == "enforce_gpu_power_limits"
        ]
        assert {(c[1], c[2]["vmid"]) for c in enforce_calls} == {
            ("gpu-01", 101),
            ("gpu-02", 102),
        }
        gpu01_call = next(c for c in enforce_calls if c[1] == "gpu-01")
        assert gpu01_call[2]["gpu_power_limits"] == {"rtx4090": 300}
        gpu02_call = next(c for c in enforce_calls if c[1] == "gpu-02")
        assert gpu02_call[2]["gpu_power_limits"] == {"rtx4090": 350}

        alert_msgs = [
            n
            for n in notifier.sent
            if n.destination == "channel:alerts" and n.kind == "gpu_power_limit_changed"
        ]
        assert len(alert_msgs) == 1
        assert "alice-changed" in alert_msgs[0].message.content
        assert "450" in alert_msgs[0].message.content
        assert "300" in alert_msgs[0].message.content

        dm_msgs = [
            n
            for n in notifier.sent
            if n.destination == "dm:d-alice" and n.kind == "gpu_power_limit_changed"
        ]
        assert len(dm_msgs) == 1
        assert "300" in dm_msgs[0].message.content

        fail_alerts = [
            n
            for n in notifier.sent
            if n.destination == "channel:alerts"
            and n.kind == "gpu_power_limit_check_failed"
        ]
        assert len(fail_alerts) == 1
        assert "alice-qga-fail" in fail_alerts[0].message.content

        events = registry.list_events()
        assert any(
            e.kind == "vm_gpu_power_limit_changed" and e.vm_id == vm_changed.id
            for e in events
        )

        # Second tick: vm_changed is now compliant; vm_qga_fail still failing -> deduped (no new alert)
        notifier.sent.clear()
        hypervisor.power_limit_results[("gpu-01", 101)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(
                    index=0,
                    name="NVIDIA GeForce RTX 4090",
                    target_watts=300,
                    previous_watts=300.0,
                    applied_watts=300.0,
                    changed=False,
                    reset_ok=True,
                ),
            ),
            config_tampered=False,
        )
        res2 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.power_limits_checked == 2
        assert res2.power_limits_reset == 0
        assert res2.power_limit_warnings == 0
        assert not any(n.kind == "gpu_power_limit_check_failed" for n in notifier.sent)

        # Third tick: vm_qga_fail recovers, then fails on fourth tick -> alerts again
        hypervisor.fail_vmids.discard(("enforce_gpu_power_limits", "gpu-02", 102))
        await run_1m_tasks(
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
        hypervisor.fail_vmids.add(("enforce_gpu_power_limits", "gpu-02", 102))
        res4 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res4.power_limit_warnings == 1
        assert any(
            n.kind == "gpu_power_limit_check_failed"
            and "alice-qga-fail" in n.message.content
            for n in notifier.sent
        )

        # Fifth tick: admin lowers gpu-01 target 300W -> 280W -> quiet update without warning
        notifier.sent.clear()
        hypervisor.fail_vmids.discard(("enforce_gpu_power_limits", "gpu-02", 102))
        registry.upsert_node(
            make_node("gpu-01", gpus={"rtx4090": 2}, power_limit_watts={"rtx4090": 280})
        )
        hypervisor.power_limit_results[("gpu-01", 101)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(
                    index=0,
                    name="NVIDIA GeForce RTX 4090",
                    target_watts=280,
                    previous_watts=300.0,
                    applied_watts=280.0,
                    changed=True,
                    reset_ok=True,
                ),
            ),
            config_tampered=True,
        )
        res5 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res5.power_limit_warnings == 0
        assert not any(n.kind == "gpu_power_limit_changed" for n in notifier.sent)

        # Sixth tick: admin changes 280W -> 260W while user had ALREADY raised GPU to 450W
        # -> MUST still warn because previous_watts (450W) != old target (280W)
        notifier.sent.clear()
        registry.upsert_node(
            make_node("gpu-01", gpus={"rtx4090": 2}, power_limit_watts={"rtx4090": 260})
        )
        hypervisor.power_limit_results[("gpu-01", 101)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(
                    index=0,
                    name="NVIDIA GeForce RTX 4090",
                    target_watts=260,
                    previous_watts=450.0,
                    applied_watts=260.0,
                    changed=True,
                    reset_ok=True,
                ),
            ),
            config_tampered=True,
        )
        res6 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res6.power_limit_warnings == 1
        assert any(n.kind == "gpu_power_limit_changed" for n in notifier.sent)
        _ = vm_qga_fail

    async def test_1m_gpu_power_limit_rollout_fail_closed_and_failure_transition(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        raw_cfg = sample_machines_config().to_dict()
        gpu_types = raw_cfg["gpu_types"]
        assert isinstance(gpu_types, dict)
        gpu_types["rtx4090"]["power_limit_watts"] = 350
        seed_machines_config(registry, parse_machines_data(raw_cfg))

        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )

        # Pre-existing 2-GPU VM with no saved target yet -> first rollout applies quietly
        vm = registry.create_vm(
            name="alice-dual",
            user_id=alice.id,
            node="gpu-01",
            vmid=201,
            ip="192.168.249.21",
            flavor="4090-2",
            image="default",
            state="running",
            assigned_gpus=("gpu-0", "gpu-1"),
            requested_duration_s=7200,
            queued_at=None,
            started_at=now - timedelta(minutes=10),
            expires_at=now + timedelta(hours=2),
            created_at=now - timedelta(minutes=10),
        )
        hypervisor.vm_statuses[("gpu-01", 201)] = "running"
        hypervisor.power_limit_results[("gpu-01", 201)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(0, "RTX 4090", 350, 450.0, 350.0, True, True),
                GpuPowerLimitEntry(1, "RTX 4090", 350, 450.0, 350.0, True, True),
            ),
            config_tampered=True,
        )
        r_rollout = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_rollout.power_limit_warnings == 0

        # Missing GPU entry (1 returned for 2-GPU flavor) -> fail-closed alert
        notifier.sent.clear()
        hypervisor.power_limit_results[("gpu-01", 201)] = GpuPowerLimitCheckResult(
            gpus=(GpuPowerLimitEntry(0, "RTX 4090", 350, 350.0, 350.0, False, True),),
            config_tampered=False,
        )
        r_short = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_short.power_limit_warnings == 1
        assert any(
            n.kind == "gpu_power_limit_check_failed" and "不足" in n.message.content
            for n in notifier.sent
        )

        # Transition from exec_error to reset_failed -> MUST alert again and record error
        notifier.sent.clear()
        hypervisor.power_limit_results[("gpu-01", 201)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(
                    0, "RTX 4090", 350, 450.0, 450.0, True, False, "NVML error"
                ),
                GpuPowerLimitEntry(1, "RTX 4090", 350, 350.0, 350.0, False, True),
            ),
            config_tampered=False,
        )
        r_reset_fail = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_reset_fail.power_limit_warnings == 1
        assert any(
            "power_limit_reset:alice-dual" in err for _, err in r_reset_fail.errors
        )
        assert any(
            n.kind == "gpu_power_limit_changed" and "リセット失敗" in n.message.content
            for n in notifier.sent
        )

        # Config-only tamper after recovery -> warns & DMs owner
        notifier.sent.clear()
        hypervisor.power_limit_results[("gpu-01", 201)] = GpuPowerLimitCheckResult(
            gpus=(
                GpuPowerLimitEntry(0, "RTX 4090", 350, 350.0, 350.0, False, True),
                GpuPowerLimitEntry(1, "RTX 4090", 350, 350.0, 350.0, False, True),
            ),
            config_tampered=True,
        )
        r_tamper_only = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r_tamper_only.power_limit_warnings == 1
        assert r_tamper_only.power_limits_reset == 0
        dm = next(
            n
            for n in notifier.sent
            if n.destination == "dm:d-alice" and n.kind == "gpu_power_limit_changed"
        )
        assert "設定ファイル" in dm.message.content
        _ = vm


class TestPeriodic1mNodeRebootAutoRestart:
    async def test_node_reboot_restarts_running_default_and_desktop_vms_only(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()

        # gpu-01 has 2x rtx4090 plus an auxiliary display GPU on desktop_display_pci
        node = make_node("gpu-01", gpus={"rtx4090": 2})
        registry.upsert_node(node)

        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        bob = registry.create_user(
            discord_id="d-bob",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        notifier.dm_allowed["d-bob"] = False

        orig_exp_alice = now + timedelta(hours=5)
        orig_exp_bob = now + timedelta(hours=3)
        started_before_outage = now - timedelta(minutes=30)

        # Running default VM (alice) -> must auto-restart keeping lease/GPUs/IP
        vm_default = registry.create_vm(
            name="alice-train",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=21600,
            queued_at=None,
            started_at=started_before_outage,
            expires_at=orig_exp_alice,
            created_at=started_before_outage,
        )
        # Running desktop VM (bob) -> must auto-restart with reset_password=False
        vm_desktop = registry.create_vm(
            name="bob-gui",
            user_id=bob.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.11",
            flavor="4090-1",
            image="desktop",
            state="running",
            assigned_gpus=("gpu-1",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=started_before_outage,
            expires_at=orig_exp_bob,
            created_at=started_before_outage,
        )
        # Intentionally stopped VM on same node -> must NOT be started
        vm_stopped = registry.create_vm(
            name="alice-stopped",
            user_id=alice.id,
            node="gpu-01",
            vmid=102,
            ip="192.168.249.12",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=started_before_outage,
        )
        # start_queued VM on same node -> must NOT be started
        vm_queued = registry.create_vm(
            name="bob-queued",
            user_id=bob.id,
            node="gpu-01",
            vmid=103,
            ip="192.168.249.13",
            flavor="4090-1",
            image="default",
            state="start_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now - timedelta(minutes=10),
            started_at=None,
            expires_at=None,
            created_at=started_before_outage,
        )

        # Simulate power outage & reboot 60 seconds ago (node_boot_at = now - 60s > started_at)
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.vm_statuses[("gpu-01", 101)] = "stopped"
        hypervisor.vm_statuses[("gpu-01", 102)] = "stopped"
        hypervisor.vm_statuses[("gpu-01", 103)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60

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

        assert res.node_reboot_restarted == 2
        assert res.poweroff_synced == 0
        assert res.errors == ()

        # get_node_uptime is cached per node (called once for 2 stopped VMs)
        uptime_calls = [c for c in hypervisor.calls if c[0] == "get_node_uptime"]
        assert len(uptime_calls) == 1

        # Both running VMs were started with their original GPUs; stopped/queued untouched
        start_calls = [c for c in hypervisor.calls if c[0] == "start_vm"]
        assert [(c[2]["vmid"], c[2]["assigned_gpus"]) for c in start_calls] == [
            (100, ["gpu-0"]),
            (101, ["gpu-1"]),
        ]
        # Desktop VM restored without resetting existing password
        desktop_calls = [c for c in hypervisor.calls if c[0] == "setup_desktop"]
        assert len(desktop_calls) == 1
        assert desktop_calls[0][2]["vmid"] == 101
        assert desktop_calls[0][2]["reset_password"] is False

        # Registry preserves state, expires_at, assigned_gpus, and IP
        refreshed_default = registry.get_vm_by_id(vm_default.id)
        refreshed_desktop = registry.get_vm_by_id(vm_desktop.id)
        assert refreshed_default is not None
        assert refreshed_default.state == "running"
        assert refreshed_default.expires_at == orig_exp_alice
        assert refreshed_default.assigned_gpus == ("gpu-0",)
        assert refreshed_default.started_at == started_before_outage
        assert refreshed_desktop is not None
        assert refreshed_desktop.state == "running"
        assert refreshed_desktop.expires_at == orig_exp_bob
        assert refreshed_desktop.assigned_gpus == ("gpu-1",)
        assert registry.get_vm_by_id(vm_stopped.id).state == "stopped"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_queued.id).state == "start_queued"  # type: ignore[union-attr]

        # Notifications: DM to alice, DM-block fallback to bob, #activity for both
        assert any(
            n.destination == "dm:d-alice" and n.kind == "node_reboot_restarted"
            for n in notifier.sent
        )
        assert any(
            n.destination == "dm:d-bob"
            and n.kind == "node_reboot_restarted"
            and n.fallback_on_dm_block is True
            for n in notifier.blocked_dms
        )
        activity_restarts = [
            n
            for n in notifier.sent
            if n.destination == "channel:activity" and n.kind == "node_reboot_restarted"
        ]
        assert len(activity_restarts) == 2

        events = registry.list_events()
        assert {e.vm_id for e in events if e.kind == "vm_auto_restarted"} == {
            vm_default.id,
            vm_desktop.id,
        }

        # Steady-state next tick (both VMs running) must NOT call get_node_uptime
        hypervisor.calls.clear()
        clock.advance(timedelta(minutes=1))
        res_steady = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_steady.node_reboot_restarted == 0
        assert not any(c[0] == "get_node_uptime" for c in hypervisor.calls)

    async def test_guest_poweroff_after_auto_restart_does_not_loop_and_second_reboot_recovers(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        vm = registry.create_vm(
            name="alice-loop",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )

        # 1st outage: node rebooted 60s ago -> auto-restarts
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60
        r1 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.node_reboot_restarted == 1
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "running"

        # 2nd outage 10m later: node rebooted 30s ago -> auto-restarts again!
        clock.advance(timedelta(minutes=10))
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 30
        r2 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2.node_reboot_restarted == 1
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "running"

        # 5m later on SAME node boot (uptime = 330s): user runs `sudo poweroff`
        # -> MUST NOT auto-restart; must sync to stopped as guest_poweroff!
        clock.advance(timedelta(minutes=5))
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 330
        r3 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r3.node_reboot_restarted == 0
        assert r3.poweroff_synced == 1
        assert registry.get_vm_by_id(vm.id).state == "stopped"  # type: ignore[union-attr]

    async def test_no_node_reboot_and_clock_tolerance_treated_as_guest_poweroff(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        # VM started 10s ago; node uptime reported as 7s -> node_boot_at is only +3s
        # after started_at (within 5s tolerance) -> treated as guest poweroff, not reboot.
        vm = registry.create_vm(
            name="alice-quick-off",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now - timedelta(seconds=10),
            expires_at=now + timedelta(hours=1),
            created_at=now - timedelta(seconds=10),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 7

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
        assert registry.get_vm_by_id(vm.id).state == "stopped"  # type: ignore[union-attr]

    async def test_expired_vm_during_outage_shuts_down_instead_of_restarting(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=3),
        )
        vm_expired = registry.create_vm(
            name="alice-exp-outage",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now - timedelta(hours=2),
            expires_at=now - timedelta(minutes=5),
            created_at=now - timedelta(hours=2),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60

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
        assert res.expired_shutdown == 1
        assert res.node_reboot_restarted == 0
        assert not any(c[0] == "start_vm" for c in hypervisor.calls)
        assert registry.get_vm_by_id(vm_expired.id).state == "stopped"  # type: ignore[union-attr]

    async def test_maintenance_node_defers_auto_restart_until_cleared(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}, maintenance=True))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        vm = registry.create_vm(
            name="alice-maint",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60

        # While maintenance=True: deferred (neither restarted nor marked stopped)
        r1 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.node_reboot_restarted == 0
        assert r1.poweroff_synced == 0
        assert registry.get_vm_by_id(vm.id).state == "running"  # type: ignore[union-attr]
        assert not any(c[0] == "start_vm" for c in hypervisor.calls)

        # Once maintenance is cleared: auto-restarts on next tick
        registry.set_node_maintenance("gpu-01", False)
        clock.advance(timedelta(minutes=1))
        hypervisor.node_uptimes["gpu-01"] = 120
        r2 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2.node_reboot_restarted == 1
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "running"

    async def test_auto_restart_failure_rolls_back_dedups_alert_isolates_siblings_and_retries(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        vm_flaky = registry.create_vm(
            name="alice-flaky",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )
        vm_ok = registry.create_vm(
            name="alice-ok",
            user_id=alice.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.11",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-1",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )

        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.vm_statuses[("gpu-01", 101)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60
        # Fail configure_guest on vmid 100 only -> must rollback vmid 100 via shutdown_vm,
        # keep DB state running for retry, alert once, and still restart sibling vmid 101!
        hypervisor.fail_vmids.add(("configure_guest", "gpu-01", 100))

        r1 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.node_reboot_restarted == 1
        assert any("auto_restart:alice-flaky" in err for _, err in r1.errors)
        assert hypervisor.vm_statuses[("gpu-01", 101)] == "running"
        # Rolled back cleanly to stopped on hypervisor so next retry re-runs start_vm
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "stopped"
        assert any(
            c[0] == "shutdown_vm" and c[2]["vmid"] == 100 for c in hypervisor.calls
        )
        assert registry.get_vm_by_id(vm_flaky.id).state == "running"  # type: ignore[union-attr]
        assert registry.get_vm_by_id(vm_ok.id).state == "running"  # type: ignore[union-attr]
        alerts_r1 = [
            n
            for n in notifier.sent
            if n.destination == "channel:alerts" and n.kind == "vm_auto_restart_failed"
        ]
        assert len(alerts_r1) == 1

        # Second tick still failing -> deduped (no duplicate alert)
        notifier.sent.clear()
        clock.advance(timedelta(minutes=1))
        hypervisor.node_uptimes["gpu-01"] = 120
        r2 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2.node_reboot_restarted == 0
        assert not any(n.kind == "vm_auto_restart_failed" for n in notifier.sent)

        # Third tick: transient error clears -> vm_flaky recovers!
        notifier.sent.clear()
        hypervisor.fail_vmids.discard(("configure_guest", "gpu-01", 100))
        clock.advance(timedelta(minutes=1))
        hypervisor.node_uptimes["gpu-01"] = 180
        r3 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r3.node_reboot_restarted == 1
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "running"
        assert any(
            n.destination == "dm:d-alice" and n.kind == "node_reboot_restarted"
            for n in notifier.sent
        )

    async def test_uptime_probe_error_keeps_vm_running_without_false_poweroff(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        vm = registry.create_vm(
            name="alice-uptime-err",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.fail_methods.add(("get_node_uptime", "gpu-01"))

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
        assert res.poweroff_synced == 0
        assert res.node_reboot_restarted == 0
        assert any(node == "gpu-01" for node, _ in res.errors)
        assert registry.get_vm_by_id(vm.id).state == "running"  # type: ignore[union-attr]

    async def test_auto_restart_start_vm_qga_timeout_rolls_back_vm_to_stopped(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(hours=2),
        )
        vm = registry.create_vm(
            name="alice-qga-reboot",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=14400,
            queued_at=None,
            started_at=now - timedelta(minutes=30),
            expires_at=now + timedelta(hours=3),
            created_at=now - timedelta(minutes=30),
        )
        hypervisor.vm_statuses[("gpu-01", 100)] = "stopped"
        hypervisor.node_uptimes["gpu-01"] = 60

        orig_start_vm = hypervisor.start_vm

        async def _boot_then_qga_timeout(node, *, vmid, flavor, assigned_gpus):
            await orig_start_vm(
                node, vmid=vmid, flavor=flavor, assigned_gpus=assigned_gpus
            )
            raise RuntimeError(
                f"QEMU Guest Agent ping timed out for VM {vmid} on {node.name}"
            )

        hypervisor.start_vm = _boot_then_qga_timeout  # type: ignore[method-assign]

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
        assert any("auto_restart:alice-qga-reboot" in err for _, err in res.errors)
        # Rolled back cleanly on Proxmox while DB stays running for next-tick retry
        assert hypervisor.vm_statuses[("gpu-01", 100)] == "stopped"
        assert any(
            c[0] == "shutdown_vm" and c[2]["vmid"] == 100 for c in hypervisor.calls
        )
        assert registry.get_vm_by_id(vm.id).state == "running"  # type: ignore[union-attr]


class TestPeriodic5mAnd1hTasks:
    async def test_5m_runs_git_fetch_off_event_loop(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        loop_thread_id = threading.get_ident()
        fetch_thread_ids: list[int] = []
        cfg = sample_machines_config()

        class _ThreadRecordingGitSource:
            def fetch_and_check(self) -> GitSyncState:
                fetch_thread_ids.append(threading.get_ident())
                return GitSyncState(
                    commit_sha="sha-thread",
                    machines_config=cfg,
                    alerts=(),
                    machines_yaml_hash="mh",
                    alerts_hash="ah",
                )

        res = await run_5m_tasks(
            git_source=_ThreadRecordingGitSource(),
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.git_synced is True
        assert len(fetch_thread_ids) == 1
        assert fetch_thread_ids[0] != loop_thread_id

    async def test_5m_git_sync_error_dedup_and_ci_gated_self_update(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        self_updater: FakeSelfUpdater,
        core_config: CoreConfig,
    ):
        cfg = sample_machines_config()
        # Error on sha-err notifies once, not twice
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-err",
                machines_config=None,
                alerts=(),
                machines_yaml_hash="",
                alerts_hash="",
                error="yaml parse error",
            )
        )
        r_err1 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_err1.git_synced is False
        assert sum(1 for n in notifier.sent if n.kind == "git_sync_failed") == 2

        notifier.sent.clear()
        await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert notifier.sent == []

        # Valid commit with ci_passed=False syncs machines/alerts but skips self_updater
        git_src.state = GitSyncState(
            commit_sha="sha-ok",
            machines_config=cfg,
            alerts=(AlertRuleFile("mlgate.rules.yml", "groups: []"),),
            machines_yaml_hash="mh1",
            alerts_hash="ah1",
            ci_passed=False,
        )
        r_ci_false = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_ci_false.git_synced is True
        assert r_ci_false.self_update is None
        assert self_updater.calls == []

        # CI flips to True -> self_updater runs once, then skipped on subsequent ticks
        git_src.state = GitSyncState(
            commit_sha="sha-ok",
            machines_config=cfg,
            alerts=(AlertRuleFile("mlgate.rules.yml", "groups: []"),),
            machines_yaml_hash="mh1",
            alerts_hash="ah1",
            ci_passed=True,
        )
        r_ci_true = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_ci_true.git_synced is False
        assert (
            r_ci_true.self_update is not None and r_ci_true.self_update.updated is True
        )
        assert len(self_updater.calls) == 1

        # New commit with rollback sends alerts
        self_updater.next_result = UpdateResult(
            updated=False, rolled_back=True, error="service failed"
        )
        git_src.state = GitSyncState(
            commit_sha="sha-rb",
            machines_config=cfg,
            alerts=(AlertRuleFile("mlgate.rules.yml", "groups: []"),),
            machines_yaml_hash="mh1",
            alerts_hash="ah1",
            ci_passed=True,
        )
        notifier.sent.clear()
        await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert any(
            n.destination == "channel:alerts" and n.kind == "self_update_failed"
            for n in notifier.sent
        )

    async def test_5m_syncs_readme_channel_posts_edits_reposts_and_deletes_extra(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        cfg = sample_machines_config()
        long_doc = (
            "# Guide v1\n\n## Sec A\n\n"
            + ("A" * 1200)
            + "\n\n## Sec B\n\n"
            + ("B" * 1200)
        )
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-doc-1",
                machines_config=cfg,
                alerts=(),
                machines_yaml_hash="mh",
                alerts_hash="ah",
                readme_markdown=long_doc,
                readme_hash="rh1",
            )
        )

        # Seed a stale console-1 DB cache record to prove channel inspection ignores DB cache
        registry.upsert_status_message(
            StatusMessageRecord(
                channel_id="channel:readme",
                page_index=0,
                message_id="console-1",
                content_hash="stale-hash",
                updated_at=clock.now(),
            )
        )

        # 1st tick: actual channel is empty -> posts 2 pages to channel:readme
        r1 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.readme_sync is not None
        assert r1.readme_sync.pages_synced == 2
        assert r1.readme_sync.reposted == 2
        assert r1.readme_sync.edited == 0
        posted = await notifier.list_channel_messages("channel:readme")
        assert posted is not None and len(posted) == 2

        # 2nd tick with unchanged content present in channel: zero send/edit calls
        notifier.sent.clear()
        notifier.edited.clear()
        r2 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2.readme_sync is not None
        assert r2.readme_sync.unchanged == 2
        assert notifier.sent == []
        assert notifier.edited == []

        # Manual deletion on Discord with UNCHANGED markdown -> detects missing page and reposts
        notifier.deleted_messages.add(posted[1].message_id)
        r2b = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2b.readme_sync is not None
        assert r2b.readme_sync.unchanged == 1
        assert r2b.readme_sync.reposted == 1
        posted_after_recover = await notifier.list_channel_messages("channel:readme")
        assert posted_after_recover is not None and len(posted_after_recover) == 2

        # 3rd tick: edit page 0 & page 1 when markdown changes
        git_src.state = GitSyncState(
            commit_sha="sha-doc-2",
            machines_config=cfg,
            alerts=(),
            machines_yaml_hash="mh",
            alerts_hash="ah",
            readme_markdown=long_doc.replace("Guide v1", "Guide v2").replace("B", "C"),
            readme_hash="rh2",
        )
        r3 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r3.readme_sync is not None
        assert r3.readme_sync.edited == 2
        assert r3.readme_sync.reposted == 0

        # 4th tick: shrink to 1 page -> edits page 0 and deletes surplus page 1 from Discord
        git_src.state = GitSyncState(
            commit_sha="sha-doc-3",
            machines_config=cfg,
            alerts=(),
            machines_yaml_hash="mh",
            alerts_hash="ah",
            readme_markdown="# Short Guide\n\nOnly one page.",
            readme_hash="rh3",
        )
        r4 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r4.readme_sync is not None
        assert r4.readme_sync.pages_synced == 1
        assert r4.readme_sync.edited == 1
        assert r4.readme_sync.deleted == 1
        remaining = await notifier.list_channel_messages("channel:readme")
        assert remaining is not None and len(remaining) == 1
        assert "Short Guide" in remaining[0].content
        assert any(ch == "channel:readme" for ch, _ in notifier.deleted)

    async def test_5m_readme_sync_is_noop_when_channel_unconfigured(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        notifier.unconfigured_channels.add("channel:readme")
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-unconf",
                machines_config=sample_machines_config(),
                alerts=(),
                machines_yaml_hash="mh",
                alerts_hash="ah",
                readme_markdown="# Guide\n\nHello.",
                readme_hash="rh",
            )
        )
        res = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.readme_sync is not None
        assert res.readme_sync.reposted == 0
        assert not any(n.destination == "channel:readme" for n in notifier.sent)

    async def test_5m_notifies_admin_on_git_main_advance_without_spurious_alert_sync(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        cfg = sample_machines_config()
        alerts = (AlertRuleFile("mlgate.rules.yml", "groups: []"),)

        # 1st tick: initial sync at sha1 -> syncs machines & alerts, notifies #admin once
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                branch="main",
                commit_subject="chore: initial deploy",
                machines_config=cfg,
                alerts=alerts,
                machines_yaml_hash="mh1",
                alerts_hash="ah1",
                readme_markdown="# Guide v1\n\nHello.",
                readme_hash="rh1",
                ci_passed=True,
            )
        )
        r1 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r1.git_synced is True
        assert len(metrics.synced_alerts) == 1
        admin_msgs_1 = [n for n in notifier.sent if n.destination == "channel:admin"]
        assert len(admin_msgs_1) == 1
        assert admin_msgs_1[0].kind == "git_synced"
        assert "`1111111`" in admin_msgs_1[0].message.content
        assert "chore: initial deploy" in admin_msgs_1[0].message.content
        assert "Prometheus アラートルール" in admin_msgs_1[0].message.content
        assert "#readme" in admin_msgs_1[0].message.content

        # 2nd tick: same commit -> no #admin notification
        notifier.sent.clear()
        r2 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r2.git_synced is False
        assert [n for n in notifier.sent if n.destination == "channel:admin"] == []

        # 3rd tick: main advances to sha2 (code-only change: machines/alerts/readme unchanged)
        git_src.state = GitSyncState(
            commit_sha="2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            branch="main",
            commit_subject="fix(status): tighten spacing",
            machines_config=cfg,
            alerts=alerts,
            machines_yaml_hash="mh1",
            alerts_hash="ah1",
            readme_markdown="# Guide v1\n\nHello.",
            readme_hash="rh1",
            ci_passed=False,
        )
        notifier.sent.clear()
        r3 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert r3.git_synced is True
        # Alerts hash did not change -> must NOT re-sync alerts
        assert len(metrics.synced_alerts) == 1
        admin_msgs_3 = [n for n in notifier.sent if n.destination == "channel:admin"]
        assert len(admin_msgs_3) == 1
        assert admin_msgs_3[0].kind == "git_synced"
        assert "`1111111` → `2222222`" in admin_msgs_3[0].message.content
        assert "fix(status): tighten spacing" in admin_msgs_3[0].message.content
        assert "Prometheus アラートルール" not in admin_msgs_3[0].message.content
        assert "CI: 未完了/失敗" in admin_msgs_3[0].message.content

    async def test_5m_does_not_duplicate_self_update_notification_when_already_notified(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        self_updater: FakeSelfUpdater,
        core_config: CoreConfig,
    ):
        cfg = sample_machines_config()
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="3333333ccccccccccccccccccccccccccccccccc",
                branch="main",
                machines_config=cfg,
                alerts=(),
                machines_yaml_hash="mh1",
                alerts_hash="ah1",
                ci_passed=True,
            )
        )
        self_updater.next_result = UpdateResult(
            updated=True,
            old_sha="2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            new_sha="3333333ccccccccccccccccccccccccccccccccc",
            notified=True,
        )
        await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert [n for n in notifier.sent if n.kind == "self_updated"] == []

    async def test_5m_self_updates_on_schema_parse_error_when_ci_passed(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        self_updater: FakeSelfUpdater,
        core_config: CoreConfig,
    ):
        # Tick 1: new schema commit fails old parser while CI is still pending -> notify once, do not self-update, do not poison last_failed_commit
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-schema-v2",
                machines_config=None,
                alerts=(),
                machines_yaml_hash="",
                alerts_hash="",
                ci_passed=False,
                error="flavors.cpu-4.gpus は 1 つ以上の GPU を指定する必要があります",
            )
        )
        r_pending = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_pending.git_synced is False
        assert r_pending.error is not None
        assert r_pending.self_update is None
        assert self_updater.calls == []
        assert sum(1 for n in notifier.sent if n.kind == "git_sync_failed") == 2
        assert registry.get_bot_state("last_failed_commit") is None

        # Tick 2: CI passes on the same commit -> self_updater runs to upgrade to new parser without re-sending git_sync_failed
        notifier.sent.clear()
        git_src.state = GitSyncState(
            commit_sha="sha-schema-v2",
            machines_config=None,
            alerts=(),
            machines_yaml_hash="",
            alerts_hash="",
            ci_passed=True,
            error="flavors.cpu-4.gpus は 1 つ以上の GPU を指定する必要があります",
        )
        r_updated = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_updated.git_synced is False
        assert r_updated.error is None
        assert (
            r_updated.self_update is not None and r_updated.self_update.updated is True
        )
        assert [sha for sha, _ in self_updater.calls] == ["sha-schema-v2"]
        assert [n for n in notifier.sent if n.kind == "git_sync_failed"] == []
        assert any(n.kind == "self_updated" for n in notifier.sent)

    async def test_5m_notifies_git_sync_failed_when_error_self_update_skipped_rolled_back_or_no_sha(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        self_updater: FakeSelfUpdater,
        core_config: CoreConfig,
    ):
        # Empty commit_sha (e.g. git fetch/pull failed) must never invoke self_updater even if ci_passed=True
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="",
                machines_config=None,
                alerts=(),
                machines_yaml_hash="",
                alerts_hash="",
                ci_passed=True,
                error="git fetch failed: network unreachable",
            )
        )
        r_fetch_err = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_fetch_err.error == "git fetch failed: network unreachable"
        assert r_fetch_err.self_update is None
        assert self_updater.calls == []
        assert sum(1 for n in notifier.sent if n.kind == "git_sync_failed") == 2

        # When self_updater skips (e.g. disabled or already on this commit), git_sync_failed is still reported
        notifier.sent.clear()
        self_updater.next_result = UpdateResult(
            updated=False, skipped=True, new_sha="sha-skip"
        )
        git_src.state = GitSyncState(
            commit_sha="sha-skip",
            machines_config=None,
            alerts=(),
            machines_yaml_hash="",
            alerts_hash="",
            ci_passed=True,
            error="invalid machines.yaml",
        )
        r_skip = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_skip.error == "invalid machines.yaml"
        assert r_skip.self_update is not None and r_skip.self_update.skipped is True
        assert sum(1 for n in notifier.sent if n.kind == "git_sync_failed") == 2

        # When self_updater rolls back, both self_update_failed and git_sync_failed are reported
        notifier.sent.clear()
        self_updater.next_result = UpdateResult(
            updated=False,
            rolled_back=True,
            new_sha="sha-rb-err",
            error="smoke check failed",
        )
        git_src.state = GitSyncState(
            commit_sha="sha-rb-err",
            machines_config=None,
            alerts=(),
            machines_yaml_hash="",
            alerts_hash="",
            ci_passed=True,
            error="invalid machines.yaml",
        )
        r_rb = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=self_updater,
            config=core_config,
        )
        assert r_rb.error == "invalid machines.yaml"
        assert r_rb.self_update is not None and r_rb.self_update.rolled_back is True
        assert sum(1 for n in notifier.sent if n.kind == "self_update_failed") == 2
        assert sum(1 for n in notifier.sent if n.kind == "git_sync_failed") == 2

    async def test_1h_due_deletions_retire_reconcile_and_backup_alert(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        backup: FakeBackupRunner,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        now = clock.now()
        registry.upsert_node(make_node("gpu-ret", state="retiring"))
        registry.upsert_node(make_node("gpu-01", state="active"))
        u = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now - timedelta(days=5),
        )
        registry.schedule_user_deletion(u.id, now - timedelta(minutes=1))
        await smb.ensure_user("alice", 20000)

        backup.next_result = BackupResult(
            local_ok=True, remote_ok=False, remote_error="sftp timeout"
        )
        res = await run_1h_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            backup=backup,
            clock=clock,
            config=core_config,
        )

        assert len(res.due_deletions.processed) == 1
        assert res.retried_retired_nodes == 1
        assert registry.get_node("gpu-ret").state == "retired"  # type: ignore[union-attr]
        assert backup.runs == 1
        assert res.errors == ()
        assert registry.get_bot_state("last_1h_run_at") == now.isoformat()
        assert any(
            n.destination == "channel:alerts" and n.kind == "backup_failed"
            for n in notifier.sent
        )

    async def test_1h_runs_backup_even_when_preceding_steps_fail(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        notifier: FakeNotifier,
        backup: FakeBackupRunner,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        class _FailingTailscale(FakeTailscaleClient):
            @override
            async def sync_acl(
                self,
                admin_emails,
                user_vm_ips,
                *,
                vm_subnet_cidr,
                infra_cidr,
            ):
                raise RuntimeError("tailscale api 503")

        class _FailingMetrics(FakeMetricsClient):
            @override
            async def sync_targets(self, nodes, running_vms):
                raise RuntimeError("prometheus reload failed")

        now = clock.now()
        registry.upsert_node(make_node("gpu-01", state="active"))

        res = await run_1h_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=_FailingTailscale(),
            metrics=_FailingMetrics(clock),
            notifier=notifier,
            backup=backup,
            clock=clock,
            config=core_config,
        )

        assert backup.runs == 1
        assert res.backup == BackupResult(local_ok=True, remote_ok=True)
        assert len(res.errors) == 2
        assert any("tailscale api 503" in err for err in res.errors)
        assert any("prometheus reload failed" in err for err in res.errors)
        assert registry.get_bot_state("last_1h_run_at") == now.isoformat()

    async def test_1h_handles_backup_exception_and_sends_alert(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        class _ExplodingBackup(FakeBackupRunner):
            @override
            async def run_backup(self) -> BackupResult:
                self.runs += 1
                raise RuntimeError("sqlite snapshot disk full")

        now = clock.now()
        exploding = _ExplodingBackup()
        res = await run_1h_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            backup=exploding,
            clock=clock,
            config=core_config,
        )

        assert exploding.runs == 1
        assert res.backup is not None
        assert res.backup.local_ok is False
        assert res.backup.remote_ok is False
        assert any("sqlite snapshot disk full" in err for err in res.errors)
        assert registry.get_bot_state("last_1h_run_at") == now.isoformat()
        assert any(
            n.destination == "channel:alerts" and n.kind == "backup_failed"
            for n in notifier.sent
        )

    async def test_periodic_template_rebuild_isolates_failures_and_respects_schedule(
        self,
        registry: Registry,
        provisioner: FakeNodeProvisioner,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        # Set clock to UTC 19:00 (default rebuild window)
        clock.advance(timedelta(hours=7))
        now = clock.now()
        assert now.hour == 19

        # gpu-01: stale (8d ago) -> due
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.update_node_templates_rev(
            "gpu-01", (now - timedelta(days=8)).isoformat()
        )
        # gpu-02: fresh (2d ago) -> not due
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 4}))
        registry.update_node_templates_rev(
            "gpu-02", (now - timedelta(days=2)).isoformat()
        )
        # amd-set: legacy non-ISO rev ("v2") -> due, simulated failure must not block gpu-01
        registry.upsert_node(
            make_node(
                "amd-set",
                gpus={"radeon-pro": 1, "mi100": 1},
                allow_flavors=("radeon-set",),
            )
        )
        provisioner.fail_rebuild_nodes.add("amd-set")

        res1 = await run_template_rebuild_tasks(
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.checked_nodes == 3
        assert set(res1.due_nodes) == {"amd-set", "gpu-01"}
        assert [r.node.name for r in res1.rebuilt] == ["gpu-01"]
        assert [r.node.name for r in res1.failed] == ["amd-set"]

        # Running again in the same hour: gpu-01 is fresh, amd-set is in failure cooldown
        res2 = await run_template_rebuild_tasks(
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.due_nodes == ()
        assert res2.rebuilt == ()
        assert res2.failed == ()

        # force=True rebuilds all active nodes regardless of interval/hour/cooldown
        provisioner.fail_rebuild_nodes.discard("amd-set")
        clock.advance(timedelta(hours=3))
        res_force = await run_template_rebuild_tasks(
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
            force=True,
        )
        assert set(res_force.due_nodes) == {"amd-set", "gpu-01", "gpu-02"}
        assert len(res_force.rebuilt) == 3
        assert res_force.failed == ()

        # If a later node transitions to retiring while an earlier node rebuilds,
        # the loop skips it safely and continues rebuilding remaining nodes.
        def _retire_gpu01(rebuilding_node):
            if rebuilding_node.name == "amd-set":
                registry.update_node_state("gpu-01", "retiring")

        provisioner.on_rebuild_hook = _retire_gpu01
        res_skip = await run_template_rebuild_tasks(
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
            force=True,
        )
        assert [r.node.name for r in res_skip.rebuilt] == ["amd-set", "gpu-02"]
        assert res_skip.failed == ()


def _periodic_peer_ips(
    rules: list[dict[str, object]],
) -> tuple[set[str], set[str]]:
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


class TestPeriodicFirewallSync:
    async def test_1m_heals_preexisting_or_failed_peer_firewalls_and_syncs_expiry_and_poweroff(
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

        alice = Actor(
            discord_id="7101",
            username="alice",
            has_user_role=True,
            has_admin_role=False,
        )
        await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaaliceKey alice@pc",
            "alice@example.invalid",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        alice_user = registry.get_user_by_discord_id("7101")
        assert alice_user is not None

        # Simulate two pre-existing running VMs from before upgrade (no bot_state recorded)
        now = clock.now()
        vm1 = registry.create_vm(
            name="alice-1",
            user_id=alice_user.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.249.11",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(hours=2),
            created_at=now,
        )
        vm2 = registry.create_vm(
            name="alice-2",
            user_id=alice_user.id,
            node="gpu-02",
            vmid=102,
            ip="192.168.249.12",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(minutes=30),
            created_at=now,
        )
        hypervisor.vm_statuses[("gpu-01", 101)] = "running"
        hypervisor.vm_statuses[("gpu-02", 102)] = "running"

        # 1st periodic run heals both pre-existing VMs to mutually allow each other
        await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert _periodic_peer_ips(hypervisor.vm_firewalls[("gpu-01", 101)]) == (
            {vm2.ip},
            {vm2.ip},
        )
        assert _periodic_peer_ips(hypervisor.vm_firewalls[("gpu-02", 102)]) == (
            {vm1.ip},
            {vm1.ip},
        )

        # 2nd periodic run is a no-op (no redundant sync_firewall_rules calls)
        hypervisor.calls.clear()
        await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert not any(c[0] == "sync_firewall_rules" for c in hypervisor.calls)

        # When vm2 expires and auto-shuts down, vm1's firewall drops vm2.ip
        clock.advance(timedelta(minutes=31))
        res_exp = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_exp.expired_shutdown == 1
        assert _periodic_peer_ips(hypervisor.vm_firewalls[("gpu-01", 101)]) == (
            set(),
            set(),
        )

        # Add vm3 via request_vm, then simulate guest poweroff on vm3
        vm3 = (
            await request_vm(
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
        ).vm
        assert vm3.node is not None and vm3.vmid is not None
        assert _periodic_peer_ips(hypervisor.vm_firewalls[("gpu-01", 101)]) == (
            {vm3.ip},
            {vm3.ip},
        )
        hypervisor.vm_statuses[(vm3.node, vm3.vmid)] = "stopped"
        hypervisor.node_uptimes[vm3.node] = 86400

        res_po = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_po.poweroff_synced == 1
        assert _periodic_peer_ips(hypervisor.vm_firewalls[("gpu-01", 101)]) == (
            set(),
            set(),
        )

    async def test_1m_node_reboot_auto_restart_reapplies_same_user_peer_firewall(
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
        registry.upsert_node(make_node("gpu-02", gpus={"rtx4090": 1}))

        alice = Actor(
            discord_id="7102",
            username="alice",
            has_user_role=True,
            has_admin_role=False,
        )
        await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaaliceKey alice@pc",
            "alice@example.invalid",
            registry=registry,
            key_inspector=key_inspector,
            smb=smb,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        vm1 = (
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
        vm2 = (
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
        assert vm1.node is not None and vm1.vmid is not None
        assert vm2.node is not None and vm2.vmid is not None

        # Simulate node reboot for vm2's node; wipe vm2's fake firewall to prove start_vm reapplies it
        clock.advance(timedelta(minutes=5))
        hypervisor.vm_statuses[(vm2.node, vm2.vmid)] = "stopped"
        hypervisor.vm_firewalls[(vm2.node, vm2.vmid)] = []
        hypervisor.node_uptimes[vm2.node] = 30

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
        assert res.node_reboot_restarted == 1
        assert _periodic_peer_ips(hypervisor.vm_firewalls[(vm2.node, vm2.vmid)]) == (
            {vm1.ip},
            {vm1.ip},
        )


class TestPeriodicCpuModelBackfill:
    async def test_1m_backfills_missing_cpu_model_once_and_isolates_probe_errors(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        from dataclasses import replace

        seed_machines_config(registry, sample_machines_config())
        n1 = make_node("gpu-01", ip="192.168.250.21", gpus={"rtx4090": 2})
        n2 = make_node("gpu-02", ip="192.168.250.22", gpus={"rtx4090": 2})
        assert n1.inventory is not None and n1.inventory.cpu_model is None
        assert n2.inventory is not None and n2.inventory.cpu_model is None
        registry.upsert_node(n1)
        registry.upsert_node(n2)
        hypervisor.probed_inventories["gpu-01"] = replace(
            n1.inventory,
            cpu_model="AMD Ryzen 9 7950X 16-Core Processor",
        )
        # gpu-02 probe fails, but must not abort storage collection or gpu-01 backfill
        hypervisor.fail_methods.add(("probe_node_inventory", "gpu-02"))
        hypervisor.node_storage["gpu-02"] = (
            NodeStorageMetric(
                node="gpu-02",
                pool="local-zfs",
                used_bytes=10 * (1024**3),
                total_bytes=100 * (1024**3),
            ),
        )

        res1 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.errors == ()
        assert metrics.published_storage
        assert any(s.node == "gpu-02" for s in metrics.published_storage[-1])
        refreshed1 = registry.get_node("gpu-01")
        assert refreshed1 is not None and refreshed1.inventory is not None
        assert refreshed1.inventory.cpu_model == "AMD Ryzen 9 7950X 16-Core Processor"
        refreshed2 = registry.get_node("gpu-02")
        assert refreshed2 is not None and refreshed2.inventory is not None
        assert refreshed2.inventory.cpu_model is None

        probe_calls_after_first = [
            c for c in hypervisor.calls if c[0] == "probe_node_inventory"
        ]
        assert [c[1] for c in probe_calls_after_first] == ["gpu-01", "gpu-02"]

        # Second tick: gpu-01 is NOT probed again; gpu-02 succeeds once failure clears
        hypervisor.fail_methods.discard(("probe_node_inventory", "gpu-02"))
        hypervisor.probed_inventories["gpu-02"] = replace(
            n2.inventory,
            cpu_model="Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz",
        )
        res2 = await run_1m_tasks(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.errors == ()
        probe_calls_after_second = [
            c for c in hypervisor.calls if c[0] == "probe_node_inventory"
        ]
        assert [c[1] for c in probe_calls_after_second] == [
            "gpu-01",
            "gpu-02",
            "gpu-02",
        ]
        refreshed2_after = registry.get_node("gpu-02")
        assert refreshed2_after is not None and refreshed2_after.inventory is not None
        assert (
            refreshed2_after.inventory.cpu_model
            == "Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz"
        )
