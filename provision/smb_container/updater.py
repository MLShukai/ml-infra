#!/usr/bin/env python3
"""Self-contained auto-updater sidecar for the ``ml-smb`` Docker container.

Polls the upstream ``ml-infra`` git repository, verifies GitHub CI check runs,
rebuilds and recreates only the ``ml-smb`` service when ``provision/smb_container/``
changes, and rolls back automatically if the updated container fails to become
healthy.
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, Self, cast

WATCHED_PATHS: tuple[str, ...] = (
    "provision/smb_container/Dockerfile",
    "provision/smb_container/entrypoint.sh",
    "provision/smb_container/smb.conf",
    "provision/smb_container/compose.smb.yaml",
)

_MOUNT_TARGET_TO_ENV: dict[str, str] = {
    "/srv/ml/users": "SMB_USERS_VOLUME",
    "/srv/ml/datasets": "SMB_DATASETS_VOLUME",
    "/var/lib/samba/private": "SMB_SAMBA_PRIVATE_VOLUME",
    "/etc/samba": "SMB_SAMBA_ETC_VOLUME",
    "/var/lib/ml-smb": "SMB_STATE_VOLUME",
}

_PASSTHROUGH_ENV_KEYS: tuple[str, ...] = (
    "ML_SMB_AUTHORIZED_KEYS",
    "MACVLAN_PARENT",
    "SMB_IP",
    "SMB_SUBNET",
    "SMB_GATEWAY",
    "SMB_USERS_VOLUME",
    "SMB_DATASETS_VOLUME",
    "SMB_SAMBA_PRIVATE_VOLUME",
    "SMB_SAMBA_ETC_VOLUME",
    "SMB_STATE_VOLUME",
)

_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

type SleepFn = Callable[[float], None]
type MonotonicFn = Callable[[], float]
type UrlOpener = Callable[..., Any]
type UpdateAction = Literal[
    "disabled",
    "initialized",
    "up_to_date",
    "skipped_failed",
    "waiting_ci",
    "synced_no_rebuild",
    "updated",
    "rolled_back",
    "error",
]

_logger = logging.getLogger("ml_smb_updater")


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result from executing a subprocess command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


class CommandRunner(Protocol):
    """Injectable subprocess runner for git and docker commands."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult: ...


class _SubprocessCommandRunner:
    """Default ``CommandRunner`` backed by ``subprocess.run``."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        merged_env: dict[str, str] | None = None
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update(env)
        proc = subprocess.run(
            list(args),
            cwd=cwd,
            env=merged_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )


class CiChecker(Protocol):
    """Checks whether CI checks have passed for a given git commit SHA."""

    def is_passed(self, github_repo: str, commit_sha: str) -> bool: ...


class GitHubCiChecker:
    """GitHub REST API check-runs verifier using stdlib ``urllib``."""

    def __init__(
        self,
        *,
        opener: UrlOpener | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._opener: UrlOpener = (
            opener if opener is not None else urllib.request.urlopen
        )
        self._timeout_s = timeout_s

    def is_passed(self, github_repo: str, commit_sha: str) -> bool:
        url = (
            f"https://api.github.com/repos/{github_repo}"
            f"/commits/{commit_sha}/check-runs"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "ml-smb-updater",
            },
        )
        try:
            with self._opener(req, timeout=self._timeout_s) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    return False
                raw = resp.read()
            parsed = cast(object, json.loads(raw.decode("utf-8")))
        except (urllib.error.URLError, OSError, ValueError, UnicodeDecodeError):
            return False

        if not isinstance(parsed, dict):
            return False
        runs = cast(dict[str, object], parsed).get("check_runs")
        if not isinstance(runs, list) or not runs:
            return False
        for item in cast(list[object], runs):
            if not isinstance(item, dict):
                return False
            run = cast(dict[str, object], item)
            if run.get("status") != "completed":
                return False
            if run.get("conclusion") not in {"success", "neutral", "skipped"}:
                return False
        return True


def _parse_bool(raw: str, env_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid boolean for {env_name}: {raw!r}")


def _parse_positive_float(raw: str, env_name: str) -> float:
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid float for {env_name}: {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{env_name} must be positive, got {value}")
    return value


@dataclass(frozen=True, slots=True)
class UpdaterConfig:
    """Runtime settings for ``SmbContainerUpdater``."""

    repo_url: str = "https://github.com/MLShukai/ml-infra.git"
    branch: str = "main"
    github_repo: str | None = "MLShukai/ml-infra"
    repo_dir: Path = Path("/var/lib/ml-smb/updater-repo")
    state_file: Path = Path("/var/lib/ml-smb/updater-state.json")
    container_name: str = "ml-smb"
    service_name: str = "ml-smb"
    compose_rel_path: str = "provision/smb_container/compose.smb.yaml"
    poll_interval_s: float = 300.0
    health_timeout_s: float = 90.0
    health_poll_interval_s: float = 3.0
    enabled: bool = True

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Self:
        """Build validated ``UpdaterConfig`` from environment variables."""
        env = os.environ if environ is None else environ

        enabled = _parse_bool(
            env.get("ML_SMB_AUTO_UPDATE", "true"), "ML_SMB_AUTO_UPDATE"
        )
        repo_url = (
            env.get(
                "ML_SMB_REPO_URL", "https://github.com/MLShukai/ml-infra.git"
            ).strip()
            or "https://github.com/MLShukai/ml-infra.git"
        )
        branch = env.get("ML_SMB_BRANCH", "main").strip() or "main"

        if "ML_SMB_GITHUB_REPO" in env:
            raw_gh = env["ML_SMB_GITHUB_REPO"].strip()
            github_repo: str | None = raw_gh or None
        else:
            github_repo = "MLShukai/ml-infra"

        poll_interval_s = _parse_positive_float(
            env.get("ML_SMB_UPDATE_INTERVAL_SECONDS", "300"),
            "ML_SMB_UPDATE_INTERVAL_SECONDS",
        )
        health_timeout_s = _parse_positive_float(
            env.get("ML_SMB_HEALTH_TIMEOUT_SECONDS", "90"),
            "ML_SMB_HEALTH_TIMEOUT_SECONDS",
        )
        repo_dir = Path(
            env.get("ML_SMB_REPO_DIR", "/var/lib/ml-smb/updater-repo").strip()
            or "/var/lib/ml-smb/updater-repo"
        )
        state_file = Path(
            env.get("ML_SMB_STATE_FILE", "/var/lib/ml-smb/updater-state.json").strip()
            or "/var/lib/ml-smb/updater-state.json"
        )
        container_name = env.get("ML_SMB_CONTAINER_NAME", "ml-smb").strip() or "ml-smb"

        return cls(
            repo_url=repo_url,
            branch=branch,
            github_repo=github_repo,
            repo_dir=repo_dir,
            state_file=state_file,
            container_name=container_name,
            poll_interval_s=poll_interval_s,
            health_timeout_s=health_timeout_s,
            enabled=enabled,
        )


@dataclass(frozen=True, slots=True)
class UpdaterState:
    """Persisted commit tracking state for ``SmbContainerUpdater``."""

    last_applied_sha: str | None = None
    last_failed_sha: str | None = None


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    """Result of a single ``SmbContainerUpdater.run_once`` pass."""

    action: UpdateAction
    old_sha: str | None = None
    new_sha: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class _ContainerSnapshot:
    project_name: str
    image_id: str | None
    image_name: str | None
    inherited_env: dict[str, str]


class SmbContainerUpdater:
    """Poll git, verify CI, rebuild ``ml-smb``, and roll back on failure."""

    def __init__(
        self,
        config: UpdaterConfig,
        *,
        cmd_runner: CommandRunner | None = None,
        ci_checker: CiChecker | None = None,
        sleep_fn: SleepFn | None = None,
        monotonic_fn: MonotonicFn = time.monotonic,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._cmd: CommandRunner = (
            cmd_runner if cmd_runner is not None else _SubprocessCommandRunner()
        )
        self._ci: CiChecker = (
            ci_checker if ci_checker is not None else GitHubCiChecker()
        )
        self._stop_event = threading.Event()
        self._sleep: SleepFn = (
            sleep_fn if sleep_fn is not None else self._interruptible_sleep
        )
        self._monotonic = monotonic_fn
        self._base_env: dict[str, str] = (
            dict(os.environ) if base_env is None else dict(base_env)
        )

    def _interruptible_sleep(self, seconds: float) -> None:
        self._stop_event.wait(seconds)

    def request_stop(self) -> None:
        """Signal ``run_forever`` to stop promptly."""
        self._stop_event.set()

    def run_once(self, *, force: bool = False) -> UpdateOutcome:
        """Execute a single update check and apply if needed."""
        if not self._config.enabled and not force:
            return UpdateOutcome(action="disabled")

        try:
            target_sha = self._fetch_remote_sha()
        except RuntimeError as exc:
            _logger.warning("Failed to fetch remote commit: %s", exc)
            return UpdateOutcome(action="error", detail=str(exc))

        state = self._load_state()
        old_sha = state.last_applied_sha

        if old_sha is None and not force:
            self._save_state(UpdaterState(last_applied_sha=target_sha))
            _logger.info("Initialized baseline commit at %s", target_sha[:12])
            return UpdateOutcome(action="initialized", new_sha=target_sha)

        if not force and target_sha == old_sha:
            return UpdateOutcome(
                action="up_to_date", old_sha=old_sha, new_sha=target_sha
            )

        if not force and target_sha == state.last_failed_sha:
            return UpdateOutcome(
                action="skipped_failed",
                old_sha=old_sha,
                new_sha=target_sha,
                detail="Commit previously failed and was rolled back",
            )

        if (
            not force
            and old_sha is not None
            and not self._has_watched_changes(old_sha, target_sha)
        ):
            self._save_state(
                UpdaterState(
                    last_applied_sha=target_sha,
                    last_failed_sha=state.last_failed_sha,
                )
            )
            _logger.info(
                "No ml-smb changes between %s and %s; skipping rebuild",
                old_sha[:12],
                target_sha[:12],
            )
            return UpdateOutcome(
                action="synced_no_rebuild", old_sha=old_sha, new_sha=target_sha
            )

        if self._config.github_repo and not self._ci.is_passed(
            self._config.github_repo, target_sha
        ):
            _logger.info(
                "CI checks have not passed yet for %s; deferring update",
                target_sha[:12],
            )
            return UpdateOutcome(
                action="waiting_ci", old_sha=old_sha, new_sha=target_sha
            )

        snapshot = self._inspect_container()
        compose_env = self._build_compose_env(snapshot)
        compose_file = self._config.repo_dir / self._config.compose_rel_path

        try:
            self._checkout(target_sha)
            self._compose_up(
                project_name=snapshot.project_name,
                compose_file=compose_file,
                compose_env=compose_env,
                build=True,
            )
            self._wait_for_healthy()
        except RuntimeError as exc:
            _logger.error(
                "Update to %s failed (%s); attempting rollback to %s",
                target_sha[:12],
                exc,
                old_sha[:12] if old_sha else "previous image",
            )
            self._rollback(
                old_sha=old_sha,
                snapshot=snapshot,
                compose_file=compose_file,
                compose_env=compose_env,
            )
            self._save_state(
                UpdaterState(last_applied_sha=old_sha, last_failed_sha=target_sha)
            )
            return UpdateOutcome(
                action="rolled_back",
                old_sha=old_sha,
                new_sha=target_sha,
                detail=str(exc),
            )

        self._save_state(
            UpdaterState(last_applied_sha=target_sha, last_failed_sha=None)
        )
        _logger.info(
            "Successfully updated %s (%s -> %s)",
            self._config.service_name,
            old_sha[:12] if old_sha else "none",
            target_sha[:12],
        )
        return UpdateOutcome(action="updated", old_sha=old_sha, new_sha=target_sha)

    def run_forever(self, *, max_iterations: int | None = None) -> None:
        """Poll continuously until stopped or ``max_iterations`` is reached."""
        iterations = 0
        while not self._stop_event.is_set():
            outcome = self.run_once()
            _logger.info(
                "Poll result: action=%s old=%s new=%s %s",
                outcome.action,
                outcome.old_sha[:12] if outcome.old_sha else "-",
                outcome.new_sha[:12] if outcome.new_sha else "-",
                outcome.detail,
            )
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if self._stop_event.is_set():
                break
            self._sleep(self._config.poll_interval_s)

    def _fetch_remote_sha(self) -> str:
        git_dir = self._config.repo_dir / ".git"
        if not git_dir.exists():
            self._config.repo_dir.parent.mkdir(parents=True, exist_ok=True)
            clone_res = self._cmd.run(
                [
                    "git",
                    "clone",
                    "--branch",
                    self._config.branch,
                    self._config.repo_url,
                    str(self._config.repo_dir),
                ]
            )
            if clone_res.returncode != 0:
                detail = clone_res.stderr.strip() or clone_res.stdout.strip()
                raise RuntimeError(f"git clone failed: {detail}")
        else:
            fetch_res = self._cmd.run(
                [
                    "git",
                    "-C",
                    str(self._config.repo_dir),
                    "fetch",
                    "--prune",
                    "origin",
                    self._config.branch,
                ]
            )
            if fetch_res.returncode != 0:
                detail = fetch_res.stderr.strip() or fetch_res.stdout.strip()
                raise RuntimeError(f"git fetch failed: {detail}")

        rev_res = self._cmd.run(
            [
                "git",
                "-C",
                str(self._config.repo_dir),
                "rev-parse",
                f"origin/{self._config.branch}",
            ]
        )
        sha = rev_res.stdout.strip()
        if rev_res.returncode != 0 or not sha:
            detail = rev_res.stderr.strip() or rev_res.stdout.strip()
            raise RuntimeError(f"git rev-parse failed: {detail}")
        return sha

    def _has_watched_changes(self, old_sha: str, new_sha: str) -> bool:
        diff_res = self._cmd.run(
            [
                "git",
                "-C",
                str(self._config.repo_dir),
                "diff",
                "--name-only",
                f"{old_sha}..{new_sha}",
                "--",
                "provision/smb_container/",
            ]
        )
        if diff_res.returncode != 0:
            return True
        changed = {
            line.strip() for line in diff_res.stdout.splitlines() if line.strip()
        }
        return bool(changed.intersection(WATCHED_PATHS))

    def _checkout(self, commit_sha: str) -> None:
        res = self._cmd.run(
            [
                "git",
                "-C",
                str(self._config.repo_dir),
                "checkout",
                "--force",
                commit_sha,
            ]
        )
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip()
            raise RuntimeError(f"git checkout {commit_sha} failed: {detail}")

    def _inspect_container(self) -> _ContainerSnapshot:
        res = self._cmd.run(["docker", "inspect", self._config.container_name])
        if res.returncode != 0 or not res.stdout.strip():
            return _ContainerSnapshot(
                project_name="smb_container",
                image_id=None,
                image_name=None,
                inherited_env={},
            )
        try:
            parsed = cast(object, json.loads(res.stdout))
        except ValueError:
            return _ContainerSnapshot(
                project_name="smb_container",
                image_id=None,
                image_name=None,
                inherited_env={},
            )
        if (
            not isinstance(parsed, list)
            or not parsed
            or not isinstance(parsed[0], dict)
        ):
            return _ContainerSnapshot(
                project_name="smb_container",
                image_id=None,
                image_name=None,
                inherited_env={},
            )

        info = cast(dict[str, Any], parsed[0])
        config_obj = cast(dict[str, Any], info.get("Config") or {})
        labels = cast(dict[str, Any], config_obj.get("Labels") or {})
        project_name = str(labels.get("com.docker.compose.project") or "smb_container")
        raw_image_id = info.get("Image")
        image_id = (
            str(raw_image_id)
            if isinstance(raw_image_id, str) and raw_image_id
            else None
        )
        raw_image_name = config_obj.get("Image")
        image_name = (
            str(raw_image_name)
            if isinstance(raw_image_name, str) and raw_image_name
            else None
        )

        inherited: dict[str, str] = {}
        for item in cast(list[object], config_obj.get("Env") or []):
            if isinstance(item, str) and item.startswith("ML_SMB_AUTHORIZED_KEYS="):
                val = item.split("=", 1)[1]
                if val:
                    inherited["ML_SMB_AUTHORIZED_KEYS"] = val

        for mount in cast(list[object], info.get("Mounts") or []):
            if not isinstance(mount, dict):
                continue
            mount_map = cast(dict[str, Any], mount)
            if mount_map.get("Type") != "bind":
                continue
            dest = mount_map.get("Destination")
            src = mount_map.get("Source")
            if (
                isinstance(dest, str)
                and isinstance(src, str)
                and dest in _MOUNT_TARGET_TO_ENV
            ):
                inherited[_MOUNT_TARGET_TO_ENV[dest]] = src

        net_settings = cast(dict[str, Any], info.get("NetworkSettings") or {})
        networks = cast(dict[str, Any], net_settings.get("Networks") or {})
        for net_cfg in networks.values():
            if not isinstance(net_cfg, dict):
                continue
            ip_addr = cast(dict[str, Any], net_cfg).get("IPAddress")
            if isinstance(ip_addr, str) and ip_addr:
                inherited["SMB_IP"] = ip_addr
                break

        return _ContainerSnapshot(
            project_name=project_name,
            image_id=image_id,
            image_name=image_name,
            inherited_env=inherited,
        )

    def _build_compose_env(self, snapshot: _ContainerSnapshot) -> dict[str, str]:
        out: dict[str, str] = {}
        for key in _PASSTHROUGH_ENV_KEYS:
            val = self._base_env.get(key, "")
            if val:
                out[key] = val
        for key, val in snapshot.inherited_env.items():
            if not out.get(key):
                out[key] = val
        return out

    def _compose_up(
        self,
        *,
        project_name: str,
        compose_file: Path,
        compose_env: Mapping[str, str],
        build: bool,
    ) -> None:
        args = [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            str(compose_file),
            "up",
            "-d",
            "--no-deps",
            "--build" if build else "--no-build",
            self._config.service_name,
        ]
        res = self._cmd.run(args, cwd=compose_file.parent, env=compose_env)
        if res.returncode != 0:
            detail = (
                res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            )
            raise RuntimeError(f"docker compose up failed: {detail}")

    def _wait_for_healthy(self) -> None:
        deadline = self._monotonic() + self._config.health_timeout_s
        last_status = "unknown"
        while True:
            res = self._cmd.run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                    self._config.container_name,
                ]
            )
            if res.returncode == 0:
                last_status = res.stdout.strip()
                if last_status in {"healthy", "running"}:
                    return
            if self._monotonic() >= deadline:
                raise RuntimeError(
                    f"Container {self._config.container_name} did not become healthy "
                    f"within {self._config.health_timeout_s:.0f}s (last status: {last_status})"
                )
            self._sleep(self._config.health_poll_interval_s)

    def _rollback(
        self,
        *,
        old_sha: str | None,
        snapshot: _ContainerSnapshot,
        compose_file: Path,
        compose_env: Mapping[str, str],
    ) -> None:
        if old_sha is not None:
            try:
                self._checkout(old_sha)
            except RuntimeError as exc:
                _logger.error("Rollback git checkout failed: %s", exc)
        if snapshot.image_id and snapshot.image_name:
            tag_res = self._cmd.run(
                ["docker", "tag", snapshot.image_id, snapshot.image_name]
            )
            if tag_res.returncode != 0:
                _logger.error(
                    "Rollback docker tag failed: %s",
                    tag_res.stderr.strip() or tag_res.stdout.strip(),
                )
        try:
            self._compose_up(
                project_name=snapshot.project_name,
                compose_file=compose_file,
                compose_env=compose_env,
                build=False,
            )
        except RuntimeError as exc:
            _logger.error("Rollback docker compose up failed: %s", exc)

    def _load_state(self) -> UpdaterState:
        if not self._config.state_file.is_file():
            return UpdaterState()
        try:
            parsed = cast(
                object, json.loads(self._config.state_file.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError) as exc:
            _logger.warning(
                "Ignoring unreadable state file %s: %s", self._config.state_file, exc
            )
            return UpdaterState()
        if not isinstance(parsed, dict):
            return UpdaterState()
        data = cast(dict[str, object], parsed)
        applied = data.get("last_applied_sha")
        failed = data.get("last_failed_sha")
        return UpdaterState(
            last_applied_sha=applied if isinstance(applied, str) and applied else None,
            last_failed_sha=failed if isinstance(failed, str) and failed else None,
        )

    def _save_state(self, state: UpdaterState) -> None:
        parent = self._config.state_file.parent
        parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                {
                    "last_applied_sha": state.last_applied_sha,
                    "last_failed_sha": state.last_failed_sha,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=f".{self._config.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self._config.state_file)
        except OSError:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``ml-smb-updater``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Auto-updater sidecar for the ml-smb Docker container."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single update check and exit.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force rebuild/update even if baseline is uninitialized or unchanged.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    config = UpdaterConfig.from_env()
    updater = SmbContainerUpdater(config)

    def _handle_signal(_signum: int, _frame: object) -> None:
        _logger.info("Shutdown signal received; stopping updater loop.")
        updater.request_stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if args.once:
        outcome = updater.run_once(force=args.force)
        _logger.info("Result: %s", outcome)
        return 1 if outcome.action in {"rolled_back", "error"} else 0

    updater.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
