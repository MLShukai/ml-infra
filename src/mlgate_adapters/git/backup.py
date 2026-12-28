"""Restic backup runner and Prometheus textfile exporter implementing ``BackupRunner``."""

import asyncio
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from mlgate_adapters.sqlite.registry import SqliteRegistry
from mlgate_core.ports import Clock
from mlgate_core.types import BackupResult


@dataclass(frozen=True, slots=True)
class CommandOutput:
    """Result returned by ``CommandRunner``."""

    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """Subprocess execution abstraction using argument lists only."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput: ...


class SubprocessCommandRunner:
    """Default ``CommandRunner`` invoking ``subprocess.run`` without a shell."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput:
        completed = subprocess.run(
            list(args),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=False,
            capture_output=True,
            text=True,
        )
        return CommandOutput(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


_METRIC_NAME = "mlgate_backup_last_success_timestamp_seconds"
_METRIC_LINE_RE = re.compile(
    rf'^{_METRIC_NAME}\{{target="(local|remote)"\}}\s+(\d+(?:\.\d+)?)\s*$'
)


def _read_existing_timestamps(textfile_path: Path) -> dict[str, int]:
    timestamps: dict[str, int] = {}
    if not textfile_path.is_file():
        return timestamps
    for line in textfile_path.read_text(encoding="utf-8").splitlines():
        match = _METRIC_LINE_RE.match(line.strip())
        if match is not None:
            timestamps[match.group(1)] = int(float(match.group(2)))
    return timestamps


def _write_textfile_atomic(textfile_path: Path, timestamps: dict[str, int]) -> None:
    textfile_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# HELP {_METRIC_NAME} Unix timestamp of last successful restic backup.",
        f"# TYPE {_METRIC_NAME} gauge",
    ]
    for target in ("local", "remote"):
        if target in timestamps:
            lines.append(f'{_METRIC_NAME}{{target="{target}"}} {timestamps[target]}')
    payload = "\n".join(lines) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{textfile_path.name}.",
        suffix=".tmp",
        dir=textfile_path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, textfile_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class ResticBackupRunner:
    """``BackupRunner`` creating SQLite snapshots and pushing to local/remote restic."""

    def __init__(
        self,
        *,
        registry: SqliteRegistry,
        snapshot_dir: Path,
        local_repo: Path | None = None,
        remote_repo: str | None = None,
        restic_password: str | None = None,
        backup_sftp_key_path: Path | None = None,
        backup_textfile_path: Path | None = None,
        extra_paths: Sequence[Path] = (),
        clock: Clock | None = None,
        cmd_runner: CommandRunner | None = None,
    ) -> None:
        self._registry = registry
        self._snapshot_dir = snapshot_dir
        self._local_repo = local_repo
        self._remote_repo = remote_repo
        self._restic_password = restic_password
        self._backup_sftp_key_path = backup_sftp_key_path
        self._backup_textfile_path = backup_textfile_path
        self._extra_paths = tuple(extra_paths)
        self._clock = clock
        self._cmd = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()

    def _now_unix(self) -> int:
        now = self._clock.now() if self._clock is not None else datetime.now(UTC)
        return int(now.timestamp())

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self._restic_password:
            env["RESTIC_PASSWORD"] = self._restic_password
        return env

    def _run_restic_target(
        self,
        repo: str,
        paths: Sequence[Path],
        *,
        is_sftp: bool,
    ) -> tuple[bool, str | None]:
        env = self._build_env()
        base_args: list[str] = ["restic", "-r", repo]
        if is_sftp:
            # Force non-interactive SSH options for unattended systemd and E2E runs.
            sftp_parts: list[str] = []
            if self._backup_sftp_key_path is not None:
                sftp_parts.extend(
                    [
                        "-i",
                        shlex.quote(str(self._backup_sftp_key_path)),
                        "-o",
                        "IdentitiesOnly=yes",
                    ]
                )
            sftp_parts.extend(
                [
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=accept-new",
                ]
            )
            base_args.extend(["-o", f"sftp.args={' '.join(sftp_parts)}"])

        backup_args = [*base_args, "backup", *(str(p) for p in paths)]
        backup_res = self._cmd.run(backup_args, env=env)
        if backup_res.returncode != 0:
            err = backup_res.stderr.strip() or backup_res.stdout.strip()
            return False, f"restic backup failed: {err}"

        forget_args = [
            *base_args,
            "forget",
            "--keep-hourly",
            "48",
            "--keep-daily",
            "30",
            "--keep-weekly",
            "12",
            "--prune",
        ]
        forget_res = self._cmd.run(forget_args, env=env)
        if forget_res.returncode != 0:
            err = forget_res.stderr.strip() or forget_res.stdout.strip()
            return False, f"restic forget failed: {err}"

        return True, None

    def _execute_sync(self) -> BackupResult:
        snapshot_path = self._snapshot_dir / "registry.db"
        self._registry.backup_to(snapshot_path)

        paths: list[Path] = [snapshot_path]
        for extra in self._extra_paths:
            if extra.exists() and extra not in paths:
                paths.append(extra)

        if self._local_repo is not None:
            try:
                local_ok, local_error = self._run_restic_target(
                    str(self._local_repo), paths, is_sftp=False
                )
            except Exception as exc:
                local_ok, local_error = False, str(exc)
        else:
            local_ok, local_error = False, "local_repo is not configured"

        if self._remote_repo is not None:
            try:
                remote_ok, remote_error = self._run_restic_target(
                    self._remote_repo,
                    paths,
                    is_sftp=self._remote_repo.startswith("sftp:"),
                )
            except Exception as exc:
                remote_ok, remote_error = False, str(exc)
        else:
            remote_ok, remote_error = False, "remote_repo is not configured"

        if self._backup_textfile_path is not None:
            now_ts = self._now_unix()
            timestamps = _read_existing_timestamps(self._backup_textfile_path)
            if local_ok:
                timestamps["local"] = now_ts
            if remote_ok:
                timestamps["remote"] = now_ts
            _write_textfile_atomic(self._backup_textfile_path, timestamps)

        return BackupResult(
            local_ok=local_ok,
            remote_ok=remote_ok,
            local_error=local_error,
            remote_error=remote_error,
        )

    async def run_backup(self) -> BackupResult:
        """Create a consistent SQLite snapshot and back up to local & remote repos."""
        return await asyncio.to_thread(self._execute_sync)
