"""Tests for ``mlgate_adapters.git`` (YAML, GitSource, Backup, NAS, SelfUpdater)."""

import shlex
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from mlgate_adapters.git import (
    CommandOutput,
    GitSelfUpdater,
    LocalGitSource,
    LocalNasManager,
    ResticBackupRunner,
    YamlConfigParser,
)
from mlgate_adapters.notify import MemoryNotifier
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_core.errors import ValidationError
from mlgate_core.ports import BackupRunner, GitSource, NasManager, SelfUpdater
from mlgate_core.types import StorageConfigDef, StorageHomeDef, StorageVolumeDef
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeMachineAgent,
    FakeProvisionRunner,
    make_machine,
)


class _FakeCommandRunner:
    def __init__(
        self,
        responses: dict[tuple[str, ...], CommandOutput] | None = None,
    ) -> None:
        self.calls: list[tuple[list[str], Path | None, Mapping[str, str] | None]] = []
        self.responses = responses or {}
        self.fail_prefixes: list[tuple[str, ...]] = []

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput:
        arg_list = list(args)
        self.calls.append((arg_list, cwd, env))
        for prefix in self.fail_prefixes:
            if tuple(arg_list[: len(prefix)]) == prefix:
                return CommandOutput(
                    returncode=1, stdout="", stderr="simulated failure"
                )
        for key, out in self.responses.items():
            if tuple(arg_list[: len(key)]) == key:
                return out
        return CommandOutput(returncode=0, stdout="", stderr="")


class TestYamlConfigParser:
    def test_parses_valid_machines_base_packages_and_alerts(self, tmp_path: Path):
        parser = YamlConfigParser()
        machines = parser.parse_machines_text(
            """
machines:
  gpu-first:
    ip: 192.168.250.21
    os: debian
    gpu: nvidia
    gpus: 4
    shared: true
    tags: [remote-desktop, large-vram]
    display: igpu
    nvidia_driver_branch: 580
  gpu-retire:
    ip: 192.168.250.22
    os: debian
    gpu: amd
    gpus: 2
    shared: false
    state: retire
"""
        )
        assert len(machines) == 2
        assert machines[0].name == "gpu-first"
        assert machines[0].sort_order == 0
        assert machines[0].display == "igpu"
        assert machines[0].state == "active"
        assert machines[0].nvidia_driver_branch == "580"
        assert machines[0].manual_tags == ("remote-desktop", "large-vram")
        assert machines[1].sort_order == 1
        assert machines[1].state == "retire"

        base = parser.parse_base_packages_text(
            """
all:
  - git
  - tmux
tags:
  remote-desktop:
    - obs-studio
"""
        )
        assert base.all == ("git", "tmux")
        assert base.tags == {"remote-desktop": ("obs-studio",)}

        alerts_dir = tmp_path / "alerts"
        alerts_dir.mkdir()
        (alerts_dir / "a.yml").write_text(
            "groups:\n  - name: test\n    rules: []\n", encoding="utf-8"
        )
        alerts = parser.parse_alerts_dir(alerts_dir)
        assert len(alerts) == 1
        assert alerts[0].filename == "a.yml"

    @pytest.mark.parametrize(
        "yaml_text",
        [
            "machines:\n  a:\n    ip: not-an-ip\n    os: debian\n    gpu: nvidia\n    gpus: 1\n    shared: true\n",
            "machines:\n  a:\n    ip: 10.0.0.1\n    os: windows\n    gpu: nvidia\n    gpus: 1\n    shared: true\n",
            "machines:\n  a:\n    ip: 10.0.0.1\n    os: debian\n    gpu: nvidia\n    gpus: true\n    shared: true\n",
            "machines:\n  a:\n    ip: 10.0.0.1\n    os: debian\n    gpu: nvidia\n    gpus: 1\n    shared: true\n    tags: [a]\n",
            "machines:\n  all:\n    ip: 10.0.0.1\n    os: debian\n    gpu: nvidia\n    gpus: 1\n    shared: true\n",
            "machines: [not, a, map]",
        ],
    )
    def test_rejects_invalid_machines_yaml(self, yaml_text: str):
        parser = YamlConfigParser()
        with pytest.raises(ValidationError):
            parser.parse_machines_text(yaml_text)

    def test_rejects_invalid_base_packages_and_alerts(self):
        parser = YamlConfigParser()
        with pytest.raises(ValidationError):
            parser.parse_base_packages_text("all:\n  - BAD_PKG!\n")
        with pytest.raises(ValidationError):
            parser.validate_alert_text("not_groups: []\n", filename="bad.yml")

    def test_parses_optional_storage_home_and_volumes_with_defaults(self):
        parser = YamlConfigParser()
        machines = parser.parse_machines_text(
            """
machines:
  plain-box:
    ip: 192.168.250.20
    os: debian
    gpu: none
    gpus: 0
    shared: true
  empty-storage-box:
    ip: 192.168.250.21
    os: debian
    gpu: none
    gpus: 0
    shared: true
    storage: {}
  storage-box:
    ip: 192.168.250.22
    os: debian
    gpu: nvidia
    gpus: 2
    shared: true
    storage:
      home:
        device: /dev/nvme1n1
      volumes:
        - name: archive
          device: /dev/sdb
        - name: scratch
          device: /dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2+part1
          mountpoint: /data/scratch
          fstype: xfs
"""
        )
        assert machines[0].storage is None
        assert machines[1].storage is None
        assert machines[2].storage == StorageConfigDef(
            home=StorageHomeDef(device="/dev/nvme1n1", fstype="ext4"),
            volumes=(
                StorageVolumeDef(
                    name="archive",
                    device="/dev/sdb",
                    mountpoint="/mnt/archive",
                    fstype="ext4",
                ),
                StorageVolumeDef(
                    name="scratch",
                    device="/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi2+part1",
                    mountpoint="/data/scratch",
                    fstype="xfs",
                ),
            ),
        )

    @pytest.mark.parametrize(
        "storage_block",
        [
            "storage:\n  unknown_key: true\n",
            "storage:\n  home:\n    device: /dev/sdb\n    mountpoint: /home\n",
            "storage:\n  home:\n    fstype: ext4\n",
            "storage:\n  volumes:\n    - name: archive\n      device: /dev/sdb\n      extra: 1\n",
            "storage:\n  volumes: not-a-list\n",
            "storage:\n  volumes:\n    - name: .ssh\n      device: /dev/sdb\n",
            "storage:\n  volumes:\n    - name: all\n      device: /dev/sdb\n",
            "storage:\n  volumes:\n    - name: archive\n      device: /dev/disk/../sda\n",
            "storage:\n  volumes:\n    - name: archive\n      device: /dev/sdb\n      mountpoint: /home/user\n",
            "storage:\n  volumes:\n    - name: archive\n      device: /dev/sdb\n      fstype: ntfs\n",
            "storage:\n  home:\n    device: /dev/sdb\n  volumes:\n    - name: archive\n      device: /dev/sdb\n",
            "storage:\n  volumes:\n    - name: archive\n      device: /dev/sdb\n    - name: archive\n      device: /dev/sdc\n",
            "storage:\n  volumes:\n    - name: a\n      device: /dev/sdb\n      mountpoint: /mnt/shared\n    - name: b\n      device: /dev/sdc\n      mountpoint: /mnt/shared\n",
        ],
    )
    def test_rejects_invalid_storage_machines_yaml(self, storage_block: str):
        parser = YamlConfigParser()
        raw = (
            "machines:\n"
            "  gpu-a:\n"
            "    ip: 192.168.250.21\n"
            "    os: debian\n"
            "    gpu: nvidia\n"
            "    gpus: 1\n"
            "    shared: true\n"
        ) + "".join(f"    {line}\n" for line in storage_block.splitlines())
        with pytest.raises(ValidationError):
            parser.parse_machines_text(raw)


class TestLocalGitSource:
    def test_reads_working_tree_and_checks_ci_via_mock_http(self, tmp_path: Path):
        (tmp_path / "packages").mkdir()
        (tmp_path / "alerts").mkdir()
        (tmp_path / "machines.yaml").write_text(
            """
machines:
  gpu-a:
    ip: 192.168.250.21
    os: debian
    gpu: nvidia
    gpus: 1
    shared: true
""",
            encoding="utf-8",
        )
        (tmp_path / "packages" / "base.yaml").write_text(
            "all:\n  - git\ntags: {}\n", encoding="utf-8"
        )
        (tmp_path / "alerts" / "rules.yml").write_text(
            "groups:\n  - name: g\n    rules: []\n", encoding="utf-8"
        )

        # Initialize a real git repo in tmp_path
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "add", "."], cwd=tmp_path, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"check_runs": [{"status": "completed", "conclusion": "success"}]},
            )
        )
        with httpx.Client(transport=transport) as http_client:
            src = LocalGitSource(
                tmp_path,
                github_repo="MLShukai/ml-infra",
                http_client=http_client,
            )
            proto: GitSource = src
            state = proto.fetch_and_check()

        assert state.error is None
        assert len(state.commit_sha) == 40
        assert len(state.machines) == 1
        assert state.base_packages.all == ("git",)
        assert len(state.alerts) == 1
        assert state.ci_passed is True
        assert state.machines_yaml_hash

        # Invalid YAML returns GitSyncState.error cleanly without raising
        (tmp_path / "machines.yaml").write_text("machines: [broken", encoding="utf-8")
        err_state = src.fetch_and_check()
        assert err_state.error is not None

    def test_pull_mode_reports_fetch_failure(self, tmp_path: Path):
        (tmp_path / "machines.yaml").write_text("machines: {}\n", encoding="utf-8")
        (tmp_path / "packages").mkdir()
        (tmp_path / "packages" / "base.yaml").write_text("all: []\n", encoding="utf-8")
        (tmp_path / "alerts").mkdir()

        cmd = _FakeCommandRunner()
        cmd.fail_prefixes.append(("git", "-C", str(tmp_path), "fetch"))
        src = LocalGitSource(tmp_path, pull=True, cmd_runner=cmd)
        state = src.fetch_and_check()
        assert state.error is not None
        assert "git fetch failed" in state.error


class TestResticBackupAndNas:
    async def test_backup_runs_independently_and_writes_textfile_metrics(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "live.db")
        try:
            reg.set_bot_state("marker", "v1")
            snapshot_dir = tmp_path / "snapshot"
            textfile = tmp_path / "prom" / "mlgate_backup.prom"
            clock = FakeClock(datetime(2026, 12, 14, 15, 0, 0, tzinfo=UTC))
            cmd = _FakeCommandRunner()
            local_repo = tmp_path / "local-repo"
            sftp_key = tmp_path / "sftp_key"
            runner = ResticBackupRunner(
                registry=reg,
                snapshot_dir=snapshot_dir,
                local_repo=local_repo,
                remote_repo="sftp:backup@remote:/srv/restic",
                restic_password="secret-restic-password",
                backup_sftp_key_path=sftp_key,
                backup_textfile_path=textfile,
                clock=clock,
                cmd_runner=cmd,
            )
            proto: BackupRunner = runner

            res1 = await proto.run_backup()
            assert res1.local_ok is True
            assert res1.remote_ok is True
            assert (snapshot_dir / "registry.db").is_file()
            prom1 = textfile.read_text(encoding="utf-8")
            ts1 = int(clock.now().timestamp())
            assert (
                f'mlgate_backup_last_success_timestamp_seconds{{target="local"}} {ts1}'
                in prom1
            )
            assert (
                f'mlgate_backup_last_success_timestamp_seconds{{target="remote"}} {ts1}'
                in prom1
            )

            # Verify password passed via env, never argv, and SFTP key option passed
            for argv, _, env in cmd.calls:
                assert "secret-restic-password" not in argv
                assert (
                    env is not None
                    and env.get("RESTIC_PASSWORD") == "secret-restic-password"
                )
            local_calls = [
                argv
                for argv, _, _ in cmd.calls
                if argv[:3] == ["restic", "-r", str(local_repo)]
            ]
            assert len(local_calls) == 2
            assert any("backup" in argv for argv in local_calls)
            assert any("forget" in argv for argv in local_calls)
            for argv in local_calls:
                assert not any("sftp.args" in arg for arg in argv)

            remote_calls = [
                argv
                for argv, _, _ in cmd.calls
                if argv[:3] == ["restic", "-r", "sftp:backup@remote:/srv/restic"]
            ]
            assert len(remote_calls) == 2
            assert any("backup" in argv for argv in remote_calls)
            assert any("forget" in argv for argv in remote_calls)
            for argv in remote_calls:
                assert "-o" in argv
                sftp_opt = argv[argv.index("-o") + 1]
                assert sftp_opt.startswith("sftp.args=")
                sftp_tokens = shlex.split(sftp_opt.removeprefix("sftp.args="))
                assert "-i" in sftp_tokens
                assert str(sftp_key) in sftp_tokens
                assert "IdentitiesOnly=yes" in sftp_tokens
                assert "BatchMode=yes" in sftp_tokens
                assert "StrictHostKeyChecking=accept-new" in sftp_tokens

            # Fail local repo on next run: remote still runs and updates while local timestamp preserved
            cmd.calls.clear()
            cmd.fail_prefixes.append(("restic", "-r", str(local_repo)))
            clock.advance(clock.now() - clock.now())  # noop check
            clock = FakeClock(datetime(2026, 12, 14, 16, 0, 0, tzinfo=UTC))
            runner2 = ResticBackupRunner(
                registry=reg,
                snapshot_dir=snapshot_dir,
                local_repo=local_repo,
                remote_repo="sftp:backup@remote:/srv/restic",
                backup_textfile_path=textfile,
                clock=clock,
                cmd_runner=cmd,
            )
            res2 = await runner2.run_backup()
            assert res2.local_ok is False
            assert res2.remote_ok is True
            prom2 = textfile.read_text(encoding="utf-8")
            ts2 = int(clock.now().timestamp())
            assert f'target="local"}} {ts1}' in prom2
            assert f'target="remote"}} {ts2}' in prom2

            local_calls2 = [
                argv
                for argv, _, _ in cmd.calls
                if argv[:3] == ["restic", "-r", str(local_repo)]
            ]
            assert len(local_calls2) == 1
            for argv in local_calls2:
                assert not any("sftp.args" in arg for arg in argv)

            remote_calls2 = [
                argv
                for argv, _, _ in cmd.calls
                if argv[:3] == ["restic", "-r", "sftp:backup@remote:/srv/restic"]
            ]
            assert len(remote_calls2) == 2
            assert any("backup" in argv for argv in remote_calls2)
            assert any("forget" in argv for argv in remote_calls2)
            for argv in remote_calls2:
                assert "-o" in argv
                sftp_opt = argv[argv.index("-o") + 1]
                assert sftp_opt.startswith("sftp.args=")
                sftp_tokens = shlex.split(sftp_opt.removeprefix("sftp.args="))
                assert "-i" not in sftp_tokens
                assert "IdentitiesOnly=yes" not in sftp_tokens
                assert "BatchMode=yes" in sftp_tokens
                assert "StrictHostKeyChecking=accept-new" in sftp_tokens
        finally:
            reg.close()

    def test_local_nas_manager_ensure_and_remove_idempotent(self, tmp_path: Path):
        chown_calls: list[tuple[Path, int, int]] = []
        nas = LocalNasManager.from_nas_admin_root(
            tmp_path / "nas-admin",
            chown_fn=lambda p, u, g: chown_calls.append((p, u, g)),
        )
        proto: NasManager = nas

        proto.ensure_user_dir("alice", 20000)
        user_dir = tmp_path / "nas-admin" / "users" / "alice"
        assert user_dir.is_dir()
        assert (user_dir.stat().st_mode & 0o777) == 0o700
        assert chown_calls == [(user_dir, 20000, 20000)]

        proto.remove_user_dir("alice")
        assert not user_dir.exists()
        # Idempotent remove when absent
        proto.remove_user_dir("alice")

        with pytest.raises(ValidationError):
            proto.ensure_user_dir("../escape", 20000)


class TestGitSelfUpdater:
    async def test_updates_deploys_agent_and_skips_same_commit(self, tmp_path: Path):
        reg = SqliteRegistry(tmp_path / "live.db")
        try:
            clock = FakeClock()
            machine = make_machine("gpu-a")
            agent = FakeMachineAgent(clock)
            provision = FakeProvisionRunner()
            notifier = MemoryNotifier()

            cmd = _FakeCommandRunner(
                responses={
                    ("git", "-C", str(tmp_path), "rev-parse", "HEAD"): CommandOutput(
                        0, "sha-old\n", ""
                    )
                }
            )
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "check_runs": [{"status": "completed", "conclusion": "success"}]
                    },
                )
            )
            async with httpx.AsyncClient(transport=transport) as http_client:
                updater = GitSelfUpdater(
                    repo_dir=tmp_path,
                    registry=reg,
                    snapshot_dir=tmp_path / "snap",
                    machine_agent=agent,
                    provision=provision,
                    notifier=notifier,
                    github_repo="MLShukai/ml-infra",
                    enabled=True,
                    agent_deploy_enabled=True,
                    env_tag="[test]",
                    http_client=http_client,
                    cmd_runner=cmd,
                    discord_health_check=lambda: _async_true(),
                )
                proto: SelfUpdater = updater
                res = await proto.check_and_update(
                    commit_sha="sha-new",
                    agent_changed=True,
                    active_machines=[machine],
                )
            assert res.updated is True
            assert res.old_sha == "sha-old"
            assert res.new_sha == "sha-new"
            assert res.agent_deployed is True
            assert provision.deployed_agents == [["gpu-a"]]
            assert any(n.destination == "channel:admin" for n in notifier.sent)
        finally:
            reg.close()

    async def test_failure_rolls_back_git_and_sqlite_and_skips_failed_commit(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "live.db")
        try:
            reg.set_bot_state("marker", "before-update")
            clock = FakeClock()
            machine = make_machine("gpu-a")
            agent = FakeMachineAgent(clock)
            agent.fail_methods.add(("status", "gpu-a"))
            notifier = MemoryNotifier()

            cmd = _FakeCommandRunner(
                responses={
                    ("git", "-C", str(tmp_path), "rev-parse", "HEAD"): CommandOutput(
                        0, "sha-old\n", ""
                    )
                }
            )
            updater = GitSelfUpdater(
                repo_dir=tmp_path,
                registry=reg,
                snapshot_dir=tmp_path / "snap",
                machine_agent=agent,
                notifier=notifier,
                enabled=True,
                cmd_runner=cmd,
            )

            res = await updater.check_and_update(
                commit_sha="sha-bad",
                agent_changed=False,
                active_machines=[machine],
            )
            assert res.updated is False
            assert res.rolled_back is True
            assert reg.get_bot_state("last_failed_commit") == "sha-bad"
            assert reg.get_bot_state("marker") == "before-update"
            assert any(
                argv == ["git", "-C", str(tmp_path), "checkout", "sha-old"]
                for argv, _, _ in cmd.calls
            )
            assert any(n.destination == "channel:alerts" for n in notifier.sent)

            # Next invocation for the same failed commit is skipped
            res_skip = await updater.check_and_update(
                commit_sha="sha-bad",
                agent_changed=False,
                active_machines=[machine],
            )
            assert res_skip.skipped is True
            assert res_skip.updated is False
        finally:
            reg.close()

    async def test_skips_when_ci_failed(self, tmp_path: Path):
        reg = SqliteRegistry(":memory:")
        try:
            agent = FakeMachineAgent(FakeClock())
            cmd = _FakeCommandRunner(
                responses={
                    ("git", "-C", str(tmp_path), "rev-parse", "HEAD"): CommandOutput(
                        0, "sha-old\n", ""
                    )
                }
            )
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "check_runs": [{"status": "completed", "conclusion": "failure"}]
                    },
                )
            )
            async with httpx.AsyncClient(transport=transport) as http_client:
                updater = GitSelfUpdater(
                    repo_dir=tmp_path,
                    registry=reg,
                    snapshot_dir=tmp_path / "snap",
                    machine_agent=agent,
                    github_repo="MLShukai/ml-infra",
                    enabled=True,
                    http_client=http_client,
                    cmd_runner=cmd,
                )
                res = await updater.check_and_update(
                    commit_sha="sha-ci-fail",
                    agent_changed=False,
                    active_machines=[],
                )
            assert res.skipped is True
            assert res.updated is False
        finally:
            reg.close()


async def _async_true() -> bool:
    return True
