"""Tests for ``mlgate_core.scheduler``."""

from datetime import UTC, datetime, timedelta

import pytest

from mlgate_core.errors import StateError, ValidationError
from mlgate_core.machines import FlavorDef, GpuTypeDef
from mlgate_core.scheduler import (
    COMPUTE_RESOURCE_BLOCK_KEY,
    VmPassthroughPlan,
    allocate_vm_ip,
    allocate_vmid,
    build_vm_firewall_rules,
    compute_blocked_gpu_pairs,
    compute_initial_tick_delay,
    flavor_max_allocatable_resources,
    is_node_blocked_for_flavor,
    is_template_rebuild_due,
    node_allocatable_limits,
    node_free_allocatable_resources,
    plan_queue_dispatch,
    plan_vm_passthrough_gpus,
    resolve_template_vmid,
    select_best_fit_node,
    select_gpu_slice,
    vm_effective_flavor,
)
from mlgate_core.types import CoreConfig, NodeGpuInfo, SettingRecord, Vm, VmImage
from tests.mlgate_core.conftest import FakeClock, make_node


def _make_vm(
    vm_id: int,
    name: str,
    *,
    flavor: str,
    state: str,
    clock: FakeClock,
    image: VmImage = "default",
    node: str | None = None,
    vmid: int | None = None,
    assigned_gpus: tuple[str, ...] | None = None,
    queued_offset_s: int = 0,
) -> Vm:
    now = clock.now()
    return Vm(
        id=vm_id,
        name=name,
        user_id=1,
        node=node,
        vmid=vmid,
        ip=f"192.168.249.{vm_id}",
        flavor=flavor,
        image=image,
        state=state,  # type: ignore[arg-type]
        assigned_gpus=assigned_gpus,
        requested_duration_s=3600,
        queued_at=now + timedelta(seconds=queued_offset_s)
        if state in {"create_queued", "start_queued"}
        else None,
        started_at=now if state == "running" else None,
        expires_at=now + timedelta(hours=1) if state == "running" else None,
        expiring_notified=False,
        created_at=now,
    )


class TestIpAndVmidAllocation:
    def test_allocate_vm_ip_skips_zero_and_255_exact_762_pool_and_exhaustion(self):
        used: set[str] = set()
        allocated: list[str] = []
        for _ in range(762):
            ip = allocate_vm_ip(
                used,
                range_start="192.168.201.1",
                range_end="192.168.203.254",
            )
            allocated.append(ip)
            used.add(ip)

        assert len(allocated) == 762
        assert allocated[0] == "192.168.201.1"
        assert "192.168.201.254" in allocated
        assert "192.168.201.255" not in allocated
        assert "192.168.202.0" not in allocated
        assert "192.168.202.1" in allocated
        assert "192.168.202.255" not in allocated
        assert "192.168.203.0" not in allocated
        assert allocated[-1] == "192.168.203.254"

        with pytest.raises(StateError):
            allocate_vm_ip(
                used,
                range_start="192.168.201.1",
                range_end="192.168.203.254",
            )

    def test_allocate_vm_ip_invalid_range(self):
        with pytest.raises(ValidationError):
            allocate_vm_ip(set(), range_start="bad", range_end="192.168.249.10")
        with pytest.raises(ValidationError):
            allocate_vm_ip(
                set(), range_start="192.168.249.20", range_end="192.168.249.10"
            )

    def test_allocate_vmid_range_and_exhaustion(self):
        assert allocate_vmid(set()) == 100
        assert allocate_vmid({100, 101}) == 102
        with pytest.raises(StateError):
            allocate_vmid(set(range(100, 9000)))


class TestGpuSliceAndBestFit:
    def test_select_gpu_slice_respects_reserved_ram_allow_flavors_and_iommu(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        # Node with 34GB RAM - 4GB host reserved = 30GB < 32GB needed for 4090-1
        low_ram = make_node("low-ram", gpus={"rtx4090": 1}, cpu_cores=16, ram_gb=34)
        assert select_gpu_slice(low_ram, flavors["4090-1"], [], flavors) is None

        exact_ram = make_node("exact-ram", gpus={"rtx4090": 1}, cpu_cores=16, ram_gb=36)
        chosen = select_gpu_slice(exact_ram, flavors["4090-1"], [], flavors)
        assert chosen is not None and len(chosen) == 1

        # allow_flavors restriction
        restricted = make_node(
            "restricted",
            gpus={"rtx4090": 2},
            allow_flavors=("4090-2",),
        )
        assert select_gpu_slice(restricted, flavors["4090-1"], [], flavors) is None
        assert select_gpu_slice(restricted, flavors["4090-2"], [], flavors) is not None

        # iommu_isolated=False rejects placement
        bad_iommu = make_node("bad-iommu", gpus={"rtx4090": 2}, iommu_isolated=False)
        assert select_gpu_slice(bad_iommu, flavors["4090-1"], [], flavors) is None

        # Heterogeneous GPU slice (radeon-set = radeon-pro + mi100)
        amd_node = make_node(
            "amd-set",
            gpus={"radeon-pro": 1, "mi100": 1},
            allow_flavors=("radeon-set",),
        )
        het_slice = select_gpu_slice(amd_node, flavors["radeon-set"], [], flavors)
        assert het_slice is not None
        assert sorted(g.gpu_type for g in het_slice) == ["mi100", "radeon-pro"]

        # Running VM consumes GPU & RAM
        running = [
            _make_vm(
                1,
                "u-1",
                flavor="4090-1",
                state="running",
                clock=clock,
                node="exact-ram",
                vmid=100,
                assigned_gpus=("gpu-0",),
            )
        ]
        assert select_gpu_slice(exact_ram, flavors["4090-1"], running, flavors) is None

    def test_select_best_fit_node_picks_fewest_remaining_gpus(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        n_four = make_node("gpu-01", gpus={"rtx4090": 4}, cpu_cores=64, ram_gb=256)
        n_two = make_node("gpu-02", gpus={"rtx4090": 2}, cpu_cores=32, ram_gb=128)
        res = select_best_fit_node([n_four, n_two], flavors["4090-1"], [], flavors)
        assert res is not None
        assert res[0].name == "gpu-02"

        # If gpu-01 has 3 GPUs used (1 free -> 0 remaining after 1-GPU fit), it beats gpu-02 (1 remaining)
        running = [
            _make_vm(
                1,
                "u-1",
                flavor="4090-2",
                state="running",
                clock=clock,
                node="gpu-01",
                vmid=100,
                assigned_gpus=("gpu-0", "gpu-1"),
            ),
            _make_vm(
                2,
                "u-2",
                flavor="4090-1",
                state="running",
                clock=clock,
                node="gpu-01",
                vmid=101,
                assigned_gpus=("gpu-2",),
            ),
        ]
        res2 = select_best_fit_node(
            [n_four, n_two], flavors["4090-1"], running, flavors
        )
        assert res2 is not None
        assert res2[0].name == "gpu-01"


class TestStrictFifoAntiStarvationQueue:
    def test_large_head_of_line_blocks_same_gpu_allows_independent_node_and_gpu(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        # gpu-01 has 2x rtx4090, 1 is running (1 free) -> cannot fit 4090-2
        n1 = make_node("gpu-01", gpus={"rtx4090": 2})
        # amd-set has radeon-pro + mi100 (free)
        n_amd = make_node(
            "amd-set",
            gpus={"radeon-pro": 1, "mi100": 1},
            allow_flavors=("radeon-set",),
        )
        # gpu-3090 has 1x rtx3090 (free)
        n_3090 = make_node("gpu-3090", gpus={"rtx3090": 1})

        running = [
            _make_vm(
                1,
                "u-run",
                flavor="4090-1",
                state="running",
                clock=clock,
                node="gpu-01",
                vmid=100,
                assigned_gpus=("gpu-0",),
            )
        ]
        # Queue order:
        # q1: wants 4090-2 (needs 2x rtx4090 -> blocked; blocks (gpu-01, rtx4090))
        # q2: wants 4090-1 (must be blocked by q1 so q1 is not starved!)
        # q3: wants 3090-1 (different GPU type -> MUST dispatch!)
        # q4: wants radeon-set (different node & GPU type -> MUST dispatch!)
        q1 = _make_vm(
            2,
            "q-4090-2",
            flavor="4090-2",
            state="create_queued",
            clock=clock,
            queued_offset_s=1,
        )
        q2 = _make_vm(
            3,
            "q-4090-1",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        q3 = _make_vm(
            4,
            "q-3090-1",
            flavor="3090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=3,
        )
        q4 = _make_vm(
            5,
            "q-amd",
            flavor="radeon-set",
            state="create_queued",
            clock=clock,
            queued_offset_s=4,
        )

        nodes = [n1, n_amd, n_3090]
        blocked = compute_blocked_gpu_pairs([q1, q2, q3, q4], nodes, running, flavors)
        assert ("gpu-01", "rtx4090") in blocked
        assert ("gpu-3090", "rtx3090") not in blocked

        actions = plan_queue_dispatch([q1, q2, q3, q4], nodes, running, flavors)
        assert [a.vm.name for a in actions] == ["q-3090-1", "q-amd"]
        assert actions[0].node.name == "gpu-3090"
        assert actions[1].node.name == "amd-set"

    def test_virtual_running_mutation_prevents_overcommit_across_dispatched_items(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        # gpu-01 has 2x rtx4090 free; 3 create_queued 4090-1 VMs arrive -> only first 2 dispatch!
        n1 = make_node("gpu-01", gpus={"rtx4090": 2})
        q1 = _make_vm(
            1,
            "q1",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=1,
        )
        q2 = _make_vm(
            2,
            "q2",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        q3 = _make_vm(
            3,
            "q3",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=3,
        )

        actions = plan_queue_dispatch([q1, q2, q3], [n1], [], flavors)
        assert [a.vm.name for a in actions] == ["q1", "q2"]
        assert actions[0].assigned_gpus[0].gpu_id != actions[1].assigned_gpus[0].gpu_id

    def test_start_queued_blocks_only_its_fixed_node(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        n1 = make_node("gpu-01", gpus={"rtx4090": 2})
        n2 = make_node("gpu-02", gpus={"rtx4090": 2})
        running = [
            _make_vm(
                1,
                "r1",
                flavor="4090-1",
                state="running",
                clock=clock,
                node="gpu-01",
                vmid=100,
                assigned_gpus=("gpu-0",),
            )
        ]
        # start_queued pinned to gpu-01 wanting 4090-2 -> blocked on gpu-01 only
        sq = _make_vm(
            2,
            "sq-n1",
            flavor="4090-2",
            state="start_queued",
            clock=clock,
            node="gpu-01",
            vmid=101,
            queued_offset_s=1,
        )
        # create_queued wanting 4090-1 can still land on gpu-02
        cq = _make_vm(
            3,
            "cq-n2",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        actions = plan_queue_dispatch([sq, cq], [n1, n2], running, flavors)
        assert len(actions) == 1
        assert actions[0].vm.name == "cq-n2"
        assert actions[0].node.name == "gpu-02"


class TestTemplateAndFirewallHelpers:
    def test_resolve_template_vmid(
        self, flavors: dict[str, FlavorDef], gpu_types: dict[str, GpuTypeDef]
    ):
        assert resolve_template_vmid("default", flavors["4090-1"], gpu_types) == 9001
        assert resolve_template_vmid("desktop", flavors["4090-1"], gpu_types) == 9002
        assert (
            resolve_template_vmid("default", flavors["radeon-set"], gpu_types) == 9011
        )
        assert (
            resolve_template_vmid("desktop", flavors["radeon-set"], gpu_types) == 9012
        )
        # Active rotated VMIDs take precedence per (image, vendor), others fall back
        assert (
            resolve_template_vmid(
                "default",
                flavors["4090-1"],
                gpu_types,
                active_vmids={"default:nvidia": 9020},
            )
            == 9020
        )
        assert (
            resolve_template_vmid(
                "desktop",
                flavors["4090-1"],
                gpu_types,
                active_vmids={"default:nvidia": 9020},
            )
            == 9002
        )

        mixed = FlavorDef(
            name="mixed",
            gpus={"rtx4090": 1, "mi100": 1},
            vcpus=8,
            ram_gb=32,
            disk_gb=100,
        )
        with pytest.raises(ValidationError):
            resolve_template_vmid("default", mixed, gpu_types)

    def test_is_template_rebuild_due_checks_state_interval_hour_rev_and_cooldown(self):
        now = datetime(2026, 12, 24, 19, 10, 0, tzinfo=UTC)
        interval_7d = 7 * 86400

        def _node_with_rev(rev: str | None, state: str = "active"):
            base = make_node("gpu-01", state=state)  # type: ignore[arg-type]
            return base.__class__(
                name=base.name,
                ip=base.ip,
                mac=base.mac,
                state=base.state,
                install_locked=base.install_locked,
                maintenance=base.maintenance,
                onboard_step=base.onboard_step,
                inventory=base.inventory,
                templates_rev=rev,
                install_disk=base.install_disk,
                gpus=base.gpus,
                extra_pools=base.extra_pools,
                allow_flavors=base.allow_flavors,
                pci_devices=base.pci_devices,
                power_limit_watts=base.power_limit_watts,
            )

        assert is_template_rebuild_due(
            _node_with_rev(None), now, interval_s=interval_7d, rebuild_hour_utc=19
        )
        assert is_template_rebuild_due(
            _node_with_rev("v2"), now, interval_s=interval_7d, rebuild_hour_utc=19
        )
        assert not is_template_rebuild_due(
            _node_with_rev(None, state="retiring"),
            now,
            interval_s=interval_7d,
            rebuild_hour_utc=19,
        )
        assert not is_template_rebuild_due(
            _node_with_rev(None), now, interval_s=0, rebuild_hour_utc=19
        )
        assert not is_template_rebuild_due(
            _node_with_rev(None), now, interval_s=interval_7d, rebuild_hour_utc=20
        )

        recent = (now - timedelta(days=6, hours=23)).isoformat()
        stale = (now - timedelta(days=7)).isoformat()
        assert not is_template_rebuild_due(
            _node_with_rev(recent), now, interval_s=interval_7d, rebuild_hour_utc=None
        )
        assert is_template_rebuild_due(
            _node_with_rev(stale), now, interval_s=interval_7d, rebuild_hour_utc=None
        )

        assert not is_template_rebuild_due(
            _node_with_rev(stale),
            now,
            interval_s=interval_7d,
            rebuild_hour_utc=19,
            last_failed_at=now - timedelta(hours=2),
        )
        assert is_template_rebuild_due(
            _node_with_rev(stale),
            now,
            interval_s=interval_7d,
            rebuild_hour_utc=19,
            last_failed_at=now - timedelta(hours=24),
        )

    def test_build_vm_firewall_rules(self, core_config: CoreConfig):
        rules = build_vm_firewall_rules(core_config)
        assert len(rules) == 8
        assert any(
            r["type"] == "out"
            and r["action"] == "ACCEPT"
            and r["dest"] == core_config.smb_ip
            and r.get("dport") == "445"
            for r in rules
        )
        assert any(
            r["type"] == "out"
            and r["action"] == "DROP"
            and r["dest"] == core_config.vm_subnet_cidr
            for r in rules
        )
        assert any(
            r["type"] == "out"
            and r["action"] == "DROP"
            and r["dest"] == core_config.corp_subnet_cidr
            for r in rules
        )

    def test_build_vm_firewall_rules_allows_same_user_peers_before_subnet_drop(
        self, core_config: CoreConfig
    ):
        rules = build_vm_firewall_rules(
            core_config,
            peer_ips=[
                "192.168.249.10",
                "192.168.249.2",
                "192.168.249.10",
                "192.168.249.5",
                " ",
            ],
            self_ip="192.168.249.5",
        )

        # Deduplicated, self-excluded, IPv4-sorted peer order
        out_peer_indices = [
            (i, r["dest"])
            for i, r in enumerate(rules)
            if r["type"] == "out"
            and r["action"] == "ACCEPT"
            and r.get("dest") in {"192.168.249.2", "192.168.249.10"}
        ]
        in_peer_indices = [
            (i, r["source"])
            for i, r in enumerate(rules)
            if r["type"] == "in"
            and r["action"] == "ACCEPT"
            and r.get("source") in {"192.168.249.2", "192.168.249.10"}
        ]
        assert [ip for _, ip in out_peer_indices] == [
            "192.168.249.2",
            "192.168.249.10",
        ]
        assert [ip for _, ip in in_peer_indices] == [
            "192.168.249.2",
            "192.168.249.10",
        ]

        # Self IP must never appear as a peer rule
        assert not any(
            r.get("dest") == "192.168.249.5" or r.get("source") == "192.168.249.5"
            for r in rules
        )

        # Peer ACCEPT rules must come BEFORE subnet DROP rules (both OUT and IN)
        out_drop_idx = next(
            i
            for i, r in enumerate(rules)
            if r["type"] == "out"
            and r["action"] == "DROP"
            and r["dest"] == core_config.vm_subnet_cidr
        )
        in_drop_idx = next(
            i
            for i, r in enumerate(rules)
            if r["type"] == "in"
            and r["action"] == "DROP"
            and r["source"] == core_config.vm_subnet_cidr
        )
        assert all(i < out_drop_idx for i, _ in out_peer_indices)
        assert all(i < in_drop_idx for i, _ in in_peer_indices)

        # Peer rules allow all protocols/ports (no proto/dport restriction)
        for i, _ in out_peer_indices + in_peer_indices:
            assert "proto" not in rules[i]
            assert "dport" not in rules[i]
            assert rules[i]["enable"] == 1


class TestDesktopDisplayGpuPlanAndExclusion:
    def test_plan_vm_passthrough_gpus_handles_aux_igpu_and_shared_dgpu(self):
        # 1. Auxiliary iGPU (5070 Ti + Ryzen 8700G iGPU): attached only on desktop
        igpu = NodeGpuInfo("display-0", "amd-igpu", "0000:c6:00.0", 25, 0)
        node_igpu = make_node(
            "pve-5070ti",
            gpus={"rtx4090": 1},
            desktop_display_pci="0000:c6:00.0",
            desktop_display_gpu=igpu,
        )
        assert node_igpu.inventory is not None
        dgpu_slice = node_igpu.inventory.gpus

        plan_default = plan_vm_passthrough_gpus(node_igpu, dgpu_slice, "default")
        assert plan_default == VmPassthroughPlan(
            gpus=dgpu_slice, display_gpu_index=None
        )

        plan_desktop = plan_vm_passthrough_gpus(node_igpu, dgpu_slice, "desktop")
        assert plan_desktop == VmPassthroughPlan(
            gpus=(dgpu_slice[0], igpu),
            display_gpu_index=1,
        )

        # 2. Compute GPU also designated as display GPU (e.g. dual 4060 with x4 at gpu-0):
        #    reordered so compute-preferred GPU is first (cuda:0) and display GPU is last.
        node_dual = make_node(
            "pve-dual",
            gpus={"rtx4090": 2},
            desktop_display_pci="0000:01:00.0",
            desktop_display_gpu=NodeGpuInfo("gpu-0", "rtx4090", "0000:01:00.0", 10, 24),
        )
        assert node_dual.inventory is not None
        dual_slice = node_dual.inventory.gpus
        assert [g.pci_address for g in dual_slice] == ["0000:01:00.0", "0000:02:00.0"]

        dual_default = plan_vm_passthrough_gpus(node_dual, dual_slice, "default")
        assert [g.pci_address for g in dual_default.gpus] == [
            "0000:02:00.0",
            "0000:01:00.0",
        ]
        assert dual_default.display_gpu_index is None

        dual_desktop = plan_vm_passthrough_gpus(node_dual, dual_slice, "desktop")
        assert [g.pci_address for g in dual_desktop.gpus] == [
            "0000:02:00.0",
            "0000:01:00.0",
        ]
        assert dual_desktop.display_gpu_index == 1

        # 3. Node without desktop_display_pci keeps slice unchanged even if stale
        #    inventory.desktop_display_gpu remains from an older onboarding snapshot
        stale_inv_node = make_node(
            "plain-stale",
            gpus={"rtx4090": 2},
            desktop_display_pci=None,
            desktop_display_gpu=igpu,
        )
        assert stale_inv_node.inventory is not None
        assert plan_vm_passthrough_gpus(
            stale_inv_node, stale_inv_node.inventory.gpus, "desktop"
        ) == VmPassthroughPlan(
            gpus=stale_inv_node.inventory.gpus, display_gpu_index=None
        )

    def test_aux_display_igpu_allows_one_desktop_vm_per_node_while_default_coexists(
        self, flavors: dict[str, FlavorDef], clock: FakeClock
    ):
        igpu = NodeGpuInfo("display-0", "amd-igpu", "0000:c6:00.0", 25, 0)
        node = make_node(
            "gpu-igpu",
            gpus={"rtx4090": 2},
            desktop_display_pci="0000:c6:00.0",
            desktop_display_gpu=igpu,
        )
        running_desktop = [
            _make_vm(
                1,
                "u-desk",
                flavor="4090-1",
                image="desktop",
                state="running",
                clock=clock,
                node="gpu-igpu",
                vmid=100,
                assigned_gpus=("gpu-0",),
            )
        ]

        # A second desktop VM cannot share the single auxiliary iGPU
        assert (
            select_gpu_slice(
                node, flavors["4090-1"], running_desktop, flavors, image="desktop"
            )
            is None
        )
        # A default VM does not need the iGPU and can still use the free dGPU
        assert (
            select_gpu_slice(
                node, flavors["4090-1"], running_desktop, flavors, image="default"
            )
            is not None
        )

        # Queue dispatch also respects auxiliary iGPU exclusivity
        q_desk_1 = _make_vm(
            2,
            "q-desk-1",
            flavor="4090-1",
            image="desktop",
            state="create_queued",
            clock=clock,
            queued_offset_s=1,
        )
        q_desk_2 = _make_vm(
            3,
            "q-desk-2",
            flavor="4090-1",
            image="desktop",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        actions = plan_queue_dispatch([q_desk_1, q_desk_2], [node], [], flavors)
        assert [a.vm.name for a in actions] == ["q-desk-1"]

        # Removing desktop_display_pci from node spec disables auxiliary exclusivity immediately
        node_cleared = make_node(
            "gpu-igpu",
            gpus={"rtx4090": 2},
            desktop_display_pci=None,
            desktop_display_gpu=igpu,
        )
        assert (
            select_gpu_slice(
                node_cleared,
                flavors["4090-1"],
                running_desktop,
                flavors,
                image="desktop",
            )
            is not None
        )


class TestComputeInitialTickDelay:
    @pytest.mark.parametrize(
        ("elapsed_s", "interval_s", "min_delay_s", "expected_s"),
        [
            (None, 3600.0, 60.0, 60.0),
            (None, 3600.0, 0.0, 0.0),
            (0.0, 3600.0, 60.0, 3600.0),
            (2700.0, 3600.0, 60.0, 900.0),
            (3570.0, 3600.0, 60.0, 60.0),
            (3600.0, 3600.0, 60.0, 60.0),
            (7200.0, 3600.0, 60.0, 60.0),
            (-120.0, 3600.0, 60.0, 3600.0),
            (None, 10.0, 60.0, 10.0),
        ],
    )
    def test_computes_remaining_delay_across_restarts(
        self,
        elapsed_s: float | None,
        interval_s: float,
        min_delay_s: float,
        expected_s: float,
    ):
        now = datetime(2026, 12, 28, 15, 0, 0, tzinfo=UTC)
        last_run_at = None if elapsed_s is None else now - timedelta(seconds=elapsed_s)
        assert (
            compute_initial_tick_delay(
                interval_s=interval_s,
                last_run_at=last_run_at,
                now=now,
                min_delay_s=min_delay_s,
            )
            == expected_s
        )


class TestCpuOnlyAndCustomResourceScheduling:
    def test_custom_vcpu_ram_leaves_surplus_for_cpu_only_best_fit_on_gpu_busy_node(
        self, clock: FakeClock
    ):
        flavors = {
            "3070-8": FlavorDef(
                name="3070-8",
                gpus={"rtx-3070": 8},
                vcpus=60,
                ram_gb=52,
                disk_gb=120,
            ),
            "cpu-8": FlavorDef(
                name="cpu-8",
                gpus={},
                vcpus=8,
                ram_gb=16,
                disk_gb=120,
            ),
        }
        # pve-3070 has 64 cores / 64 GB RAM (60 GB usable) and 8x 3070 all allocated to
        # a custom VM using only 16 vCPU and 26 GB RAM -> 48 vCPU / 34 GB RAM surplus.
        n_busy_gpu = make_node(
            "pve-3070", gpus={"rtx-3070": 8}, cpu_cores=64, ram_gb=64
        )
        # pve-idle has 1 free GPU and plenty of CPU/RAM -> should be preserved when
        # placing CPU-only VMs.
        n_idle_gpu = make_node(
            "pve-4060-a", gpus={"rtx-4060": 1}, cpu_cores=32, ram_gb=64
        )
        now = clock.now()
        running_custom = [
            Vm(
                id=1,
                name="alice-train",
                user_id=1,
                node="pve-3070",
                vmid=100,
                ip="192.168.249.1",
                flavor="3070-8",
                image="default",
                state="running",
                assigned_gpus=tuple(f"gpu-{i}" for i in range(8)),
                requested_duration_s=3600,
                queued_at=None,
                started_at=now,
                expires_at=now + timedelta(hours=1),
                expiring_notified=False,
                created_at=now,
                vcpus=16,
                ram_gb=26,
            )
        ]

        eff = vm_effective_flavor(running_custom[0], flavors)
        assert eff is not None and eff.vcpus == 16 and eff.ram_gb == 26

        # CPU-only VM prefers pve-3070 (0 free GPUs, surplus CPU/RAM) over pve-4060-a (1 free GPU)
        chosen = select_best_fit_node(
            [n_idle_gpu, n_busy_gpu],
            flavors["cpu-8"],
            running_custom,
            flavors,
        )
        assert chosen is not None
        assert chosen[0].name == "pve-3070"
        assert chosen[1] == ()

        # Requesting 49 vCPUs does not fit on pve-3070 (48 left) or pve-4060-a (32 total)
        too_big = FlavorDef(name="cpu-8", gpus={}, vcpus=49, ram_gb=8, disk_gb=120)
        assert (
            select_best_fit_node(
                [n_idle_gpu, n_busy_gpu], too_big, running_custom, flavors
            )
            is None
        )

    def test_cpu_only_and_compute_starved_queue_items_block_node_compute(
        self, clock: FakeClock
    ):
        flavors = {
            "4090-1": FlavorDef(
                name="4090-1", gpus={"rtx4090": 1}, vcpus=16, ram_gb=32, disk_gb=100
            ),
            "cpu-4": FlavorDef(name="cpu-4", gpus={}, vcpus=4, ram_gb=8, disk_gb=100),
        }
        # Node has 2 GPUs, 24 vCPU, 68 GB RAM (64 usable)
        node = make_node("gpu-01", gpus={"rtx4090": 2}, cpu_cores=24, ram_gb=68)
        now = clock.now()
        # Running CPU-only VM uses 16 vCPU, leaving 8 vCPU and 2 free GPUs
        running = [
            Vm(
                id=1,
                name="bob-prep",
                user_id=2,
                node="gpu-01",
                vmid=100,
                ip="192.168.249.1",
                flavor="cpu-4",
                image="default",
                state="running",
                assigned_gpus=(),
                requested_duration_s=3600,
                queued_at=None,
                started_at=now,
                expires_at=now + timedelta(hours=1),
                expiring_notified=False,
                created_at=now,
                vcpus=16,
                ram_gb=16,
            )
        ]
        # q1 wants 4090-1 (needs 16 vCPU -> GPUs are free, but CPU is insufficient)
        q1 = _make_vm(
            2,
            "q-gpu",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=1,
        )
        # q2 wants cpu-4 (needs 4 vCPU -> would fit if not blocked by q1!)
        q2 = _make_vm(
            3,
            "q-cpu",
            flavor="cpu-4",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        blocked = compute_blocked_gpu_pairs([q1, q2], [node], running, flavors)
        assert ("gpu-01", "rtx4090") in blocked
        assert ("gpu-01", COMPUTE_RESOURCE_BLOCK_KEY) in blocked
        assert is_node_blocked_for_flavor("gpu-01", flavors["cpu-4"], blocked)
        assert plan_queue_dispatch([q1, q2], [node], running, flavors) == []

        # Also: a queued large CPU-only VM blocks smaller CPU-only and GPU VMs on its candidates
        q_big_cpu = Vm(
            id=4,
            name="q-big-cpu",
            user_id=1,
            node=None,
            vmid=None,
            ip="192.168.249.4",
            flavor="cpu-4",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now + timedelta(seconds=1),
            started_at=None,
            expires_at=None,
            expiring_notified=False,
            created_at=now,
            vcpus=16,
            ram_gb=16,
        )
        q_small_cpu = _make_vm(
            5,
            "q-small-cpu",
            flavor="cpu-4",
            state="create_queued",
            clock=clock,
            queued_offset_s=2,
        )
        blocked2 = compute_blocked_gpu_pairs(
            [q_big_cpu, q_small_cpu], [node], running, flavors
        )
        assert ("gpu-01", COMPUTE_RESOURCE_BLOCK_KEY) in blocked2
        assert (
            plan_queue_dispatch([q_big_cpu, q_small_cpu], [node], running, flavors)
            == []
        )

    def test_resolve_template_vmid_for_cpu_only_flavor_uses_node_vendor_or_active_vmids(
        self, gpu_types: dict[str, GpuTypeDef]
    ):
        cpu_flavor = FlavorDef(name="cpu-4", gpus={}, vcpus=4, ram_gb=8, disk_gb=120)
        assert (
            resolve_template_vmid(
                "default", cpu_flavor, gpu_types, node_gpus={"rtx4090": 2}
            )
            == 9001
        )
        assert (
            resolve_template_vmid(
                "default", cpu_flavor, gpu_types, node_gpus={"radeon-pro": 1}
            )
            == 9011
        )
        assert (
            resolve_template_vmid(
                "default",
                cpu_flavor,
                gpu_types,
                node_gpus={"rtx4090": 2},
                active_vmids={"default:nvidia": 9025},
            )
            == 9025
        )
        assert (
            resolve_template_vmid(
                "default",
                cpu_flavor,
                gpu_types,
                active_vmids={"default:amd": 9031},
            )
            == 9031
        )

    def test_allocatable_limits_and_flavor_max_respect_host_reserve_and_scoped_settings(
        self, clock: FakeClock
    ):
        now = clock.now()
        n3070 = make_node("pve-3070", gpus={"rtx-3070": 8}, cpu_cores=64, ram_gb=64)
        n4060 = make_node(
            "pve-4060-dual",
            gpus={"rtx-4060": 2},
            cpu_cores=32,
            ram_gb=64,
            allow_flavors=("4060-2", "cpu-4"),
        )
        n_retiring = make_node(
            "pve-old",
            state="retiring",
            gpus={"rtx-3070": 8},
            cpu_cores=128,
            ram_gb=256,
        )
        n_no_inv = make_node("pve-empty", gpus={"rtx-3070": 8}, with_inventory=False)

        # Base hardware limits subtract host_reserved_ram_gb (4 GB)
        assert node_allocatable_limits(n3070) == (64, 60)
        assert node_allocatable_limits(n_no_inv) == (0, 0)

        # Scoped settings clamp hardware limits per scope precedence
        settings = [
            SettingRecord("vm.max_vcpus", "*", "48", 1, now),
            SettingRecord("vm.max_ram_gb", "node:pve-3070", "40", 1, now),
            SettingRecord("vm.max_vcpus", "flavor:cpu-4", "16", 1, now),
        ]
        assert node_allocatable_limits(n3070, settings) == (48, 40)
        assert node_allocatable_limits(n3070, settings, flavor="cpu-4") == (16, 40)
        assert node_allocatable_limits(n4060, settings, flavor="4060-2") == (32, 60)

        # Free allocatable accounts for running custom VM usage and clamps to 1-VM cap
        flavors = {
            "3070-8": FlavorDef("3070-8", {"rtx-3070": 8}, 60, 52, 120),
            "4060-2": FlavorDef("4060-2", {"rtx-4060": 2}, 32, 52, 120),
            "cpu-4": FlavorDef("cpu-4", {}, 4, 8, 120),
        }
        running = [
            Vm(
                id=1,
                name="alice-1",
                user_id=1,
                node="pve-3070",
                vmid=100,
                ip="192.168.249.1",
                flavor="3070-8",
                image="default",
                state="running",
                assigned_gpus=tuple(f"gpu-{i}" for i in range(8)),
                requested_duration_s=3600,
                queued_at=None,
                started_at=now,
                expires_at=now + timedelta(hours=1),
                expiring_notified=False,
                created_at=now,
                vcpus=16,
                ram_gb=26,
            )
        ]
        # Free on pve-3070: 64-16=48 vCPU (capped to 48), 60-26=34 GB (below 40 cap)
        assert node_free_allocatable_resources(n3070, running, flavors, settings) == (
            48,
            34,
        )
        # For cpu-4, free vCPU is clamped by flavor cap 16
        assert node_free_allocatable_resources(
            n3070, running, flavors, settings, flavor="cpu-4"
        ) == (16, 34)

        # Flavor max across cluster excludes retiring/no-inventory nodes and respects allow_flavors + caps
        all_nodes = [n3070, n4060, n_retiring, n_no_inv]
        assert flavor_max_allocatable_resources(
            flavors["3070-8"], all_nodes, settings
        ) == (48, 40)
        assert flavor_max_allocatable_resources(
            flavors["4060-2"], all_nodes, settings
        ) == (32, 60)
        # cpu-4 can run on pve-3070 (16, 40) or pve-4060-dual (16, 60) -> max is (16, 60)
        assert flavor_max_allocatable_resources(
            flavors["cpu-4"], all_nodes, settings
        ) == (16, 60)
        assert (
            flavor_max_allocatable_resources(
                FlavorDef("4090-1", {"rtx-4090": 1}, 8, 32, 120),
                all_nodes,
                settings,
            )
            is None
        )


class TestRequestedNodeQueueScheduling:
    def test_create_queued_with_requested_node_pins_placement_and_blocks_only_target(
        self, clock: FakeClock
    ):
        flavors = {
            "4090-1": FlavorDef("4090-1", {"rtx-4090": 1}, 8, 32, 100),
            "cpu-4": FlavorDef("cpu-4", {}, 4, 8, 100),
        }
        node_a = make_node("pve-a", gpus={"rtx-4090": 1}, cpu_cores=16, ram_gb=64)
        node_b = make_node("pve-b", gpus={"rtx-4090": 1}, cpu_cores=16, ram_gb=64)

        # node_a is busy (GPU + CPU used); node_b is completely free.
        busy_a = _make_vm(
            1,
            "u1-run",
            flavor="4090-1",
            state="running",
            clock=clock,
            node="pve-a",
            vmid=100,
            assigned_gpus=("gpu-0",),
        )
        # Pinned create_queued VM targeting pve-a must NOT jump onto free pve-b
        pinned_a = Vm(
            id=2,
            name="u2-pin",
            user_id=2,
            node=None,
            vmid=None,
            ip="192.168.249.2",
            flavor="4090-1",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=clock.now(),
            started_at=None,
            expires_at=None,
            expiring_notified=False,
            created_at=clock.now(),
            requested_node="pve-a",
        )
        # Unpinned create_queued VM behind pinned_a CAN still land on pve-b
        unpinned_later = _make_vm(
            3,
            "u3-any",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=10,
        )

        actions = plan_queue_dispatch(
            [pinned_a, unpinned_later],
            [node_a, node_b],
            [busy_a],
            flavors,
        )
        assert [(a.vm.name, a.kind, a.node.name) for a in actions] == [
            ("u3-any", "create", "pve-b")
        ]

        blocked = compute_blocked_gpu_pairs(
            [pinned_a],
            [node_a, node_b],
            [busy_a],
            flavors,
        )
        assert ("pve-a", "rtx-4090") in blocked
        assert ("pve-b", "rtx-4090") not in blocked

        # Once pve-a becomes free, pinned_a dispatches onto pve-a (even if pve-b is also free)
        actions_free = plan_queue_dispatch(
            [pinned_a],
            [node_a, node_b],
            [],
            flavors,
        )
        assert [(a.vm.name, a.kind, a.node.name) for a in actions_free] == [
            ("u2-pin", "create", "pve-a")
        ]

    def test_unhostable_pinned_create_queued_does_not_deadlock_target_node(
        self, clock: FakeClock
    ):
        flavors = {
            "4090-1": FlavorDef("4090-1", {"rtx-4090": 1}, 8, 32, 100),
            "cpu-4": FlavorDef("cpu-4", {}, 4, 8, 100),
        }
        # pve-a later restricted allow_flavors to ["4090-1"], so pinned cpu-4 can never host there
        node_a = make_node(
            "pve-a",
            gpus={"rtx-4090": 1},
            cpu_cores=16,
            ram_gb=64,
            allow_flavors=("4090-1",),
        )
        unhostable_pin = Vm(
            id=1,
            name="u1-stale-pin",
            user_id=1,
            node=None,
            vmid=None,
            ip="192.168.249.1",
            flavor="cpu-4",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=clock.now(),
            started_at=None,
            expires_at=None,
            expiring_notified=False,
            created_at=clock.now(),
            requested_node="pve-a",
        )
        valid_later = _make_vm(
            2,
            "u2-valid",
            flavor="4090-1",
            state="create_queued",
            clock=clock,
            queued_offset_s=10,
        )

        blocked = compute_blocked_gpu_pairs([unhostable_pin], [node_a], [], flavors)
        assert blocked == set()

        actions = plan_queue_dispatch(
            [unhostable_pin, valid_later], [node_a], [], flavors
        )
        assert [(a.vm.name, a.kind, a.node.name) for a in actions] == [
            ("u2-valid", "create", "pve-a")
        ]
