"""Tests for ``ResticBackupRunner``."""

import stat
from datetime import UTC, datetime
from pathlib import Path

from mlgate_adapters.git.backup import CommandOutput, ResticBackupRunner
from mlgate_adapters.sqlite.registry import SqliteRegistry


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _FakeCmdRunner:
    def __init__(self, *, fail_cmds: set[tuple[str, ...]] | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.fail_cmds = fail_cmds or set()

    def run(
        self,
        args: list[str] | tuple[str, ...],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandOutput:
        _ = cwd
        arg_list = list(args)
        self.calls.append((arg_list, dict(env) if env is not None else None))
        for pattern in self.fail_cmds:
            if all(tok in arg_list for tok in pattern):
                return CommandOutput(returncode=1, stdout="", stderr="simulated error")
        return CommandOutput(returncode=0, stdout="ok", stderr="")


class TestResticBackupRunner:
    async def test_runs_local_and_remote_backups_and_writes_textfile_atomically(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "registry.db"
        reg = SqliteRegistry(db_path)
        reg.set_bot_state("test_key", "test_val")

        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=UTC)
        snapshot_dir = tmp_path / "snapshot"
        local_repo = tmp_path / "local-repo"
        textfile = tmp_path / "prom" / "mlgate_backup.prom"
        sftp_key = tmp_path / "backup_sftp_ed25519"
        extra_cfg = tmp_path / "pve-tokens.json"
        extra_cfg.write_text("{}", encoding="utf-8")

        cmd = _FakeCmdRunner()
        runner = ResticBackupRunner(
            registry=reg,
            snapshot_dir=snapshot_dir,
            local_repo=local_repo,
            remote_repo="sftp:backup@10.0.0.10:/data/mlgate-backup",
            restic_password="test-restic-password",
            backup_sftp_key_path=sftp_key,
            backup_textfile_path=textfile,
            extra_paths=[extra_cfg],
            clock=_StaticClock(now),
            cmd_runner=cmd,  # type: ignore[arg-type]
        )

        try:
            res = await runner.run_backup()
        finally:
            reg.close()

        assert res.local_ok is True
        assert res.remote_ok is True
        assert res.local_error is None
        assert res.remote_error is None
        assert (snapshot_dir / "registry.db").is_file()

        assert len(cmd.calls) == 4
        local_backup, local_forget, remote_backup, remote_forget = cmd.calls
        assert local_backup[0][:4] == ["restic", "-r", str(local_repo), "backup"]
        assert str(snapshot_dir / "registry.db") in local_backup[0]
        assert str(extra_cfg) in local_backup[0]
        assert local_backup[1] is not None
        assert local_backup[1]["RESTIC_PASSWORD"] == "test-restic-password"
        assert "--keep-hourly" in local_forget[0]
        assert "--prune" in local_forget[0]

        assert "sftp.args=" in " ".join(remote_backup[0])
        assert "BatchMode=yes" in " ".join(remote_backup[0])
        assert str(sftp_key) in " ".join(remote_backup[0])
        assert "forget" in remote_forget[0]

        ts = int(now.timestamp())
        prom_text = textfile.read_text(encoding="utf-8")
        assert (
            f'mlgate_backup_last_success_timestamp_seconds{{target="local"}} {ts}'
            in prom_text
        )
        assert (
            f'mlgate_backup_last_success_timestamp_seconds{{target="remote"}} {ts}'
            in prom_text
        )
        assert stat.S_IMODE(textfile.stat().st_mode) == 0o644
        assert list(textfile.parent.glob("*.tmp")) == []

    async def test_preserves_previous_remote_timestamp_when_remote_fails(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "registry.db")
        t1 = datetime(2026, 12, 16, 14, 0, 0, tzinfo=UTC)
        t2 = datetime(2026, 12, 16, 15, 0, 0, tzinfo=UTC)
        textfile = tmp_path / "mlgate_backup.prom"
        textfile.write_text(
            f'mlgate_backup_last_success_timestamp_seconds{{target="local"}} {int(t1.timestamp())}\n'
            f'mlgate_backup_last_success_timestamp_seconds{{target="remote"}} {int(t1.timestamp())}\n',
            encoding="utf-8",
        )

        cmd = _FakeCmdRunner(fail_cmds={("sftp:backup@10.0.0.10:/repo", "backup")})
        runner = ResticBackupRunner(
            registry=reg,
            snapshot_dir=tmp_path / "snapshot",
            local_repo=tmp_path / "local-repo",
            remote_repo="sftp:backup@10.0.0.10:/repo",
            backup_textfile_path=textfile,
            clock=_StaticClock(t2),
            cmd_runner=cmd,  # type: ignore[arg-type]
        )

        try:
            res = await runner.run_backup()
        finally:
            reg.close()

        assert res.local_ok is True
        assert res.remote_ok is False
        assert res.remote_error is not None
        prom_text = textfile.read_text(encoding="utf-8")
        assert (
            f'mlgate_backup_last_success_timestamp_seconds{{target="local"}} {int(t2.timestamp())}'
            in prom_text
        )
        assert (
            f'mlgate_backup_last_success_timestamp_seconds{{target="remote"}} {int(t1.timestamp())}'
            in prom_text
        )
