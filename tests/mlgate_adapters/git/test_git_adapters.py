"""Tests for ``LocalGitSource``, ``GitSelfUpdater``, and ``ResticBackupRunner``."""

import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import override

import httpx
import pytest

from mlgate_adapters.git import GitSelfUpdater, LocalGitSource, ResticBackupRunner
from mlgate_adapters.git.backup import CommandOutput
from mlgate_adapters.notify import MemoryNotifier
from mlgate_adapters.sqlite.registry import SqliteRegistry
from mlgate_core.types import Node

_VALID_MACHINES_YAML = """
gpu_types:
  rtx4090:
    vendor: nvidia
    vram_gb: 24
flavors:
  4090-1:
    gpus: { rtx4090: 1 }
    vcpus: 8
    ram_gb: 32
    disk_gb: 100
nodes:
  gpu-01:
    ip: 192.168.250.20
    mac: AA:BB:CC:DD:EE:01
    install_disk: /dev/nvme0n1
    gpus: { rtx4090: 2 }
    extra_pools:
      fast:
        device: /dev/nvme1n1
        kind: zfs
        vm_quota_gb: 200
    allow_flavors: [4090-1]
"""


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _FakeCmdRunner:
    def __init__(
        self,
        *,
        head_sha: str = "1111111111111111111111111111111111111111",
        fail_prefixes: tuple[tuple[str, ...], ...] = (),
    ) -> None:
        self.head_sha = head_sha
        self.fail_prefixes = fail_prefixes
        self.calls: list[tuple[list[str], Path | None]] = []

    def run(
        self,
        args: list[str] | tuple[str, ...],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandOutput:
        _ = env
        arg_list = list(args)
        self.calls.append((arg_list, cwd))
        for prefix in self.fail_prefixes:
            if (
                len(arg_list) >= len(prefix)
                and tuple(arg_list[: len(prefix)]) == prefix
            ):
                return CommandOutput(returncode=1, stdout="", stderr="cmd failed")
        if "rev-parse" in arg_list:
            return CommandOutput(returncode=0, stdout=f"{self.head_sha}\n", stderr="")
        if "log" in arg_list:
            return CommandOutput(
                returncode=0, stdout="feat(core): test commit\n", stderr=""
            )
        if "checkout" in arg_list:
            self.head_sha = arg_list[-1]
        return CommandOutput(returncode=0, stdout="ok\n", stderr="")


def _make_active_node(name: str = "gpu-01") -> Node:
    return Node(
        name=name,
        ip="192.168.250.20",
        mac="aa:bb:cc:dd:ee:01",
        state="active",
        install_locked=True,
        maintenance=False,
        onboard_step="completed",
        inventory=None,
        templates_rev=None,
    )


class TestLocalGitSource:
    def test_parses_machines_yaml_alerts_and_runs_git_pull_without_shell(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "machines.yaml").write_text(_VALID_MACHINES_YAML, encoding="utf-8")
        alerts = repo / "alerts"
        alerts.mkdir()
        (alerts / "mlgate.rules.yml").write_text(
            "groups:\n  - name: mlgate\n    rules: []\n",
            encoding="utf-8",
        )

        sha = "abcdef1234567890abcdef1234567890abcdef12"
        cmd = _FakeCmdRunner(head_sha=sha)
        http_client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "check_runs": [{"status": "completed", "conclusion": "success"}]
                    },
                )
            )
        )
        try:
            src = LocalGitSource(
                repo,
                pull=True,
                github_repo="MLShukai/ml-infra",
                cmd_runner=cmd,  # type: ignore[arg-type]
                http_client=http_client,
            )
            state = src.fetch_and_check()
        finally:
            http_client.close()

        assert state.error is None
        assert state.commit_sha == sha
        assert state.branch == "main"
        assert state.commit_subject == "feat(core): test commit"
        assert state.ci_passed is True
        assert state.machines_config is not None
        assert "gpu-01" in state.machines_config.nodes
        assert state.machines_config.nodes["gpu-01"].mac == "aa:bb:cc:dd:ee:01"
        assert len(state.alerts) == 1
        assert state.alerts[0].filename == "mlgate.rules.yml"
        assert state.readme_markdown is None
        assert state.readme_hash == ""
        assert cmd.calls[0][0] == ["git", "-C", str(repo), "fetch", "origin", "main"]
        assert cmd.calls[1][0] == [
            "git",
            "-C",
            str(repo),
            "pull",
            "--ff-only",
            "origin",
            "main",
        ]

    def test_loads_user_guide_markdown_and_hash_when_present(self, tmp_path: Path):
        repo = tmp_path / "repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "machines.yaml").write_text(_VALID_MACHINES_YAML, encoding="utf-8")
        guide_text = "# ML Guide\n\nUse `/request`.\n"
        (repo / "docs" / "discord-readme.md").write_text(guide_text, encoding="utf-8")

        src = LocalGitSource(repo, pull=False)
        state = src.fetch_and_check()
        assert state.error is None
        assert state.readme_markdown == guide_text
        assert len(state.readme_hash) == 64

    def test_returns_error_state_on_invalid_machines_yaml_or_pull_failure(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "machines.yaml").write_text("nodes:\n  bad: {}\n", encoding="utf-8")

        src = LocalGitSource(repo, pull=False)
        invalid_state = src.fetch_and_check()
        assert invalid_state.error is not None
        assert invalid_state.machines_config is None

        cmd = _FakeCmdRunner(fail_prefixes=(("git", "-C", str(repo), "fetch"),))
        src_pull_fail = LocalGitSource(repo, pull=True, cmd_runner=cmd)  # type: ignore[arg-type]
        pull_err = src_pull_fail.fetch_and_check()
        assert pull_err.error is not None
        assert "git fetch failed" in pull_err.error


class TestGitSelfUpdater:
    async def test_updates_with_uv_sync_frozen_and_restarts_ml_gate_service(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        reg = SqliteRegistry(tmp_path / "registry.db")
        notifier = MemoryNotifier()
        cmd = _FakeCmdRunner(head_sha="oldsha000000")

        async def smoke_ok() -> bool:
            return True

        updater = GitSelfUpdater(
            repo_dir=repo,
            registry=reg,
            snapshot_dir=tmp_path / "snapshots",
            notifier=notifier,
            enabled=True,
            restart_service=True,
            cmd_runner=cmd,  # type: ignore[arg-type]
            smoke_check=smoke_ok,
        )
        try:
            res = await updater.check_and_update(
                commit_sha="newsha111111",
                active_nodes=[_make_active_node()],
            )
        finally:
            reg.close()

        assert res.updated is True
        assert res.rolled_back is False
        assert res.notified is True
        assert res.old_sha == "oldsha000000"
        assert res.new_sha == "newsha111111"

        flat_cmds = [c[0] for c in cmd.calls]
        assert ["git", "-C", str(repo), "checkout", "newsha111111"] in flat_cmds
        assert ["uv", "sync", "--frozen", "--no-dev"] in flat_cmds
        assert ["systemctl", "restart", "--no-block", "ml-gate.service"] in flat_cmds
        assert len(notifier.sent) == 1
        assert "ml-gate" in notifier.sent[0].message.content
        assert "ml-gates" not in notifier.sent[0].message.content

    @pytest.mark.parametrize(
        "restart_rc", [-int(signal.SIGTERM), 128 + int(signal.SIGTERM)]
    )
    async def test_does_not_rollback_when_self_restart_exits_with_sigterm(
        self, tmp_path: Path, restart_rc: int
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        reg = SqliteRegistry(tmp_path / "registry.db")
        notifier = MemoryNotifier()

        class _SigtermRestartCmdRunner(_FakeCmdRunner):
            @override
            def run(
                self,
                args: list[str] | tuple[str, ...],
                *,
                cwd: Path | None = None,
                env: dict[str, str] | None = None,
            ) -> CommandOutput:
                arg_list = list(args)
                if arg_list[:2] == ["systemctl", "restart"]:
                    self.calls.append((arg_list, cwd))
                    return CommandOutput(returncode=restart_rc, stdout="", stderr="")
                return super().run(args, cwd=cwd, env=env)

        cmd = _SigtermRestartCmdRunner(head_sha="oldsha000000")
        updater = GitSelfUpdater(
            repo_dir=repo,
            registry=reg,
            snapshot_dir=tmp_path / "snapshots",
            notifier=notifier,
            enabled=True,
            restart_service=True,
            cmd_runner=cmd,  # type: ignore[arg-type]
        )
        try:
            res = await updater.check_and_update(
                commit_sha="newsha111111",
                active_nodes=[_make_active_node()],
            )
            assert res.updated is True
            assert res.rolled_back is False
            assert reg.get_bot_state("last_updated_commit") == "newsha111111"
            assert reg.get_bot_state("last_failed_commit") is None
        finally:
            reg.close()

        flat_cmds = [c[0] for c in cmd.calls]
        assert ["git", "-C", str(repo), "checkout", "oldsha000000"] not in flat_cmds
        assert len(notifier.sent) == 1

    async def test_rolls_back_when_systemctl_restart_fails_with_nonzero_error(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        reg = SqliteRegistry(tmp_path / "registry.db")
        notifier = MemoryNotifier()
        cmd = _FakeCmdRunner(
            head_sha="oldsha000000",
            fail_prefixes=(("systemctl", "restart"),),
        )
        updater = GitSelfUpdater(
            repo_dir=repo,
            registry=reg,
            snapshot_dir=tmp_path / "snapshots",
            notifier=notifier,
            enabled=True,
            restart_service=True,
            cmd_runner=cmd,  # type: ignore[arg-type]
        )
        try:
            res = await updater.check_and_update(
                commit_sha="badsha333333",
                active_nodes=[_make_active_node()],
            )
            assert res.updated is False
            assert res.rolled_back is True
            assert res.error is not None
            assert "systemctl restart" in res.error
            assert reg.get_bot_state("last_failed_commit") == "badsha333333"
        finally:
            reg.close()

        flat_cmds = [c[0] for c in cmd.calls]
        assert ["git", "-C", str(repo), "checkout", "oldsha000000"] in flat_cmds
        assert ["uv", "sync", "--frozen", "--no-dev"] in flat_cmds

    async def test_updates_even_when_git_source_already_fast_forwarded_head_and_notifies_before_restart(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        reg = SqliteRegistry(tmp_path / "registry.db")
        notifier = MemoryNotifier()
        events: list[str] = []

        class _OrderTrackingCmdRunner(_FakeCmdRunner):
            @override
            def run(
                self,
                args: list[str] | tuple[str, ...],
                *,
                cwd: Path | None = None,
                env: dict[str, str] | None = None,
            ) -> CommandOutput:
                arg_list = list(args)
                if arg_list[:2] == ["systemctl", "restart"]:
                    # By the time systemctl restart runs, notification and bot_state must already be done
                    events.append(
                        f"restart:notified={len(notifier.sent)}:state={reg.get_bot_state('last_updated_commit')}"
                    )
                return super().run(args, cwd=cwd, env=env)

        cmd = _OrderTrackingCmdRunner(head_sha="oldsha000000")
        updater = GitSelfUpdater(
            repo_dir=repo,
            registry=reg,
            snapshot_dir=tmp_path / "snapshots",
            notifier=notifier,
            enabled=True,
            restart_service=True,
            cmd_runner=cmd,  # type: ignore[arg-type]
        )
        # Simulate LocalGitSource having already run `git pull --ff-only` advancing HEAD
        cmd.head_sha = "newsha111111"
        try:
            res = await updater.check_and_update(
                commit_sha="newsha111111",
                active_nodes=[_make_active_node()],
            )
            assert res.updated is True
            assert res.skipped is False
            assert res.notified is True
            assert res.old_sha == "oldsha000000"
            assert res.new_sha == "newsha111111"
            assert events == ["restart:notified=1:state=newsha111111"]
            assert "`oldsha0` → `newsha1`" in notifier.sent[0].message.content
        finally:
            reg.close()

    async def test_rolls_back_and_records_failed_commit_when_smoke_check_fails(
        self, tmp_path: Path
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        reg = SqliteRegistry(tmp_path / "registry.db")
        reg.set_bot_state("marker", "before-update")
        notifier = MemoryNotifier()
        cmd = _FakeCmdRunner(head_sha="oldsha000000")

        async def smoke_fail() -> bool:
            return False

        updater = GitSelfUpdater(
            repo_dir=repo,
            registry=reg,
            snapshot_dir=tmp_path / "snapshots",
            notifier=notifier,
            enabled=True,
            restart_service=True,
            cmd_runner=cmd,  # type: ignore[arg-type]
            smoke_check=smoke_fail,
        )
        try:
            res = await updater.check_and_update(
                commit_sha="badsha222222",
                active_nodes=[_make_active_node()],
            )
            assert res.updated is False
            assert res.rolled_back is True
            assert res.error is not None
            assert "smoke check" in res.error
            assert reg.get_bot_state("marker") == "before-update"
            assert reg.get_bot_state("last_failed_commit") == "badsha222222"

            # Subsequent attempt for same failed commit is skipped cleanly
            res2 = await updater.check_and_update(
                commit_sha="badsha222222",
                active_nodes=[],
            )
            assert res2.skipped is True
        finally:
            reg.close()

        flat_cmds = [c[0] for c in cmd.calls]
        assert ["git", "-C", str(repo), "checkout", "oldsha000000"] in flat_cmds
        assert [
            "systemctl",
            "restart",
            "--no-block",
            "ml-gate.service",
        ] not in flat_cmds
        assert len(notifier.sent) == 2
        assert {n.destination for n in notifier.sent} == {
            "channel:admin",
            "channel:alerts",
        }
        assert all("ml-gate" in n.message.content for n in notifier.sent)
        assert all("ml-gates" not in n.message.content for n in notifier.sent)

    async def test_backup_runner_integrates_with_sqlite_registry(self, tmp_path: Path):
        reg = SqliteRegistry(tmp_path / "registry.db")
        cmd = _FakeCmdRunner()
        runner = ResticBackupRunner(
            registry=reg,
            snapshot_dir=tmp_path / "snapshot",
            local_repo=tmp_path / "local-repo",
            clock=_StaticClock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)),
            cmd_runner=cmd,  # type: ignore[arg-type]
        )
        try:
            res = await runner.run_backup()
        finally:
            reg.close()

        assert res.local_ok is True
        assert res.remote_ok is False
