"""Unit and contract tests for ``provision/smb_container/updater.py``."""

import json
import urllib.error
from collections.abc import Mapping, Sequence
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from provision.smb_container.updater import (
    WATCHED_PATHS,
    CommandResult,
    GitHubCiChecker,
    SmbContainerUpdater,
    UpdaterConfig,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeCiChecker:
    def __init__(self, passed: bool = True) -> None:
        self.passed = passed
        self.calls: list[tuple[str, str]] = []

    def is_passed(self, github_repo: str, commit_sha: str) -> bool:
        self.calls.append((github_repo, commit_sha))
        return self.passed


class _FakeCommandRunner:
    """Deterministic command runner simulating git and docker CLI calls."""

    def __init__(
        self,
        *,
        remote_sha: str = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222",
        changed_files: Sequence[str] = ("provision/smb_container/entrypoint.sh",),
        inspect_payload: Mapping[str, Any] | None = None,
        health_sequence: Sequence[str] = ("starting", "healthy"),
        compose_up_rc: int = 0,
        compose_up_stderr: str = "",
        rollback_up_rc: int = 0,
    ) -> None:
        self.remote_sha = remote_sha
        self.changed_files = list(changed_files)
        self.inspect_payload: dict[str, Any] = (
            dict(inspect_payload)
            if inspect_payload is not None
            else {
                "Image": "sha256:oldimage0001",
                "Config": {
                    "Image": "smb_container-ml-smb:latest",
                    "Labels": {"com.docker.compose.project": "nas_smb"},
                    "Env": [
                        "PATH=/usr/local/sbin:/usr/local/bin",
                        "ML_SMB_AUTHORIZED_KEYS=ssh-ed25519 AAAAC3NzaTestKey ml-gate",
                    ],
                },
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": "/volume1/ml/users",
                        "Destination": "/srv/ml/users",
                    },
                    {
                        "Type": "bind",
                        "Source": "/volume1/ml/datasets",
                        "Destination": "/srv/ml/datasets",
                    },
                    {
                        "Type": "volume",
                        "Name": "nas_smb_ml_smb_state",
                        "Destination": "/var/lib/ml-smb",
                    },
                ],
                "NetworkSettings": {
                    "Networks": {
                        "nas_smb_ml_lan": {"IPAddress": "192.168.250.3"},
                    }
                },
            }
        )
        self.health_sequence = list(health_sequence)
        self.health_index = 0
        self.compose_up_rc = compose_up_rc
        self.compose_up_stderr = compose_up_stderr
        self.rollback_up_rc = rollback_up_rc
        self.calls: list[tuple[list[str], Path | None, dict[str, str] | None]] = []

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        cmd = list(args)
        env_copy = dict(env) if env is not None else None
        self.calls.append((cmd, cwd, env_copy))

        if cmd[:2] == ["git", "clone"]:
            target = Path(cmd[-1])
            (target / ".git").mkdir(parents=True, exist_ok=True)
            return CommandResult(0)

        if cmd[0] == "git" and "fetch" in cmd:
            return CommandResult(0)

        if cmd[0] == "git" and "rev-parse" in cmd:
            return CommandResult(0, stdout=f"{self.remote_sha}\n")

        if cmd[0] == "git" and "diff" in cmd:
            return CommandResult(0, stdout="\n".join(self.changed_files) + "\n")

        if cmd[0] == "git" and "checkout" in cmd:
            return CommandResult(0)

        if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
            idx = min(self.health_index, len(self.health_sequence) - 1)
            status = self.health_sequence[idx]
            self.health_index += 1
            return CommandResult(0, stdout=f"{status}\n")

        if cmd[:2] == ["docker", "inspect"]:
            return CommandResult(0, stdout=json.dumps([self.inspect_payload]))

        if cmd[:2] == ["docker", "tag"]:
            return CommandResult(0)

        if cmd[:2] == ["docker", "compose"] and "up" in cmd:
            if "--no-build" in cmd:
                return CommandResult(self.rollback_up_rc)
            return CommandResult(self.compose_up_rc, stderr=self.compose_up_stderr)

        return CommandResult(0)


def _make_config(tmp_path: Path, **overrides: Any) -> UpdaterConfig:
    defaults: dict[str, Any] = {
        "repo_url": "https://github.com/MLShukai/ml-infra.git",
        "branch": "main",
        "github_repo": "MLShukai/ml-infra",
        "repo_dir": tmp_path / "repo",
        "state_file": tmp_path / "updater-state.json",
        "container_name": "ml-smb",
        "service_name": "ml-smb",
        "poll_interval_s": 300.0,
        "health_timeout_s": 10.0,
        "health_poll_interval_s": 2.0,
        "enabled": True,
    }
    defaults.update(overrides)
    return UpdaterConfig(**defaults)


class TestUpdaterConfig:
    def test_from_env_uses_defaults_and_overrides(self, tmp_path: Path):
        default_cfg = UpdaterConfig.from_env({})
        assert default_cfg.enabled is True
        assert default_cfg.branch == "main"
        assert default_cfg.github_repo == "MLShukai/ml-infra"
        assert default_cfg.poll_interval_s == 300.0
        assert default_cfg.health_timeout_s == 90.0

        custom = UpdaterConfig.from_env(
            {
                "ML_SMB_AUTO_UPDATE": "false",
                "ML_SMB_REPO_URL": "https://example.invalid/ml-infra.git",
                "ML_SMB_BRANCH": "release",
                "ML_SMB_GITHUB_REPO": "",
                "ML_SMB_UPDATE_INTERVAL_SECONDS": "60",
                "ML_SMB_HEALTH_TIMEOUT_SECONDS": "45",
                "ML_SMB_STATE_FILE": str(tmp_path / "state.json"),
                "ML_SMB_REPO_DIR": str(tmp_path / "repo"),
            }
        )
        assert custom.enabled is False
        assert custom.repo_url == "https://example.invalid/ml-infra.git"
        assert custom.branch == "release"
        assert custom.github_repo is None
        assert custom.poll_interval_s == 60.0
        assert custom.health_timeout_s == 45.0
        assert custom.state_file == tmp_path / "state.json"
        assert custom.repo_dir == tmp_path / "repo"

    @pytest.mark.parametrize(
        "env_var,bad_value",
        [
            ("ML_SMB_UPDATE_INTERVAL_SECONDS", "0"),
            ("ML_SMB_UPDATE_INTERVAL_SECONDS", "abc"),
            ("ML_SMB_HEALTH_TIMEOUT_SECONDS", "-5"),
        ],
    )
    def test_from_env_rejects_invalid_numeric_values(
        self, env_var: str, bad_value: str
    ):
        with pytest.raises(ValueError):
            UpdaterConfig.from_env({env_var: bad_value})


class TestSmbContainerUpdater:
    def test_disabled_skips_all_external_commands(self, tmp_path: Path):
        runner = _FakeCommandRunner()
        ci = _FakeCiChecker()
        updater = SmbContainerUpdater(
            _make_config(tmp_path, enabled=False),
            cmd_runner=runner,
            ci_checker=ci,
        )

        outcome = updater.run_once()
        assert outcome.action == "disabled"
        assert runner.calls == []
        assert ci.calls == []

    def test_first_run_records_baseline_without_rebuilding(self, tmp_path: Path):
        sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        runner = _FakeCommandRunner(remote_sha=sha)
        ci = _FakeCiChecker()
        cfg = _make_config(tmp_path)
        updater = SmbContainerUpdater(cfg, cmd_runner=runner, ci_checker=ci)

        outcome = updater.run_once()
        assert outcome.action == "initialized"
        assert outcome.new_sha == sha
        assert not any(cmd[:2] == ["docker", "compose"] for cmd, _, _ in runner.calls)

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == sha
        assert saved["last_failed_sha"] is None

    def test_up_to_date_and_skipped_failed_commits_are_noops(self, tmp_path: Path):
        sha_ok = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        sha_bad = "cccc3333cccc3333cccc3333cccc3333cccc3333"
        cfg = _make_config(tmp_path)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": sha_ok, "last_failed_sha": sha_bad}),
            encoding="utf-8",
        )

        runner_same = _FakeCommandRunner(remote_sha=sha_ok)
        updater_same = SmbContainerUpdater(cfg, cmd_runner=runner_same)
        assert updater_same.run_once().action == "up_to_date"

        runner_bad = _FakeCommandRunner(remote_sha=sha_bad)
        updater_bad = SmbContainerUpdater(cfg, cmd_runner=runner_bad)
        assert updater_bad.run_once().action == "skipped_failed"
        assert not any(
            cmd[:2] == ["docker", "compose"] for cmd, _, _ in runner_bad.calls
        )

    def test_unrelated_commit_advances_state_without_rebuilding(self, tmp_path: Path):
        old_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        new_sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
        cfg = _make_config(tmp_path)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": old_sha, "last_failed_sha": None}),
            encoding="utf-8",
        )
        runner = _FakeCommandRunner(
            remote_sha=new_sha,
            changed_files=("src/mlgate_core/scheduler.py", "README.md"),
        )
        ci = _FakeCiChecker()
        updater = SmbContainerUpdater(cfg, cmd_runner=runner, ci_checker=ci)

        outcome = updater.run_once()
        assert outcome.action == "synced_no_rebuild"
        assert outcome.old_sha == old_sha
        assert outcome.new_sha == new_sha
        assert ci.calls == []
        assert not any(cmd[:2] == ["docker", "compose"] for cmd, _, _ in runner.calls)

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == new_sha

    def test_waits_when_ci_checks_have_not_passed(self, tmp_path: Path):
        old_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        new_sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
        cfg = _make_config(tmp_path)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": old_sha, "last_failed_sha": None}),
            encoding="utf-8",
        )
        runner = _FakeCommandRunner(remote_sha=new_sha)
        ci = _FakeCiChecker(passed=False)
        updater = SmbContainerUpdater(cfg, cmd_runner=runner, ci_checker=ci)

        outcome = updater.run_once()
        assert outcome.action == "waiting_ci"
        assert ci.calls == [("MLShukai/ml-infra", new_sha)]
        assert not any(cmd[:2] == ["docker", "compose"] for cmd, _, _ in runner.calls)

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == old_sha

    @pytest.mark.parametrize("changed_path", WATCHED_PATHS)
    def test_rebuilds_only_ml_smb_preserving_project_and_mounts(
        self, tmp_path: Path, changed_path: str
    ):
        old_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        new_sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
        cfg = _make_config(tmp_path)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": old_sha, "last_failed_sha": None}),
            encoding="utf-8",
        )
        runner = _FakeCommandRunner(
            remote_sha=new_sha,
            changed_files=(changed_path,),
            health_sequence=("starting", "healthy"),
        )
        ci = _FakeCiChecker(passed=True)
        clock = _FakeClock()
        updater = SmbContainerUpdater(
            cfg,
            cmd_runner=runner,
            ci_checker=ci,
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
            base_env={"MACVLAN_PARENT": "enp3s0"},
        )

        outcome = updater.run_once()
        assert outcome.action == "updated"
        assert outcome.old_sha == old_sha
        assert outcome.new_sha == new_sha

        compose_calls = [
            (cmd, env)
            for cmd, _, env in runner.calls
            if cmd[:2] == ["docker", "compose"] and "up" in cmd
        ]
        assert len(compose_calls) == 1
        compose_cmd, compose_env = compose_calls[0]
        assert "-p" in compose_cmd
        assert compose_cmd[compose_cmd.index("-p") + 1] == "nas_smb"
        assert "--build" in compose_cmd
        assert "--no-deps" in compose_cmd
        assert compose_cmd[-1] == "ml-smb"

        assert compose_env is not None
        assert compose_env["MACVLAN_PARENT"] == "enp3s0"
        assert (
            compose_env["ML_SMB_AUTHORIZED_KEYS"]
            == "ssh-ed25519 AAAAC3NzaTestKey ml-gate"
        )
        assert compose_env["SMB_USERS_VOLUME"] == "/volume1/ml/users"
        assert compose_env["SMB_DATASETS_VOLUME"] == "/volume1/ml/datasets"
        assert compose_env["SMB_IP"] == "192.168.250.3"
        assert "SMB_STATE_VOLUME" not in compose_env

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == new_sha
        assert saved["last_failed_sha"] is None

    def test_rolls_back_and_records_failed_sha_when_healthcheck_times_out(
        self, tmp_path: Path
    ):
        old_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        new_sha = "dddd4444dddd4444dddd4444dddd4444dddd4444"
        cfg = _make_config(tmp_path, health_timeout_s=6.0, health_poll_interval_s=2.0)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": old_sha, "last_failed_sha": None}),
            encoding="utf-8",
        )
        runner = _FakeCommandRunner(
            remote_sha=new_sha,
            health_sequence=("starting", "unhealthy", "unhealthy", "unhealthy"),
        )
        clock = _FakeClock()
        updater = SmbContainerUpdater(
            cfg,
            cmd_runner=runner,
            ci_checker=_FakeCiChecker(passed=True),
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
        )

        outcome = updater.run_once()
        assert outcome.action == "rolled_back"
        assert outcome.old_sha == old_sha
        assert outcome.new_sha == new_sha
        assert "healthy" in outcome.detail.lower()

        cmds = [cmd for cmd, _, _ in runner.calls]
        assert [
            "docker",
            "tag",
            "sha256:oldimage0001",
            "smb_container-ml-smb:latest",
        ] in cmds
        rollback_ups = [
            cmd
            for cmd in cmds
            if cmd[:2] == ["docker", "compose"] and "--no-build" in cmd
        ]
        assert len(rollback_ups) == 1
        assert rollback_ups[0][-1] == "ml-smb"

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == old_sha
        assert saved["last_failed_sha"] == new_sha

    def test_rolls_back_when_compose_up_build_fails(self, tmp_path: Path):
        old_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
        new_sha = "eeee5555eeee5555eeee5555eeee5555eeee5555"
        cfg = _make_config(tmp_path)
        cfg.state_file.write_text(
            json.dumps({"last_applied_sha": old_sha, "last_failed_sha": None}),
            encoding="utf-8",
        )
        runner = _FakeCommandRunner(
            remote_sha=new_sha,
            compose_up_rc=1,
            compose_up_stderr="Dockerfile syntax error",
        )
        updater = SmbContainerUpdater(
            cfg,
            cmd_runner=runner,
            ci_checker=_FakeCiChecker(passed=True),
        )

        outcome = updater.run_once()
        assert outcome.action == "rolled_back"
        assert "Dockerfile syntax error" in outcome.detail

        saved = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        assert saved["last_applied_sha"] == old_sha
        assert saved["last_failed_sha"] == new_sha

    def test_force_updates_even_on_first_run_and_without_watched_diff(
        self, tmp_path: Path
    ):
        sha = "ffff6666ffff6666ffff6666ffff6666ffff6666"
        cfg = _make_config(tmp_path)
        runner = _FakeCommandRunner(
            remote_sha=sha,
            changed_files=("README.md",),
            health_sequence=("healthy",),
        )
        updater = SmbContainerUpdater(
            cfg,
            cmd_runner=runner,
            ci_checker=_FakeCiChecker(passed=True),
        )

        outcome = updater.run_once(force=True)
        assert outcome.action == "updated"
        assert outcome.new_sha == sha


class TestGitHubCiChecker:
    @pytest.mark.parametrize(
        "payload,expected",
        [
            (
                {
                    "check_runs": [
                        {"status": "completed", "conclusion": "success"},
                        {"status": "completed", "conclusion": "skipped"},
                    ]
                },
                True,
            ),
            (
                {
                    "check_runs": [
                        {"status": "in_progress", "conclusion": None},
                    ]
                },
                False,
            ),
            (
                {
                    "check_runs": [
                        {"status": "completed", "conclusion": "failure"},
                    ]
                },
                False,
            ),
            ({"check_runs": []}, False),
        ],
    )
    def test_evaluates_check_runs_json(self, payload: dict[str, Any], expected: bool):
        class _FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_exc: object):
                return False

            def read(self) -> bytes:
                return json.dumps(payload).encode("utf-8")

        checker = GitHubCiChecker(opener=lambda _req, timeout=15.0: _FakeResponse())
        assert checker.is_passed("MLShukai/ml-infra", "deadbeef") is expected

    def test_returns_false_on_network_error(self):
        def _boom(_req: object, timeout: float = 15.0):
            raise urllib.error.URLError("offline")

        checker = GitHubCiChecker(opener=_boom)
        assert checker.is_passed("MLShukai/ml-infra", "deadbeef") is False

    def test_returns_false_on_http_error(self):
        def _http_err(_req: object, timeout: float = 15.0):
            raise urllib.error.HTTPError(
                "https://api.github.com/...",
                403,
                "rate limited",
                Message(),
                BytesIO(b"{}"),
            )

        checker = GitHubCiChecker(opener=_http_err)
        assert checker.is_passed("MLShukai/ml-infra", "deadbeef") is False
