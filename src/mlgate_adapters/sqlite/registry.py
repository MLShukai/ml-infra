"""SQLite implementation of ``mlgate_core.ports.Registry``."""

import json
import os
import sqlite3
import tempfile
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from mlgate_adapters.sqlite.migrations import apply_migrations, get_user_version
from mlgate_core.errors import ValidationError
from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolKind,
    ExtraPoolName,
    normalize_mac,
)
from mlgate_core.types import (
    UNSET,
    AuditEvent,
    Node,
    NodeInventory,
    NodeState,
    SettingRecord,
    SshKey,
    StatusMessageRecord,
    UnsetType,
    User,
    Vm,
    VmImage,
    VmState,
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


def _row_opt_str_tuple(row: sqlite3.Row, key: str) -> tuple[str, ...] | None:
    raw = _row_opt_str(row, key)
    if raw is None:
        return None
    loaded = cast(object, json.loads(raw))
    if not isinstance(loaded, list):
        raise TypeError(f"Expected JSON array for column {key!r}")
    items = cast(list[object], loaded)
    return tuple(str(item) for item in items)


def _normalize_mac_lookup(mac: str) -> str:
    try:
        return normalize_mac(mac)
    except ValidationError:
        return mac.strip().lower()


def _encode_node_spec(node: Node) -> str:
    payload: dict[str, object] = {
        "install_disk": node.install_disk,
        "gpus": dict(node.gpus),
        "extra_pools": {
            pname: {
                "name": pool.name,
                "device": pool.device,
                "kind": pool.kind,
                "vm_quota_gb": pool.vm_quota_gb,
            }
            for pname, pool in node.extra_pools.items()
        },
        "allow_flavors": list(node.allow_flavors),
        "pci_devices": list(node.pci_devices),
        "power_limit_watts": dict(node.power_limit_watts),
        "desktop_display_pci": node.desktop_display_pci,
        "cpu_label": node.cpu_label,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _decode_node_spec(
    raw_json: str,
) -> tuple[
    str,
    dict[str, int],
    dict[ExtraPoolName, ExtraPoolDef],
    tuple[str, ...],
    tuple[str, ...],
    dict[str, int],
    str | None,
    str | None,
]:
    loaded = cast(object, json.loads(raw_json or "{}"))
    if not isinstance(loaded, Mapping):
        raise TypeError("Expected JSON object for nodes.spec_json")
    spec = cast(Mapping[str, object], loaded)

    raw_disk = spec.get("install_disk", "")
    if not isinstance(raw_disk, str):
        raise TypeError("Expected str for nodes.spec_json.install_disk")
    install_disk = raw_disk

    raw_gpus = spec.get("gpus", {})
    if not isinstance(raw_gpus, Mapping):
        raise TypeError("Expected mapping for nodes.spec_json.gpus")
    gpus: dict[str, int] = {}
    for gkey, gval in cast(Mapping[object, object], raw_gpus).items():
        if (
            not isinstance(gkey, str)
            or not isinstance(gval, int)
            or isinstance(gval, bool)
        ):
            raise TypeError("Invalid entry in nodes.spec_json.gpus")
        gpus[gkey] = gval

    raw_pools = spec.get("extra_pools", {})
    if not isinstance(raw_pools, Mapping):
        raise TypeError("Expected mapping for nodes.spec_json.extra_pools")
    extra_pools: dict[ExtraPoolName, ExtraPoolDef] = {}
    for pname, pval in cast(Mapping[object, object], raw_pools).items():
        if pname not in {"fast", "hdd"} or not isinstance(pval, Mapping):
            raise TypeError("Invalid pool entry in nodes.spec_json.extra_pools")
        pmap = cast(Mapping[str, object], pval)
        device = pmap.get("device")
        kind = pmap.get("kind")
        quota = pmap.get("vm_quota_gb")
        if (
            not isinstance(device, str)
            or kind not in {"zfs", "lvmthin"}
            or not isinstance(quota, int)
            or isinstance(quota, bool)
        ):
            raise TypeError("Invalid pool fields in nodes.spec_json.extra_pools")
        pool_name = cast(ExtraPoolName, pname)
        extra_pools[pool_name] = ExtraPoolDef(
            name=pool_name,
            device=device,
            kind=cast(ExtraPoolKind, kind),
            vm_quota_gb=quota,
        )

    raw_allow = spec.get("allow_flavors", [])
    if not isinstance(raw_allow, list):
        raise TypeError("Expected list for nodes.spec_json.allow_flavors")
    allow_flavors = tuple(str(item) for item in cast(list[object], raw_allow))

    raw_pci = spec.get("pci_devices", [])
    if not isinstance(raw_pci, list):
        raise TypeError("Expected list for nodes.spec_json.pci_devices")
    pci_devices = tuple(str(item) for item in cast(list[object], raw_pci))

    raw_pl = spec.get("power_limit_watts", {})
    if not isinstance(raw_pl, Mapping):
        raise TypeError("Expected mapping for nodes.spec_json.power_limit_watts")
    power_limit_watts: dict[str, int] = {}
    for gkey, gval in cast(Mapping[object, object], raw_pl).items():
        if (
            not isinstance(gkey, str)
            or not isinstance(gval, int)
            or isinstance(gval, bool)
        ):
            raise TypeError("Invalid entry in nodes.spec_json.power_limit_watts")
        power_limit_watts[gkey] = gval

    raw_display_pci = spec.get("desktop_display_pci")
    if raw_display_pci is not None and not isinstance(raw_display_pci, str):
        raise TypeError("Expected str | None for nodes.spec_json.desktop_display_pci")
    desktop_display_pci = raw_display_pci

    raw_cpu_label = spec.get("cpu_label")
    if raw_cpu_label is not None and not isinstance(raw_cpu_label, str):
        raise TypeError("Expected str | None for nodes.spec_json.cpu_label")
    cpu_label = raw_cpu_label

    return (
        install_disk,
        gpus,
        extra_pools,
        allow_flavors,
        pci_devices,
        power_limit_watts,
        desktop_display_pci,
        cpu_label,
    )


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


def _row_to_node(row: sqlite3.Row) -> Node:
    inv_raw = _row_opt_str(row, "inventory")
    inventory = NodeInventory.from_json(inv_raw) if inv_raw is not None else None
    (
        install_disk,
        gpus,
        extra_pools,
        allow_flavors,
        pci_devices,
        power_limit_watts,
        desktop_display_pci,
        cpu_label,
    ) = _decode_node_spec(_row_str(row, "spec_json"))
    return Node(
        name=_row_str(row, "name"),
        ip=_row_str(row, "ip"),
        mac=_row_opt_str(row, "mac"),
        state=cast(NodeState, _row_str(row, "state")),
        install_locked=_row_bool(row, "install_locked"),
        maintenance=_row_bool(row, "maintenance"),
        onboard_step=_row_opt_str(row, "onboard_step"),
        inventory=inventory,
        templates_rev=_row_opt_str(row, "templates_rev"),
        install_disk=install_disk,
        gpus=gpus,
        extra_pools=extra_pools,
        allow_flavors=allow_flavors,
        pci_devices=pci_devices,
        power_limit_watts=power_limit_watts,
        desktop_display_pci=desktop_display_pci,
        cpu_label=cpu_label,
    )


def _row_to_vm(row: sqlite3.Row) -> Vm:
    return Vm(
        id=_row_int(row, "id"),
        name=_row_str(row, "name"),
        user_id=_row_int(row, "user_id"),
        node=_row_opt_str(row, "node"),
        vmid=_row_opt_int(row, "vmid"),
        ip=_row_str(row, "ip"),
        flavor=_row_str(row, "flavor"),
        image=cast(VmImage, _row_str(row, "image")),
        state=cast(VmState, _row_str(row, "state")),
        assigned_gpus=_row_opt_str_tuple(row, "assigned_gpus"),
        requested_duration_s=_row_int(row, "requested_duration_s"),
        queued_at=_row_opt_dt(row, "queued_at"),
        started_at=_row_opt_dt(row, "started_at"),
        expires_at=_row_opt_dt(row, "expires_at"),
        expiring_notified=_row_bool(row, "expiring_notified"),
        created_at=_row_dt(row, "created_at"),
        destroyed_at=_row_opt_dt(row, "destroyed_at"),
        needs_identity_regen=_row_bool(row, "needs_identity_regen"),
        vcpus=_row_opt_int(row, "vcpus"),
        ram_gb=_row_opt_int(row, "ram_gb"),
        requested_node=_row_opt_str(row, "requested_node"),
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
        kind=_row_str(row, "kind"),
        user_id=_row_opt_int(row, "user_id"),
        vm_id=_row_opt_int(row, "vm_id"),
        node=_row_opt_str(row, "node"),
        payload=_row_json_dict(row, "payload"),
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

    def _ensure_uid_floor_in_tx(self, min_next_uid: int) -> None:
        floor_row = self._conn.execute(
            "SELECT value FROM bot_state WHERE key = ?",
            (_UID_FLOOR_KEY,),
        ).fetchone()
        current_floor = (
            int(_row_str(floor_row, "value")) if floor_row is not None else _UID_MIN
        )
        new_floor = max(_UID_MIN, current_floor, min_next_uid)
        self._conn.execute(
            "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
            (_UID_FLOOR_KEY, str(new_floor)),
        )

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

    def backup_to(self, dest_path: Path | str) -> None:
        """Create a consistent SQLite snapshot at ``dest_path`` atomically."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest.name}.",
            suffix=".tmp",
            dir=dest.parent,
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
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def restore_from(self, src_path: Path | str) -> None:
        """Restore the active database contents from a SQLite backup file."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"SQLite backup file not found: {src}")
        src_uri = f"{src.resolve().as_uri()}?mode=ro"
        with self._lock:
            if self._db_target == ":memory:" or self._db_target.startswith("file:"):
                src_conn = sqlite3.connect(src_uri, uri=True)
                try:
                    src_conn.backup(self._conn)
                finally:
                    src_conn.close()
                self._configure_connection()
                apply_migrations(self._conn)
                return

            db_path = Path(self._db_target)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{db_path.name}.",
                suffix=".restore.tmp",
                dir=db_path.parent,
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                src_conn = sqlite3.connect(src_uri, uri=True)
                try:
                    stage_conn = sqlite3.connect(str(tmp_path))
                    try:
                        src_conn.backup(stage_conn)
                    finally:
                        stage_conn.close()
                finally:
                    src_conn.close()
                self._conn.close()
                os.replace(tmp_path, db_path)
                for sidecar in (
                    db_path.with_name(f"{db_path.name}-wal"),
                    db_path.with_name(f"{db_path.name}-shm"),
                ):
                    sidecar.unlink(missing_ok=True)
                self._conn = sqlite3.connect(
                    self._db_target,
                    detect_types=0,
                    check_same_thread=False,
                )
                self._conn.row_factory = sqlite3.Row
                self._configure_connection()
                apply_migrations(self._conn)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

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
                floor_row = self._conn.execute(
                    "SELECT value FROM bot_state WHERE key = ?",
                    (_UID_FLOOR_KEY,),
                ).fetchone()
                floor_val = (
                    int(_row_str(floor_row, "value"))
                    if floor_row is not None
                    else _UID_MIN
                )
                next_uid = max(_UID_MIN, floor_val, max_existing + 1)
                self._conn.execute(
                    "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
                    (_UID_FLOOR_KEY, str(next_uid + 1)),
                )
            return next_uid

    def ensure_uid_floor(self, min_next_uid: int) -> None:
        with self._lock:
            with self._write_tx():
                self._ensure_uid_floor_in_tx(min_next_uid)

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
                self._ensure_uid_floor_in_tx(uid + 1)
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
    # Nodes
    # ------------------------------------------------------------------

    def get_node(self, name: str) -> Node | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE name = ?",
                (name,),
            ).fetchone()
            return _row_to_node(row) if row is not None else None

    def get_node_by_mac(self, mac: str) -> Node | None:
        norm_mac = _normalize_mac_lookup(mac)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE REPLACE(LOWER(mac), '-', ':') = ? "
                "ORDER BY CASE WHEN state = 'retired' THEN 1 ELSE 0 END",
                (norm_mac,),
            ).fetchone()
            return _row_to_node(row) if row is not None else None

    def list_nodes(self, *, states: frozenset[NodeState] | None = None) -> list[Node]:
        with self._lock:
            if states is not None:
                if not states:
                    return []
                placeholders = ", ".join("?" for _ in states)
                rows = self._conn.execute(
                    f"SELECT * FROM nodes WHERE state IN ({placeholders}) ORDER BY name ASC",
                    tuple(sorted(states)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM nodes ORDER BY name ASC"
                ).fetchall()
            return [_row_to_node(row) for row in rows]

    def upsert_node(self, node: Node) -> Node:
        inv_json = node.inventory.to_json() if node.inventory is not None else None
        spec_json = _encode_node_spec(node)
        with self._lock:
            with self._write_tx():
                self._conn.execute(
                    """
                    INSERT INTO nodes (
                        name, ip, mac, state, install_locked, maintenance,
                        onboard_step, inventory, templates_rev, spec_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        ip = excluded.ip,
                        mac = excluded.mac,
                        state = excluded.state,
                        install_locked = excluded.install_locked,
                        maintenance = excluded.maintenance,
                        onboard_step = excluded.onboard_step,
                        inventory = excluded.inventory,
                        templates_rev = excluded.templates_rev,
                        spec_json = excluded.spec_json
                    """,
                    (
                        node.name,
                        node.ip,
                        node.mac,
                        node.state,
                        1 if node.install_locked else 0,
                        1 if node.maintenance else 0,
                        node.onboard_step,
                        inv_json,
                        node.templates_rev,
                        spec_json,
                    ),
                )
            stored = self.get_node(node.name)
            assert stored is not None
            return stored

    def update_node_state(
        self,
        name: str,
        state: NodeState,
        *,
        onboard_step: str | None = None,
    ) -> Node:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE nodes SET state = ?, onboard_step = ? WHERE name = ?",
                    (state, onboard_step, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)
            updated = self.get_node(name)
            assert updated is not None
            return updated

    def set_node_install_locked(self, name: str, locked: bool) -> Node:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE nodes SET install_locked = ? WHERE name = ?",
                    (1 if locked else 0, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)
            updated = self.get_node(name)
            assert updated is not None
            return updated

    def set_node_maintenance(self, name: str, maintenance: bool) -> Node:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE nodes SET maintenance = ? WHERE name = ?",
                    (1 if maintenance else 0, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)
            updated = self.get_node(name)
            assert updated is not None
            return updated

    def update_node_inventory(self, name: str, inventory: NodeInventory) -> Node:
        inv_json = inventory.to_json()
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE nodes SET inventory = ? WHERE name = ?",
                    (inv_json, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)
            updated = self.get_node(name)
            assert updated is not None
            return updated

    def update_node_templates_rev(self, name: str, templates_rev: str) -> Node:
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    "UPDATE nodes SET templates_rev = ? WHERE name = ?",
                    (templates_rev, name),
                )
                if cur.rowcount == 0:
                    raise KeyError(name)
            updated = self.get_node(name)
            assert updated is not None
            return updated

    def atomic_lock_node_for_install(
        self, mac: str
    ) -> tuple[Literal["ok", "locked", "unknown"], Node | None]:
        norm_mac = _normalize_mac_lookup(mac)
        with self._lock:
            with self._write_tx():
                row = self._conn.execute(
                    "SELECT * FROM nodes "
                    "WHERE REPLACE(LOWER(mac), '-', ':') = ? AND state != 'retired'",
                    (norm_mac,),
                ).fetchone()
                if row is None:
                    return "unknown", None
                node = _row_to_node(row)
                if node.install_locked:
                    return "locked", node
                self._conn.execute(
                    "UPDATE nodes SET install_locked = 1, state = 'installing' WHERE name = ?",
                    (node.name,),
                )
                updated_row = self._conn.execute(
                    "SELECT * FROM nodes WHERE name = ?",
                    (node.name,),
                ).fetchone()
                assert updated_row is not None
                return "ok", _row_to_node(updated_row)

    # ------------------------------------------------------------------
    # VMs
    # ------------------------------------------------------------------

    def get_vm_by_id(self, vm_id: int) -> Vm | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vms WHERE id = ?",
                (vm_id,),
            ).fetchone()
            return _row_to_vm(row) if row is not None else None

    def get_vm_by_name(self, name: str) -> Vm | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vms WHERE name = ? AND state != 'destroyed'",
                (name,),
            ).fetchone()
            return _row_to_vm(row) if row is not None else None

    def list_vms(
        self,
        *,
        user_id: int | None = None,
        node: str | None = None,
        states: frozenset[VmState] | None = None,
        include_destroyed: bool = False,
    ) -> list[Vm]:
        if states is not None and not states:
            return []
        clauses: list[str] = []
        params: list[object] = []
        if not include_destroyed:
            clauses.append("state != 'destroyed'")
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(user_id)
        if node is not None:
            clauses.append("node = ?")
            params.append(node)
        if states is not None:
            placeholders = ", ".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(sorted(states))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM vms {where} ORDER BY id ASC",
                params,
            ).fetchall()
            return [_row_to_vm(row) for row in rows]

    def list_live_vm_ips(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ip FROM vms WHERE state != 'destroyed'"
            ).fetchall()
            return {_row_str(row, "ip") for row in rows}

    def list_live_vmids(self, node: str) -> set[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT vmid FROM vms WHERE node = ? AND state != 'destroyed' AND vmid IS NOT NULL",
                (node,),
            ).fetchall()
            return {_row_int(row, "vmid") for row in rows}

    def create_vm(
        self,
        *,
        name: str,
        user_id: int,
        node: str | None,
        vmid: int | None,
        ip: str,
        flavor: str,
        image: VmImage,
        state: VmState,
        assigned_gpus: tuple[str, ...] | None,
        requested_duration_s: int,
        queued_at: datetime | None,
        started_at: datetime | None,
        expires_at: datetime | None,
        created_at: datetime,
        needs_identity_regen: bool = False,
        vcpus: int | None = None,
        ram_gb: int | None = None,
        requested_node: str | None = None,
    ) -> Vm:
        gpus_json = (
            json.dumps(list(assigned_gpus), ensure_ascii=False)
            if assigned_gpus is not None
            else None
        )
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    """
                    INSERT INTO vms (
                        name, user_id, node, vmid, ip, flavor, image, state,
                        assigned_gpus, requested_duration_s, queued_at, started_at,
                        expires_at, expiring_notified, created_at, destroyed_at,
                        needs_identity_regen, vcpus, ram_gb, requested_node
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        user_id,
                        node,
                        vmid,
                        ip,
                        flavor,
                        image,
                        state,
                        gpus_json,
                        requested_duration_s,
                        _encode_dt(queued_at) if queued_at is not None else None,
                        _encode_dt(started_at) if started_at is not None else None,
                        _encode_dt(expires_at) if expires_at is not None else None,
                        _encode_dt(created_at),
                        1 if needs_identity_regen else 0,
                        vcpus,
                        ram_gb,
                        requested_node,
                    ),
                )
                vm_id = cur.lastrowid
            assert vm_id is not None
            created = self.get_vm_by_id(vm_id)
            assert created is not None
            return created

    def update_vm(
        self,
        vm_id: int,
        *,
        name: str | UnsetType = UNSET,
        node: str | None | UnsetType = UNSET,
        vmid: int | None | UnsetType = UNSET,
        flavor: str | UnsetType = UNSET,
        state: VmState | UnsetType = UNSET,
        assigned_gpus: tuple[str, ...] | None | UnsetType = UNSET,
        requested_duration_s: int | UnsetType = UNSET,
        queued_at: datetime | None | UnsetType = UNSET,
        started_at: datetime | None | UnsetType = UNSET,
        expires_at: datetime | None | UnsetType = UNSET,
        expiring_notified: bool | UnsetType = UNSET,
        destroyed_at: datetime | None | UnsetType = UNSET,
        needs_identity_regen: bool | UnsetType = UNSET,
        vcpus: int | None | UnsetType = UNSET,
        ram_gb: int | None | UnsetType = UNSET,
        requested_node: str | None | UnsetType = UNSET,
    ) -> Vm:
        with self._lock:
            with self._write_tx():
                existing = self.get_vm_by_id(vm_id)
                if existing is None:
                    raise KeyError(vm_id)

                new_name = existing.name if isinstance(name, UnsetType) else name
                new_node = existing.node if isinstance(node, UnsetType) else node
                new_vmid = existing.vmid if isinstance(vmid, UnsetType) else vmid
                new_flavor = (
                    existing.flavor if isinstance(flavor, UnsetType) else flavor
                )
                new_state = existing.state if isinstance(state, UnsetType) else state
                new_gpus = (
                    existing.assigned_gpus
                    if isinstance(assigned_gpus, UnsetType)
                    else assigned_gpus
                )
                new_duration = (
                    existing.requested_duration_s
                    if isinstance(requested_duration_s, UnsetType)
                    else requested_duration_s
                )
                new_queued_at = (
                    existing.queued_at
                    if isinstance(queued_at, UnsetType)
                    else queued_at
                )
                new_started_at = (
                    existing.started_at
                    if isinstance(started_at, UnsetType)
                    else started_at
                )
                new_expires_at = (
                    existing.expires_at
                    if isinstance(expires_at, UnsetType)
                    else expires_at
                )
                new_expiring = (
                    existing.expiring_notified
                    if isinstance(expiring_notified, UnsetType)
                    else expiring_notified
                )
                new_destroyed_at = (
                    existing.destroyed_at
                    if isinstance(destroyed_at, UnsetType)
                    else destroyed_at
                )
                new_regen = (
                    existing.needs_identity_regen
                    if isinstance(needs_identity_regen, UnsetType)
                    else needs_identity_regen
                )
                new_vcpus = existing.vcpus if isinstance(vcpus, UnsetType) else vcpus
                new_ram_gb = (
                    existing.ram_gb if isinstance(ram_gb, UnsetType) else ram_gb
                )
                new_requested_node = (
                    existing.requested_node
                    if isinstance(requested_node, UnsetType)
                    else requested_node
                )

                self._conn.execute(
                    """
                    UPDATE vms
                    SET name = ?, node = ?, vmid = ?, flavor = ?, state = ?, assigned_gpus = ?,
                        requested_duration_s = ?, queued_at = ?, started_at = ?,
                        expires_at = ?, expiring_notified = ?, destroyed_at = ?,
                        needs_identity_regen = ?, vcpus = ?, ram_gb = ?, requested_node = ?
                    WHERE id = ?
                    """,
                    (
                        new_name,
                        new_node,
                        new_vmid,
                        new_flavor,
                        new_state,
                        json.dumps(list(new_gpus), ensure_ascii=False)
                        if new_gpus is not None
                        else None,
                        new_duration,
                        _encode_dt(new_queued_at)
                        if new_queued_at is not None
                        else None,
                        _encode_dt(new_started_at)
                        if new_started_at is not None
                        else None,
                        _encode_dt(new_expires_at)
                        if new_expires_at is not None
                        else None,
                        1 if new_expiring else 0,
                        _encode_dt(new_destroyed_at)
                        if new_destroyed_at is not None
                        else None,
                        1 if new_regen else 0,
                        new_vcpus,
                        new_ram_gb,
                        new_requested_node,
                        vm_id,
                    ),
                )
            updated = self.get_vm_by_id(vm_id)
            assert updated is not None
            return updated

    def delete_vm_record(self, vm_id: int) -> None:
        with self._lock:
            with self._write_tx():
                self._conn.execute("DELETE FROM vms WHERE id = ?", (vm_id,))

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
        kind: str,
        user_id: int | None = None,
        vm_id: int | None = None,
        node: str | None = None,
        payload: dict[str, object] | None = None,
    ) -> AuditEvent:
        payload_json = (
            json.dumps(payload, ensure_ascii=False) if payload is not None else None
        )
        with self._lock:
            with self._write_tx():
                cur = self._conn.execute(
                    """
                    INSERT INTO events (at, kind, user_id, vm_id, node, payload)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (_encode_dt(at), kind, user_id, vm_id, node, payload_json),
                )
                ev_id = cur.lastrowid
            row = self._conn.execute(
                "SELECT * FROM events WHERE id = ?",
                (ev_id,),
            ).fetchone()
            assert row is not None
            return _row_to_event(row)

    def list_events(self, *, limit: int = 100) -> list[AuditEvent]:
        capped = max(0, limit)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?",
                (capped,),
            ).fetchall()
            return [_row_to_event(row) for row in rows]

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
