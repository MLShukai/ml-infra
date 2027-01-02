"""Tests for ``mlgate_core.usecases.status``."""

from datetime import timedelta

import pytest

from mlgate_core.errors import ExternalServiceError, PermissionDeniedError
from mlgate_core.ports import Registry
from mlgate_core.types import (
    Actor,
    CoreConfig,
    NodeHostMetrics,
    NodeStorageMetric,
    StatusMessageRecord,
    VmDiskPoolUsage,
    VmDiskUsage,
    VmMetrics,
)
from mlgate_core.usecases.status import (
    classify_node_visual_status,
    get_status_detail,
    get_status_list,
    sync_status_board,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeMetricsClient,
    FakeNotifier,
    make_node,
    seed_machines_config,
)


def _node_metrics(
    name: str, *, up: bool = True, down_since_s: int | None = None
) -> NodeHostMetrics:
    return NodeHostMetrics(
        node=name,
        up=up,
        down_since_seconds=down_since_s,
        cpu_cores=32,
        load1=1.2,
        mem_used_bytes=16 * 1024**3,
        mem_total_bytes=128 * 1024**3,
        storage_pools=(
            NodeStorageMetric(name, "local-zfs", 20 * 1024**3, 200 * 1024**3),
        ),
    )


class TestStatusUseCases:
    def test_visual_status_classification(self):
        n_ok = make_node("gpu-01")
        n_maint = make_node("gpu-02", maintenance=True)
        up_m = _node_metrics("gpu-01", up=True)
        down_m = _node_metrics("gpu-01", up=False, down_since_s=300)

        assert (
            classify_node_visual_status(n_ok, None, {"rtx4090": 2}, {"rtx4090": 2})
            == "down"
        )
        assert (
            classify_node_visual_status(n_ok, down_m, {"rtx4090": 2}, {"rtx4090": 2})
            == "down"
        )
        assert (
            classify_node_visual_status(n_maint, up_m, {"rtx4090": 0}, {"rtx4090": 2})
            == "maintenance"
        )
        assert (
            classify_node_visual_status(n_ok, up_m, {"rtx4090": 0}, {"rtx4090": 2})
            == "full"
        )
        assert (
            classify_node_visual_status(n_ok, up_m, {"rtx4090": 1}, {"rtx4090": 2})
            == "partial"
        )
        assert (
            classify_node_visual_status(n_ok, up_m, {"rtx4090": 2}, {"rtx4090": 2})
            == "free"
        )

    async def test_status_list_cluster_mine_and_detail(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        user_a = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        user_b = registry.create_user(
            discord_id="d-bob",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.upsert_node(
            make_node(
                "amd-set",
                gpus={"radeon-pro": 1, "mi100": 1},
                allow_flavors=("radeon-set",),
            )
        )
        metrics.node_metrics["gpu-01"] = _node_metrics("gpu-01", up=True)
        metrics.node_metrics["amd-set"] = _node_metrics("amd-set", up=True)

        registry.create_vm(
            name="alice-1",
            user_id=user_a.id,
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
            expires_at=now + timedelta(hours=2),
            created_at=now,
        )
        registry.create_vm(
            name="bob-q",
            user_id=user_b.id,
            node=None,
            vmid=None,
            ip="192.168.249.2",
            flavor="4090-2",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now,
            started_at=None,
            expires_at=None,
            created_at=now,
        )
        metrics.vm_metrics["alice-1"] = VmMetrics("alice-1", "192.168.249.1", up=True)

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        cluster = await get_status_list(
            alice,
            "all",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert cluster.mode == "cluster"
        by_name = {e.node.name: e for e in cluster.entries}
        assert by_name["gpu-01"].visual_status == "partial"
        assert by_name["gpu-01"].free_gpus == {"rtx4090": 1}
        assert by_name["gpu-01"].set_flavor_gpus is None
        assert by_name["amd-set"].visual_status == "free"
        assert by_name["amd-set"].set_flavor_gpus == {"radeon-pro": 1, "mi100": 1}
        # Queue has bob-q wanting 4090-2 (blocks rtx4090 on gpu-01), so only radeon-set is available
        assert cluster.available_flavors == ("radeon-set",)
        assert cluster.available_flavor_vram_gb == {"radeon-set": 80}
        assert len(cluster.queue_items) == 1

        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        mine = await get_status_list(
            bob,
            "mine",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert mine.mode == "mine"
        assert len(mine.my_vms) == 1
        assert mine.my_vms[0].queue_position == 1

        detail = await get_status_detail(
            alice,
            "gpu-01",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert detail.used_vcpus == 8
        assert detail.used_ram_gb == 32
        assert detail.free_gpus == {"rtx4090": 1}
        assert detail.allow_flavor_vram_gb == {}

        detail_amd = await get_status_detail(
            alice,
            "amd-set",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert detail_amd.allow_flavor_vram_gb == {"radeon-set": 80}

    async def test_status_board_sync_pagination_unchanged_edit_repost_and_cleanup(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        for idx in range(25):
            name = f"gpu-{idx:02d}"
            registry.upsert_node(make_node(name, ip=f"192.168.250.{30 + idx}"))
            metrics.node_metrics[name] = _node_metrics(name, up=True)

        res1 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.pages_synced == 2
        assert res1.reposted == 2

        res2 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.unchanged == 2
        assert len(notifier.edited) == 0

        # Modify node on page 0 -> edits msg-1 only
        registry.set_node_maintenance("gpu-00", True)
        res3 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res3.edited == 1
        assert res3.unchanged == 1

        # Simulate deleted msg-1 -> reposts on next hash change
        notifier.deleted_messages.add("msg-1")
        registry.set_node_maintenance("gpu-00", False)
        res4 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res4.reposted == 1

        # Legacy hash triggers edit
        p0 = registry.get_status_message("channel:status", 0)
        assert p0 is not None
        registry.upsert_status_message(
            StatusMessageRecord(
                channel_id=p0.channel_id,
                page_index=p0.page_index,
                message_id=p0.message_id,
                content_hash="old-hash",
                updated_at=p0.updated_at,
            )
        )
        res5 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res5.edited == 1

    async def test_status_mine_includes_per_vm_disk_usage_and_survives_unreachable_node(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        user_a = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.upsert_node(
            make_node("gpu-02", ip="192.168.250.21", gpus={"rtx4090": 2})
        )
        metrics.node_metrics["gpu-01"] = _node_metrics("gpu-01", up=True)
        metrics.node_metrics["gpu-02"] = _node_metrics("gpu-02", up=False)

        registry.create_vm(
            name="alice-1",
            user_id=user_a.id,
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
            expires_at=now + timedelta(hours=2),
            created_at=now,
        )
        registry.create_vm(
            name="alice-2",
            user_id=user_a.id,
            node="gpu-02",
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
            name="alice-q",
            user_id=user_a.id,
            node=None,
            vmid=None,
            ip="192.168.249.3",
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

        used_1 = 15 * 1024**3
        alloc_1 = 120 * 1024**3
        hypervisor.vm_disks[("gpu-01", 100)] = VmDiskUsage(
            node="gpu-01",
            vmid=100,
            used_bytes=used_1,
            allocated_bytes=alloc_1,
            pools=(VmDiskPoolUsage("local-zfs", used_1, alloc_1),),
        )
        hypervisor.fail_methods.add(("get_node_vm_disks", "gpu-02"))

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        mine = await get_status_list(
            alice,
            "mine",
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert mine.mode == "mine"
        assert mine.total_vm_count == 3
        assert mine.total_running_count == 1
        assert mine.total_stopped_count == 1
        assert mine.total_queued_count == 1
        assert mine.total_disk_used_bytes == used_1
        assert mine.total_disk_allocated_bytes == alloc_1
        by_name = {entry.vm.name: entry for entry in mine.my_vms}
        assert by_name["alice-1"].disk is not None
        assert by_name["alice-1"].disk.used_bytes == used_1
        assert by_name["alice-2"].disk is None
        assert by_name["alice-q"].disk is None

    async def test_status_users_admin_only_aggregates_all_users_disks_and_paginates(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        metrics.node_metrics["gpu-01"] = _node_metrics("gpu-01", up=True)

        users = []
        for idx in range(12):
            u = registry.create_user(
                discord_id=f"d-u{idx:02d}",
                username=f"user{idx:02d}",
                uid=20000 + idx,
                ts_email=f"user{idx:02d}@example.com",
                is_admin=(idx == 0),
                created_at=now,
            )
            users.append(u)

        # user05 has 2 VMs (1 running + 1 stopped), user02 has 1 VM (bigger disk)
        registry.create_vm(
            name="u5-run",
            user_id=users[5].id,
            node="gpu-01",
            vmid=105,
            ip="192.168.249.10",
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
        registry.create_vm(
            name="u5-stop",
            user_id=users[5].id,
            node="gpu-01",
            vmid=106,
            ip="192.168.249.11",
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
            name="u2-stop",
            user_id=users[2].id,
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
            created_at=now,
        )

        hypervisor.vm_disks[("gpu-01", 105)] = VmDiskUsage(
            node="gpu-01",
            vmid=105,
            used_bytes=10 * 1024**3,
            allocated_bytes=100 * 1024**3,
            pools=(VmDiskPoolUsage("local-zfs", 10 * 1024**3, 100 * 1024**3),),
        )
        hypervisor.vm_disks[("gpu-01", 106)] = VmDiskUsage(
            node="gpu-01",
            vmid=106,
            used_bytes=20 * 1024**3,
            allocated_bytes=100 * 1024**3,
            pools=(VmDiskPoolUsage("local-zfs", 20 * 1024**3, 100 * 1024**3),),
        )
        hypervisor.vm_disks[("gpu-01", 102)] = VmDiskUsage(
            node="gpu-01",
            vmid=102,
            used_bytes=50 * 1024**3,
            allocated_bytes=200 * 1024**3,
            pools=(VmDiskPoolUsage("local-zfs", 50 * 1024**3, 200 * 1024**3),),
        )

        non_admin = Actor("d-u01", has_user_role=True, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await get_status_list(
                non_admin,
                "users",
                registry=registry,
                metrics=metrics,
                clock=clock,
                hypervisor=hypervisor,
                config=core_config,
            )

        admin = Actor("d-u00", has_user_role=True, has_admin_role=True)
        page0 = await get_status_list(
            admin,
            "users",
            page=0,
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert page0.mode == "users"
        assert page0.total_pages == 2
        assert page0.page == 0
        assert len(page0.user_summaries) == 10
        assert page0.user_summaries[0].username == "user05"
        assert page0.user_summaries[0].total_disk_used_bytes == 30 * 1024**3
        assert page0.user_summaries[1].username == "user02"
        assert page0.user_summaries[1].total_disk_used_bytes == 50 * 1024**3
        assert page0.total_vm_count == 3
        assert page0.total_running_count == 1
        assert page0.total_stopped_count == 2
        assert page0.total_disk_used_bytes == 80 * 1024**3
        assert page0.total_disk_allocated_bytes == 400 * 1024**3
        assert len(page0.cluster_storage_pools) == 1

        page1 = await get_status_list(
            admin,
            "users",
            page=1,
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert page1.page == 1
        assert len(page1.user_summaries) == 2
        assert page1.total_disk_used_bytes == 80 * 1024**3

    async def test_status_mine_and_users_survive_prometheus_outage_while_cluster_fails(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        user_a = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        user_b = registry.create_user(
            discord_id="d-bob",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.create_user(
            discord_id="d-admin",
            username="admin",
            uid=20002,
            ts_email="admin@example.com",
            is_admin=True,
            created_at=now,
        )
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.create_vm(
            name="alice-1",
            user_id=user_a.id,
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
            expires_at=now + timedelta(hours=2),
            created_at=now,
        )
        registry.create_vm(
            name="bob-1",
            user_id=user_b.id,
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

        used_1 = 12 * 1024**3
        alloc_1 = 120 * 1024**3
        hypervisor.vm_disks[("gpu-01", 100)] = VmDiskUsage(
            node="gpu-01",
            vmid=100,
            used_bytes=used_1,
            allocated_bytes=alloc_1,
            pools=(VmDiskPoolUsage("local-zfs", used_1, alloc_1),),
        )
        hypervisor.node_storage["gpu-01"] = (
            NodeStorageMetric("gpu-01", "local-zfs", 30 * 1024**3, 200 * 1024**3),
        )

        metrics.fail_query = True

        # /status mine with a running VM degrades gracefully (metrics=None, disk intact)
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        mine_alice = await get_status_list(
            alice,
            "mine",
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert mine_alice.mode == "mine"
        assert len(mine_alice.my_vms) == 1
        assert mine_alice.my_vms[0].vm.name == "alice-1"
        assert mine_alice.my_vms[0].metrics is None
        assert mine_alice.my_vms[0].disk is not None
        assert mine_alice.my_vms[0].disk.used_bytes == used_1
        assert metrics.queried_targets[-1] == ([], ["alice-1"])

        # /status mine with no running VMs skips Prometheus completely
        metrics.queried_targets.clear()
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        mine_bob = await get_status_list(
            bob,
            "mine",
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert mine_bob.mode == "mine"
        assert len(mine_bob.my_vms) == 1
        assert mine_bob.my_vms[0].vm.name == "bob-1"
        assert metrics.queried_targets == []

        # /status users degrades gracefully and falls back to hypervisor node storage
        admin = Actor("d-admin", has_user_role=True, has_admin_role=True)
        users_res = await get_status_list(
            admin,
            "users",
            registry=registry,
            metrics=metrics,
            clock=clock,
            hypervisor=hypervisor,
            config=core_config,
        )
        assert users_res.mode == "users"
        assert users_res.total_vm_count == 2
        assert len(users_res.cluster_storage_pools) == 1
        assert users_res.cluster_storage_pools[0].pool == "local-zfs"

        # Cluster overview and node detail still fail loudly instead of showing fake down nodes
        with pytest.raises(ExternalServiceError):
            await get_status_list(
                alice,
                "all",
                registry=registry,
                metrics=metrics,
                clock=clock,
                hypervisor=hypervisor,
                config=core_config,
            )
        with pytest.raises(ExternalServiceError):
            await get_status_detail(
                alice,
                "gpu-01",
                registry=registry,
                metrics=metrics,
                clock=clock,
                config=core_config,
            )

    async def test_status_config_accessible_to_all_users_with_overrides_and_without_prometheus(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        now = clock.now()
        admin_user = registry.create_user(
            discord_id="d-admin",
            username="admin",
            uid=20000,
            ts_email="admin@example.com",
            is_admin=True,
            created_at=now,
        )
        registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20001,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.set_setting(
            key="vm.max_per_user",
            scope="*",
            value="8",
            updated_by=admin_user.id,
            updated_at=now,
        )
        registry.set_setting(
            key="request.max_duration",
            scope="flavor:4090-2",
            value="7d",
            updated_by=admin_user.id,
            updated_at=now,
        )
        registry.set_setting(
            key="request.default_duration",
            scope="node:gpu-01",
            value="12h",
            updated_by=admin_user.id,
            updated_at=now,
        )

        # Config view must work even when Prometheus is unreachable
        metrics.fail_query = True

        # No-role or unregistered user is rejected
        stranger = Actor("d-stranger", has_user_role=False, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await get_status_list(
                stranger,
                "config",
                registry=registry,
                metrics=metrics,
                clock=clock,
                config=core_config,
            )

        unregistered = Actor("d-new", has_user_role=True, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await get_status_list(
                unregistered,
                "config",
                registry=registry,
                metrics=metrics,
                clock=clock,
                config=core_config,
            )

        # Regular registered ml-user can view effective settings and scoped overrides
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        cfg_res = await get_status_list(
            alice,
            "config",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert cfg_res.mode == "config"
        assert cfg_res.vm_limit == 8
        assert metrics.queried_targets == []
        by_key = {item.key: item for item in cfg_res.config_items}
        assert by_key["vm.max_per_user"].value == "8"
        assert by_key["vm.max_per_user"].default_value == "5"
        assert by_key["vm.max_per_user"].source_scope == "*"
        assert by_key["request.default_duration"].value == "1d"
        assert by_key["request.default_duration"].source_scope == "default"
        assert [(ov.scope, ov.key, ov.value) for ov in cfg_res.config_overrides] == [
            ("flavor:4090-2", "request.max_duration", "7d"),
            ("node:gpu-01", "request.default_duration", "12h"),
        ]

        # Admin without registration can also view settings
        admin_unreg = Actor("d-admin-only", has_user_role=False, has_admin_role=True)
        admin_cfg = await get_status_list(
            admin_unreg,
            "config",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert admin_cfg.mode == "config"
        assert admin_cfg.vm_limit == 8

    async def test_status_detail_and_cluster_reflect_custom_resources_and_cpu_only_queue(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        from mlgate_core.machines import parse_machines_data

        cfg = parse_machines_data(
            {
                "gpu_types": {"rtx-3070": {"vendor": "nvidia", "vram_gb": 8}},
                "flavors": {
                    "3070-8": {
                        "gpus": {"rtx-3070": 8},
                        "vcpus": 60,
                        "ram_gb": 52,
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
                    }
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
        metrics.node_metrics["pve-3070"] = _node_metrics("pve-3070", up=True)
        now = clock.now()
        user_a = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.create_vm(
            name="alice-train",
            user_id=user_a.id,
            node="pve-3070",
            vmid=100,
            ip="192.168.249.1",
            flavor="3070-8",
            vcpus=16,
            ram_gb=26,
            image="default",
            state="running",
            assigned_gpus=tuple(f"gpu-{i}" for i in range(8)),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(hours=2),
            created_at=now,
        )
        registry.create_vm(
            name="alice-qcpu",
            user_id=user_a.id,
            node=None,
            vmid=None,
            ip="192.168.249.2",
            flavor="cpu-8",
            vcpus=60,
            ram_gb=20,
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now,
            started_at=None,
            expires_at=None,
            created_at=now,
        )

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        detail = await get_status_detail(
            alice,
            "pve-3070",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert detail.used_vcpus == 16
        assert detail.used_ram_gb == 26
        assert detail.total_vcpus == 64
        assert detail.total_ram_gb == 64
        assert detail.free_vcpus == 48
        assert detail.max_vcpus == 64
        assert detail.free_ram_gb == 34  # 64 - 4(host reserve) - 26
        assert detail.max_ram_gb == 60  # 64 - 4(host reserve)

        cluster = await get_status_list(
            alice,
            "all",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert len(cluster.queue_items) == 1
        assert cluster.queue_items[0].gpu_label == "CPU"
        assert "60c/20GB" in cluster.queue_items[0].flavor
        assert len(cluster.entries) == 1
        assert cluster.entries[0].free_vcpus == 48
        assert cluster.entries[0].max_vcpus == 64
        assert cluster.entries[0].free_ram_gb == 34
        assert cluster.entries[0].max_ram_gb == 60

        # /status config reports per-flavor default and max allocatable vCPU/RAM
        registry.set_setting(
            key="vm.max_vcpus",
            scope="flavor:cpu-8",
            value="32",
            updated_by=None,
            updated_at=now,
        )
        cfg_res = await get_status_list(
            alice,
            "config",
            registry=registry,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        by_flavor = {fl.name: fl for fl in cfg_res.flavor_limits}
        assert by_flavor["3070-8"].default_vcpus == 60
        assert by_flavor["3070-8"].default_ram_gb == 52
        assert by_flavor["3070-8"].max_vcpus == 64
        assert by_flavor["3070-8"].max_ram_gb == 60
        assert by_flavor["3070-8"].vram_gb == 64
        assert by_flavor["cpu-8"].default_vcpus == 8
        assert by_flavor["cpu-8"].default_ram_gb == 16
        assert by_flavor["cpu-8"].max_vcpus == 32
        assert by_flavor["cpu-8"].max_ram_gb == 60
        assert by_flavor["cpu-8"].vram_gb is None
