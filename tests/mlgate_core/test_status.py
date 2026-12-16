"""Tests for ``mlgate_core.usecases.status``."""

from datetime import timedelta

from mlgate_core.types import (
    Actor,
    CoreConfig,
    NodeHostMetrics,
    NodeStorageMetric,
    StatusMessageRecord,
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
    FakeMetricsClient,
    FakeNotifier,
    FakeRegistry,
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
        registry: FakeRegistry,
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
        assert by_name["amd-set"].visual_status == "free"
        # Queue has bob-q wanting 4090-2 (blocks rtx4090 on gpu-01), so only radeon-set is available
        assert cluster.available_flavors == ("radeon-set",)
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

    async def test_status_board_sync_pagination_unchanged_edit_repost_and_cleanup(
        self,
        registry: FakeRegistry,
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
