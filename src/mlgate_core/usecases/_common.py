"""Shared internal helpers for ``mlgate_core.usecases``."""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import cast

from mlgate_core.errors import PermissionDeniedError
from mlgate_core.ports import Clock, MachineAgent, Notifier, Registry
from mlgate_core.types import (
    Actor,
    CoreConfig,
    DesktopCredentials,
    DiscordMessage,
    Machine,
    Notification,
    User,
)

DEBOUNCE_BACKUP_KEY = "next_backup_due_at"
LAST_GIT_SHA_KEY = "last_git_sha"
LAST_UPDATED_COMMIT_KEY = "last_updated_commit"
LAST_BASE_PACKAGES_HASH_KEY = "last_base_packages_hash"
LAST_ALERTS_HASH_KEY = "last_alerts_hash"


async def push_admins_to_active_machines(
    registry: Registry,
    machine_agent: MachineAgent,
) -> list[tuple[str, bool]]:
    """Push current active admin usernames to all active/retiring machines."""
    admins = [
        u.username
        for u in registry.list_users()
        if u.is_admin and u.delete_at is None and not u.deleted
    ]
    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    for machine in machines:
        registry.set_machine_sync_flags(machine.name, admins_synced=False)

    results: list[tuple[str, bool]] = []
    for machine in machines:
        try:
            await machine_agent.admins_set(machine, admins)
            registry.set_machine_sync_flags(machine.name, admins_synced=True)
            results.append((machine.name, True))
        except Exception:
            results.append((machine.name, False))
    return results


async def sync_actor_admin_flag(
    actor: Actor,
    user: User | None,
    registry: Registry,
    machine_agent: MachineAgent,
) -> User | None:
    """Sync ``users.is_admin`` with ``actor.has_admin_role`` and push ``admins_set``."""
    if user is None or user.deleted:
        return user
    if user.is_admin == actor.has_admin_role:
        return user
    updated = registry.update_user_admin(user.id, actor.has_admin_role)
    await push_admins_to_active_machines(registry, machine_agent)
    return updated


async def require_actor_user(
    actor: Actor,
    registry: Registry,
    machine_agent: MachineAgent,
) -> User:
    """Validate role + active registration and sync ``is_admin`` if changed."""
    if not actor.has_user_role and not actor.has_admin_role:
        raise PermissionDeniedError("権限がありません（ml-user ロールが必要です）")
    user = registry.get_user_by_discord_id(actor.discord_id)
    if user is None or user.deleted:
        raise PermissionDeniedError("先に /register で利用者登録を行ってください")
    if user.delete_at is not None:
        raise PermissionDeniedError("現在アカウント削除予定のため操作できません")
    synced = await sync_actor_admin_flag(actor, user, registry, machine_agent)
    assert synced is not None
    return synced


async def require_admin_actor(
    actor: Actor,
    registry: Registry,
    machine_agent: MachineAgent,
) -> User | None:
    """Validate ``ml-admin`` role and sync ``is_admin`` if user is registered."""
    if not actor.has_admin_role:
        raise PermissionDeniedError("このコマンドは管理者（ml-admin）のみ実行できます")
    user = registry.get_user_by_discord_id(actor.discord_id)
    if user is not None and not user.deleted:
        if user.delete_at is not None:
            raise PermissionDeniedError("現在アカウント削除予定のため操作できません")
        user = await sync_actor_admin_flag(actor, user, registry, machine_agent)
    return user


def actor_display_name(actor: Actor, user: User | None) -> str:
    """Resolve readable display name for audit logs and notifications."""
    if user is not None:
        return user.username
    if actor.username:
        return actor.username
    return actor.discord_id


def schedule_debounced_backup(registry: Registry, clock: Clock) -> datetime:
    """Schedule a 5-minute debounced restic backup in ``bot_state``."""
    due = clock.now() + timedelta(minutes=5)
    registry.set_bot_state(DEBOUNCE_BACKUP_KEY, due.isoformat())
    return due


def advance_contiguous_events_seq(registry: Registry, machine: Machine) -> int:
    """Advance ``machines.events_seq`` strictly across contiguous stored seqs."""
    next_seq = machine.events_seq + 1
    while registry.has_machine_event(machine.name, next_seq):
        next_seq += 1
    final_seq = next_seq - 1
    if final_seq > machine.events_seq:
        registry.update_machine_events_seq(machine.name, final_seq)
    return final_seq


def record_inline_seqs(
    registry: Registry,
    machine: Machine,
    seqs: Sequence[int],
    at: datetime,
    *,
    kind: str,
    user_id: int | None,
    payload: dict[str, object] | None = None,
) -> None:
    """Record already-handled inline event seqs as notified and advance seq."""
    if not seqs:
        return
    for seq in sorted(set(seqs)):
        registry.record_event(
            at=at,
            machine=machine.name,
            seq=seq,
            kind=kind,
            user_id=user_id,
            payload=payload,
            notified=True,
        )
    advance_contiguous_events_seq(registry, machine)


async def send_dm_by_username(
    registry: Registry,
    notifier: Notifier,
    username: str,
    kind: str,
    message: DiscordMessage,
) -> bool:
    """Look up a registered user by username and deliver a DM notification."""
    user = registry.get_user_by_username(username)
    if user is None or user.deleted:
        return False
    await notifier.send(
        Notification(
            destination=f"dm:{user.discord_id}",
            kind=kind,
            message=message,
            target_user_discord_id=user.discord_id,
        )
    )
    return True


def effective_config(config: CoreConfig | None) -> CoreConfig:
    """Return provided ``CoreConfig`` or sensible defaults."""
    return config if config is not None else CoreConfig()


def parse_iso_dt(raw: object) -> datetime | None:
    """Parse an ISO-8601 timestamp string (supporting ``Z`` suffix)."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def payload_str(payload: dict[str, object], key: str) -> str | None:
    """Return string field from an untyped event payload dict."""
    val = payload.get(key)
    return val if isinstance(val, str) else None


def payload_int(payload: dict[str, object], key: str) -> int | None:
    """Return non-bool integer field from an untyped event payload dict."""
    val = payload.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def extract_desktop_creds(raw: object) -> DesktopCredentials | None:
    """Extract ``DesktopCredentials`` from an event payload mapping."""
    if not isinstance(raw, dict):
        return None
    mapping = cast(dict[str, object], raw)
    user = mapping.get("user")
    rdp = mapping.get("rdp_port")
    sun = mapping.get("sunshine_port")
    pw = mapping.get("password")
    if (
        isinstance(user, str)
        and isinstance(rdp, int)
        and not isinstance(rdp, bool)
        and isinstance(sun, int)
        and not isinstance(sun, bool)
        and isinstance(pw, str)
    ):
        return DesktopCredentials(
            user=user, rdp_port=rdp, sunshine_port=sun, password=pw
        )
    return None
