"""Versioned SQLite DDL schema for the ``ml-gates`` control-plane registry."""

SCHEMA_VERSION = 1

DDL_V1: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        discord_id TEXT NOT NULL,
        username TEXT NOT NULL,
        uid INTEGER NOT NULL UNIQUE,
        ts_email TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        delete_at TEXT,
        deleted INTEGER NOT NULL DEFAULT 0,
        deleted_at TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS users_live_name
        ON users(username) WHERE deleted = 0
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS users_live_discord
        ON users(discord_id) WHERE deleted = 0
    """,
    """
    CREATE TABLE IF NOT EXISTS ssh_keys (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        key TEXT NOT NULL,
        comment TEXT,
        fingerprint TEXT NOT NULL,
        added_at TEXT NOT NULL,
        UNIQUE (user_id, fingerprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounts (
        user_id INTEGER NOT NULL REFERENCES users(id),
        machine TEXT NOT NULL,
        state TEXT NOT NULL,
        keys_synced INTEGER NOT NULL DEFAULT 1,
        ts_invite_id TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (user_id, machine)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS machines (
        name TEXT PRIMARY KEY,
        ip TEXT NOT NULL,
        ts_device_id TEXT NOT NULL,
        tags TEXT NOT NULL,
        state TEXT NOT NULL,
        onboard_step TEXT,
        inventory TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        events_seq INTEGER NOT NULL DEFAULT 0,
        config_synced INTEGER NOT NULL DEFAULT 1,
        packages_synced INTEGER NOT NULL DEFAULT 1,
        admins_synced INTEGER NOT NULL DEFAULT 1,
        os TEXT NOT NULL DEFAULT 'debian',
        gpu TEXT NOT NULL DEFAULT 'nvidia',
        gpus INTEGER NOT NULL DEFAULT 0,
        shared INTEGER NOT NULL DEFAULT 1,
        display TEXT NOT NULL DEFAULT 'nvidia',
        sort_order INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT '*',
        value TEXT NOT NULL,
        updated_by INTEGER REFERENCES users(id),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (key, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        machine TEXT,
        seq INTEGER,
        kind TEXT NOT NULL,
        user_id INTEGER,
        payload TEXT,
        notified INTEGER NOT NULL DEFAULT 0,
        UNIQUE (machine, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS packages (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        target TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT,
        requested_by INTEGER REFERENCES users(id),
        requested_at TEXT NOT NULL,
        decided_by INTEGER REFERENCES users(id),
        decided_at TEXT,
        reject_reason TEXT,
        admin_message_id TEXT,
        reminded_at TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS packages_live
        ON packages(name) WHERE state IN ('pending', 'approved')
    """,
    """
    CREATE TABLE IF NOT EXISTS package_requesters (
        package_id INTEGER NOT NULL REFERENCES packages(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        PRIMARY KEY (package_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS package_status (
        package_id INTEGER NOT NULL REFERENCES packages(id),
        machine TEXT NOT NULL,
        state TEXT NOT NULL,
        version TEXT,
        message TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (package_id, machine)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS status_messages (
        channel_id TEXT NOT NULL,
        page_index INTEGER NOT NULL,
        message_id TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (channel_id, page_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bot_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)
