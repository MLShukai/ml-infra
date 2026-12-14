"""Machine-side occupancy state, configuration, pure transitions, and locked storage."""

import json
import os
import re
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from agent.system import atomic_write_text, flock_exclusive

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
STORAGE_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_STORAGE_VOLUME_NAMES = frozenset({"all", "lost+found", "nas", "datasets"})
_UNMANAGED_RESERVED_STORAGE_VOLUME_NAMES = frozenset({"all", "lost+found"})
UID_MIN = 20000
UID_MAX = 59999
STATE_VERSION = 1

type GpuKind = Literal["nvidia", "amd", "none"]
type RequestStatus = Literal["acquired", "queued", "rejected"]
type ReleaseStatus = Literal["handover", "released", "unbooked", "noop"]


def validate_username(user: str) -> str:
    """Validate a Linux username against the strict mlgate regex."""
    if not USERNAME_RE.fullmatch(user):
        raise ValueError(f"Invalid username: {user!r}")
    return user


def validate_uid(uid: int) -> int:
    """Validate a POSIX UID within the managed user range."""
    if uid < UID_MIN or uid > UID_MAX:
        raise ValueError(f"UID {uid} outside allowed range {UID_MIN}..{UID_MAX}")
    return uid


def format_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as UTC ISO-8601 with ``Z`` suffix."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC ``datetime``."""
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Holder:
    """Current active machine occupant."""

    user: str
    since: datetime
    expires: datetime
    desktop: bool = False
    expiring_notified: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "user": self.user,
            "since": format_iso(self.since),
            "expires": format_iso(self.expires),
            "desktop": self.desktop,
            "expiring_notified": self.expiring_notified,
        }


@dataclass(frozen=True, slots=True)
class QueueEntry:
    """Queued reservation waiting for the current holder to finish."""

    user: str
    duration_s: int
    requested_at: datetime
    desktop: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "user": self.user,
            "duration_s": self.duration_s,
            "requested_at": format_iso(self.requested_at),
            "desktop": self.desktop,
        }


@dataclass(frozen=True, slots=True)
class State:
    """Authoritative machine occupancy state stored in ``/etc/mlgate/state.json``."""

    version: int = STATE_VERSION
    holder: Holder | None = None
    queue: tuple[QueueEntry, ...] = ()
    last_holder: str | None = None
    maintenance: bool = False
    corrupted: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "holder": self.holder.to_dict() if self.holder is not None else None,
            "queue": [entry.to_dict() for entry in self.queue],
            "last_holder": self.last_holder,
            "maintenance": self.maintenance,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=False) + "\n"

    @classmethod
    def from_json(cls, raw_text: str) -> "State":
        """Parse ``state.json`` text with backward compatibility and corruption fallback."""
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError:
            return cls(corrupted=True)
        return parse_state_object(loaded)


def _parse_holder(raw: object) -> Holder | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("holder must be a mapping or null")
    data = cast(dict[str, object], raw)
    user = data.get("user")
    since_raw = data.get("since")
    expires_raw = data.get("expires")
    if (
        not isinstance(user, str)
        or not isinstance(since_raw, str)
        or not isinstance(expires_raw, str)
    ):
        raise ValueError("holder missing required string fields")
    validate_username(user)
    desktop_raw = data.get("desktop", False)
    expiring_raw = data.get("expiring_notified", False)
    if not isinstance(desktop_raw, bool) or not isinstance(expiring_raw, bool):
        raise ValueError("holder boolean fields have invalid type")
    return Holder(
        user=user,
        since=parse_iso(since_raw),
        expires=parse_iso(expires_raw),
        desktop=desktop_raw,
        expiring_notified=expiring_raw,
    )


def _parse_queue(raw: object) -> tuple[QueueEntry, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("queue must be a list")
    entries: list[QueueEntry] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise ValueError("queue entry must be a mapping")
        data = cast(dict[str, object], item)
        user = data.get("user")
        duration_s = data.get("duration_s")
        requested_raw = data.get("requested_at")
        desktop_raw = data.get("desktop", False)
        if (
            not isinstance(user, str)
            or isinstance(duration_s, bool)
            or not isinstance(duration_s, int)
            or duration_s <= 0
            or not isinstance(requested_raw, str)
            or not isinstance(desktop_raw, bool)
        ):
            raise ValueError("queue entry has invalid fields")
        validate_username(user)
        entries.append(
            QueueEntry(
                user=user,
                duration_s=duration_s,
                requested_at=parse_iso(requested_raw),
                desktop=desktop_raw,
            )
        )
    return tuple(entries)


def parse_state_object(loaded: object) -> State:
    """Convert a decoded JSON value into ``State``, treating invalid shapes as corrupted."""
    if not isinstance(loaded, dict):
        return State(corrupted=True)
    data = cast(dict[str, object], loaded)
    try:
        version_raw = data.get("version", STATE_VERSION)
        if isinstance(version_raw, bool) or not isinstance(version_raw, int):
            raise ValueError("version must be an int")
        holder = _parse_holder(data.get("holder"))
        queue = _parse_queue(data.get("queue"))
        last_holder = data.get("last_holder")
        if last_holder is not None:
            if not isinstance(last_holder, str):
                raise ValueError("last_holder must be str or null")
            validate_username(last_holder)
        maintenance = data.get("maintenance", False)
        if not isinstance(maintenance, bool):
            raise ValueError("maintenance must be bool")
        return State(
            version=version_raw,
            holder=holder,
            queue=queue,
            last_holder=last_holder,
            maintenance=maintenance,
            corrupted=False,
        )
    except (ValueError, TypeError):
        return State(corrupted=True)


@dataclass(frozen=True, slots=True)
class AgentConfig:
    """Machine-local configuration pushed by ``ml-gates`` via ``config-set``."""

    notify_expiring_before_s: int = 3600
    kill_term_grace_s: int = 10
    gpu: str = "nvidia"
    remote_desktop: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "notify_expiring_before_s": self.notify_expiring_before_s,
            "kill_term_grace_s": self.kill_term_grace_s,
            "gpu": self.gpu,
            "remote_desktop": self.remote_desktop,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"

    @classmethod
    def from_json_lenient(cls, raw_text: str) -> "AgentConfig":
        """Load ``config.json``, falling back to defaults on missing or invalid fields."""
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError:
            return cls()
        if not isinstance(loaded, dict):
            return cls()
        data = cast(dict[str, object], loaded)
        defaults = cls()

        notify_val = data.get(
            "notify_expiring_before_s", defaults.notify_expiring_before_s
        )
        notify_s = (
            notify_val
            if isinstance(notify_val, int)
            and not isinstance(notify_val, bool)
            and notify_val >= 0
            else defaults.notify_expiring_before_s
        )

        grace_val = data.get("kill_term_grace_s", defaults.kill_term_grace_s)
        grace_s = (
            grace_val
            if isinstance(grace_val, int)
            and not isinstance(grace_val, bool)
            and grace_val >= 1
            else defaults.kill_term_grace_s
        )

        gpu_val = data.get("gpu", defaults.gpu)
        gpu = (
            gpu_val
            if isinstance(gpu_val, str) and gpu_val in {"nvidia", "amd", "none"}
            else defaults.gpu
        )

        rd_val = data.get("remote_desktop", defaults.remote_desktop)
        remote_desktop = rd_val if isinstance(rd_val, bool) else defaults.remote_desktop

        return cls(
            notify_expiring_before_s=notify_s,
            kill_term_grace_s=grace_s,
            gpu=gpu,
            remote_desktop=remote_desktop,
        )

    @classmethod
    def validate_payload(cls, raw_text: str) -> "AgentConfig":
        """Strictly validate a JSON payload supplied to ``mlgate config-set``."""
        loaded = json.loads(raw_text)
        if not isinstance(loaded, dict):
            raise ValueError("config payload must be a JSON object")
        data = cast(dict[str, object], loaded)

        notify_val = data.get("notify_expiring_before_s", 3600)
        if (
            isinstance(notify_val, bool)
            or not isinstance(notify_val, int)
            or notify_val < 0
        ):
            raise ValueError("notify_expiring_before_s must be a non-negative integer")

        grace_val = data.get("kill_term_grace_s", 10)
        if (
            isinstance(grace_val, bool)
            or not isinstance(grace_val, int)
            or grace_val < 1
        ):
            raise ValueError("kill_term_grace_s must be a positive integer")

        gpu_val = data.get("gpu", "nvidia")
        if not isinstance(gpu_val, str) or gpu_val not in {"nvidia", "amd", "none"}:
            raise ValueError("gpu must be one of 'nvidia', 'amd', 'none'")

        rd_val = data.get("remote_desktop", False)
        if not isinstance(rd_val, bool):
            raise ValueError("remote_desktop must be a boolean")

        return cls(
            notify_expiring_before_s=notify_val,
            kill_term_grace_s=grace_val,
            gpu=gpu_val,
            remote_desktop=rd_val,
        )


@dataclass(frozen=True, slots=True)
class StorageVolumeSpec:
    """Per-machine storage volume or home-link entry loaded from ``storage.json``."""

    name: str
    target_template: str
    managed_local: bool = True

    def resolve_target(self, user: str) -> Path:
        """Resolve the per-user target path for ``user``."""
        cleaned = validate_username(user)
        return Path(self.target_template.replace("{user}", cleaned))


@dataclass(frozen=True, slots=True)
class EventRecord:
    """Persisted event line stored in ``/var/lib/mlgate/events.jsonl``."""

    seq: int
    at: datetime
    kind: str
    user: str | None
    payload: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "at": format_iso(self.at),
            "kind": self.kind,
            "user": self.user,
            "payload": self.payload,
        }

    def to_json_line(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "EventRecord":
        seq = data["seq"]
        at_raw = data["at"]
        kind = data["kind"]
        user = data.get("user")
        payload_raw = data.get("payload", {})
        if (
            isinstance(seq, bool)
            or not isinstance(seq, int)
            or not isinstance(at_raw, str)
            or not isinstance(kind, str)
            or (user is not None and not isinstance(user, str))
            or not isinstance(payload_raw, dict)
        ):
            raise ValueError("Invalid event record shape")
        return cls(
            seq=seq,
            at=parse_iso(at_raw),
            kind=kind,
            user=user,
            payload=dict(cast(dict[str, object], payload_raw)),
        )


@dataclass(frozen=True, slots=True)
class PendingEvent:
    """Unpersisted event emitted by a pure state transition."""

    kind: str
    user: str | None
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class RequestTransition:
    """Result of applying ``request`` to ``State``."""

    ok: bool
    state: State
    status: RequestStatus
    expires: datetime | None = None
    position: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    events: tuple[PendingEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class ReleaseTransition:
    """Result of applying ``release`` to ``State``."""

    state: State
    status: ReleaseStatus
    old_holder: Holder | None = None
    new_holder: Holder | None = None
    stop_holder_processes: bool = False
    teardown_old_desktop: bool = False
    setup_new_desktop: bool = False
    events: tuple[PendingEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class TickTransition:
    """Result of applying periodic ``tick`` expiration/warning rules to ``State``."""

    state: State
    expired_holder: Holder | None = None
    new_holder: Holder | None = None
    stop_holder_processes: bool = False
    teardown_old_desktop: bool = False
    setup_new_desktop: bool = False
    events: tuple[PendingEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class DisableTransition:
    """Result of removing a user from occupancy and queue (disable, purge, wipe)."""

    state: State
    released: bool
    was_holder: bool
    was_last_holder: bool
    old_holder: Holder | None = None
    new_holder: Holder | None = None
    teardown_old_desktop: bool = False
    setup_new_desktop: bool = False
    events: tuple[PendingEvent, ...] = ()


def apply_request(
    state: State,
    user: str,
    duration_s: int,
    *,
    desktop: bool = False,
    now: datetime,
) -> RequestTransition:
    """Purely evaluate a machine occupancy or reservation request."""
    validate_username(user)
    if duration_s <= 0:
        raise ValueError("duration_s must be positive")

    if state.maintenance:
        return RequestTransition(
            ok=False,
            state=state,
            status="rejected",
            error_code="maintenance",
            error_message="Machine is in maintenance mode",
        )

    if state.holder is not None and state.holder.user == user:
        return RequestTransition(
            ok=False,
            state=state,
            status="rejected",
            error_code="already_holder",
            error_message=f"{user} is already holding this machine",
        )

    for idx, entry in enumerate(state.queue, start=1):
        if entry.user == user:
            return RequestTransition(
                ok=False,
                state=state,
                status="rejected",
                position=idx,
                error_code="already_queued",
                error_message=f"{user} is already queued at position {idx}",
            )

    if state.holder is None:
        expires = now + timedelta(seconds=duration_s)
        new_holder = Holder(
            user=user,
            since=now,
            expires=expires,
            desktop=desktop,
            expiring_notified=False,
        )
        new_state = replace(state, holder=new_holder, corrupted=False)
        return RequestTransition(
            ok=True,
            state=new_state,
            status="acquired",
            expires=expires,
        )

    new_entry = QueueEntry(
        user=user,
        duration_s=duration_s,
        requested_at=now,
        desktop=desktop,
    )
    new_queue = (*state.queue, new_entry)
    position = len(new_queue)
    new_state = replace(state, queue=new_queue, corrupted=False)
    event = PendingEvent(
        kind="booked",
        user=user,
        payload={
            "holder": state.holder.user,
            "position": position,
            "duration_s": duration_s,
            "desktop": desktop,
        },
    )
    return RequestTransition(
        ok=True,
        state=new_state,
        status="queued",
        position=position,
        events=(event,),
    )


def _handover_to_next(
    state: State,
    old_holder: Holder,
    remaining_queue: tuple[QueueEntry, ...],
    *,
    now: datetime,
    reason: str,
    last_holder_override: str | None = None,
) -> tuple[State, Holder, PendingEvent]:
    next_entry = remaining_queue[0]
    expires = now + timedelta(seconds=next_entry.duration_s)
    new_holder = Holder(
        user=next_entry.user,
        since=now,
        expires=expires,
        desktop=next_entry.desktop,
        expiring_notified=False,
    )
    new_last = (
        last_holder_override if last_holder_override is not None else old_holder.user
    )
    new_state = State(
        version=state.version,
        holder=new_holder,
        queue=remaining_queue[1:],
        last_holder=new_last,
        maintenance=state.maintenance,
        corrupted=False,
    )
    event = PendingEvent(
        kind="handover",
        user=new_holder.user,
        payload={
            "old_user": old_holder.user,
            "new_user": new_holder.user,
            "expires": format_iso(expires),
            "reason": reason,
            "desktop": new_holder.desktop,
        },
    )
    return new_state, new_holder, event


def apply_release(
    state: State,
    user: str,
    *,
    admin: bool = False,
    now: datetime,
) -> ReleaseTransition:
    """Purely release the active holder or cancel ``user``'s queued reservation."""
    validate_username(user)

    if state.holder is not None and (state.holder.user == user or admin):
        old_holder = state.holder
        if state.queue:
            new_state, new_holder, event = _handover_to_next(
                state, old_holder, state.queue, now=now, reason="released"
            )
            return ReleaseTransition(
                state=new_state,
                status="handover",
                old_holder=old_holder,
                new_holder=new_holder,
                stop_holder_processes=True,
                teardown_old_desktop=old_holder.desktop,
                setup_new_desktop=new_holder.desktop,
                events=(event,),
            )

        new_state = State(
            version=state.version,
            holder=None,
            queue=(),
            last_holder=old_holder.user,
            maintenance=state.maintenance,
            corrupted=False,
        )
        event = PendingEvent(
            kind="released",
            user=old_holder.user,
            payload={"by": user, "admin": admin},
        )
        return ReleaseTransition(
            state=new_state,
            status="released",
            old_holder=old_holder,
            new_holder=None,
            stop_holder_processes=False,
            teardown_old_desktop=old_holder.desktop,
            setup_new_desktop=False,
            events=(event,),
        )

    filtered = tuple(entry for entry in state.queue if entry.user != user)
    if len(filtered) != len(state.queue):
        new_state = replace(state, queue=filtered, corrupted=False)
        return ReleaseTransition(state=new_state, status="unbooked")

    return ReleaseTransition(state=replace(state, corrupted=False), status="noop")


def apply_tick(
    state: State,
    *,
    now: datetime,
    notify_expiring_before_s: int,
) -> TickTransition:
    """Purely evaluate holder expiration and expiring-soon notification rules."""
    if state.holder is None:
        return TickTransition(state=replace(state, corrupted=False))

    holder = state.holder
    if now >= holder.expires:
        if state.queue:
            new_state, new_holder, event = _handover_to_next(
                state, holder, state.queue, now=now, reason="expired"
            )
            return TickTransition(
                state=new_state,
                expired_holder=holder,
                new_holder=new_holder,
                stop_holder_processes=True,
                teardown_old_desktop=holder.desktop,
                setup_new_desktop=new_holder.desktop,
                events=(event,),
            )

        new_state = State(
            version=state.version,
            holder=None,
            queue=(),
            last_holder=holder.user,
            maintenance=state.maintenance,
            corrupted=False,
        )
        event = PendingEvent(
            kind="expired",
            user=holder.user,
            payload={
                "since": format_iso(holder.since),
                "expires": format_iso(holder.expires),
            },
        )
        return TickTransition(
            state=new_state,
            expired_holder=holder,
            new_holder=None,
            stop_holder_processes=False,
            teardown_old_desktop=holder.desktop,
            setup_new_desktop=False,
            events=(event,),
        )

    if notify_expiring_before_s > 0 and not holder.expiring_notified:
        remaining_s = (holder.expires - now).total_seconds()
        if remaining_s <= notify_expiring_before_s:
            updated_holder = replace(holder, expiring_notified=True)
            new_state = replace(state, holder=updated_holder, corrupted=False)
            event = PendingEvent(
                kind="expiring",
                user=holder.user,
                payload={
                    "has_queue": bool(state.queue),
                    "expires": format_iso(holder.expires),
                    "remaining_s": max(0, int(remaining_s)),
                },
            )
            return TickTransition(state=new_state, events=(event,))

    return TickTransition(state=replace(state, corrupted=False))


def _remove_user_from_state(
    state: State,
    user: str,
    *,
    now: datetime,
    reason: str,
) -> DisableTransition:
    validate_username(user)
    was_holder = state.holder is not None and state.holder.user == user
    was_last_holder = state.last_holder == user
    filtered_queue = tuple(entry for entry in state.queue if entry.user != user)
    was_queued = len(filtered_queue) != len(state.queue)

    if was_holder and state.holder is not None:
        old_holder = state.holder
        if filtered_queue:
            next_entry = filtered_queue[0]
            expires = now + timedelta(seconds=next_entry.duration_s)
            new_holder = Holder(
                user=next_entry.user,
                since=now,
                expires=expires,
                desktop=next_entry.desktop,
                expiring_notified=False,
            )
            new_last = None if was_last_holder else state.last_holder
            new_state = State(
                version=state.version,
                holder=new_holder,
                queue=filtered_queue[1:],
                last_holder=new_last,
                maintenance=state.maintenance,
                corrupted=False,
            )
            event = PendingEvent(
                kind="handover",
                user=new_holder.user,
                payload={
                    "old_user": user,
                    "new_user": new_holder.user,
                    "expires": format_iso(expires),
                    "reason": reason,
                    "desktop": new_holder.desktop,
                },
            )
            return DisableTransition(
                state=new_state,
                released=True,
                was_holder=True,
                was_last_holder=was_last_holder,
                old_holder=old_holder,
                new_holder=new_holder,
                teardown_old_desktop=old_holder.desktop,
                setup_new_desktop=new_holder.desktop,
                events=(event,),
            )

        new_state = State(
            version=state.version,
            holder=None,
            queue=(),
            last_holder=None,
            maintenance=state.maintenance,
            corrupted=False,
        )
        event = PendingEvent(
            kind="released",
            user=user,
            payload={"by": user, "admin": True, "reason": reason},
        )
        return DisableTransition(
            state=new_state,
            released=True,
            was_holder=True,
            was_last_holder=was_last_holder,
            old_holder=old_holder,
            new_holder=None,
            teardown_old_desktop=old_holder.desktop,
            setup_new_desktop=False,
            events=(event,),
        )

    new_last_holder = None if was_last_holder else state.last_holder
    new_state = State(
        version=state.version,
        holder=state.holder,
        queue=filtered_queue,
        last_holder=new_last_holder,
        maintenance=state.maintenance,
        corrupted=False,
    )
    return DisableTransition(
        state=new_state,
        released=was_queued,
        was_holder=False,
        was_last_holder=was_last_holder,
    )


def apply_disable(state: State, user: str, *, now: datetime) -> DisableTransition:
    """Purely remove a disabled user from holder/queue (handing over if queued)."""
    return _remove_user_from_state(state, user, now=now, reason="disabled")


def apply_wipe(
    state: State, user: str, *, now: datetime, reason: str = "wiped"
) -> DisableTransition:
    """Purely remove a wiped or purged user from holder/queue and ``last_holder``."""
    return _remove_user_from_state(state, user, now=now, reason=reason)


def apply_maintenance(state: State, enabled: bool) -> State:
    """Purely toggle maintenance mode on ``State``."""
    return replace(state, maintenance=enabled, corrupted=False)


def build_banner(state: State, *, now: datetime | None = None) -> str:
    """Render the sshd ``/etc/mlgate/banner`` text from the current ``State``."""
    lines = ["=== ml-infra managed machine ==="]
    if state.maintenance:
        lines.append("Status: MAINTENANCE (admin login only)")
    elif state.holder is not None:
        expires_str = format_iso(state.holder.expires)
        lines.append(
            f"Status: OCCUPIED by {state.holder.user} (until {expires_str}, queue: {len(state.queue)})"
        )
        if now is not None and now >= state.holder.expires:
            lines.append("Note: Current occupancy has expired; awaiting tick cleanup.")
    else:
        lines.append("Status: IDLE (request access via Discord /request)")
    lines.append("Only authorized admins or the current holder may log in via SSH.")
    return "\n".join(lines) + "\n"


class StateStore:
    """Locked filesystem store for ``/etc/mlgate`` and ``/var/lib/mlgate``."""

    def __init__(
        self,
        root: Path = Path("/etc/mlgate"),
        var_dir: Path = Path("/var/lib/mlgate"),
    ) -> None:
        self._root = root
        self._var_dir = var_dir

    @property
    def root(self) -> Path:
        return self._root

    @property
    def var_dir(self) -> Path:
        return self._var_dir

    @property
    def state_path(self) -> Path:
        return self._root / "state.json"

    @property
    def lock_path(self) -> Path:
        return self._root / "state.lock"

    @property
    def config_path(self) -> Path:
        return self._root / "config.json"

    @property
    def admins_path(self) -> Path:
        return self._root / "admins"

    @property
    def banner_path(self) -> Path:
        return self._root / "banner"

    @property
    def keys_dir(self) -> Path:
        return self._root / "keys"

    @property
    def packages_path(self) -> Path:
        return self._root / "packages.json"

    @property
    def storage_path(self) -> Path:
        return self._root / "storage.json"

    @property
    def events_path(self) -> Path:
        return self._var_dir / "events.jsonl"

    @property
    def last_boot_id_path(self) -> Path:
        return self._var_dir / "last_boot_id"

    def key_path(self, user: str) -> Path:
        validate_username(user)
        return self.keys_dir / f"{user}.pub"

    @contextmanager
    def lock(self) -> Generator[None, None, None]:
        """Acquire exclusive flock on ``<root>/state.lock``."""
        with flock_exclusive(self.lock_path, mode=0o600):
            yield

    def load_state_status(self) -> tuple[State, str | None]:
        """Read ``state.json``, returning ``(state, problem_reason_or_none)``."""
        if not self.state_path.exists():
            return State(), "missing"
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return State(corrupted=True), f"unreadable: {exc}"
        state = State.from_json(raw)
        if state.corrupted:
            return state, "corrupt"
        return state, None

    def load_state(self) -> State:
        """Read ``state.json`` with backward-compatible defaults and corruption fallback."""
        state, _ = self.load_state_status()
        return state

    def save_state(self, state: State) -> None:
        """Atomically persist ``state.json`` with mode 0644."""
        atomic_write_text(self.state_path, state.to_json(), mode=0o644)

    def load_config(self) -> AgentConfig:
        """Load ``config.json`` or fall back to defaults when absent/unreadable."""
        if not self.config_path.exists():
            return AgentConfig()
        try:
            raw = self.config_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return AgentConfig()
        return AgentConfig.from_json_lenient(raw)

    def save_config(self, config: AgentConfig) -> None:
        """Atomically persist ``config.json`` with mode 0644."""
        atomic_write_text(self.config_path, config.to_json(), mode=0o644)

    def load_storage_volumes(self) -> tuple[StorageVolumeSpec, ...]:
        """Load per-machine storage volume and home-link definitions from ``storage.json``."""
        if not self.storage_path.is_file():
            return ()
        try:
            raw = self.storage_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ()
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            return ()
        if not isinstance(loaded, dict):
            return ()
        data = cast(dict[str, object], loaded)
        volumes_raw = data.get("volumes")
        if not isinstance(volumes_raw, list):
            return ()

        specs: list[StorageVolumeSpec] = []
        seen_names: set[str] = set()
        for item in cast(list[object], volumes_raw):
            if not isinstance(item, dict):
                continue
            entry = cast(dict[str, object], item)
            name = entry.get("name")
            if (
                not isinstance(name, str)
                or not STORAGE_VOLUME_NAME_RE.fullmatch(name)
                or name in seen_names
            ):
                continue

            if "target" in entry:
                target_raw = entry.get("target")
                if "managed_local" in entry:
                    managed_raw = entry["managed_local"]
                    if not isinstance(managed_raw, bool):
                        continue
                    managed_local = managed_raw
                else:
                    managed_local = True
                if (
                    not isinstance(target_raw, str)
                    or not target_raw
                    or "\x00" in target_raw
                    or not target_raw.startswith("/")
                    or target_raw.startswith("//")
                    or target_raw.endswith("/")
                    or any(seg in {".", ".."} for seg in target_raw.split("/"))
                ):
                    continue
                without_placeholder = target_raw.replace("{user}", "")
                if "{" in without_placeholder or "}" in without_placeholder:
                    continue
                target_template = target_raw
            elif "base_dir" in entry:
                base_dir_raw = entry.get("base_dir")
                if (
                    not isinstance(base_dir_raw, str)
                    or not base_dir_raw
                    or "\x00" in base_dir_raw
                    or not base_dir_raw.startswith("/")
                    or base_dir_raw.startswith("//")
                    or any(seg in {".", ".."} for seg in base_dir_raw.split("/"))
                    or "{" in base_dir_raw
                    or "}" in base_dir_raw
                    or not Path(base_dir_raw).is_absolute()
                ):
                    continue
                clean_base = base_dir_raw.rstrip("/")
                target_template = f"{clean_base}/{{user}}"
                managed_local = True
            else:
                continue

            reserved = (
                RESERVED_STORAGE_VOLUME_NAMES
                if managed_local
                else _UNMANAGED_RESERVED_STORAGE_VOLUME_NAMES
            )
            if name in reserved:
                continue

            spec = StorageVolumeSpec(
                name=name,
                target_template=target_template,
                managed_local=managed_local,
            )
            if managed_local:
                if target_template.count("{user}") != 1:
                    continue
                if "{user}" in str(Path(target_template).parent):
                    continue
                sample = spec.resolve_target("sampleuser")
                if sample.parent == Path("/") or sample.name != "sampleuser":
                    continue

            seen_names.add(name)
            specs.append(spec)
        return tuple(specs)

    def load_admins(self) -> set[str]:
        """Load admin usernames from ``/etc/mlgate/admins``."""
        if not self.admins_path.exists():
            return set()
        try:
            lines = self.admins_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return set()
        return {
            stripped
            for line in lines
            if (stripped := line.strip()) and not stripped.startswith("#")
        }

    def save_admins(self, admins: Sequence[str]) -> int:
        """Atomically persist admin usernames, returning the stored count."""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in admins:
            name = raw.strip()
            if not name or name.startswith("#"):
                continue
            validate_username(name)
            if name not in seen:
                seen.add(name)
                cleaned.append(name)
        body = "\n".join(cleaned) + ("\n" if cleaned else "")
        atomic_write_text(self.admins_path, body, mode=0o644)
        return len(cleaned)

    def save_banner(self, state: State, *, now: datetime | None = None) -> None:
        """Regenerate and atomically replace ``/etc/mlgate/banner``."""
        atomic_write_text(self.banner_path, build_banner(state, now=now), mode=0o644)

    def load_keys(self, user: str) -> list[str] | None:
        """Return non-empty key lines for ``user``, or ``None`` if keyfile absent/unreadable."""
        path = self.key_path(user)
        if not path.is_file():
            return None
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return None
        return [
            stripped
            for line in lines
            if (stripped := line.strip()) and not stripped.startswith("#")
        ]

    def save_keys(self, user: str, raw_keys_text: str) -> int:
        """Atomically replace ``keys/<user>.pub`` and return the number of key lines."""
        lines = [
            stripped
            for line in raw_keys_text.splitlines()
            if (stripped := line.strip()) and not stripped.startswith("#")
        ]
        body = "\n".join(lines) + ("\n" if lines else "")
        atomic_write_text(self.key_path(user), body, mode=0o644)
        return len(lines)

    def remove_keys(self, user: str) -> bool:
        """Remove ``keys/<user>.pub`` if present, returning whether a file was deleted."""
        path = self.key_path(user)
        if not path.exists():
            return False
        path.unlink(missing_ok=True)
        return True

    def read_events(self, since: int = 0) -> tuple[list[EventRecord], int]:
        """Read events with ``seq > since`` and return ``(events, last_seq)``."""
        if not self.events_path.exists():
            return [], 0
        events: list[EventRecord] = []
        last_seq = 0
        for line in self.events_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                loaded = json.loads(stripped)
                if not isinstance(loaded, dict):
                    continue
                record = EventRecord.from_dict(cast(dict[str, object], loaded))
            except (json.JSONDecodeError, ValueError, KeyError):
                continue
            if record.seq > last_seq:
                last_seq = record.seq
            if record.seq > since:
                events.append(record)
        return events, last_seq

    def append_event(
        self,
        kind: str,
        user: str | None,
        payload: Mapping[str, object],
        *,
        now: datetime,
    ) -> EventRecord:
        """Append a single sequenced event line to ``events.jsonl``."""
        _, last_seq = self.read_events(since=0)
        record = EventRecord(
            seq=last_seq + 1,
            at=now,
            kind=kind,
            user=user,
            payload=dict(payload),
        )
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(record.to_json_line() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(self.events_path, 0o644)
        return record
