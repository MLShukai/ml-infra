"""Snapshot tests for pure ``mlgate_core.render`` functions."""

from datetime import timedelta
from pathlib import Path

import pytest

from mlgate_core.render import (
    README_MAX_MESSAGE_LEN,
    VISUAL_STATUS_ICON,
    render_activity_maintenance,
    render_activity_node_published,
    render_activity_vm_destroyed,
    render_activity_vm_expired,
    render_activity_vm_extended,
    render_activity_vm_poweroff,
    render_activity_vm_queued,
    render_activity_vm_started,
    render_activity_vm_stopped,
    render_activity_vms_stopped_for_delete,
    render_add_keys_reply,
    render_admin_config_changed,
    render_admin_delete_scheduled,
    render_admin_maintenance,
    render_admin_pve_install_locked,
    render_admin_pve_install_served,
    render_admin_queue_dispatch_failed,
    render_admin_startup,
    render_admin_unknown_pve_install,
    render_admin_user_purged,
    render_admin_user_registered,
    render_admin_user_restored,
    render_admin_vm_destroyed_by_admin,
    render_admin_vm_missing,
    render_admin_vm_stopped_by_admin,
    render_backup_failed_alert,
    render_clone_vm_reply,
    render_config_list_reply,
    render_config_reset_reply,
    render_config_set_reply,
    render_confirm_prompt,
    render_delete_user_reply,
    render_desktop_credentials_dm,
    render_desktop_reply,
    render_destroy_vm_reply,
    render_dm_blocked_fallback,
    render_error,
    render_expired_dm,
    render_expiring_dm,
    render_extend_vm_reply,
    render_git_sync_admin,
    render_gpu_power_limit_check_failed_alert,
    render_gpu_power_limit_reset_alert,
    render_gpu_power_limit_reset_dm,
    render_list_keys_reply,
    render_maintenance_reply,
    render_node_sync_admin,
    render_onboard_result,
    render_poweroff_dm,
    render_queued_started_dm,
    render_readme_pages,
    render_register_reply,
    render_remove_key_reply,
    render_request_vm_reply,
    render_restore_user_reply,
    render_retire_completed,
    render_retire_notice_dm,
    render_self_updated,
    render_shutdown_vm_reply,
    render_start_vm_reply,
    render_status_board_page,
    render_status_detail,
    render_status_list,
    render_user_guide_dm,
)
from mlgate_core.types import (
    AddKeysResult,
    BackupResult,
    CloneVmResult,
    ConfigListResult,
    ConfigResetResult,
    ConfigSetResult,
    DeleteUserResult,
    DesktopCredentials,
    DesktopInfoResult,
    DestroyVmResult,
    ExtendVmResult,
    GpuMetric,
    GpuPowerLimitCheckResult,
    GpuPowerLimitEntry,
    KeyLineResult,
    ListKeysResult,
    MaintenanceResult,
    NodeHostMetrics,
    NodeStatusEntry,
    NodeStorageMetric,
    OnboardNodeResult,
    PurgedUserSummary,
    PveInstallDisk,
    PveInstallProbe,
    QueueSummaryEntry,
    ReadmeSyncResult,
    RegisterResult,
    RemoveKeyResult,
    RequestVmResult,
    ResolvedSetting,
    RestoreUserResult,
    RetireNodeResult,
    SelectMenuSpec,
    ShutdownVmResult,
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


class TestRenderStatusSnapshots:
    @pytest.mark.parametrize("env_tag", ["[dev]", "[test]", ""])
    def test_status_board_and_list_with_set_frame_and_refresh_button(
        self, clock: FakeClock, env_tag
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
            ),
            NodeStatusEntry(
                node=make_node("gpu-maint", maintenance=True),
                metrics=NodeHostMetrics("gpu-maint", True, None, 32, 0.1, 4, 128),
                visual_status="maintenance",
                free_gpus={"rtx4090": 2},
                total_gpus={"rtx4090": 2},
            ),
            NodeStatusEntry(
                node=make_node("gpu-down"),
                metrics=NodeHostMetrics("gpu-down", False, 720, 0, 0.0, 0, 0),
                visual_status="down",
                free_gpus={"rtx4090": 2},
                total_gpus={"rtx4090": 2},
            ),
            NodeStatusEntry(
                node=make_node("gpu-full"),
                metrics=NodeHostMetrics("gpu-full", True, None, 32, 2.0, 64, 128),
                visual_status="full",
                free_gpus={"rtx4090": 0},
                total_gpus={"rtx4090": 2},
            ),
        ]
        queue_items = (QueueSummaryEntry("rtx4090", "bob", "4090-2"),)

        board = render_status_board_page(
            entries,
            now,
            queue_items=queue_items,
            available_flavors=("radeon-set",),
            page=0,
            total_pages=1,
            env_tag=env_tag,
        )
        assert board.ephemeral is False
        assert board.suppress_mentions is True
        desc = board.embeds[0].description or ""
        assert f"{VISUAL_STATUS_ICON['partial']} **gpu-01**" in desc
        assert "(セット枠)" in desc
        assert "12分前から応答なし" in desc
        assert "予約待ち: rtx4090 (1件: @bob 4090-2)" in desc
        if env_tag:
            assert (board.embeds[0].footer or "").endswith(env_tag)

        list_msg = render_status_list(
            StatusListResult(
                mode="cluster",
                entries=tuple(entries),
                collected_at=now,
                tailnet="test.example.ts.net",
                queue_items=queue_items,
                available_flavors=("radeon-set",),
                page=0,
                total_pages=2,
            ),
            env_tag=env_tag,
        )
        assert list_msg.ephemeral is True
        assert list_msg.components[0].components[0].label == "更新"  # type: ignore[union-attr]
        assert list_msg.components[0].components[0].custom_id == "status:refresh:all:0"
        assert "(セット枠)" in (list_msg.embeds[0].description or "")
        sel = list_msg.components[1].components[0]
        assert isinstance(sel, SelectMenuSpec) and sel.custom_id == "status:select"

        mine_msg = render_status_list(
            StatusListResult(
                mode="mine",
                entries=(),
                collected_at=now,
                tailnet="test.example.ts.net",
                my_vms=(vm_entry,),
                vm_limit=5,
            ),
            env_tag=env_tag,
        )
        assert mine_msg.components[0].components[0].label == "更新"  # type: ignore[union-attr]
        assert mine_msg.components[0].components[0].custom_id == "status:refresh:mine:0"

    def test_status_detail_snapshot(self, clock: FakeClock):
        now = clock.now()
        n = make_node("gpu-01", gpus={"rtx4090": 2})
        vm = _sample_vm(clock)
        detail = render_status_detail(
            StatusDetailResult(
                node=n,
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
            ),
            env_tag="[dev]",
        )
        assert detail.ephemeral is True
        assert detail.components[0].components[0].custom_id == "status:detail:gpu-01"
        assert any(f.name == "GPU 割り当て" for f in detail.embeds[0].fields)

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
        assert "合計:" in mine_desc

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
        assert "alice-1" in users_desc
        assert "local-zfs" in users_desc
        btn_ids = [c.custom_id for c in users_msg.components[0].components]  # type: ignore[union-attr]
        assert "status:refresh:users:0" in btn_ids
        assert "status:page:users:1" in btn_ids


class TestRenderAllUseCaseRepliesAndChannels:
    def test_activity_messages_always_suppress_mentions(self, clock: FakeClock):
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

    def test_users_keys_vm_admin_config_and_dm_renderers(self, clock: FakeClock):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)
        vm = _sample_vm(clock)
        creds = DesktopCredentials("alice", vm.ip, 3389, 47989, 47990, "secretpw")
        key = SshKey(1, 1, "ssh-ed25519 AAAAC3", "pc", "SHA256:abc", now)

        reg_msg = render_register_reply(
            RegisterResult(
                False, user, (KeyLineResult(1, True, "SHA256:abc", "pc"),), False
            ),
            env_tag="[test]",
        )
        assert reg_msg.ephemeral is True and "テスト用の DM" in reg_msg.content
        reg_member_msg = render_register_reply(
            RegisterResult(
                False,
                user,
                (KeyLineResult(1, True, "SHA256:abc", "pc"),),
                True,
                ts_already_member=True,
            ),
        )
        assert "参加済み" in reg_member_msg.content
        reg_manual_msg = render_register_reply(
            RegisterResult(
                False,
                user,
                (KeyLineResult(1, True, "SHA256:abc", "pc"),),
                True,
                ts_manual_invite_required=True,
            ),
        )
        assert "管理者" in reg_manual_msg.content
        assert "[test]" in render_admin_user_registered(user, env_tag="[test]").content
        assert (
            "Invite external users"
            in render_admin_user_registered(user, manual_invite_required=True).content
        )
        assert (
            "削除予定"
            in render_delete_user_reply(
                DeleteUserResult(user, now, ("alice-1",), ("alice-2",)),
                env_tag="[test]",
            ).content
        )
        assert "削除予定" in render_admin_delete_scheduled(user, now).content
        assert "復元" in render_restore_user_reply(RestoreUserResult(user)).content
        assert "復元" in render_admin_user_restored(user).content
        assert (
            "本削除"
            in render_admin_user_purged(
                PurgedUserSummary(user, ("alice-1",), ())
            ).content
        )
        assert (
            "追加結果"
            in render_add_keys_reply(
                AddKeysResult(user, (KeyLineResult(1, True, "SHA256:abc", "pc"),), 1)
            ).content
        )
        assert (
            "削除しました"
            in render_remove_key_reply(RemoveKeyResult(user, key)).content
        )
        assert (
            "登録済み" in render_list_keys_reply(ListKeysResult(user, (key,))).content
        )

        req_msg = render_request_vm_reply(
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
        assert "https://guide.example" in req_msg.content
        assert "secretpw" in req_msg.content
        assert req_msg.content.endswith("[dev]")
        assert (
            "停止し"
            in render_shutdown_vm_reply(ShutdownVmResult(vm, "running")).content
        )
        assert (
            "起動しました"
            in render_start_vm_reply(
                StartVmResult(vm, "running", flavor_changed=True)
            ).content
        )
        assert (
            "延長しました"
            in render_extend_vm_reply(
                ExtendVmResult(vm, now, now + timedelta(hours=2))
            ).content
        )
        assert "複製しました" in render_clone_vm_reply(CloneVmResult(vm, vm)).content
        assert (
            "完全に破棄"
            in render_destroy_vm_reply(DestroyVmResult(vm, "running", vm.ip)).content
        )
        assert (
            "secretpw"
            in render_desktop_reply(
                DesktopInfoResult(vm, creds, dm_blocked=True)
            ).content
        )

        # DMs and fallback
        assert "guide" in render_user_guide_dm("https://guide.example").content
        assert "secretpw" in render_desktop_credentials_dm(vm.name, creds).content
        assert (
            "起動しました"
            in render_queued_started_dm(vm, "alice", desktop_creds=creds).content
        )
        assert "/extend" in render_expiring_dm(vm, has_queue=False).content
        assert "予約待ち" in render_expiring_dm(vm, has_queue=True).content
        assert "期限が切れた" in render_expired_dm(vm).content
        assert "poweroff" in render_poweroff_dm(vm).content
        assert "取り外し" in render_retire_notice_dm("gpu-01").content
        fb = render_dm_blocked_fallback("12345", env_tag="[test]")
        assert "<@12345>" in fb.content and "/status mine" in fb.content
        assert "secretpw" not in fb.content

        # Admin, pve-install, nodes, config, backup, confirm, error
        node = make_node("gpu-01")
        assert (
            "停止"
            in render_admin_vm_stopped_by_admin("alice-1", "alice", "gop").content
        )
        assert (
            "破棄"
            in render_admin_vm_destroyed_by_admin("alice-1", "alice", "gop").content
        )
        assert "missing" in render_admin_vm_missing(vm).content
        assert "ロールバック" in render_admin_queue_dispatch_failed(vm, "err").content
        assert (
            "200" in render_admin_pve_install_served(node, "aa:bb:cc:dd:ee:01").content
        )
        assert (
            "403" in render_admin_pve_install_locked(node, "aa:bb:cc:dd:ee:01").content
        )
        assert (
            "404"
            in render_admin_unknown_pve_install(
                PveInstallProbe(
                    macs=("aa:bb:cc:dd:ee:ff",),
                    dmi_manufacturer="Dell",
                    dmi_product="R750",
                    disks=(PveInstallDisk("/dev/nvme0n1", "NVMe", 1024**4),),
                )
            ).content
        )
        assert (
            "新規ノード"
            in render_node_sync_admin(
                SyncMachinesResult(added=("gpu-01",), alerts_synced=True)
            ).content
        )
        assert (
            "完了"
            in render_onboard_result(
                OnboardNodeResult(node, ("1_token", "2_storage"))
            ).content
        )
        assert (
            "retired"
            in render_retire_completed(RetireNodeResult(node, True, False)).content
        )
        assert (
            "メンテナンス"
            in render_maintenance_reply(MaintenanceResult(node, True)).content
        )
        assert "メンテナンス" in render_admin_maintenance("gpu-01", True, "gop").content
        assert (
            "設定一覧"
            in render_config_list_reply(
                ConfigListResult(
                    "*",
                    (ResolvedSetting("vm.max_per_user", "5", "5", "default"),),
                )
            ).content
        )
        assert (
            "変更しました"
            in render_config_set_reply(
                ConfigSetResult("vm.max_per_user", "*", "5", "8")
            ).content
        )
        assert (
            "解除しました"
            in render_config_reset_reply(
                ConfigResetResult("vm.max_per_user", "*", "8", "5")
            ).content
        )
        assert (
            "設定変更"
            in render_admin_config_changed(
                "vm.max_per_user", "*", "5", "8", "gop"
            ).content
        )
        assert (
            "バックアップ失敗"
            in render_backup_failed_alert(
                BackupResult(local_ok=False, remote_ok=True, local_error="disk full")
            ).content
        )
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
        assert "alice-1" in pl_alert.content
        assert "450" in pl_alert.content and "300" in pl_alert.content
        assert "設定ファイル" in pl_alert.content
        assert pl_alert.content.endswith("[test]")

        pl_dm = render_gpu_power_limit_reset_dm(vm, pl_res, env_tag="[test]")
        assert pl_dm.suppress_mentions is True
        assert "alice-1" in pl_dm.content and "300" in pl_dm.content

        pl_tamper_only_dm = render_gpu_power_limit_reset_dm(
            vm,
            GpuPowerLimitCheckResult(
                gpus=(
                    GpuPowerLimitEntry(0, "RTX 4090", 300, 300.0, 300.0, False, True),
                ),
                config_tampered=True,
            ),
            env_tag="[test]",
        )
        assert "設定ファイル" in pl_tamper_only_dm.content
        assert "/etc/mlgate/power-limit.json" in pl_tamper_only_dm.content

        pl_fail = render_gpu_power_limit_check_failed_alert(
            vm, "alice", "@everyone " + ("x" * 2500), env_tag="[test]"
        )
        assert pl_fail.suppress_mentions is True
        assert len(pl_fail.content) < 2000
        assert "alice-1" in pl_fail.content
        conf = render_confirm_prompt("確認", "続行？", "ok", "cancel", env_tag="[dev]")
        assert conf.ephemeral is True and (conf.embeds[0].footer or "") == "[dev]"
        assert "❌ boom [test]" == render_error("boom", env_tag="[test]").content


class TestRenderReadmePages:
    def test_strips_mermaid_blocks_and_respects_discord_limit(self):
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

    def test_renders_discord_readme_as_single_message_with_github_link(self):
        readme_path = Path(__file__).resolve().parents[2] / "docs" / "discord-readme.md"
        pages = render_readme_pages(readme_path.read_text(encoding="utf-8"))
        assert len(pages) == 1
        assert 0 < len(pages[0].content) <= README_MAX_MESSAGE_LEN
        assert (
            "https://github.com/MLShukai/ml-infra/blob/main/docs/user-guide.md"
            in pages[0].content
        )

    def test_renders_real_user_guide_within_discord_limits(self):
        guide_path = Path(__file__).resolve().parents[2] / "docs" / "user-guide.md"
        pages = render_readme_pages(guide_path.read_text(encoding="utf-8"))
        assert len(pages) >= 1
        assert all(0 < len(p.content) <= 2000 for p in pages)
        assert all(len(p.content) <= README_MAX_MESSAGE_LEN for p in pages)
        assert all("```mermaid" not in p.content for p in pages)
        assert render_readme_pages("   \n\n") == ()


class TestRenderGitSyncAndLifecycle:
    def test_render_git_sync_admin_tracks_sha_transition_diff_and_ci(self):
        msg = render_git_sync_admin(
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
        assert msg.ephemeral is False
        assert "git `main` に追従しました" in msg.content
        assert "`1111111` → `2222222`" in msg.content
        assert "feat(notify): add main sync message" in msg.content
        assert "新規ノード登録: gpu-03" in msg.content
        assert "定義更新: gpu-01" in msg.content
        assert "取り外し開始: gpu-02" in msg.content
        assert "Prometheus アラートルールを同期しました" in msg.content
        assert "#ml-readme" in msg.content
        assert "更新 1" in msg.content
        assert "CI: 未完了/失敗" in msg.content
        assert msg.content.endswith("[test]")

    def test_render_git_sync_admin_initial_sync_without_changes(self):
        msg = render_git_sync_admin(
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
        assert "git `main` を同期しました: `abcdef1`" in msg.content
        assert "CI: 通過済み" in msg.content
        assert "Prometheus アラートルール" not in msg.content
        assert "#ml-readme" not in msg.content

    def test_render_self_updated_with_and_without_old_sha(self):
        with_old = render_self_updated(
            "2222222bbbbbbbb", old_sha="1111111aaaaaaaa", env_tag="[dev]"
        )
        assert "`1111111` → `2222222`" in with_old.content
        assert with_old.content.endswith("[dev]")

        without_old = render_self_updated("2222222bbbbbbbb")
        assert "`2222222`" in without_old.content

    def test_render_admin_startup_includes_env_and_optional_commit_info(self):
        full = render_admin_startup(
            commit_sha="abcdef1234567890",
            branch="main",
            commit_subject="feat(bot): startup notify",
            env_name="prod",
        )
        assert full.ephemeral is False
        assert "ml-gate" in full.content
        assert "起動しました" in full.content
        assert "`prod`" in full.content
        assert "`abcdef1`" in full.content
        assert "`main`" in full.content
        assert "feat(bot): startup notify" in full.content

        minimal = render_admin_startup(env_name="dev", env_tag="[dev]")
        assert "起動しました" in minimal.content
        assert "`dev`" in minimal.content
        assert minimal.content.endswith("[dev]")
