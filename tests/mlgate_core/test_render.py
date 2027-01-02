"""Contract tests for pure ``mlgate_core.render`` invariants and formatting."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mlgate_core.render import (
    README_MAX_MESSAGE_LEN,
    VISUAL_STATUS_ICON,
    format_cpu_model_short,
    format_node_display_label,
    render_activity_maintenance,
    render_activity_node_published,
    render_activity_node_reboot,
    render_activity_vm_auto_restarted,
    render_activity_vm_changed,
    render_activity_vm_destroyed,
    render_activity_vm_expired,
    render_activity_vm_extended,
    render_activity_vm_poweroff,
    render_activity_vm_queued,
    render_activity_vm_restarted,
    render_activity_vm_started,
    render_activity_vm_stopped,
    render_activity_vms_stopped_for_delete,
    render_admin_delete_scheduled,
    render_admin_node_reboot,
    render_admin_user_registered,
    render_admin_vm_auto_restart_failed,
    render_admin_vm_restarted_by_admin,
    render_change_vm_reply,
    render_confirm_prompt,
    render_delete_user_reply,
    render_desktop_reply,
    render_dm_blocked_fallback,
    render_error,
    render_expiring_dm,
    render_extend_vm_reply,
    render_git_sync_admin,
    render_gpu_power_limit_check_failed_alert,
    render_gpu_power_limit_reset_alert,
    render_list_keys_reply,
    render_node_reboot_restarted_dm,
    render_node_rebooting_dm,
    render_queued_started_dm,
    render_readme_pages,
    render_reboot_node_reply,
    render_rename_vm_reply,
    render_request_vm_reply,
    render_restart_vm_reply,
    render_start_vm_reply,
    render_status_board_page,
    render_status_detail,
    render_status_list,
    render_tailscale_invite_pending_alert,
    render_template_rebuild_result,
    render_user_command_error_alert,
    resolve_node_cpu_label,
)
from mlgate_core.types import (
    BuiltTemplateInfo,
    ChangeVmResult,
    DeleteUserResult,
    DesktopCredentials,
    DesktopInfoResult,
    ExtendVmResult,
    FlavorResourceLimit,
    GpuMetric,
    GpuPowerLimitCheckResult,
    GpuPowerLimitEntry,
    ListKeysResult,
    NodeHostMetrics,
    NodeStatusEntry,
    NodeStorageMetric,
    QueueSummaryEntry,
    ReadmeSyncResult,
    RebootNodeResult,
    RebuildNodeTemplatesResult,
    RenameVmResult,
    RequestVmResult,
    ResolvedSetting,
    RestartVmResult,
    SelectMenuSpec,
    SettingRecord,
    SshKey,
    StartVmResult,
    StatusDetailResult,
    StatusListResult,
    SyncMachinesResult,
    User,
    UserStatusSummary,
    Vm,
    VmDiskPoolUsage,
    VmDiskUsage,
    VmMetrics,
    VmStatusEntry,
)
from tests.mlgate_core.conftest import FakeClock, make_node


def _sample_vm(
    clock: FakeClock,
    *,
    name: str = "alice-1",
    node: str | None = "gpu-01",
    state: str = "running",
    flavor: str = "4090-1",
) -> Vm:
    now = clock.now()
    return Vm(
        id=1,
        name=name,
        user_id=1,
        node=node,
        vmid=100 if node else None,
        ip="192.168.249.10",
        flavor=flavor,
        image="default",
        state=state,  # type: ignore[arg-type]
        assigned_gpus=("gpu-0",) if state == "running" else None,
        requested_duration_s=3600,
        queued_at=now if "queued" in state else None,
        started_at=now if state == "running" else None,
        expires_at=now + timedelta(hours=18) if state == "running" else None,
        expiring_notified=False,
        created_at=now,
    )


class TestRenderStatusContracts:
    @pytest.mark.parametrize("env_tag", ["[dev]", "[test]", ""])
    def test_status_board_and_list_component_ids_and_env_tag(
        self, clock: FakeClock, env_tag: str
    ):
        now = clock.now()
        vm = _sample_vm(clock)
        vm_entry = VmStatusEntry(
            vm=vm,
            owner_username="alice",
            metrics=VmMetrics(
                vm_name=vm.name,
                ip=vm.ip,
                up=True,
                gpus=(
                    GpuMetric(
                        index=0,
                        name="RTX 4090",
                        utilization_ratio=0.9,
                        memory_used_bytes=20 * 1024**3,
                        memory_total_bytes=24 * 1024**3,
                        temperature_celsius=70.0,
                        power_watts=320.0,
                    ),
                ),
            ),
        )
        entries = [
            NodeStatusEntry(
                node=make_node("gpu-01", gpus={"rtx4090": 2}),
                metrics=NodeHostMetrics("gpu-01", True, None, 32, 1.0, 16, 128),
                visual_status="partial",
                running_vms=(vm_entry,),
                stopped_count=1,
                free_gpus={"rtx4090": 1},
                total_gpus={"rtx4090": 2},
            ),
            NodeStatusEntry(
                node=make_node(
                    "amd-set",
                    gpus={"radeon-pro": 1, "mi100": 1},
                    allow_flavors=("radeon-set",),
                ),
                metrics=NodeHostMetrics("amd-set", True, None, 32, 0.5, 8, 128),
                visual_status="free",
                free_gpus={"radeon-pro": 1, "mi100": 1},
                total_gpus={"radeon-pro": 1, "mi100": 1},
                set_flavor_gpus={"radeon-pro": 1, "mi100": 1},
            ),
            NodeStatusEntry(
                node=make_node(
                    "pve-4060-dual",
                    gpus={"rtx-4060": 2},
                    allow_flavors=("4060-2",),
                ),
                metrics=NodeHostMetrics("pve-4060-dual", True, None, 32, 0.2, 4, 64),
                visual_status="free",
                free_gpus={"rtx-4060": 2},
                total_gpus={"rtx-4060": 2},
                set_flavor_gpus={"rtx-4060": 2},
            ),
            NodeStatusEntry(
                node=make_node(
                    "pve-4060-dual-busy",
                    gpus={"rtx-4060": 2},
                    allow_flavors=("4060-2",),
                ),
                metrics=NodeHostMetrics(
                    "pve-4060-dual-busy", True, None, 32, 0.8, 32, 64
                ),
                visual_status="full",
                free_gpus={"rtx-4060": 0},
                total_gpus={"rtx-4060": 2},
                set_flavor_gpus={"rtx-4060": 2},
            ),
            NodeStatusEntry(
                node=make_node("gpu-down"),
                metrics=NodeHostMetrics("gpu-down", False, 720, 0, 0.0, 0, 0),
                visual_status="down",
                free_gpus={"rtx4090": 2},
                total_gpus={"rtx4090": 2},
            ),
        ]
        queue_items = (QueueSummaryEntry("rtx4090", "bob", "4090-2"),)

        board = render_status_board_page(
            entries,
            now,
            queue_items=queue_items,
            available_flavors=("radeon-set", "4060-2"),
            available_flavor_vram_gb={"radeon-set": 80, "4060-2": 16},
            page=0,
            total_pages=1,
            env_tag=env_tag,
        )
        assert board.ephemeral is False
        assert board.suppress_mentions is True
        desc = board.embeds[0].description or ""
        assert len(desc) <= 4096
        assert f"{VISUAL_STATUS_ICON['partial']} **gpu-01**" in desc
        assert "[mi100 + radeon-pro 空き 1/1 (セット枠)]" in desc
        assert "[rtx-4060×2 空き 1/1 (セット枠)]" in desc
        assert "[rtx-4060×2 空き 0/1 (セット枠)]" in desc
        assert "12分前から応答なし" in desc
        assert "予約待ち: rtx4090 (1件: @bob 4090-2)" in desc
        assert (
            "利用可能な枠 (Flavor): radeon-set (VRAM 80GB), 4060-2 (VRAM 16GB)" in desc
        )
        board_btn_ids = [c.custom_id for c in board.components[0].components]
        assert "board:mine" in board_btn_ids
        assert "board:config" in board_btn_ids
        footer = board.embeds[0].footer or ""
        if env_tag:
            assert footer.endswith(env_tag)
        else:
            assert "[dev]" not in footer and "[test]" not in footer

        list_msg = render_status_list(
            StatusListResult(
                mode="cluster",
                entries=tuple(entries),
                collected_at=now,
                tailnet="test.example.ts.net",
                queue_items=queue_items,
                available_flavors=("radeon-set",),
                available_flavor_vram_gb={"radeon-set": 80},
                page=0,
                total_pages=2,
            ),
            env_tag=env_tag,
        )
        assert list_msg.ephemeral is True
        assert "radeon-set (VRAM 80GB)" in (list_msg.embeds[0].description or "")
        assert list_msg.components[0].components[0].custom_id == "status:refresh:all:0"
        sel = list_msg.components[1].components[0]
        assert isinstance(sel, SelectMenuSpec) and sel.custom_id == "status:select"

        detail = render_status_detail(
            StatusDetailResult(
                node=make_node(
                    "gpu-01", gpus={"rtx4090": 2}, allow_flavors=("4090-2",)
                ),
                metrics=NodeHostMetrics(
                    "gpu-01",
                    True,
                    None,
                    32,
                    1.5,
                    32 * 1024**3,
                    128 * 1024**3,
                    storage_pools=(
                        NodeStorageMetric(
                            "gpu-01", "fast", 10 * 1024**3, 100 * 1024**3
                        ),
                    ),
                ),
                visual_status="partial",
                running_vms=(VmStatusEntry(vm, "alice"),),
                stopped_vms=(),
                start_queued_vms=(),
                free_gpus={"rtx4090": 1},
                total_gpus={"rtx4090": 2},
                used_vcpus=8,
                total_vcpus=32,
                used_ram_gb=32,
                total_ram_gb=128,
                collected_at=now,
                allow_flavor_vram_gb={"4090-2": 48},
            ),
            env_tag=env_tag,
        )
        assert detail.ephemeral is True
        assert detail.components[0].components[0].custom_id == "status:detail:gpu-01"
        node_info_field = next(
            f for f in detail.embeds[0].fields if f.name == "ノード情報"
        )
        assert "4090-2 (VRAM 48GB)" in node_info_field.value

    def test_status_mine_and_users_render_disk_usage_and_pagination(
        self, clock: FakeClock
    ):
        now = clock.now()
        vm1 = _sample_vm(clock, name="alice-1", state="running")
        vm2 = _sample_vm(clock, name="alice-2", state="stopped")
        disk1 = VmDiskUsage(
            node="gpu-01",
            vmid=100,
            used_bytes=18 * 1024**3,
            allocated_bytes=620 * 1024**3,
            pools=(
                VmDiskPoolUsage("local-zfs", 12 * 1024**3, 120 * 1024**3),
                VmDiskPoolUsage("fast", 6 * 1024**3, 500 * 1024**3),
            ),
        )
        disk2 = VmDiskUsage(
            node="gpu-01",
            vmid=101,
            used_bytes=None,
            allocated_bytes=120 * 1024**3,
            pools=(VmDiskPoolUsage("local-zfs", None, 120 * 1024**3),),
        )
        mine_entries = (
            VmStatusEntry(vm=vm1, owner_username="alice", disk=disk1),
            VmStatusEntry(vm=vm2, owner_username="alice", disk=disk2),
        )
        mine_msg = render_status_list(
            StatusListResult(
                mode="mine",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                my_vms=mine_entries,
                vm_limit=5,
                total_vm_count=2,
                total_running_count=1,
                total_stopped_count=1,
                total_disk_used_bytes=18 * 1024**3,
                total_disk_allocated_bytes=740 * 1024**3,
            ),
            env_tag="[dev]",
        )
        mine_desc = mine_msg.embeds[0].description or ""
        assert "18.0GB/620GB" in mine_desc
        assert "/:12.0GB" in mine_desc
        assert "fast:6.0GB" in mine_desc
        assert "割当 120GB" in mine_desc
        assert mine_msg.components[0].components[0].custom_id == "status:refresh:mine:0"

        users_msg = render_status_list(
            StatusListResult(
                mode="users",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                user_summaries=(
                    UserStatusSummary(
                        username="alice",
                        vm_limit=5,
                        vms=mine_entries,
                        running_count=1,
                        stopped_count=1,
                        queued_count=0,
                        total_disk_used_bytes=18 * 1024**3,
                        total_disk_allocated_bytes=740 * 1024**3,
                        disk_known_count=2,
                    ),
                ),
                cluster_storage_pools=(
                    NodeStorageMetric(
                        "gpu-01", "local-zfs", 30 * 1024**3, 1000 * 1024**3
                    ),
                ),
                total_vm_count=2,
                total_running_count=1,
                total_stopped_count=1,
                total_disk_used_bytes=18 * 1024**3,
                total_disk_allocated_bytes=740 * 1024**3,
                page=0,
                total_pages=2,
            ),
            env_tag="[dev]",
        )
        assert users_msg.ephemeral is True
        users_desc = users_msg.embeds[0].description or ""
        assert len(users_desc) <= 4096
        assert "全体合計: 2 台" in users_desc
        assert "@alice" in users_desc
        btn_ids = [c.custom_id for c in users_msg.components[0].components]  # type: ignore[union-attr]
        assert "status:refresh:users:0" in btn_ids
        assert "status:page:users:1" in btn_ids

    @pytest.mark.parametrize(
        ("utc_dt", "expected_footer"),
        [
            (datetime(2026, 12, 24, 12, 55, 0, tzinfo=UTC), "取得: 21:55 JST"),
            (datetime(2026, 12, 24, 16, 5, 0, tzinfo=UTC), "取得: 01:05 JST"),
        ],
    )
    def test_status_footers_render_jst_from_utc(
        self, utc_dt: datetime, expected_footer: str
    ):
        node = make_node("gpu-01", gpus={"rtx4090": 2})
        entry = NodeStatusEntry(
            node=node,
            metrics=NodeHostMetrics("gpu-01", True, None, 32, 0.5, 8, 128),
            visual_status="free",
            free_gpus={"rtx4090": 2},
            total_gpus={"rtx4090": 2},
        )
        board = render_status_board_page([entry], utc_dt)
        cluster = render_status_list(
            StatusListResult(
                mode="cluster",
                entries=(entry,),
                collected_at=utc_dt,
                tailnet="test.example.ts.net",
            )
        )
        mine = render_status_list(
            StatusListResult(
                mode="mine",
                entries=(),
                collected_at=utc_dt,
                tailnet="test.example.ts.net",
                vm_limit=5,
            )
        )
        users = render_status_list(
            StatusListResult(
                mode="users",
                entries=(),
                collected_at=utc_dt,
                tailnet="test.example.ts.net",
                vm_limit=5,
            )
        )
        detail = render_status_detail(
            StatusDetailResult(
                node=node,
                metrics=entry.metrics,
                visual_status="free",
                running_vms=(),
                stopped_vms=(),
                start_queued_vms=(),
                free_gpus={"rtx4090": 2},
                total_gpus={"rtx4090": 2},
                used_vcpus=0,
                total_vcpus=32,
                used_ram_gb=0,
                total_ram_gb=128,
                collected_at=utc_dt,
            )
        )
        for msg in (board, cluster, mine, users, detail):
            assert msg.embeds[0].footer == expected_footer

    @pytest.mark.parametrize("env_tag", ["", "[test]"])
    def test_status_config_renders_effective_settings_overrides_and_refresh(
        self, clock: FakeClock, env_tag: str
    ):
        now = clock.now()
        msg = render_status_list(
            StatusListResult(
                mode="config",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                vm_limit=8,
                config_items=(
                    ResolvedSetting("vm.max_per_user", "8", "5", "*"),
                    ResolvedSetting("request.min_duration", "1h", "1h", "default"),
                    ResolvedSetting("request.default_duration", "1d", "1d", "default"),
                    ResolvedSetting("request.max_duration", "14d", "14d", "default"),
                    ResolvedSetting("notify.expiring_before", "1h", "1h", "default"),
                    ResolvedSetting("keys.max_per_user", "10", "10", "default"),
                ),
                config_overrides=(
                    SettingRecord(
                        key="request.max_duration",
                        scope="flavor:4090-2",
                        value="7d",
                        updated_by=1,
                        updated_at=now,
                    ),
                ),
            ),
            env_tag=env_tag,
        )
        assert msg.ephemeral is True
        assert msg.suppress_mentions is True
        assert msg.embeds[0].title == "現在のクラスタ設定"
        desc = msg.embeds[0].description or ""
        assert "vm.max_per_user" in desc
        assert "`8`" in desc
        assert "既定: `5`" in desc
        assert "flavor:4090-2" in desc
        assert "`7d`" in desc
        assert msg.components[0].components[0].custom_id == "status:refresh:config:0"
        footer = msg.embeds[0].footer or ""
        assert "21:00 JST" in footer
        if env_tag:
            assert footer.endswith(env_tag)
        else:
            assert "[test]" not in footer

    def test_status_board_detail_and_config_render_allocatable_vcpu_ram_limits(
        self, clock: FakeClock
    ):
        now = clock.now()
        entry = NodeStatusEntry(
            node=make_node("pve-3070", gpus={"rtx-3070": 8}, cpu_cores=64, ram_gb=64),
            metrics=NodeHostMetrics("pve-3070", True, None, 64, 0.4, 8, 64),
            visual_status="partial",
            free_gpus={"rtx-3070": 0},
            total_gpus={"rtx-3070": 8},
            free_vcpus=48,
            max_vcpus=64,
            free_ram_gb=34,
            max_ram_gb=60,
        )
        board = render_status_board_page([entry], now)
        board_desc = board.embeds[0].description or ""
        assert "空き 48/64c・34/60GB" in board_desc

        detail = render_status_detail(
            StatusDetailResult(
                node=entry.node,
                metrics=entry.metrics,
                visual_status="partial",
                running_vms=(),
                stopped_vms=(),
                start_queued_vms=(),
                free_gpus={"rtx-3070": 0},
                total_gpus={"rtx-3070": 8},
                used_vcpus=16,
                total_vcpus=64,
                used_ram_gb=26,
                total_ram_gb=64,
                free_vcpus=48,
                max_vcpus=64,
                free_ram_gb=34,
                max_ram_gb=60,
                collected_at=now,
            )
        )
        compute_field = next(
            f for f in detail.embeds[0].fields if f.name == "計算リソース予約状況"
        )
        assert "空き 48・1VM上限 64" in compute_field.value
        assert "空き 34 GB・1VM上限 60 GB" in compute_field.value

        cfg_msg = render_status_list(
            StatusListResult(
                mode="config",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                config_items=(
                    ResolvedSetting("vm.max_vcpus", "0", "0", "default"),
                    ResolvedSetting("vm.max_ram_gb", "0", "0", "default"),
                ),
                flavor_limits=(
                    FlavorResourceLimit("3070-8", 64, 60, 52, 64, 60),
                    FlavorResourceLimit("cpu-4", None, 4, 8, 32, 60),
                ),
            )
        )
        cfg_desc = cfg_msg.embeds[0].description or ""
        assert "Flavor ごとのカスタム割当上限" in cfg_desc
        assert "`3070-8` (VRAM 64GB): 既定 `60c / 52GB` → 最大 `64c / 60GB`" in cfg_desc
        assert "`cpu-4`: 既定 `4c / 8GB` → 最大 `32c / 60GB`" in cfg_desc


class TestRenderJstTimestamps:
    @pytest.mark.parametrize(
        ("dt", "expected"),
        [
            (datetime(2026, 12, 24, 12, 55, 0, tzinfo=UTC), "2026-12-24 21:55 JST"),
            (datetime(2026, 12, 24, 16, 5, 0, tzinfo=UTC), "2026-12-25 01:05 JST"),
            (
                datetime(2026, 12, 25, 1, 5, 0, tzinfo=timezone(timedelta(hours=9))),
                "2026-12-25 01:05 JST",
            ),
            (datetime(2026, 12, 24, 16, 5, 0), "2026-12-25 01:05 JST"),
        ],
    )
    def test_all_datetime_messages_render_in_jst(self, dt: datetime, expected: str):
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, dt)
        vm = Vm(
            id=1,
            name="alice-1",
            user_id=1,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=dt,
            expires_at=dt,
            expiring_notified=False,
            created_at=dt,
        )
        key = SshKey(
            id=1,
            user_id=1,
            key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest alice@laptop",
            comment="alice@laptop",
            fingerprint="SHA256:abc",
            added_at=dt,
        )

        messages = [
            render_request_vm_reply(
                RequestVmResult(vm=vm, user=user, status="running")
            ),
            render_start_vm_reply(StartVmResult(vm=vm, status="running")),
            render_extend_vm_reply(
                ExtendVmResult(vm=vm, old_expires_at=dt, new_expires_at=dt)
            ),
            render_queued_started_dm(vm, "alice"),
            render_expiring_dm(vm),
            render_activity_vm_started(vm, "alice", "4090-1"),
            render_activity_vm_extended("alice-1", "alice", dt),
            render_delete_user_reply(
                DeleteUserResult(
                    user=user,
                    delete_at=dt,
                    stopped_vms=(),
                    cancelled_queues=(),
                    smb_disabled=True,
                )
            ),
            render_admin_delete_scheduled(user, dt),
            render_list_keys_reply(ListKeysResult(user=user, keys=(key,))),
        ]

        for msg in messages:
            assert expected in msg.content
            assert "UTC" not in msg.content

    def test_missing_expiry_renders_dash(self, clock: FakeClock):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)
        vm = Vm(
            id=1,
            name="alice-1",
            user_id=1,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=None,
            expiring_notified=False,
            created_at=now,
        )
        msg = render_request_vm_reply(
            RequestVmResult(vm=vm, user=user, status="running")
        )
        assert "- 期限: —" in msg.content


class TestRenderSafetyInvariants:
    def test_activity_messages_always_suppress_mentions_and_append_env_tag(
        self, clock: FakeClock
    ):
        now = clock.now()
        vm = _sample_vm(clock)
        activity_msgs = [
            render_activity_vm_started(vm, "alice", "4090-1", env_tag="[dev]"),
            render_activity_vm_queued(vm, "alice", "4090-1", 1, env_tag="[dev]"),
            render_activity_vm_stopped("alice-1", "alice", env_tag="[dev]"),
            render_activity_vm_extended("alice-1", "alice", now, env_tag="[dev]"),
            render_activity_vm_destroyed("alice-1", "alice", env_tag="[dev]"),
            render_activity_vm_expired("alice-1", "alice", env_tag="[dev]"),
            render_activity_vm_poweroff("alice-1", "alice", env_tag="[dev]"),
            render_activity_vm_auto_restarted(vm, "alice", env_tag="[dev]"),
            render_activity_maintenance("gpu-01", True, "gop", env_tag="[dev]"),
            render_activity_node_published("gpu-01", env_tag="[dev]"),
            render_activity_vms_stopped_for_delete(
                "alice", ["alice-1"], env_tag="[dev]"
            ),
        ]
        for msg in activity_msgs:
            assert msg.suppress_mentions is True
            assert msg.ephemeral is False
            assert msg.content.endswith("[dev]")

    def test_credentials_included_in_ephemeral_reply_only_when_dm_blocked(
        self, clock: FakeClock
    ):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)
        vm = _sample_vm(clock)
        creds = DesktopCredentials("alice", vm.ip, 3389, 47989, 47990, "secretpw-xyz")

        req_dm_ok = render_request_vm_reply(
            RequestVmResult(
                vm=vm,
                user=user,
                status="running",
                desktop_credentials=creds,
                dm_blocked=False,
                user_guide_url="https://guide.example",
                is_first_request=True,
            ),
        )
        assert req_dm_ok.ephemeral is True
        assert "secretpw-xyz" not in req_dm_ok.content

        req_dm_blocked = render_request_vm_reply(
            RequestVmResult(
                vm=vm,
                user=user,
                status="running",
                desktop_credentials=creds,
                dm_blocked=True,
                user_guide_url="https://guide.example",
                is_first_request=True,
            ),
            env_tag="[dev]",
        )
        assert req_dm_blocked.ephemeral is True
        assert "secretpw-xyz" in req_dm_blocked.content
        assert "https://guide.example" in req_dm_blocked.content
        assert req_dm_blocked.content.endswith("[dev]")

        desk_ok = render_desktop_reply(DesktopInfoResult(vm, creds, dm_blocked=False))
        assert "secretpw-xyz" not in desk_ok.content
        desk_blocked = render_desktop_reply(
            DesktopInfoResult(vm, creds, dm_blocked=True)
        )
        assert "secretpw-xyz" in desk_blocked.content

        fb = render_dm_blocked_fallback("12345", env_tag="[test]")
        assert "<@12345>" in fb.content
        assert "secretpw-xyz" not in fb.content
        assert vm.ip not in fb.content

        # Preserved desktop password (password="") renders connection info without secrets
        preserved_creds = DesktopCredentials("alice", vm.ip, 3389, 47989, 47990, "")
        start_preserved = render_start_vm_reply(
            StartVmResult(
                vm=vm,
                status="running",
                desktop_credentials=preserved_creds,
                dm_blocked=False,
            )
        )
        assert start_preserved.ephemeral is True
        assert f"{vm.ip}:3389" in start_preserved.content
        assert f"https://{vm.ip}:47990" in start_preserved.content
        assert "変更なし" in start_preserved.content
        assert f"/desktop {vm.name}" in start_preserved.content
        assert "DM を送信できませんでした" not in start_preserved.content

        # Issued password on StartVmResult must still stay out of ephemeral reply when DM succeeded
        start_with_secret_dm_ok = render_start_vm_reply(
            StartVmResult(
                vm=vm,
                status="running",
                desktop_credentials=creds,
                dm_blocked=False,
            )
        )
        assert "secretpw-xyz" not in start_with_secret_dm_ok.content

        # Queued start DM with preserved password omits secret value and notes unchanged password
        queued_preserved_dm = render_queued_started_dm(
            vm, "alice", desktop_creds=preserved_creds
        )
        assert f"{vm.ip}:3389" in queued_preserved_dm.content
        assert "変更なし" in queued_preserved_dm.content
        assert "一時パスワード" not in queued_preserved_dm.content

        # Queued create DM with issued password renders the password
        queued_issued_dm = render_queued_started_dm(vm, "alice", desktop_creds=creds)
        assert "secretpw-xyz" in queued_issued_dm.content

    def test_alerts_suppress_mentions_and_truncate_oversized_error_text(
        self, clock: FakeClock
    ):
        vm = _sample_vm(clock)
        pl_res = GpuPowerLimitCheckResult(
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
            config_tampered=True,
        )
        pl_alert = render_gpu_power_limit_reset_alert(
            vm, "alice", pl_res, env_tag="[test]"
        )
        assert pl_alert.ephemeral is False
        assert pl_alert.suppress_mentions is True
        assert "450" in pl_alert.content and "300" in pl_alert.content
        assert pl_alert.content.endswith("[test]")

        pl_fail = render_gpu_power_limit_check_failed_alert(
            vm, "alice", "@everyone " + ("x" * 2500), env_tag="[test]"
        )
        assert pl_fail.suppress_mentions is True
        assert len(pl_fail.content) < 2000

        reboot_dm = render_node_reboot_restarted_dm(vm, env_tag="[test]")
        assert reboot_dm.ephemeral is False
        assert vm.name in reboot_dm.content
        assert str(vm.node) in reboot_dm.content
        assert vm.ip in reboot_dm.content
        assert reboot_dm.content.endswith("[test]")

        reboot_fail = render_admin_vm_auto_restart_failed(
            vm, "alice", "@everyone " + ("e" * 2500), env_tag="[test]"
        )
        assert reboot_fail.ephemeral is False
        assert reboot_fail.suppress_mentions is True
        assert vm.name in reboot_fail.content
        assert "alice" in reboot_fail.content
        assert len(reboot_fail.content) < 2000
        assert reboot_fail.content.endswith("[test]")

        conf = render_confirm_prompt("確認", "続行？", "ok", "cancel", env_tag="[dev]")
        assert conf.ephemeral is True and (conf.embeds[0].footer or "") == "[dev]"
        assert render_error("boom", env_tag="[test]").content == "❌ boom [test]"
        assert render_error("boom", env_tag="").content == "❌ boom"


class TestRenderReadmePages:
    def test_strips_mermaid_keeps_code_fences_balanced_and_respects_discord_limit(self):
        sample = (
            "# Title\n\n"
            "Intro paragraph.\n\n"
            "```mermaid\nflowchart LR\n  A --> B\n```\n\n"
            "## Section 1\n\n"
            + ("A" * 1200)
            + "\n\n## Section 2\n\n"
            + "```bash\n"
            + "\n".join(f"echo line-{i:03d}" for i in range(150))
            + "\n```\n"
        )
        pages = render_readme_pages(sample, env_tag="[test]")
        assert len(pages) >= 2
        for page in pages:
            assert page.ephemeral is False
            assert page.suppress_mentions is True
            assert len(page.content) <= 2000
            assert "```mermaid" not in page.content
            assert page.content.count("```") % 2 == 0
        assert pages[-1].content.endswith("[test]")
        assert render_readme_pages("   \n\n") == ()

    def test_real_docs_render_within_discord_limits(self):
        repo_root = Path(__file__).resolve().parents[2]

        readme_pages = render_readme_pages(
            (repo_root / "docs" / "discord-readme.md").read_text(encoding="utf-8")
        )
        assert len(readme_pages) == 1
        assert 0 < len(readme_pages[0].content) <= README_MAX_MESSAGE_LEN

        guide_pages = render_readme_pages(
            (repo_root / "docs" / "user-guide.md").read_text(encoding="utf-8")
        )
        assert len(guide_pages) >= 1
        assert all(0 < len(p.content) <= README_MAX_MESSAGE_LEN for p in guide_pages)
        assert all("```mermaid" not in p.content for p in guide_pages)


class TestRenderGitSyncAdmin:
    def test_distinguishes_initial_sync_and_sha_advance_with_diffs(self):
        advanced = render_git_sync_admin(
            branch="main",
            old_sha="1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            new_sha="2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            commit_subject="feat(notify): add main sync message",
            sync_result=SyncMachinesResult(
                added=("gpu-03",),
                updated=("gpu-01",),
                retiring=("gpu-02",),
                alerts_synced=True,
            ),
            readme_sync=ReadmeSyncResult(
                pages_synced=1, reposted=0, edited=1, unchanged=0, deleted=0
            ),
            ci_passed=False,
            env_tag="[test]",
        )
        assert "`1111111` → `2222222`" in advanced.content
        assert "gpu-03" in advanced.content and "gpu-02" in advanced.content
        assert "Prometheus アラートルール" in advanced.content
        assert "#readme" in advanced.content
        assert "CI: 未完了/失敗" in advanced.content
        assert advanced.content.endswith("[test]")

        initial = render_git_sync_admin(
            branch="main",
            old_sha=None,
            new_sha="abcdef1234567890",
            commit_subject="chore: initial",
            sync_result=SyncMachinesResult(),
            readme_sync=ReadmeSyncResult(
                pages_synced=1, reposted=0, edited=0, unchanged=1, deleted=0
            ),
            ci_passed=True,
        )
        assert "`abcdef1`" in initial.content
        assert "→" not in initial.content
        assert "CI: 通過済み" in initial.content
        assert "Prometheus アラートルール" not in initial.content
        assert "#readme" not in initial.content


class TestRenderTemplateRebuildResult:
    def test_renders_success_with_gc_details_and_failure_preserving_existing(self):
        node = make_node("gpu-01")
        ok_msg = render_template_rebuild_result(
            RebuildNodeTemplatesResult(
                node=node,
                revision="2026-12-24T19:00:00+00:00",
                active_vmids={"default:nvidia": 9020, "desktop:nvidia": 9021},
                built_templates=(
                    BuiltTemplateInfo(
                        9020, "tpl-debian-default-nvidia-20261224", "default", "nvidia"
                    ),
                    BuiltTemplateInfo(
                        9021, "tpl-debian-desktop-nvidia-20261224", "desktop", "nvidia"
                    ),
                ),
                removed_vmids=(9002,),
                retained_vmids=(9001,),
                cleanup_error=None,
            ),
            env_tag="[test]",
        )
        assert ok_msg.ephemeral is False
        assert "gpu-01" in ok_msg.content
        assert "9020" in ok_msg.content and "9021" in ok_msg.content
        assert "9002" in ok_msg.content
        assert "9001" in ok_msg.content
        assert ok_msg.content.endswith("[test]")

        fail_msg = render_template_rebuild_result(
            RebuildNodeTemplatesResult(
                node=node,
                revision="2026-12-24T19:00:00+00:00",
                error="virt-customize failed",
            ),
            env_tag="[dev]",
        )
        assert "gpu-01" in fail_msg.content
        assert "virt-customize failed" in fail_msg.content
        assert "既存テンプレート" in fail_msg.content
        assert fail_msg.content.endswith("[dev]")


class TestRenderRenameVm:
    @pytest.mark.parametrize("env_tag", ["", "[test]"])
    def test_renders_ephemeral_rename_reply(self, clock: FakeClock, env_tag: str):
        vm = _sample_vm(clock, name="alice-exp2", state="running")
        msg = render_rename_vm_reply(
            RenameVmResult(vm=vm, old_name="alice-1", new_name="alice-exp2"),
            env_tag=env_tag,
        )
        assert msg.ephemeral is True
        assert "`alice-1`" in msg.content
        assert "`alice-exp2`" in msg.content
        assert vm.ip in msg.content
        assert vm.state in msg.content
        if env_tag:
            assert msg.content.endswith(env_tag)
        else:
            assert "[test]" not in msg.content


class TestRenderRestartVm:
    @pytest.mark.parametrize("env_tag", ["", "[test]"])
    def test_renders_ephemeral_restart_reply_and_dm_fallbacks(
        self, clock: FakeClock, env_tag: str
    ):
        vm = _sample_vm(clock, name="alice-1", state="running")
        msg = render_restart_vm_reply(RestartVmResult(vm=vm), env_tag=env_tag)
        assert msg.ephemeral is True
        assert "`alice-1`" in msg.content
        assert vm.ip in msg.content
        assert "JST" in msg.content
        if env_tag:
            assert msg.content.endswith(env_tag)
        else:
            assert "[test]" not in msg.content

        # Preserved password on restart renders connection info without secrets
        preserved_creds = DesktopCredentials(
            username="alice",
            ip=vm.ip,
            password="",
        )
        msg_preserved = render_restart_vm_reply(
            RestartVmResult(
                vm=vm, desktop_credentials=preserved_creds, dm_blocked=False
            ),
            env_tag=env_tag,
        )
        assert f"{vm.ip}:3389" in msg_preserved.content
        assert "変更なし" in msg_preserved.content
        assert "/desktop alice-1" in msg_preserved.content
        assert "DM を送信できませんでした" not in msg_preserved.content

        # Owner DM blocked with desktop credentials -> includes fallback credentials
        creds = DesktopCredentials(
            username="alice",
            ip=vm.ip,
            password="tmp-password-123",
        )
        msg_owner_blocked = render_restart_vm_reply(
            RestartVmResult(vm=vm, desktop_credentials=creds, dm_blocked=True),
            env_tag=env_tag,
        )
        assert "tmp-password-123" in msg_owner_blocked.content

        # Admin proxy DM blocked (credentials omitted) -> warns without leaking password
        msg_proxy_blocked = render_restart_vm_reply(
            RestartVmResult(vm=vm, desktop_credentials=None, dm_blocked=True),
            env_tag=env_tag,
        )
        assert "/desktop" in msg_proxy_blocked.content

        act = render_activity_vm_restarted(vm, "alice", env_tag="[test]")
        assert act.ephemeral is False
        assert act.suppress_mentions is True
        assert "`alice-1`" in act.content
        assert "@alice" in act.content

        adm = render_admin_vm_restarted_by_admin(
            "alice-1", "alice", "ops", env_tag="[test]"
        )
        assert adm.ephemeral is False
        assert "`ops`" in adm.content and "`alice-1`" in adm.content


class TestRenderUserCommandErrorAlert:
    @pytest.mark.parametrize(
        ("is_system_error", "expected_icon"),
        [(False, "⚠️"), (True, "🚨")],
    )
    def test_renders_severity_actor_args_and_env_tag(
        self, is_system_error: bool, expected_icon: str
    ):
        msg = render_user_command_error_alert(
            command="/request",
            actor_name="alice",
            actor_discord_id="11",
            error_type="ExternalServiceError" if is_system_error else "ValidationError",
            error_message="Proxmox API returned 500\nwith `backticks`",
            is_system_error=is_system_error,
            arguments={"flavor": "4090-1", "key": "<redacted>"},
            env_tag="[test]",
        )
        assert msg.ephemeral is False
        assert msg.suppress_mentions is True
        assert msg.content.startswith(expected_icon)
        assert "`/request`" in msg.content
        assert "`@alice`" in msg.content
        assert "`11`" in msg.content
        assert "flavor=4090-1" in msg.content
        assert "key=<redacted>" in msg.content
        assert "Proxmox API returned 500 with 'backticks'" in msg.content
        assert msg.content.endswith("[test]")

    def test_omits_empty_arguments_and_truncates_oversized_error(self):
        msg = render_user_command_error_alert(
            command="/start",
            actor_name="alice",
            actor_discord_id="11",
            error_type="RuntimeError",
            error_message="@everyone " + ("x" * 2500),
            is_system_error=True,
            arguments=None,
            env_tag="[dev]",
        )
        assert msg.ephemeral is False
        assert msg.suppress_mentions is True
        assert "- 引数:" not in msg.content
        assert len(msg.content) < 2000
        assert msg.content.endswith("[dev]")


class TestRenderTailscaleInvitePendingAlert:
    def test_renders_command_user_email_guidance_and_env_tag(self):
        msg = render_tailscale_invite_pending_alert(
            command="/request",
            username="alice",
            discord_id="11",
            ts_email="alice@example.com",
            env_tag="[test]",
        )
        assert msg.ephemeral is False
        assert msg.suppress_mentions is True
        assert msg.content.startswith("⚠️")
        assert "`/request`" in msg.content
        assert "`@alice`" in msg.content
        assert "<@11>" in msg.content
        assert "`11`" in msg.content
        assert "`alice@example.com`" in msg.content
        assert "Invite external users" in msg.content
        assert msg.content.endswith("[test]")

    def test_sanitizes_control_chars_and_truncates_oversized_fields(self):
        msg = render_tailscale_invite_pending_alert(
            command="/request\n`injected`",
            username="alice`" + ("x" * 200),
            discord_id="11\n22",
            ts_email="alice@example.com\n`bad`",
            env_tag="[dev]",
        )
        assert msg.ephemeral is False
        assert msg.suppress_mentions is True
        assert "injected" in msg.content
        assert "`/request 'injected'`" in msg.content
        assert len(msg.content) < 2000
        assert msg.content.endswith("[dev]")


class TestRenderAdminUserRegistered:
    def test_mentions_invite_link_for_non_email_idp_login(self):
        user = User(
            1,
            "11",
            "myxyy",
            20001,
            "myxyy@github",
            False,
            datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
        )
        msg = render_admin_user_registered(
            user, manual_invite_required=True, env_tag="[test]"
        )
        assert msg.ephemeral is False
        assert "`myxyy@github`" in msg.content
        assert "Invite external users" in msg.content
        assert "招待リンク" in msg.content
        assert msg.content.endswith("[test]")

    def test_standard_email_manual_invite_notice(self):
        user = User(
            1,
            "11",
            "alice",
            20001,
            "alice@example.com",
            False,
            datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
        )
        msg = render_admin_user_registered(
            user, manual_invite_required=True, env_tag="[test]"
        )
        assert "`alice@example.com`" in msg.content
        assert "Invite external users" in msg.content
        assert "招待リンク" not in msg.content


class TestNodeRebootRender:
    def test_reboot_reply_activity_admin_and_owner_dm(self):
        node = make_node(name="pve-4060-dual", state="active")
        res_with_vms = RebootNodeResult(
            node=node,
            running_vms=("alice-1", "bob-1"),
            notified_users=("alice", "bob"),
        )
        reply = render_reboot_node_reply(res_with_vms, env_tag="[test]")
        assert reply.ephemeral is True
        assert "`pve-4060-dual`" in reply.content
        assert "`alice-1`" in reply.content and "`bob-1`" in reply.content
        assert "自動再起動" in reply.content
        assert reply.content.endswith("[test]")

        res_idle = RebootNodeResult(node=node)
        reply_idle = render_reboot_node_reply(res_idle, env_tag="[test]")
        assert reply_idle.ephemeral is True
        assert "`pve-4060-dual`" in reply_idle.content
        assert "稼働中 VM" not in reply_idle.content

        mnt_node = make_node(name="pve-4060-dual", state="active", maintenance=True)
        reply_mnt = render_reboot_node_reply(
            RebootNodeResult(node=mnt_node, running_vms=("alice-1",)),
            env_tag="[test]",
        )
        assert "メンテナンス" in reply_mnt.content

        act = render_activity_node_reboot(
            "pve-4060-dual", "boss", ("alice-1",), env_tag="[test]"
        )
        assert act.ephemeral is False
        assert act.suppress_mentions is True
        assert "pve-4060-dual" in act.content
        assert "@boss" in act.content
        assert "alice-1" in act.content
        assert act.content.endswith("[test]")

        adm = render_admin_node_reboot(
            "pve-4060-dual", "boss", ("alice-1",), env_tag="[test]"
        )
        assert adm.ephemeral is False
        assert "boss" in adm.content
        assert "pve-4060-dual" in adm.content
        assert "alice-1" in adm.content
        assert adm.content.endswith("[test]")

        dm = render_node_rebooting_dm(
            "pve-4060-dual", ("alice-1",), maintenance=False, env_tag="[test]"
        )
        assert dm.ephemeral is False
        assert "pve-4060-dual" in dm.content
        assert "alice-1" in dm.content
        assert "自動再起動" in dm.content
        assert dm.content.endswith("[test]")

        dm_mnt = render_node_rebooting_dm(
            "pve-4060-dual", ("alice-1",), maintenance=True, env_tag="[test]"
        )
        assert "メンテナンス" in dm_mnt.content


class TestCustomResourcesAndChangeRender:
    def test_change_reply_activity_and_cpu_only_status_formatting(
        self, clock: FakeClock
    ):
        now = clock.now()
        vm_custom = Vm(
            id=1,
            name="alice-train",
            user_id=1,
            node="pve-3070",
            vmid=100,
            ip="192.168.249.10",
            flavor="3070-8",
            vcpus=16,
            ram_gb=26,
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(hours=3),
            expiring_notified=False,
            created_at=now,
        )
        res_run = ChangeVmResult(
            vm=vm_custom,
            old_flavor="3070-8",
            old_vcpus=None,
            old_ram_gb=None,
            effective_vcpus=16,
            effective_ram_gb=26,
            restarted=True,
        )
        reply = render_change_vm_reply(res_run, env_tag="[test]")
        assert reply.ephemeral is True
        assert "alice-train" in reply.content
        assert "16c/26GB" in reply.content
        assert "再起動" in reply.content
        assert reply.content.endswith("[test]")

        act = render_activity_vm_changed(
            vm_custom,
            "alice",
            "3070-8",
            "3070-8 (16c/26GB)",
            restarted=True,
            env_tag="[test]",
        )
        assert act.ephemeral is False
        assert act.suppress_mentions is True
        assert "@alice" in act.content
        assert "3070-8 (16c/26GB)" in act.content

        vm_cpu = Vm(
            id=2,
            name="bob-prep",
            user_id=2,
            node="pve-3070",
            vmid=101,
            ip="192.168.249.11",
            flavor="cpu-8",
            vcpus=12,
            ram_gb=16,
            image="default",
            state="running",
            assigned_gpus=(),
            requested_duration_s=3600,
            queued_at=None,
            started_at=now,
            expires_at=now + timedelta(hours=2),
            expiring_notified=False,
            created_at=now,
        )
        mine_msg = render_status_list(
            StatusListResult(
                mode="mine",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                my_vms=(VmStatusEntry(vm=vm_cpu, owner_username="bob"),),
                vm_limit=5,
            )
        )
        desc = mine_msg.embeds[0].description or ""
        assert "cpu-8 (12c/16GB)" in desc
        assert "CPUのみ" in desc


class TestCpuLabelAndRequestedNodeRender:
    @pytest.mark.parametrize(
        ("raw_model", "expected"),
        [
            ("AMD Ryzen 7 8700G w/ Radeon 780M Graphics", "Ryzen 7 8700G"),
            ("AMD Ryzen 9 7950X 16-Core Processor", "Ryzen 9 7950X"),
            ("AMD EPYC 7763 64-Core Processor", "EPYC 7763"),
            ("Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz", "Xeon E5-2680 v4"),
            ("13th Gen Intel(R) Core(TM) i9-13900K", "Core i9-13900K"),
            ("Intel(R) Core(TM) Ultra 9 285K", "Core Ultra 9 285K"),
            ("Custom ARM Neoverse N2", "Custom ARM Neoverse N2"),
        ],
    )
    def test_format_cpu_model_short(self, raw_model: str, expected: str):
        assert format_cpu_model_short(raw_model) == expected

    def test_resolve_cpu_label_precedence_and_status_render(self, clock: FakeClock):
        from dataclasses import replace

        from mlgate_core.types import (
            NodeHostMetrics,
            NodeStatusEntry,
            RequestVmResult,
            SelectMenuSpec,
            StatusDetailResult,
            User,
        )
        from tests.mlgate_core.conftest import make_node

        now = clock.now()
        base = make_node("pve-5070ti", gpus={"rtx-5070ti": 1}, cpu_cores=16, ram_gb=48)
        assert base.inventory is not None
        auto_node = replace(
            base,
            inventory=replace(
                base.inventory,
                cpu_model="AMD Ryzen 7 8700G w/ Radeon 780M Graphics",
            ),
        )
        assert resolve_node_cpu_label(auto_node) == "Ryzen 7 8700G"
        assert format_node_display_label(auto_node) == "pve-5070ti (Ryzen 7 8700G)"

        override_node = replace(auto_node, cpu_label="8700G-custom")
        assert resolve_node_cpu_label(override_node) == "8700G-custom"
        assert format_node_display_label(override_node) == "pve-5070ti (8700G-custom)"

        no_cpu_node = make_node("pve-plain", gpus={"rtx-4060": 1})
        assert resolve_node_cpu_label(no_cpu_node) is None
        assert format_node_display_label(no_cpu_node) == "pve-plain"

        entry = NodeStatusEntry(
            node=auto_node,
            metrics=NodeHostMetrics(
                node="pve-5070ti",
                up=True,
                down_since_seconds=None,
                load1=0.5,
                cpu_cores=16,
                mem_used_bytes=8 * (1024**3),
                mem_total_bytes=48 * (1024**3),
            ),
            visual_status="free",
            running_vms=(),
            stopped_count=0,
            queued_start_count=0,
            free_gpus={"rtx-5070ti": 1},
            total_gpus={"rtx-5070ti": 1},
            free_vcpus=16,
            max_vcpus=16,
            free_ram_gb=44,
            max_ram_gb=44,
        )
        board = render_status_board_page([entry], now)
        assert "Ryzen 7 8700G" in (board.embeds[0].description or "")
        select_comp = board.components[1].components[0]
        assert isinstance(select_comp, SelectMenuSpec)
        assert "Ryzen 7 8700G" in (select_comp.options[0].description or "")

        detail = render_status_detail(
            StatusDetailResult(
                node=auto_node,
                metrics=entry.metrics,
                visual_status="free",
                running_vms=(),
                stopped_vms=(),
                start_queued_vms=(),
                free_gpus={"rtx-5070ti": 1},
                total_gpus={"rtx-5070ti": 1},
                used_vcpus=0,
                total_vcpus=16,
                used_ram_gb=0,
                total_ram_gb=48,
                collected_at=now,
                free_vcpus=16,
                max_vcpus=16,
                free_ram_gb=44,
                max_ram_gb=44,
            )
        )
        detail_text = "\n".join(f.value for f in detail.embeds[0].fields)
        assert "AMD Ryzen 7 8700G w/ Radeon 780M Graphics" in detail_text

        # Requested node in create_queued reply, activity, and /status mine
        user = User(
            id=1,
            discord_id="1001",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        queued_vm = Vm(
            id=5,
            name="alice-cpu",
            user_id=1,
            node=None,
            vmid=None,
            ip="192.168.249.55",
            flavor="cpu-8",
            image="default",
            state="create_queued",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=now,
            started_at=None,
            expires_at=None,
            expiring_notified=False,
            created_at=now,
            requested_node="pve-5070ti",
        )
        req_msg = render_request_vm_reply(
            RequestVmResult(
                vm=queued_vm,
                user=user,
                status="create_queued",
                queue_position=1,
            )
        )
        assert "pve-5070ti" in req_msg.content

        act_msg = render_activity_vm_queued(queued_vm, "alice", "cpu-8", 1)
        assert "pve-5070ti" in act_msg.content

        mine_msg = render_status_list(
            StatusListResult(
                mode="mine",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                my_vms=(
                    VmStatusEntry(
                        vm=queued_vm, owner_username="alice", queue_position=1
                    ),
                ),
                vm_limit=5,
            )
        )
        assert "pve-5070ti" in (mine_msg.embeds[0].description or "")
