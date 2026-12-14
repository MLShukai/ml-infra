"""Tests for ``mlgate_adapters.sqlite`` (schema, migrations, and ``SqliteRegistry``)."""

import asyncio
import concurrent.futures
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mlgate_adapters.sqlite import SCHEMA_VERSION, SqliteRegistry, apply_migrations
from mlgate_core.ports import Registry
from mlgate_core.types import Machine, StatusMessageRecord


def _dt(hour: int = 12, minute: int = 0) -> datetime:
    return datetime(2026, 12, 14, hour, minute, 0, tzinfo=UTC)


def _sample_machine(name: str = "gpu-a", sort_order: int = 0) -> Machine:
    return Machine(
        name=name,
        ip="192.168.250.21",
        ts_device_id="dev-1",
        tags=("nvidia", "debian"),
        state="active",
        onboard_step="10_publish",
        inventory={"gpu": "nvidia", "gpus": 2},
        enabled=True,
        events_seq=0,
        config_synced=True,
        packages_synced=True,
        admins_synced=True,
        os="debian",
        gpu="nvidia",
        gpus=2,
        shared=True,
        display="nvidia",
        sort_order=sort_order,
    )


class TestSqliteSchemaAndPragmas:
    def test_file_db_sets_wal_fk_busy_timeout_and_schema_version(self, tmp_path: Path):
        db_path = tmp_path / "nested" / "registry.db"
        reg = SqliteRegistry(db_path)
        try:
            assert reg.schema_version() == SCHEMA_VERSION
            # Idempotent re-migration
            assert reg.run_migrations() == SCHEMA_VERSION
            # Protocol conformance check
            proto_reg: Registry = reg
            assert proto_reg.list_users() == []
        finally:
            reg.close()

        raw = sqlite3.connect(str(db_path))
        try:
            journal_mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
            user_version = raw.execute("PRAGMA user_version").fetchone()[0]
            assert str(journal_mode).lower() == "wal"
            assert user_version == SCHEMA_VERSION
            tables = {
                row[0]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert {
                "users",
                "ssh_keys",
                "accounts",
                "machines",
                "settings",
                "events",
                "packages",
                "package_requesters",
                "package_status",
                "status_messages",
                "bot_state",
            }.issubset(tables)
        finally:
            raw.close()

    def test_rejects_newer_schema_version(self, tmp_path: Path):
        db_path = tmp_path / "future.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
        with pytest.raises(RuntimeError, match="newer"):
            apply_migrations(conn)
        conn.close()

    def test_enforces_foreign_keys(self):
        reg = SqliteRegistry(":memory:")
        try:
            with pytest.raises(sqlite3.IntegrityError):
                reg.add_ssh_key(
                    user_id=9999,
                    key="ssh-ed25519 AAAAC3Test",
                    comment=None,
                    fingerprint="SHA256:missing",
                    added_at=_dt(),
                )
        finally:
            reg.close()


class TestSqliteUsersAndUidPolicy:
    def test_uid_allocation_starts_at_20000_never_reused_and_respects_floor(self):
        reg = SqliteRegistry(":memory:")
        try:
            uid1 = reg.allocate_next_uid()
            assert uid1 == 20000
            user1 = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=uid1,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            reg.mark_user_deleted(user1.id, _dt(11))

            # Deleted user's UID is never reused; same username & discord_id can re-register
            uid2 = reg.allocate_next_uid()
            assert uid2 == 20001
            user2 = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=uid2,
                ts_email="alice2@example.com",
                is_admin=True,
                created_at=_dt(12),
            )
            assert user2.id != user1.id
            assert reg.get_user_by_username("alice") == user2
            assert reg.get_user_by_discord_id("d-1") == user2
            assert len(reg.list_users(include_deleted=False)) == 1
            assert len(reg.list_users(include_deleted=True)) == 2

            # ensure_uid_floor raises floor without lowering it later
            reg.ensure_uid_floor(20050)
            reg.ensure_uid_floor(20010)
            assert reg.allocate_next_uid() == 20050
            assert reg.allocate_next_uid() == 20051
        finally:
            reg.close()

    def test_live_partial_unique_indexes_reject_duplicate_active_users(self):
        reg = SqliteRegistry(":memory:")
        try:
            reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(),
            )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_user(
                    discord_id="d-other",
                    username="alice",
                    uid=20001,
                    ts_email="other@example.com",
                    is_admin=False,
                    created_at=_dt(),
                )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_user(
                    discord_id="d-alice",
                    username="bob",
                    uid=20002,
                    ts_email="bob@example.com",
                    is_admin=False,
                    created_at=_dt(),
                )
        finally:
            reg.close()

    def test_user_lifecycle_schedule_restore_due_deletions_and_keys(self):
        reg = SqliteRegistry(":memory:")
        try:
            u = reg.create_user(
                discord_id="d-bob",
                username="bob",
                uid=20000,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            u = reg.update_user_ts_email(u.id, "bob-new@example.com")
            u = reg.update_user_admin(u.id, True)
            assert u.ts_email == "bob-new@example.com"
            assert u.is_admin is True

            due_at = _dt(12)
            reg.schedule_user_deletion(u.id, due_at)
            assert reg.list_due_deletions(due_at - timedelta(seconds=1)) == []
            assert len(reg.list_due_deletions(due_at)) == 1

            restored = reg.restore_user(u.id)
            assert restored.delete_at is None
            assert reg.list_due_deletions(due_at + timedelta(days=1)) == []

            k1 = reg.add_ssh_key(
                user_id=u.id,
                key="ssh-ed25519 AAAAC3Bob1",
                comment="laptop",
                fingerprint="SHA256:bob1",
                added_at=_dt(10),
            )
            k2 = reg.add_ssh_key(
                user_id=u.id,
                key="ssh-ed25519 AAAAC3Bob2",
                comment="desktop",
                fingerprint="SHA256:bob2",
                added_at=_dt(11),
            )
            assert [k.id for k in reg.list_ssh_keys(u.id)] == [k1.id, k2.id]
            reg.delete_ssh_key(k1.id)
            assert [k.id for k in reg.list_ssh_keys(u.id)] == [k2.id]
            reg.delete_user_ssh_keys(u.id)
            assert reg.list_ssh_keys(u.id) == []
        finally:
            reg.close()


class TestSqliteEntitiesAndBackup:
    def test_machines_accounts_settings_events_packages_and_bot_state(self):
        reg = SqliteRegistry(":memory:")
        try:
            user = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=True,
                created_at=_dt(9),
            )

            # Machines & sort_order
            reg.upsert_machine(_sample_machine("gpu-b", sort_order=2))
            reg.upsert_machine(_sample_machine("gpu-a", sort_order=1))
            assert [m.name for m in reg.list_machines()] == ["gpu-a", "gpu-b"]

            m_upd = reg.update_machine_state(
                "gpu-a", "retiring", onboard_step="retire_wait", enabled=False
            )
            assert m_upd.state == "retiring"
            assert m_upd.onboard_step == "retire_wait"
            assert m_upd.enabled is False

            reg.update_machine_inventory("gpu-a", {"gpu": "nvidia", "gpus": 4})
            reg.update_machine_ts_device_id("gpu-a", "ts-new")
            reg.update_machine_events_seq("gpu-a", 42)
            reg.set_machine_sync_flags(
                "gpu-a", config_synced=False, packages_synced=False, admins_synced=False
            )
            m_after = reg.get_machine("gpu-a")
            assert m_after is not None
            assert m_after.inventory == {"gpu": "nvidia", "gpus": 4}
            assert m_after.ts_device_id == "ts-new"
            assert m_after.events_seq == 42
            assert m_after.config_synced is False
            assert m_after.packages_synced is False
            assert m_after.admins_synced is False
            assert [
                m.name for m in reg.list_machines(states=frozenset({"active"}))
            ] == ["gpu-b"]

            # Accounts
            reg.upsert_account(
                user_id=user.id,
                machine="gpu-a",
                state="active",
                keys_synced=False,
                ts_invite_id="inv-1",
                created_at=_dt(10),
            )
            assert len(reg.list_unsynced_key_accounts()) == 1
            reg.set_account_keys_synced(user.id, "gpu-a", True)
            reg.set_account_ts_invite_id(user.id, "gpu-a", None)
            acct = reg.get_account(user.id, "gpu-a")
            assert acct is not None
            assert acct.keys_synced is True
            assert acct.ts_invite_id is None
            assert len(reg.list_accounts_for_user(user.id)) == 1
            assert len(reg.list_accounts_for_machine("gpu-a")) == 1
            reg.delete_account(user.id, "gpu-a")
            assert reg.get_account(user.id, "gpu-a") is None

            # Settings
            reg.set_setting(
                key="kill.term_grace",
                scope="*",
                value="15s",
                updated_by=user.id,
                updated_at=_dt(10),
            )
            assert len(reg.list_settings(key="kill.term_grace", scope="*")) == 1
            assert reg.delete_setting("kill.term_grace", "*") is True
            assert reg.delete_setting("kill.term_grace", "*") is False

            # Events: NULL (machine, seq) allows multiple; non-NULL deduplicates
            _, ins1 = reg.record_event(
                at=_dt(10),
                machine=None,
                seq=None,
                kind="user_registered",
                user_id=user.id,
                payload={"username": "alice"},
                notified=True,
            )
            _, ins2 = reg.record_event(
                at=_dt(11),
                machine=None,
                seq=None,
                kind="config_changed",
                user_id=user.id,
                payload=None,
                notified=True,
            )
            assert ins1 is True and ins2 is True

            ev_m1, ins_m1 = reg.record_event(
                at=_dt(12),
                machine="gpu-a",
                seq=7,
                kind="expired",
                user_id=user.id,
                payload={"user": "alice"},
                notified=False,
            )
            ev_m1_dup, ins_m1_dup = reg.record_event(
                at=_dt(12),
                machine="gpu-a",
                seq=7,
                kind="expired",
                user_id=user.id,
                payload={"user": "alice"},
                notified=False,
            )
            assert ins_m1 is True
            assert ins_m1_dup is False
            assert ev_m1_dup.id == ev_m1.id
            assert reg.has_machine_event("gpu-a", 7) is True
            reg.mark_event_notified(ev_m1.id)

            # Packages, partial unique index, requesters, statuses
            pkg = reg.create_package(
                name="ripgrep",
                target="all",
                state="pending",
                reason="fast search",
                requested_by=user.id,
                requested_at=_dt(10),
            )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_package(
                    name="ripgrep",
                    target="tag:nvidia",
                    state="pending",
                    reason=None,
                    requested_by=user.id,
                    requested_at=_dt(10),
                )
            pkg = reg.update_package(
                pkg.id,
                state="rejected",
                decided_by=user.id,
                decided_at=_dt(11),
                reject_reason="no",
                admin_message_id="msg-100",
                reminded_at=_dt(12),
            )
            assert pkg.admin_message_id == "msg-100"
            assert pkg.reminded_at == _dt(12)
            assert reg.get_live_package_by_name("ripgrep") is None

            # Re-requesting after rejection succeeds
            pkg2 = reg.create_package(
                name="ripgrep",
                target="all",
                state="approved",
                reason=None,
                requested_by=user.id,
                requested_at=_dt(13),
                decided_by=user.id,
                decided_at=_dt(13),
            )
            assert reg.get_live_package_by_name("ripgrep") == pkg2
            assert len(reg.list_packages(states=frozenset({"approved"}))) == 1

            reg.add_package_requester(pkg2.id, user.id)
            reg.add_package_requester(pkg2.id, user.id)
            assert reg.list_package_requesters(pkg2.id) == [user.id]

            reg.upsert_package_status(
                package_id=pkg2.id,
                machine="gpu-a",
                state="installed",
                version="14.1.0",
                message=None,
                updated_at=_dt(14),
            )
            assert len(reg.list_package_statuses(package_id=pkg2.id)) == 1
            reg.delete_package_statuses_for_machine(pkg2.id, "gpu-a")
            assert reg.list_package_statuses(machine="gpu-a") == []

            # Status messages & bot_state
            sm = StatusMessageRecord(
                channel_id="channel:status",
                page_index=0,
                message_id="999",
                content_hash="abc",
                updated_at=_dt(15),
            )
            reg.upsert_status_message(sm)
            assert reg.get_status_message("channel:status", 0) == sm
            assert reg.list_status_messages("channel:status") == [sm]
            reg.delete_status_message("channel:status", 0)
            assert reg.get_status_message("channel:status", 0) is None

            reg.set_bot_state("last_git_sha", "sha-1")
            assert reg.get_bot_state("last_git_sha") == "sha-1"
            reg.set_bot_state("last_git_sha", None)
            assert reg.get_bot_state("last_git_sha") is None
        finally:
            reg.close()

    def test_backup_to_and_restore_from_produce_consistent_snapshots(
        self, tmp_path: Path
    ):
        live_path = tmp_path / "live.db"
        backup_path = tmp_path / "snapshot" / "registry.db"
        reg = SqliteRegistry(live_path)
        try:
            reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            reg.set_bot_state("last_git_sha", "good-sha")
            reg.backup_to(backup_path)
            assert backup_path.is_file()

            # Mutate live DB after backup
            reg.create_user(
                discord_id="d-bob",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=_dt(11),
            )
            reg.set_bot_state("last_git_sha", "bad-sha")
            assert len(reg.list_users()) == 2

            # Restore rolls live DB back to snapshot state
            reg.restore_from(backup_path)
            assert [u.username for u in reg.list_users()] == ["alice"]
            assert reg.get_bot_state("last_git_sha") == "good-sha"
        finally:
            reg.close()


class TestSqliteConcurrencyFixes:
    async def test_shared_registry_concurrent_backup_and_crud_across_threads(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "shared.db"
        reg = SqliteRegistry(db_path)
        try:

            async def backup_worker() -> None:
                for idx in range(15):
                    await asyncio.to_thread(
                        reg.backup_to, tmp_path / "snaps" / f"snap-{idx}.db"
                    )

            async def crud_worker() -> None:
                for idx in range(30):
                    uid = reg.allocate_next_uid()
                    reg.create_user(
                        discord_id=f"d-{idx}",
                        username=f"u_{idx}",
                        uid=uid,
                        ts_email=f"u_{idx}@example.com",
                        is_admin=False,
                        created_at=_dt(12, idx % 60),
                    )
                    reg.set_bot_state("counter", str(idx))
                    _ = reg.list_users()
                    await asyncio.sleep(0)

            await asyncio.gather(backup_worker(), crud_worker())
            assert len(reg.list_users()) == 30
        finally:
            reg.close()

    def test_allocate_next_uid_is_unique_across_concurrent_connections(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "uid-race.db"
        init_reg = SqliteRegistry(db_path)
        init_reg.close()

        def worker(count: int) -> list[int]:
            reg = SqliteRegistry(db_path)
            try:
                return [reg.allocate_next_uid() for _ in range(count)]
            finally:
                reg.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker, 25) for _ in range(4)]
            allocated = [uid for fut in futs for uid in fut.result()]

        assert len(allocated) == 100
        assert len(set(allocated)) == 100
        assert sorted(allocated) == list(range(20000, 20100))
