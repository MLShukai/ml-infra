"""Tests for ``mlgate_core.usecases.status``."""

from datetime import timedelta

from mlgate_core.types import Actor, CoreConfig, MachineMetrics, StatusMessageRecord
from mlgate_core.usecases.status import (
    classify_visual_status,
    get_status_detail,
    get_status_list,
    sync_status_board,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeMachineAgent,
    FakeMetricsClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


def _metrics(
    name: str,
    clock: FakeClock,
    *,
    up: bool = True,
    stale_s: int = 0,
    maintenance: bool = False,
    holder: str | None = None,
    leftovers: tuple[tuple[str, str], ...] = (),
) -> MachineMetrics:
    now = clock.now()
    return MachineMetrics(
        machine=name,
        up=up,
        tick_timestamp=now - timedelta(seconds=stale_s),
        down_since_seconds=None if up else 300,
        cpu_cores=16,
        load1=0.5,
        mem_used_bytes=4 * 1024**3,
        mem_total_bytes=64 * 1024**3,
        disk_root_ratio=0.25,
        disk_home_ratio=0.1,
        nas_mounted=True,
        maintenance=maintenance,
        holder=holder,
        holder_expires=now + timedelta(hours=4) if holder else None,
        queue=(),
        last_holder=None,
        leftovers=leftovers,
        logged_in_users=(),
        gpus=(),
    )


class TestStatusUseCases:
    def test_visual_status_priority_order(self, clock: FakeClock):
        now = clock.now()
        assert classify_visual_status(None, now) == "down"
        assert classify_visual_status(_metrics("a", clock, up=False), now) == "down"
        assert classify_visual_status(_metrics("a", clock, stale_s=180), now) == "down"
        assert (
            classify_visual_status(
                _metrics("a", clock, maintenance=True, holder="alice"), now
            )
            == "maintenance"
        )
        assert (
            classify_visual_status(
                _metrics("a", clock, holder="alice", leftovers=(("bob", "process"),)),
                now,
            )
            == "occupied"
        )
        assert (
            classify_visual_status(
                _metrics("a", clock, leftovers=(("bob", "process"),)), now
            )
            == "idle_leftover"
        )
        assert classify_visual_status(_metrics("a", clock), now) == "idle"

    async def test_status_list_mine_and_detail(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        metrics: FakeMetricsClient,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        registry.upsert_machine(make_machine("gpu-a", sort_order=1))
        registry.upsert_machine(make_machine("gpu-b", sort_order=2))
        metrics.metrics_by_machine["gpu-a"] = _metrics("gpu-a", clock, holder="alice")
        metrics.metrics_by_machine["gpu-b"] = _metrics("gpu-b", clock, holder="bob")

        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        mine = await get_status_list(
            alice,
            "mine",
            registry=registry,
            machine_agent=machine_agent,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert [e.machine.name for e in mine.entries] == ["gpu-a"]

        detail = await get_status_detail(
            alice,
            "gpu-a",
            registry=registry,
            machine_agent=machine_agent,
            metrics=metrics,
            clock=clock,
            config=core_config,
        )
        assert detail.visual_status == "occupied"
        assert detail.tailnet == "test.ts.net"

    async def test_status_board_sync_pagination_unchanged_edit_and_repost(
        self,
        registry: InMemoryRegistry,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        for idx in range(25):
            name = f"gpu-{idx:02d}"
            registry.upsert_machine(make_machine(name, sort_order=idx))
            metrics.metrics_by_machine[name] = _metrics(name, clock)

        res1 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res1.pages_synced == 2
        assert res1.reposted == 2
        assert len(notifier.sent) == 2

        # Unchanged content skips edit
        res2 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.unchanged == 2
        assert len(notifier.edited) == 0

        # Change state on page 1 -> edits msg-1 only
        metrics.metrics_by_machine["gpu-00"] = _metrics("gpu-00", clock, holder="alice")
        res3 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res3.edited == 1
        assert res3.unchanged == 1

        # Simulate deleted msg-1 -> reposts on change
        notifier.deleted_messages.add("msg-1")
        metrics.metrics_by_machine["gpu-00"] = _metrics("gpu-00", clock)
        res4 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res4.reposted == 1
        assert len(notifier.sent) == 3

        # Board posts include interactive persistent UI components
        board_msg = notifier.sent[0].message
        assert len(board_msg.components) == 2
        assert board_msg.components[0].components[0].custom_id == "board:mine"
        assert board_msg.components[1].components[0].custom_id == "board:detail:0"

        # Legacy hash computed without components triggers an edit to attach UI components
        existing_p0 = registry.get_status_message("channel:status", 0)
        assert existing_p0 is not None
        legacy_record = StatusMessageRecord(
            channel_id=existing_p0.channel_id,
            page_index=existing_p0.page_index,
            message_id=existing_p0.message_id,
            content_hash="legacy-hash-without-components",
            updated_at=existing_p0.updated_at,
        )
        registry.upsert_status_message(legacy_record)
        edits_before = len(notifier.edited)
        res5 = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res5.edited == 1
        assert res5.unchanged == 1
        assert len(notifier.edited) == edits_before + 1
        assert len(notifier.edited[-1][2].components) == 2
