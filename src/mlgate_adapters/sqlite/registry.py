"""SQLite implementation of ``mlgate_core.ports.Registry``."""

import json
import os
import sqlite3
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from mlgate_adapters.sqlite.migrations import apply_migrations, get_user_version
from mlgate_core.types import (
    Account,
    AccountState,
    AuditEvent,
    Machine,
    MachineState,
    PackageInstallState,
    PackageRecord,
    PackageState,
    PackageStatusRecord,
    SettingRecord,
    SshKey,
    StatusMessageRecord,
    User,
)

_UID_MIN = 20000
_UID_FLOOR_KEY = "uid_floor"


def _encode_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _decode_dt(raw: str) -> datetime:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _row_str(row: sqlite3.Row, key: str) -> str:
    val = cast(object, row[key])
    if not isinstance(val, str):
        raise TypeError(f"Expected str for column {key!r}, got {type(val).__name__}")
    return val


def _row_opt_str(row: sqlite3.Row, key: str) -> str | None:
    val = cast(object, row[key])
    if val is None:
        return None
    if not isinstance(val, str):
        raise TypeError(
            f"Expected str | None for column {key!r}, got {type(val).__name__}"
        )
    return val


def _row_int(row: sqlite3.Row, key: str) -> int:
    val = cast(object, row[key])
    if not isinstance(val, int) or isinstance(val, bool):
        raise TypeError(f"Expected int for column {key!r}, got {type(val).__name__}")
    return val


def _row_opt_int(row: sqlite3.Row, key: str) -> int | None:
    val = cast(object, row[key])
    if val is None:
        return None
    if not isinstance(val, int) or isinstance(val, bool):
        raise TypeError(
            f"Expected int | None for column {key!r}, got {type(val).__name__}"
        )
    return val


def _row_bool(row: sqlite3.Row, key: str) -> bool:
    return bool(_row_int(row, key))


def _row_dt(row: sqlite3.Row, key: str) -> datetime:
    return _decode_dt(_row_str(row, key))


def _row_opt_dt(row: sqlite3.Row, key: str) -> datetime | None:
    raw = _row_opt_str(row, key)
    return _decode_dt(raw) if raw is not None else None


def _row_json_dict(row: sqlite3.Row, key: str) -> dict[str, object] | None:
    raw = _row_opt_str(row, key)
    if raw is None:
        return None
    loaded = cast(object, json.loads(raw))
    if not isinstance(loaded, dict):
        raise TypeError(f"Expected JSON object for column {key!r}")
    return cast(dict[str, object], loaded)


def _row_json_str_tuple(row: sqlite3.Row, key: str) -> tuple[str, ...]:
    loaded = cast(object, json.loads(_row_str(row, key)))
    if not isinstance(loaded, list):
        raise TypeError(f"Expected JSON array for column {key!r}")
    items = cast(list[object], loaded)
    return tuple(str(item) for item in items)


def _row_to_user(row: sqlite3.Row) -> User:
    return User(
        id=_row_int(row, "id"),
        discord_id=_row_str(row, "discord_id"),
        username=_row_str(row, "username"),
        uid=_row_int(row, "uid"),
        ts_email=_row_str(row, "ts_email"),
        is_admin=_row_bool(row, "is_admin"),
        created_at=_row_dt(row, "created_at"),
        delete_at=_row_opt_dt(row, "delete_at"),
        deleted=_row_bool(row, "deleted"),
        deleted_at=_row_opt_dt(row, "deleted_at"),
    )


def _row_to_ssh_key(row: sqlite3.Row) -> SshKey:
    return SshKey(
        id=_row_int(row, "id"),
        user_id=_row_int(row, "user_id"),
        key=_row_str(row, "key"),
        comment=_row_opt_str(row, "comment"),
        fingerprint=_row_str(row, "fingerprint"),
        added_at=_row_dt(row, "added_at"),
    )


def _row_to_account(row: sqlite3.Row) -> Account:
    return Account(
        user_id=_row_int(row, "user_id"),
        machine=_row_str(row, "machine"),
        state=cast(AccountState, _row_str(row, "state")),
        keys_synced=_row_bool(row, "keys_synced"),
        ts_invite_id=_row_opt_str(row, "ts_invite_id"),
        created_at=_row_dt(row, "created_at"),
    )


def _row_to_machine(row: sqlite3.Row) -> Machine:
    return Machine(
        name=_row_str(row, "name"),
        ip=_row_str(row, "ip"),
        ts_device_id=_row_str(row, "ts_device_id"),
        tags=_row_json_str_tuple(row, "tags"),
        state=cast(MachineState, _row_str(row, "state")),
        onboard_step=_row_opt_str(row, "onboard_step"),
        inventory=_row_json_dict(row, "inventory"),
        enabled=_row_bool(row, "enabled"),
        events_seq=_row_int(row, "events_seq"),
        config_synced=_row_bool(row, "config_synced"),
        packages_synced=_row_bool(row, "packages_synced"),
        admins_synced=_row_bool(row, "admins_synced"),
        os=_row_str(row, "os"),
        gpu=_row_str(row, "gpu"),
        gpus=_row_int(row, "gpus"),
        shared=_row_bool(row, "shared"),
        display=_row_str(row, "display"),
        sort_order=_row_int(row, "sort_order"),
    )


def _row_to_setting(row: sqlite3.Row) -> SettingRecord:
    return SettingRecord(
        key=_row_str(row, "key"),
        scope=_row_str(row, "scope"),
        value=_row_str(row, "value"),
        updated_by=_row_opt_int(row, "updated_by"),
        updated_at=_row_dt(row, "updated_at"),
    )


def _row_to_event(row: sqlite3.Row) -> AuditEvent:
    return AuditEvent(
        id=_row_int(row, "id"),
        at=_row_dt(row, "at"),
        machine=_row_opt_str(row, "machine"),
        seq=_row_opt_int(row, "seq"),
        kind=_row_str(row, "kind"),
        user_id=_row_opt_int(row, "user_id"),
        payload=_row_json_dict(row, "payload"),
        notified=_row_bool(row, "notified"),
    )


def _row_to_package(row: sqlite3.Row) -> PackageRecord:
    return PackageRecord(
        id=_row_int(row, "id"),
        name=_row_str(row, "name"),
        target=_row_str(row, "target"),
        state=cast(PackageState, _row_str(row, "state")),
        reason=_row_opt_str(row, "reason"),
        requested_by=_row_opt_int(row, "requested_by"),
        requested_at=_row_dt(row, "requested_at"),
        decided_by=_row_opt_int(row, "decided_by"),
        decided_at=_row_opt_dt(row, "decided_at"),
        reject_reason=_row_opt_str(row, "reject_reason"),
        admin_message_id=_row_opt_str(row, "admin_message_id"),
        reminded_at=_row_opt_dt(row, "reminded_at"),
    )


def _row_to_package_status(row: sqlite3.Row) -> PackageStatusRecord:
    return PackageStatusRecord(
        package_id=_row_int(row, "package_id"),
        machine=_row_str(row, "machine"),
        state=cast(PackageInstallState, _row_str(row, "state")),
        version=_row_opt_str(row, "version"),
        message=_row_opt_str(row, "message"),
        updated_at=_row_dt(row, "updated_at"),
    )


def _row_to_status_message(row: sqlite3.Row) -> StatusMessageRecord:
    return StatusMessageRecord(
        channel_id=_row_str(row, "channel_id"),
        page_index=_row_int(row, "page_index"),
        message_id=_row_str(row, "message_id"),
        content_hash=_row_str(row, "content_hash"),
        updated_at=_row_dt(row, "updated_at"),
    )


class SqliteRegistry:
    """SQLite-backed ``Registry`` with WAL mode, versioned schema, and snapshots."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self._db_target = str(db_path)
        self._lock = threading.RLock()
        if self._db_target != ":memory:" and not self._db_target.startswith("file:"):
            Path(self._db_target).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self._db_target,
            detect_types=0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        apply_migrations(self._conn)

    def _configure_connection(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    @contextmanager
    def _write_tx(self) -> Generator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self._conn.rollback()
            raise
        self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def schema_version(self) -> int:
        """Return the current ``PRAGMA user_version``."""
        with self._lock:
            return get_user_version(self._conn)

    def run_migrations(self) -> int:
        """Apply any pending schema migrations and return the resulting version."""
        with self._lock:
            return apply_migrations(self._conn)

    def backup_to(self, dest_path: Path) -> None:
        """Create a consistent SQLite snapshot at ``dest_path`` atomically."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest_path.name}.",
            suffix=".tmp",
            dir=dest_path.parent,
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with self._lock:
                dest_conn = sqlite3.connect(str(tmp_path))
                try:
                    self._conn.backup(dest_conn)
                finally:
                    dest_conn.close()
            os.replace(tmp_path, dest_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def restore_from(self, src_path: Path) -> None:
        """Restore the active database contents from a SQLite backup file."""
        if not src_path.is_file():
            raise FileNotFoundError(f"SQLite backup file not found: {src_path}")
        with self._lock:
            src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
            try:
                src_conn.backup(self._conn)
            finally:
                src_conn.close()
            self._configure_connection()
            apply_migrations(self._conn)

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    def get_user_by_discord_id(self, discord_id: str) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE discord_id = ? AND deleted = 0",
                (discord_id,),
            ).fetchone()
            return _row_to_user(row) if row is not None else None

    def get_user_by_username(self, username: str) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ? AND deleted = 0",
                (username,),
            ).fetchone()
            return _row_to_user(row) if row is not None else None

    def get_user_by_id(self, user_id: int) -> User | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return _row_to_user(row) if row is not None else None

    def list_users(self, *, include_deleted: bool = False) -> list[User]:
        query = (
            "SELECT * FROM users ORDER BY id"
            if include_deleted
            else "SELECT * FROM users WHERE deleted = 0 ORDER BY id"
        )
        with self._lock:
            rows = self._conn.execute(query).fetchall()
            return [_row_to_user(row) for row in rows]

    def list_due_deletions(self, now: datetime) -> list[User]:
        now_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users WHERE deleted = 0 AND delete_at IS NOT NULL ORDER BY id"
            ).fetchall()
            due: list[User] = []
            for row in rows:
                user = _row_to_user(row)
                if user.delete_at is not None and user.delete_at <= now_utc:
                    due.append(user)
            return due

    def allocate_next_uid(self) -> int:
        with self._lock:
            with self._write_tx():
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(uid), ?) AS max_uid FROM users",
                    (_UID_MIN - 1,),
                ).fetchone()
                max_existing = (
                    _row_int(row, "max_uid") if row is not None else _UID_MIN - 1
                )
                floor_raw = self.get_bot_state(_UID_FLOOR_KEY)
                floor_val = int(floor_raw) if floor_raw is not None else _UID_MIN
                next_uid = max(_UID_MIN, floor_val, max_existing + 1)
                self._conn.execute(
                    "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
                    (_UID_FLOOR_KEY, str(next_uid + 1)),
                )
            return next_uid

    def ensure_uid_floor(self, min_next_uid: int) -> None:
        with self._lock:
            with self._write_tx():
                floor_raw = self.get_bot_state(_UID_FLOOR_KEY)
                current_floor = int(floor_raw) if floor_raw is not None else _UID_MIN
                new_floor = max(_UID_MIN, current_floor, min_next_uid)
                self._conn.execute(
                    "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
                    (_UID_FLOOR_KEY, str(new_floor)),
                )

    def create_user(
        self,
        *,
        discord_id: str,
        username: str,
        uid: int,
        ts_email: str,
        is_admin: bool,
        created_at: datetime,
    ) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    """
                    INSERT INTO users (
                        discord_id, username, uid, ts_email, is_admin, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        discord_id,
                        username,
                        uid,
                        ts_email,
                        1 if is_admin else 0,
                        _encode_dt(created_at),
                    ),
                )
                user_id = cur.lastrowid
            assert user_id is not None
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    def update_user_ts_email(self, user_id: int, ts_email: str) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE users SET ts_email = ? WHERE id = ?",
                    (ts_email, user_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(user_id)
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    def update_user_admin(self, user_id: int, is_admin: bool) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE users SET is_admin = ? WHERE id = ?",
                    (1 if is_admin else 0, user_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(user_id)
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    def schedule_user_deletion(self, user_id: int, delete_at: datetime) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE users SET delete_at = ? WHERE id = ?",
                    (_encode_dt(delete_at), user_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(user_id)
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    def restore_user(self, user_id: int) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE users SET delete_at = NULL, deleted = 0, deleted_at = NULL WHERE id = ?",
                    (user_id,),
                )
                if cur.rowcount == 0:
                    raise KeyError(user_id)
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    def mark_user_deleted(self, user_id: int, deleted_at: datetime) -> User:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE users SET deleted = 1, deleted_at = ? WHERE id = ?",
                    (_encode_dt(deleted_at), user_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(user_id)
            user = self.get_user_by_id(user_id)
            assert user is not None
            return user

    # ------------------------------------------------------------------
    # SSH keys
    # ------------------------------------------------------------------

    def list_ssh_keys(self, user_id: int) -> list[SshKey]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ssh_keys WHERE user_id = ? ORDER BY id",
                (user_id,),
            ).fetchall()
            return [_row_to_ssh_key(row) for row in rows]

    def add_ssh_key(
        self,
        *,
        user_id: int,
        key: str,
        comment: str | None,
        fingerprint: str,
        added_at: datetime,
    ) -> SshKey:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    """
                    INSERT INTO ssh_keys (user_id, key, comment, fingerprint, added_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, key, comment, fingerprint, _encode_dt(added_at)),
                )
                key_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM ssh_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
            assert row is not None
            return _row_to_ssh_key(row)

    def delete_ssh_key(self, key_id: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute("DELETE FROM ssh_keys WHERE id = ?", (key_id,))

    def delete_user_ssh_keys(self, user_id: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute("DELETE FROM ssh_keys WHERE user_id = ?", (user_id,))

    # ------------------------------------------------------------------
    # Machine accounts
    # ------------------------------------------------------------------

    def get_account(self, user_id: int, machine: str) -> Account | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM accounts WHERE user_id = ? AND machine = ?",
                (user_id, machine),
            ).fetchone()
            return _row_to_account(row) if row is not None else None

    def list_accounts_for_user(self, user_id: int) -> list[Account]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts WHERE user_id = ? ORDER BY machine",
                (user_id,),
            ).fetchall()
            return [_row_to_account(row) for row in rows]

    def list_accounts_for_machine(self, machine: str) -> list[Account]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts WHERE machine = ? ORDER BY user_id",
                (machine,),
            ).fetchall()
            return [_row_to_account(row) for row in rows]

    def list_unsynced_key_accounts(self) -> list[Account]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts WHERE keys_synced = 0 ORDER BY user_id, machine"
            ).fetchall()
            return [_row_to_account(row) for row in rows]

    def upsert_account(
        self,
        *,
        user_id: int,
        machine: str,
        state: AccountState,
        keys_synced: bool,
        ts_invite_id: str | None,
        created_at: datetime,
    ) -> Account:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO accounts (
                        user_id, machine, state, keys_synced, ts_invite_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, machine) DO UPDATE SET
                        state = excluded.state,
                        keys_synced = excluded.keys_synced,
                        ts_invite_id = excluded.ts_invite_id,
                        created_at = excluded.created_at
                    """,
                    (
                        user_id,
                        machine,
                        state,
                        1 if keys_synced else 0,
                        ts_invite_id,
                        _encode_dt(created_at),
                    ),
                )
            acct = self.get_account(user_id, machine)
            assert acct is not None
            return acct

    def set_account_keys_synced(self, user_id: int, machine: str, synced: bool) -> None:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE accounts SET keys_synced = ? WHERE user_id = ? AND machine = ?",
                    (1 if synced else 0, user_id, machine),
                )
                if cur.rowcount == 0:
                    raise KeyError((user_id, machine))

    def set_account_ts_invite_id(
        self, user_id: int, machine: str, ts_invite_id: str | None
    ) -> None:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE accounts SET ts_invite_id = ? WHERE user_id = ? AND machine = ?",
                    (ts_invite_id, user_id, machine),
                )
                if cur.rowcount == 0:
                    raise KeyError((user_id, machine))

    def delete_account(self, user_id: int, machine: str) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    "DELETE FROM accounts WHERE user_id = ? AND machine = ?",
                    (user_id, machine),
                )

    # ------------------------------------------------------------------
    # Machines
    # ------------------------------------------------------------------

    def get_machine(self, name: str) -> Machine | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM machines WHERE name = ?",
                (name,),
            ).fetchone()
            return _row_to_machine(row) if row is not None else None

    def list_machines(
        self, *, states: frozenset[MachineState] | None = None
    ) -> list[Machine]:
        with self._lock:
            if states is not None:
                if not states:
                    return []
                placeholders = ", ".join("?" for _ in states)
                rows = self._conn.execute(
                    f"SELECT * FROM machines WHERE state IN ({placeholders}) "
                    "ORDER BY sort_order ASC, name ASC",
                    tuple(sorted(states)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM machines ORDER BY sort_order ASC, name ASC"
                ).fetchall()
            return [_row_to_machine(row) for row in rows]

    def upsert_machine(self, machine: Machine) -> Machine:
        tags_json = json.dumps(list(machine.tags), ensure_ascii=False)
        inv_json = (
            json.dumps(machine.inventory, ensure_ascii=False)
            if machine.inventory is not None
            else None
        )
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO machines (
                        name, ip, ts_device_id, tags, state, onboard_step, inventory,
                        enabled, events_seq, config_synced, packages_synced, admins_synced,
                        os, gpu, gpus, shared, display, sort_order
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        ip = excluded.ip,
                        ts_device_id = excluded.ts_device_id,
                        tags = excluded.tags,
                        state = excluded.state,
                        onboard_step = excluded.onboard_step,
                        inventory = excluded.inventory,
                        enabled = excluded.enabled,
                        events_seq = excluded.events_seq,
                        config_synced = excluded.config_synced,
                        packages_synced = excluded.packages_synced,
                        admins_synced = excluded.admins_synced,
                        os = excluded.os,
                        gpu = excluded.gpu,
                        gpus = excluded.gpus,
                        shared = excluded.shared,
                        display = excluded.display,
                        sort_order = excluded.sort_order
                    """,
                    (
                        machine.name,
                        machine.ip,
                        machine.ts_device_id,
                        tags_json,
                        machine.state,
                        machine.onboard_step,
                        inv_json,
                        1 if machine.enabled else 0,
                        machine.events_seq,
                        1 if machine.config_synced else 0,
                        1 if machine.packages_synced else 0,
                        1 if machine.admins_synced else 0,
                        machine.os,
                        machine.gpu,
                        machine.gpus,
                        1 if machine.shared else 0,
                        machine.display,
                        machine.sort_order,
                    ),
                )
            stored = self.get_machine(machine.name)
            assert stored is not None
            return stored

    def update_machine_state(
        self,
        name: str,
        state: MachineState,
        *,
        onboard_step: str | None = None,
        enabled: bool | None = None,
    ) -> Machine:
        with self._lock:
            with self._write_tx():
                existing = self.get_machine(name)
                if existing is None:
                    raise KeyError(name)
                new_step = (
                    onboard_step if onboard_step is not None else existing.onboard_step
                )
                new_enabled = enabled if enabled is not None else existing.enabled
                self._conn.execute(
                    """
                    UPDATE machines
                    SET state = ?, onboard_step = ?, enabled = ?
                    WHERE name = ?
                    """,
                    (state, new_step, 1 if new_enabled else 0, name),
                )
            updated = self.get_machine(name)
            assert updated is not None
            return updated

    def update_machine_inventory(self, name: str, inventory: dict[str, object]) -> None:
        inv_json = json.dumps(inventory, ensure_ascii=False)
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE machines SET inventory = ? WHERE name = ?",
                    (inv_json, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)

    def update_machine_ts_device_id(self, name: str, ts_device_id: str) -> None:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE machines SET ts_device_id = ? WHERE name = ?",
                    (ts_device_id, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)

    def update_machine_events_seq(self, name: str, seq: int) -> None:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE machines SET events_seq = ? WHERE name = ?",
                    (seq, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)

    def set_machine_sync_flags(
        self,
        name: str,
        *,
        config_synced: bool | None = None,
        packages_synced: bool | None = None,
        admins_synced: bool | None = None,
    ) -> None:
        with self._lock:
            with self._write_tx():
                existing = self.get_machine(name)
                if existing is None:
                    raise KeyError(name)
                cfg_val = (
                    existing.config_synced if config_synced is None else config_synced
                )
                pkg_val = (
                    existing.packages_synced
                    if packages_synced is None
                    else packages_synced
                )
                adm_val = (
                    existing.admins_synced if admins_synced is None else admins_synced
                )
                self._conn.execute(
                    """
                    UPDATE machines
                    SET config_synced = ?, packages_synced = ?, admins_synced = ?
                    WHERE name = ?
                    """,
                    (
                        1 if cfg_val else 0,
                        1 if pkg_val else 0,
                        1 if adm_val else 0,
                        name,
                    ),
                )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def list_settings(
        self, *, key: str | None = None, scope: str | None = None
    ) -> list[SettingRecord]:
        clauses: list[str] = []
        params: list[str] = []
        if key is not None:
            clauses.append("key = ?")
            params.append(key)
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM settings {where} ORDER BY key, scope",
                params,
            ).fetchall()
            return [_row_to_setting(row) for row in rows]

    def set_setting(
        self,
        *,
        key: str,
        scope: str,
        value: str,
        updated_by: int | None,
        updated_at: datetime,
    ) -> SettingRecord:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO settings (key, scope, value, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(key, scope) DO UPDATE SET
                        value = excluded.value,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at
                    """,
                    (key, scope, value, updated_by, _encode_dt(updated_at)),
                )
            row = self._conn.execute(
                "SELECT * FROM settings WHERE key = ? AND scope = ?",
                (key, scope),
            ).fetchone()
            assert row is not None
            return _row_to_setting(row)

    def delete_setting(self, key: str, scope: str) -> bool:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "DELETE FROM settings WHERE key = ? AND scope = ?",
                    (key, scope),
                )
                return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def record_event(
        self,
        *,
        at: datetime,
        machine: str | None,
        seq: int | None,
        kind: str,
        user_id: int | None,
        payload: dict[str, object] | None,
        notified: bool,
    ) -> tuple[AuditEvent, bool]:
        payload_json = (
            json.dumps(payload, ensure_ascii=False) if payload is not None else None
        )
        with self._lock:
            with self._write_tx():
                if machine is not None and seq is not None:
                    existing = self._conn.execute(
                        "SELECT * FROM events WHERE machine = ? AND seq = ?",
                        (machine, seq),
                    ).fetchone()
                    if existing is not None:
                        return _row_to_event(existing), False
                cur = self._conn.execute(
                    """
                    INSERT INTO events (at, machine, seq, kind, user_id, payload, notified)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _encode_dt(at),
                        machine,
                        seq,
                        kind,
                        user_id,
                        payload_json,
                        1 if notified else 0,
                    ),
                )
                ev_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM events WHERE id = ?",
                (ev_id,),
            ).fetchone()
            assert row is not None
            return _row_to_event(row), True

    def has_machine_event(self, machine: str, seq: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM events WHERE machine = ? AND seq = ?",
                (machine, seq),
            ).fetchone()
            return row is not None

    def mark_event_notified(self, event_id: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    "UPDATE events SET notified = 1 WHERE id = ?",
                    (event_id,),
                )

    # ------------------------------------------------------------------
    # Packages
    # ------------------------------------------------------------------

    def get_package_by_id(self, package_id: int) -> PackageRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM packages WHERE id = ?",
                (package_id,),
            ).fetchone()
            return _row_to_package(row) if row is not None else None

    def get_live_package_by_name(self, name: str) -> PackageRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM packages
                WHERE name = ? AND state IN ('pending', 'approved')
                """,
                (name,),
            ).fetchone()
            return _row_to_package(row) if row is not None else None

    def list_packages(
        self, *, states: frozenset[PackageState] | None = None
    ) -> list[PackageRecord]:
        with self._lock:
            if states is not None:
                if not states:
                    return []
                placeholders = ", ".join("?" for _ in states)
                rows = self._conn.execute(
                    f"SELECT * FROM packages WHERE state IN ({placeholders}) ORDER BY id",
                    tuple(sorted(states)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM packages ORDER BY id"
                ).fetchall()
            return [_row_to_package(row) for row in rows]

    def create_package(
        self,
        *,
        name: str,
        target: str,
        state: PackageState,
        reason: str | None,
        requested_by: int | None,
        requested_at: datetime,
        decided_by: int | None = None,
        decided_at: datetime | None = None,
    ) -> PackageRecord:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    """
                    INSERT INTO packages (
                        name, target, state, reason, requested_by, requested_at,
                        decided_by, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        target,
                        state,
                        reason,
                        requested_by,
                        _encode_dt(requested_at),
                        decided_by,
                        _encode_dt(decided_at) if decided_at is not None else None,
                    ),
                )
                pkg_id = cur.lastrowid
            assert pkg_id is not None
            pkg = self.get_package_by_id(pkg_id)
            assert pkg is not None
            return pkg

    def update_package(
        self,
        package_id: int,
        *,
        target: str | None = None,
        state: PackageState | None = None,
        decided_by: int | None = None,
        decided_at: datetime | None = None,
        reject_reason: str | None = None,
        admin_message_id: str | None = None,
        reminded_at: datetime | None = None,
    ) -> PackageRecord:
        with self._lock:
            with self._write_tx():
                existing = self.get_package_by_id(package_id)
                if existing is None:
                    raise KeyError(package_id)
                new_target = target if target is not None else existing.target
                new_state = state if state is not None else existing.state
                new_decided_by = (
                    decided_by if decided_by is not None else existing.decided_by
                )
                new_decided_at = (
                    decided_at if decided_at is not None else existing.decided_at
                )
                new_reject = (
                    reject_reason
                    if reject_reason is not None
                    else existing.reject_reason
                )
                new_admin_msg = (
                    admin_message_id
                    if admin_message_id is not None
                    else existing.admin_message_id
                )
                new_reminded = (
                    reminded_at if reminded_at is not None else existing.reminded_at
                )
                self._conn.execute(
                    """
                    UPDATE packages
                    SET target = ?, state = ?, decided_by = ?, decided_at = ?,
                        reject_reason = ?, admin_message_id = ?, reminded_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_target,
                        new_state,
                        new_decided_by,
                        _encode_dt(new_decided_at)
                        if new_decided_at is not None
                        else None,
                        new_reject,
                        new_admin_msg,
                        _encode_dt(new_reminded) if new_reminded is not None else None,
                        package_id,
                    ),
                )
            updated = self.get_package_by_id(package_id)
            assert updated is not None
            return updated

    def add_package_requester(self, package_id: int, user_id: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO package_requesters (package_id, user_id)
                    VALUES (?, ?)
                    """,
                    (package_id, user_id),
                )

    def list_package_requesters(self, package_id: int) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id FROM package_requesters WHERE package_id = ? ORDER BY rowid",
                (package_id,),
            ).fetchall()
            return [_row_int(row, "user_id") for row in rows]

    def upsert_package_status(
        self,
        *,
        package_id: int,
        machine: str,
        state: PackageInstallState,
        version: str | None,
        message: str | None,
        updated_at: datetime,
    ) -> PackageStatusRecord:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO package_status (
                        package_id, machine, state, version, message, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(package_id, machine) DO UPDATE SET
                        state = excluded.state,
                        version = excluded.version,
                        message = excluded.message,
                        updated_at = excluded.updated_at
                    """,
                    (
                        package_id,
                        machine,
                        state,
                        version,
                        message,
                        _encode_dt(updated_at),
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM package_status WHERE package_id = ? AND machine = ?",
                (package_id, machine),
            ).fetchone()
            assert row is not None
            return _row_to_package_status(row)

    def list_package_statuses(
        self, *, package_id: int | None = None, machine: str | None = None
    ) -> list[PackageStatusRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if package_id is not None:
            clauses.append("package_id = ?")
            params.append(package_id)
        if machine is not None:
            clauses.append("machine = ?")
            params.append(machine)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM package_status {where} ORDER BY package_id, machine",
                params,
            ).fetchall()
            return [_row_to_package_status(row) for row in rows]

    def delete_package_statuses_for_machine(
        self, package_id: int, machine: str
    ) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    "DELETE FROM package_status WHERE package_id = ? AND machine = ?",
                    (package_id, machine),
                )

    # ------------------------------------------------------------------
    # Status messages & bot state
    # ------------------------------------------------------------------

    def get_status_message(
        self, channel_id: str, page_index: int
    ) -> StatusMessageRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM status_messages WHERE channel_id = ? AND page_index = ?",
                (channel_id, page_index),
            ).fetchone()
            return _row_to_status_message(row) if row is not None else None

    def list_status_messages(self, channel_id: str) -> list[StatusMessageRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM status_messages WHERE channel_id = ? ORDER BY page_index",
                (channel_id,),
            ).fetchall()
            return [_row_to_status_message(row) for row in rows]

    def upsert_status_message(self, record: StatusMessageRecord) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO status_messages (
                        channel_id, page_index, message_id, content_hash, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(channel_id, page_index) DO UPDATE SET
                        message_id = excluded.message_id,
                        content_hash = excluded.content_hash,
                        updated_at = excluded.updated_at
                    """,
                    (
                        record.channel_id,
                        record.page_index,
                        record.message_id,
                        record.content_hash,
                        _encode_dt(record.updated_at),
                    ),
                )

    def delete_status_message(self, channel_id: str, page_index: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    "DELETE FROM status_messages WHERE channel_id = ? AND page_index = ?",
                    (channel_id, page_index),
                )

    def get_bot_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM bot_state WHERE key = ?",
                (key,),
            ).fetchone()
            return _row_str(row, "value") if row is not None else None

    def set_bot_state(self, key: str, value: str | None) -> None:
        with self._lock:
            with self._write_tx():
                if value is None:
                    self._conn.execute("DELETE FROM bot_state WHERE key = ?", (key,))
                else:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
                        (key, value),
                    )
