"""Snapshot tests for pure ``mlgate_core.render`` functions."""

from datetime import timedelta

from mlgate_core.render import (
    VISUAL_STATUS_ICON,
    render_confirm_prompt,
    render_desktop_reply,
    render_package_approval_request,
    render_package_approval_resolved,
    render_register_reply,
    render_release_reply,
    render_request_reply,
    render_status_board_page,
    render_status_detail,
    render_status_list,
    render_tailscale_revoke_notice,
)
from mlgate_core.types import (
    DesktopControlResult,
    DesktopMachineOutcome,
    GpuMetric,
    KeyLineResult,
    MachineMetrics,
    MachineStatusEntry,
    PackageRecord,
    PackageStatusRecord,
    RegisterResult,
    ReleaseMachineOutcome,
    ReleaseMachinesResult,
    RequestMachineOutcome,
    RequestMachinesResult,
    SelectMenuSpec,
    StatusDetailResult,
    StatusListResult,
    User,
)
from tests.mlgate_core.conftest import FakeClock, make_machine


class TestRenderSnapshots:
    def test_status_board_icons_and_env_tag(self, clock: FakeClock):
        now = clock.now()
        entries = [
            MachineStatusEntry(
                machine=make_machine(
                    "gpu-b", tags=("nvidia", "multigpu"), sort_order=1
                ),
                metrics=MachineMetrics(
                    machine="gpu-b",
                    up=True,
                    tick_timestamp=now,
                    down_since_seconds=None,
                    cpu_cores=32,
                    load1=2.0,
                    mem_used_bytes=16 * 1024**3,
                    mem_total_bytes=64 * 1024**3,
                    disk_root_ratio=0.3,
                    disk_home_ratio=0.2,
                    nas_mounted=True,
                    maintenance=False,
                    holder="alice",
                    holder_expires=now + timedelta(hours=18),
                    queue=(("bob", 86400),),
                    last_holder=None,
                    leftovers=(),
                    logged_in_users=("alice",),
                    gpus=(
                        GpuMetric(
                            index=0,
                            name="RTX 4090",
                            utilization_ratio=0.92,
                            memory_used_bytes=80 * 1024**3,
                            memory_total_bytes=96 * 1024**3,
                            temperature_celsius=71.0,
                            power_watts=350.0,
                            user_memories=(("alice", "process", 80 * 1024**3),),
                        ),
                    ),
                ),
                visual_status="occupied",
            ),
            MachineStatusEntry(
                machine=make_machine("gpu-c", tags=("nvidia",), sort_order=2),
                metrics=MachineMetrics(
                    machine="gpu-c",
                    up=True,
                    tick_timestamp=now,
                    down_since_seconds=None,
                    cpu_cores=16,
                    load1=1.0,
                    mem_used_bytes=8 * 1024**3,
                    mem_total_bytes=32 * 1024**3,
                    disk_root_ratio=0.2,
                    disk_home_ratio=0.1,
                    nas_mounted=True,
                    maintenance=False,
                    holder=None,
                    holder_expires=None,
                    queue=(),
                    last_holder="bob",
                    leftovers=(("bob", "process"),),
                    logged_in_users=(),
                    gpus=(),
                ),
                visual_status="idle_leftover",
            ),
            MachineStatusEntry(
                machine=make_machine("gpu-a", tags=("nvidia",), sort_order=3),
                metrics=None,
                visual_status="idle",
            ),
            MachineStatusEntry(
                machine=make_machine("gpu-m", tags=("nvidia",), sort_order=4),
                metrics=None,
                visual_status="maintenance",
            ),
            MachineStatusEntry(
                machine=make_machine("gpu-d", tags=("nvidia",), sort_order=5),
                metrics=MachineMetrics(
                    machine="gpu-d",
                    up=False,
                    tick_timestamp=now - timedelta(minutes=12),
                    down_since_seconds=720,
                    cpu_cores=0,
                    load1=0.0,
                    mem_used_bytes=0,
                    mem_total_bytes=0,
                    disk_root_ratio=0.0,
                    disk_home_ratio=0.0,
                    nas_mounted=False,
                    maintenance=False,
                    holder=None,
                    holder_expires=None,
                    queue=(),
                    last_holder=None,
                    leftovers=(),
                    logged_in_users=(),
                    gpus=(),
                ),
                visual_status="down",
            ),
        ]

        msg = render_status_board_page(
            entries, now, page=0, total_pages=1, env_tag="[test]"
        )
        assert msg.ephemeral is False
        assert msg.suppress_mentions is True
        desc = msg.embeds[0].description or ""
        assert f"{VISUAL_STATUS_ICON['occupied']} **gpu-b**" in desc
        assert "@alice 残り18時間・予約1" in desc
        assert "GPU 92%・80/96GB" in desc
        assert f"{VISUAL_STATUS_ICON['idle_leftover']} **gpu-c**" in desc
        assert "@bob のジョブが動作中" in desc
        assert f"{VISUAL_STATUS_ICON['idle']} **gpu-a**" in desc
        assert f"{VISUAL_STATUS_ICON['maintenance']} **gpu-m**" in desc
        assert f"{VISUAL_STATUS_ICON['down']} **gpu-d**" in desc
        assert "12分前から応答なし" in desc
        assert msg.embeds[0].footer == "取得: 12:00 | [test]"
        assert len(msg.components) == 2
        assert msg.components[0].components[0].custom_id == "board:mine"
        select_comp = msg.components[1].components[0]
        assert isinstance(select_comp, SelectMenuSpec)
        assert select_comp.custom_id == "board:detail:0"
        assert [opt.value for opt in select_comp.options] == [
            "gpu-b",
            "gpu-c",
            "gpu-a",
            "gpu-m",
            "gpu-d",
        ]

        empty_msg = render_status_board_page([], now, page=0, total_pages=1)
        assert len(empty_msg.components) == 1
        assert empty_msg.components[0].components[0].custom_id == "board:mine"

    def test_status_list_and_detail_components(self, clock: FakeClock):
        now = clock.now()
        m = make_machine("gpu-a")
        entry = MachineStatusEntry(machine=m, metrics=None, visual_status="idle")
        list_msg = render_status_list(
            StatusListResult(
                entries=(entry,),
                collected_at=now,
                tailnet="test.ts.net",
                page=0,
                total_pages=2,
                selector="all",
            ),
            env_tag="[dev]",
        )
        assert list_msg.ephemeral is True
        assert len(list_msg.components) == 2
        assert list_msg.components[0].components[0].custom_id == "status:refresh:all:0"
        assert list_msg.components[1].components[0].custom_id == "status:select"
        assert "[dev]" in (list_msg.embeds[0].footer or "")

        detail_msg = render_status_detail(
            StatusDetailResult(
                machine=m,
                metrics=None,
                visual_status="idle",
                collected_at=now,
                tailnet="test.ts.net",
                package_statuses=(
                    (
                        "ripgrep",
                        PackageStatusRecord(1, "gpu-a", "installed", "14.1", None, now),
                    ),
                ),
            ),
            env_tag="",
        )
        assert detail_msg.components[0].components[0].custom_id == "status:detail:gpu-a"
        assert any(
            f.name == "タグ・IP・接続先" and "gpu-a.test.ts.net" in f.value
            for f in detail_msg.embeds[0].fields
        )

    def test_register_dm_blocked_warning_and_buttons(self, clock: FakeClock):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)
        msg = render_register_reply(
            RegisterResult(
                is_update=False,
                user=user,
                key_results=(KeyLineResult(1, True, "SHA256:abc", "laptop"),),
                dm_ok=False,
            ),
            env_tag="[test]",
        )
        assert msg.ephemeral is True
        assert "テスト用の DM を送信できませんでした" in msg.content
        assert msg.content.endswith("[test]")

        pkg = PackageRecord(
            id=7,
            name="ripgrep",
            target="all",
            state="pending",
            reason="search",
            requested_by=1,
            requested_at=now,
            decided_by=None,
            decided_at=None,
            reject_reason=None,
        )
        req_msg = render_package_approval_request(
            pkg,
            "alice",
            "14.1",
            "fast grep",
            ("gpu-a",),
            admin_role_id="999",
            env_tag="[test]",
        )
        assert "<@&999>" in req_msg.content
        assert req_msg.components[0].components[0].custom_id == "pkg_approve:7"
        assert req_msg.components[0].components[1].custom_id == "pkg_reject:7"

        res_msg = render_package_approval_resolved(
            pkg, approved=True, decided_by="admin", decided_at=now, env_tag="[test]"
        )
        assert res_msg.components == ()

        rev_msg = render_tailscale_revoke_notice(
            "alice", "alice@example.com", "gpu-a", 1, env_tag="[test]"
        )
        assert rev_msg.components[0].components[0].custom_id == "ts_revoke:1:gpu-a"

        conf_msg = render_confirm_prompt("確認", "実行しますか？", "ok:1", "cancel:1")
        assert conf_msg.ephemeral is True
        assert conf_msg.components[0].components[0].custom_id == "ok:1"

    def test_request_and_desktop_replies_include_ephemeral_dm_blocked_warning(
        self, clock: FakeClock
    ):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)

        req_msg = render_request_reply(
            RequestMachinesResult(
                user=user,
                duration_s=3600,
                desktop=True,
                outcomes=(
                    RequestMachineOutcome(
                        machine="gpu-a",
                        ok=True,
                        status="acquired",
                        expires=now + timedelta(hours=1),
                        first_time_machine=True,
                        ts_invite_sent=True,
                        dm_blocked=True,
                    ),
                ),
            ),
            env_tag="[test]",
        )
        assert req_msg.ephemeral is True
        assert "DM を送信できませんでした" in req_msg.content
        assert "ダイレクトメッセージを受け取れる設定" in req_msg.content
        assert "DM の Tailscale 招待を承認" not in req_msg.content

        desk_msg = render_desktop_reply(
            DesktopControlResult(
                state="on",
                outcomes=(
                    DesktopMachineOutcome(
                        machine="gpu-a",
                        ok=True,
                        state="on",
                        dm_blocked=True,
                    ),
                ),
            ),
            env_tag="[test]",
        )
        assert desk_msg.ephemeral is True
        assert "接続情報の DM 送信に失敗しました" in desk_msg.content
        assert "接続情報を DM で送信しました" not in desk_msg.content
        assert "DM を送信できませんでした" in desk_msg.content
        assert "ダイレクトメッセージを受け取れる設定" in desk_msg.content

        rel_msg = render_release_reply(
            ReleaseMachinesResult(
                actor_username="alice",
                is_admin=False,
                outcomes=(
                    ReleaseMachineOutcome(
                        machine="gpu-a",
                        ok=True,
                        status="handover",
                        new_holder="bob",
                        dm_blocked=True,
                    ),
                ),
            ),
            env_tag="[test]",
        )
        assert rel_msg.ephemeral is True
        assert "DM を送信できませんでした" in rel_msg.content
        assert "ダイレクトメッセージを受け取れる設定" in rel_msg.content
