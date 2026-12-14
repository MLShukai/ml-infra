"""Challenger regression tests for ``SqliteRegistry`` WAL concurrency, partial indexes, and snapshots."""

import concurrent.futures
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mlgate_adapters.sqlite import SCHEMA_VERSION, SqliteRegistry


def _dt(minute: int = 0) -> datetime:
    return datetime(2026, 12, 14, 12, minute, 0, tzinfo=UTC)


class TestSqliteWalConcurrencyAndPartialIndexes:
    def test_wal_concurrent_readers_and_writers_across_connections(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "registry.db"
        init_reg = SqliteRegistry(db_path)
        init_reg.close()

        errors: list[tuple[str, int, str, str]] = []

        def writer(worker_id: int, base_uid: int) -> None:
            reg = SqliteRegistry(db_path)
            try:
                for idx in range(20):
                    user = reg.create_user(
                        discord_id=f"d-{worker_id}-{idx}",
                        username=f"u_{worker_id}_{idx}",
                        uid=base_uid + idx,
                        ts_email=f"u{worker_id}_{idx}@example.com",
                        is_admin=False,
                        created_at=_dt(idx % 60),
                    )
                    reg.set_bot_state(f"writer-{worker_id}", str(idx))
                    if idx % 5 == 0:
                        reg.mark_user_deleted(user.id, _dt((idx + 1) % 60))
                        reg.create_user(
                            discord_id=f"d-{worker_id}-{idx}",
                            username=f"u_{worker_id}_{idx}",
                            uid=base_uid + 1000 + idx,
                            ts_email=f"u{worker_id}_{idx}_re@example.com",
                            is_admin=True,
                            created_at=_dt((idx + 2) % 60),
                        )
            except Exception as exc:
                errors.append(("writer", worker_id, type(exc).__name__, str(exc)))
            finally:
                reg.close()

        def reader(reader_id: int) -> None:
            reg = SqliteRegistry(db_path)
            try:
                for _ in range(30):
                    live_users = reg.list_users(include_deleted=False)
                    assert all(not u.deleted for u in live_users)
                    _ = reg.get_bot_state("writer-0")
            except Exception as exc:
                errors.append(("reader", reader_id, type(exc).__name__, str(exc)))
            finally:
                reg.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futs = [
                pool.submit(writer, 0, 20000),
                pool.submit(writer, 1, 30000),
                pool.submit(reader, 0),
                pool.submit(reader, 1),
                pool.submit(reader, 2),
            ]
            for fut in futs:
                fut.result()

        assert errors == []

        verify = SqliteRegistry(db_path)
        try:
            assert len(verify.list_users(include_deleted=False)) == 40
            assert len(verify.list_users(include_deleted=True)) == 48
        finally:
            verify.close()

    def test_deleted_user_reregistration_with_same_username_and_discord_id(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "rereg.db"
        reg = SqliteRegistry(db_path)
        try:
            uid1 = reg.allocate_next_uid()
            u1 = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=uid1,
                ts_email="alice1@example.com",
                is_admin=False,
                created_at=_dt(0),
            )
            reg.add_ssh_key(
                user_id=u1.id,
                key="ssh-ed25519 AAAA first",
                comment="first",
                fingerprint="SHA256:first",
                added_at=_dt(0),
            )

            # Live partial unique indexes block a second active user with same name or discord_id.
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_user(
                    discord_id="d-other",
                    username="alice",
                    uid=20099,
                    ts_email="other@example.com",
                    is_admin=False,
                    created_at=_dt(1),
                )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_user(
                    discord_id="d-alice",
                    username="other",
                    uid=20098,
                    ts_email="other@example.com",
                    is_admin=False,
                    created_at=_dt(1),
                )

            # Soft-delete u1, then re-register twice with same username and discord_id.
            reg.mark_user_deleted(u1.id, _dt(5))
            uid2 = reg.allocate_next_uid()
            assert uid2 == uid1 + 1
            u2 = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=uid2,
                ts_email="alice2@example.com",
                is_admin=True,
                created_at=_dt(6),
            )
            reg.mark_user_deleted(u2.id, _dt(7))
            uid3 = reg.allocate_next_uid()
            assert uid3 == uid2 + 1
            u3 = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=uid3,
                ts_email="alice3@example.com",
                is_admin=False,
                created_at=_dt(8),
            )

            assert len({u1.id, u2.id, u3.id}) == 3
            assert len({u1.uid, u2.uid, u3.uid}) == 3
            assert reg.get_user_by_username("alice") == u3
            assert reg.get_user_by_discord_id("d-alice") == u3
            assert reg.list_ssh_keys(u3.id) == []
            assert len(reg.list_ssh_keys(u1.id)) == 1
        finally:
            reg.close()


class TestSqliteBackupAndRestore:
    def test_backup_to_produces_consistent_monotonic_snapshots_under_active_writes(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "live.db"
        writer_reg = SqliteRegistry(db_path)
        backup_reg = SqliteRegistry(db_path)
        snapshots: list[Path] = []
        stop = False
        errors: list[tuple[str, str, str]] = []

        def writer() -> None:
            idx = 0
            try:
                while not stop:
                    writer_reg.create_user(
                        discord_id=f"d-{idx}",
                        username=f"user_{idx}",
                        uid=20000 + idx,
                        ts_email=f"user_{idx}@example.com",
                        is_admin=False,
                        created_at=_dt() + timedelta(seconds=idx),
                    )
                    writer_reg.set_bot_state("last_user", f"user_{idx}")
                    idx += 1
            except Exception as exc:
                errors.append(("writer", type(exc).__name__, str(exc)))

        def backuper() -> None:
            try:
                for snap_idx in range(12):
                    snap_path = tmp_path / "snaps" / f"snap-{snap_idx}.db"
                    backup_reg.backup_to(snap_path)
                    snapshots.append(snap_path)
            except Exception as exc:
                errors.append(("backup", type(exc).__name__, str(exc)))

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fw = pool.submit(writer)
                fb = pool.submit(backuper)
                fb.result()
                stop = True
                fw.result()

            assert errors == []
            assert len(snapshots) == 12

            counts: list[int] = []
            for snap_path in snapshots:
                raw = sqlite3.connect(str(snap_path))
                try:
                    integrity = raw.execute("PRAGMA integrity_check").fetchone()
                    assert integrity is not None and integrity[0] == "ok"
                finally:
                    raw.close()

                snap_reg = SqliteRegistry(snap_path)
                try:
                    assert snap_reg.schema_version() == SCHEMA_VERSION
                    users = snap_reg.list_users()
                    counts.append(len(users))
                    last_user = snap_reg.get_bot_state("last_user")
                    if users:
                        assert last_user is not None
                finally:
                    snap_reg.close()

            assert counts == sorted(counts)
        finally:
            backup_reg.close()
            writer_reg.close()

    def test_restore_from_missing_raises_and_valid_restore_preserves_pragmas(
        self, tmp_path: Path
    ):
        live_path = tmp_path / "live.db"
        snap_path = tmp_path / "snap.db"
        reg = SqliteRegistry(live_path)
        try:
            with pytest.raises(FileNotFoundError):
                reg.restore_from(tmp_path / "does-not-exist.db")

            u = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=True,
                created_at=_dt(0),
            )
            reg.set_bot_state("last_git_sha", "sha-good")
            reg.backup_to(snap_path)

            reg.create_user(
                discord_id="d-2",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=_dt(1),
            )
            reg.set_bot_state("last_git_sha", "sha-bad")

            reg.restore_from(snap_path)
            assert [item.username for item in reg.list_users()] == ["alice"]
            assert reg.get_bot_state("last_git_sha") == "sha-good"
            assert reg.schema_version() == SCHEMA_VERSION

            # Foreign keys remain enforced after restore_from.
            with pytest.raises(sqlite3.IntegrityError):
                reg.add_ssh_key(
                    user_id=u.id + 999,
                    key="ssh-ed25519 AAAA bad",
                    comment=None,
                    fingerprint="SHA256:bad",
                    added_at=_dt(2),
                )
        finally:
            reg.close()
