"""Idempotent SQLite schema migrations keyed by ``PRAGMA user_version``."""

import sqlite3

from mlgate_adapters.sqlite.schema import DDL_V1, SCHEMA_VERSION


def get_user_version(conn: sqlite3.Connection) -> int:
    """Return the current SQLite ``PRAGMA user_version`` integer."""
    row = conn.execute("PRAGMA user_version").fetchone()
    if row is None:
        return 0
    raw = row[0]
    if not isinstance(raw, int):
        raise RuntimeError(f"Unexpected PRAGMA user_version value: {raw!r}")
    return raw


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply pending schema migrations up to ``SCHEMA_VERSION`` idempotently."""
    current = get_user_version(conn)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {current} is newer than supported {SCHEMA_VERSION}"
        )
    if current < 1:
        conn.execute("BEGIN")
        try:
            for stmt in DDL_V1:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return get_user_version(conn)

    if current < 2:
        conn.execute("BEGIN")
        try:
            vm_cols = _table_columns(conn, "vms")
            if "vcpus" not in vm_cols:
                conn.execute("ALTER TABLE vms ADD COLUMN vcpus INTEGER")
            if "ram_gb" not in vm_cols:
                conn.execute("ALTER TABLE vms ADD COLUMN ram_gb INTEGER")
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    if current < 3:
        conn.execute("BEGIN")
        try:
            vm_cols = _table_columns(conn, "vms")
            if "requested_node" not in vm_cols:
                conn.execute("ALTER TABLE vms ADD COLUMN requested_node TEXT")
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_user_version(conn)
