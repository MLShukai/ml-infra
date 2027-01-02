"""Versioned SQLite DDL schema for the ``ml-gate`` control-plane registry."""

SCHEMA_VERSION = 3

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
    CREATE TABLE IF NOT EXISTS nodes (
        name TEXT PRIMARY KEY,
        ip TEXT NOT NULL,
        mac TEXT,
        state TEXT NOT NULL,
        install_locked INTEGER NOT NULL DEFAULT 0,
        maintenance INTEGER NOT NULL DEFAULT 0,
        onboard_step TEXT,
        inventory TEXT,
        templates_rev TEXT,
        spec_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS nodes_mac
        ON nodes(mac) WHERE mac IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS vms (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id),
        node TEXT,
        vmid INTEGER,
        ip TEXT NOT NULL,
        flavor TEXT NOT NULL,
        image TEXT NOT NULL,
        state TEXT NOT NULL,
        assigned_gpus TEXT,
        requested_duration_s INTEGER NOT NULL,
        queued_at TEXT,
        started_at TEXT,
        expires_at TEXT,
        expiring_notified INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        destroyed_at TEXT,
        needs_identity_regen INTEGER NOT NULL DEFAULT 0,
        vcpus INTEGER,
        ram_gb INTEGER,
        requested_node TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS vms_live_name
        ON vms(name) WHERE state != 'destroyed'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS vms_live_ip
        ON vms(ip) WHERE state != 'destroyed'
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS vms_live_node_vmid
        ON vms(node, vmid) WHERE state != 'destroyed' AND vmid IS NOT NULL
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
        kind TEXT NOT NULL,
        user_id INTEGER,
        vm_id INTEGER,
        node TEXT,
        payload TEXT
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
