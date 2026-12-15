"""Deterministic in-memory fakes and fixtures for ``tests/mlgate_core``."""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from mlgate_core.types import (
    Account,
    AccountCreateResult,
    AccountDisableResult,
    AccountPurgeResult,
    AccountState,
    AdminsSetResult,
    AgentDesktopResult,
    AgentEvent,
    AgentEventsResult,
    AgentPkgApplyItem,
    AgentPkgApplyResult,
    AgentPkgCheckRemoveResult,
    AgentPkgCheckResult,
    AgentReleaseResult,
    AgentRequestResult,
    AgentStatusResult,
    AgentWipeResult,
    AlertRuleFile,
    AuditEvent,
    BackupResult,
    BasePackages,
    ClusterSnapshot,
    CoreConfig,
    DesktopCredentials,
    DiscordMessage,
    GitSyncState,
    InspectedKey,
    KeysSetResult,
    Machine,
    MachineAccountInfo,
    MachineDef,
    MachineMetrics,
    MachineState,
    Notification,
    OnboardProvisionResult,
    PackageInstallState,
    PackageRecord,
    PackageState,
    PackageStatusRecord,
    SettingRecord,
    SshKey,
    StatusMessageRecord,
    TailscaleInvite,
    UpdateResult,
    User,
)


class FakeClock:
    """Advanceable deterministic UTC clock."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class InMemoryRegistry:
    """In-memory ``Registry`` implementation mirroring SQLite constraints."""

    def __init__(self) -> None:
        self._users: dict[int, User] = {}
        self._next_user_id = 1
        self._next_uid = 20000
        self._ssh_keys: dict[int, SshKey] = {}
        self._next_key_id = 1
        self._accounts: dict[tuple[int, str], Account] = {}
        self._machines: dict[str, Machine] = {}
        self._settings: dict[tuple[str, str], SettingRecord] = {}
        self._events: list[AuditEvent] = []
        self._next_event_id = 1
        self._packages: dict[int, PackageRecord] = {}
        self._next_package_id = 1
        self._package_requesters: dict[int, list[int]] = {}
        self._package_statuses: dict[tuple[int, str], PackageStatusRecord] = {}
        self._status_messages: dict[tuple[str, int], StatusMessageRecord] = {}
        self._bot_state: dict[str, str] = {}

    def get_user_by_discord_id(self, discord_id: str) -> User | None:
        for user in self._users.values():
            if user.discord_id == discord_id and not user.deleted:
                return user
        return None

    def get_user_by_username(self, username: str) -> User | None:
        for user in self._users.values():
            if user.username == username and not user.deleted:
                return user
        return None

    def get_user_by_id(self, user_id: int) -> User | None:
        return self._users.get(user_id)

    def list_users(self, *, include_deleted: bool = False) -> list[User]:
        return [u for u in self._users.values() if include_deleted or not u.deleted]

    def list_due_deletions(self, now: datetime) -> list[User]:
        return [
            u
            for u in self._users.values()
            if not u.deleted and u.delete_at is not None and u.delete_at <= now
        ]

    def allocate_next_uid(self) -> int:
        uid = self._next_uid
        self._next_uid += 1
        return uid

    def ensure_uid_floor(self, min_next_uid: int) -> None:
        if min_next_uid > self._next_uid:
            self._next_uid = min_next_uid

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
        user = User(
            id=self._next_user_id,
            discord_id=discord_id,
            username=username,
            uid=uid,
            ts_email=ts_email,
            is_admin=is_admin,
            created_at=created_at,
        )
        self._users[user.id] = user
        self._next_user_id += 1
        return user

    def update_user_ts_email(self, user_id: int, ts_email: str) -> User:
        u = self._users[user_id]
        updated = User(
            id=u.id,
            discord_id=u.discord_id,
            username=u.username,
            uid=u.uid,
            ts_email=ts_email,
            is_admin=u.is_admin,
            created_at=u.created_at,
            delete_at=u.delete_at,
            deleted=u.deleted,
            deleted_at=u.deleted_at,
        )
        self._users[user_id] = updated
        return updated

    def update_user_admin(self, user_id: int, is_admin: bool) -> User:
        u = self._users[user_id]
        updated = User(
            id=u.id,
            discord_id=u.discord_id,
            username=u.username,
            uid=u.uid,
            ts_email=u.ts_email,
            is_admin=is_admin,
            created_at=u.created_at,
            delete_at=u.delete_at,
            deleted=u.deleted,
            deleted_at=u.deleted_at,
        )
        self._users[user_id] = updated
        return updated

    def schedule_user_deletion(self, user_id: int, delete_at: datetime) -> User:
        u = self._users[user_id]
        updated = User(
            id=u.id,
            discord_id=u.discord_id,
            username=u.username,
            uid=u.uid,
            ts_email=u.ts_email,
            is_admin=u.is_admin,
            created_at=u.created_at,
            delete_at=delete_at,
            deleted=u.deleted,
            deleted_at=u.deleted_at,
        )
        self._users[user_id] = updated
        return updated

    def restore_user(self, user_id: int) -> User:
        u = self._users[user_id]
        updated = User(
            id=u.id,
            discord_id=u.discord_id,
            username=u.username,
            uid=u.uid,
            ts_email=u.ts_email,
            is_admin=u.is_admin,
            created_at=u.created_at,
            delete_at=None,
            deleted=False,
            deleted_at=None,
        )
        self._users[user_id] = updated
        return updated

    def mark_user_deleted(self, user_id: int, deleted_at: datetime) -> User:
        u = self._users[user_id]
        updated = User(
            id=u.id,
            discord_id=u.discord_id,
            username=u.username,
            uid=u.uid,
            ts_email=u.ts_email,
            is_admin=u.is_admin,
            created_at=u.created_at,
            delete_at=u.delete_at,
            deleted=True,
            deleted_at=deleted_at,
        )
        self._users[user_id] = updated
        return updated

    def list_ssh_keys(self, user_id: int) -> list[SshKey]:
        return [k for k in self._ssh_keys.values() if k.user_id == user_id]

    def add_ssh_key(
        self,
        *,
        user_id: int,
        key: str,
        comment: str | None,
        fingerprint: str,
        added_at: datetime,
    ) -> SshKey:
        rec = SshKey(
            id=self._next_key_id,
            user_id=user_id,
            key=key,
            comment=comment,
            fingerprint=fingerprint,
            added_at=added_at,
        )
        self._ssh_keys[rec.id] = rec
        self._next_key_id += 1
        return rec

    def delete_ssh_key(self, key_id: int) -> None:
        self._ssh_keys.pop(key_id, None)

    def delete_user_ssh_keys(self, user_id: int) -> None:
        for kid in [k.id for k in self._ssh_keys.values() if k.user_id == user_id]:
            del self._ssh_keys[kid]

    def get_account(self, user_id: int, machine: str) -> Account | None:
        return self._accounts.get((user_id, machine))

    def list_accounts_for_user(self, user_id: int) -> list[Account]:
        return [a for a in self._accounts.values() if a.user_id == user_id]

    def list_accounts_for_machine(self, machine: str) -> list[Account]:
        return [a for a in self._accounts.values() if a.machine == machine]

    def list_unsynced_key_accounts(self) -> list[Account]:
        return [a for a in self._accounts.values() if not a.keys_synced]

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
        acct = Account(
            user_id=user_id,
            machine=machine,
            state=state,
            keys_synced=keys_synced,
            ts_invite_id=ts_invite_id,
            created_at=created_at,
        )
        self._accounts[(user_id, machine)] = acct
        return acct

    def set_account_keys_synced(self, user_id: int, machine: str, synced: bool) -> None:
        a = self._accounts[(user_id, machine)]
        self._accounts[(user_id, machine)] = Account(
            user_id=a.user_id,
            machine=a.machine,
            state=a.state,
            keys_synced=synced,
            ts_invite_id=a.ts_invite_id,
            created_at=a.created_at,
        )

    def set_account_ts_invite_id(
        self, user_id: int, machine: str, ts_invite_id: str | None
    ) -> None:
        a = self._accounts[(user_id, machine)]
        self._accounts[(user_id, machine)] = Account(
            user_id=a.user_id,
            machine=a.machine,
            state=a.state,
            keys_synced=a.keys_synced,
            ts_invite_id=ts_invite_id,
            created_at=a.created_at,
        )

    def delete_account(self, user_id: int, machine: str) -> None:
        self._accounts.pop((user_id, machine), None)

    def get_machine(self, name: str) -> Machine | None:
        return self._machines.get(name)

    def list_machines(
        self, *, states: frozenset[MachineState] | None = None
    ) -> list[Machine]:
        items = list(self._machines.values())
        if states is not None:
            items = [m for m in items if m.state in states]
        return sorted(items, key=lambda m: (m.sort_order, m.name))

    def upsert_machine(self, machine: Machine) -> Machine:
        self._machines[machine.name] = machine
        return machine

    def update_machine_state(
        self,
        name: str,
        state: MachineState,
        *,
        onboard_step: str | None = None,
        enabled: bool | None = None,
    ) -> Machine:
        m = self._machines[name]
        updated = Machine(
            name=m.name,
            ip=m.ip,
            ts_device_id=m.ts_device_id,
            tags=m.tags,
            state=state,
            onboard_step=onboard_step if onboard_step is not None else m.onboard_step,
            inventory=m.inventory,
            enabled=enabled if enabled is not None else m.enabled,
            events_seq=m.events_seq,
            config_synced=m.config_synced,
            packages_synced=m.packages_synced,
            admins_synced=m.admins_synced,
            os=m.os,
            gpu=m.gpu,
            gpus=m.gpus,
            shared=m.shared,
            display=m.display,
            sort_order=m.sort_order,
        )
        self._machines[name] = updated
        return updated

    def update_machine_inventory(self, name: str, inventory: dict[str, object]) -> None:
        m = self._machines[name]
        self._machines[name] = Machine(
            name=m.name,
            ip=m.ip,
            ts_device_id=m.ts_device_id,
            tags=m.tags,
            state=m.state,
            onboard_step=m.onboard_step,
            inventory=inventory,
            enabled=m.enabled,
            events_seq=m.events_seq,
            config_synced=m.config_synced,
            packages_synced=m.packages_synced,
            admins_synced=m.admins_synced,
            os=m.os,
            gpu=m.gpu,
            gpus=m.gpus,
            shared=m.shared,
            display=m.display,
            sort_order=m.sort_order,
        )

    def update_machine_ts_device_id(self, name: str, ts_device_id: str) -> None:
        m = self._machines[name]
        self._machines[name] = Machine(
            name=m.name,
            ip=m.ip,
            ts_device_id=ts_device_id,
            tags=m.tags,
            state=m.state,
            onboard_step=m.onboard_step,
            inventory=m.inventory,
            enabled=m.enabled,
            events_seq=m.events_seq,
            config_synced=m.config_synced,
            packages_synced=m.packages_synced,
            admins_synced=m.admins_synced,
            os=m.os,
            gpu=m.gpu,
            gpus=m.gpus,
            shared=m.shared,
            display=m.display,
            sort_order=m.sort_order,
        )

    def update_machine_events_seq(self, name: str, seq: int) -> None:
        m = self._machines[name]
        self._machines[name] = Machine(
            name=m.name,
            ip=m.ip,
            ts_device_id=m.ts_device_id,
            tags=m.tags,
            state=m.state,
            onboard_step=m.onboard_step,
            inventory=m.inventory,
            enabled=m.enabled,
            events_seq=seq,
            config_synced=m.config_synced,
            packages_synced=m.packages_synced,
            admins_synced=m.admins_synced,
            os=m.os,
            gpu=m.gpu,
            gpus=m.gpus,
            shared=m.shared,
            display=m.display,
            sort_order=m.sort_order,
        )

    def set_machine_sync_flags(
        self,
        name: str,
        *,
        config_synced: bool | None = None,
        packages_synced: bool | None = None,
        admins_synced: bool | None = None,
    ) -> None:
        m = self._machines[name]
        self._machines[name] = Machine(
            name=m.name,
            ip=m.ip,
            ts_device_id=m.ts_device_id,
            tags=m.tags,
            state=m.state,
            onboard_step=m.onboard_step,
            inventory=m.inventory,
            enabled=m.enabled,
            events_seq=m.events_seq,
            config_synced=(
                config_synced if config_synced is not None else m.config_synced
            ),
            packages_synced=(
                packages_synced if packages_synced is not None else m.packages_synced
            ),
            admins_synced=(
                admins_synced if admins_synced is not None else m.admins_synced
            ),
            os=m.os,
            gpu=m.gpu,
            gpus=m.gpus,
            shared=m.shared,
            display=m.display,
            sort_order=m.sort_order,
        )

    def list_settings(
        self, *, key: str | None = None, scope: str | None = None
    ) -> list[SettingRecord]:
        return [
            r
            for r in self._settings.values()
            if (key is None or r.key == key) and (scope is None or r.scope == scope)
        ]

    def set_setting(
        self,
        *,
        key: str,
        scope: str,
        value: str,
        updated_by: int | None,
        updated_at: datetime,
    ) -> SettingRecord:
        rec = SettingRecord(
            key=key,
            scope=scope,
            value=value,
            updated_by=updated_by,
            updated_at=updated_at,
        )
        self._settings[(key, scope)] = rec
        return rec

    def delete_setting(self, key: str, scope: str) -> bool:
        return self._settings.pop((key, scope), None) is not None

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
        if machine is not None and seq is not None:
            for existing in self._events:
                if existing.machine == machine and existing.seq == seq:
                    return existing, False
        ev = AuditEvent(
            id=self._next_event_id,
            at=at,
            machine=machine,
            seq=seq,
            kind=kind,
            user_id=user_id,
            payload=payload,
            notified=notified,
        )
        self._events.append(ev)
        self._next_event_id += 1
        return ev, True

    def has_machine_event(self, machine: str, seq: int) -> bool:
        return any(ev.machine == machine and ev.seq == seq for ev in self._events)

    def mark_event_notified(self, event_id: int) -> None:
        for idx, ev in enumerate(self._events):
            if ev.id == event_id:
                self._events[idx] = AuditEvent(
                    id=ev.id,
                    at=ev.at,
                    machine=ev.machine,
                    seq=ev.seq,
                    kind=ev.kind,
                    user_id=ev.user_id,
                    payload=ev.payload,
                    notified=True,
                )
                return

    def list_events(self) -> list[AuditEvent]:
        return list(self._events)

    def get_package_by_id(self, package_id: int) -> PackageRecord | None:
        return self._packages.get(package_id)

    def get_live_package_by_name(self, name: str) -> PackageRecord | None:
        for p in self._packages.values():
            if p.name == name and p.state in {"pending", "approved"}:
                return p
        return None

    def list_packages(
        self, *, states: frozenset[PackageState] | None = None
    ) -> list[PackageRecord]:
        items = list(self._packages.values())
        if states is not None:
            items = [p for p in items if p.state in states]
        return items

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
        pkg = PackageRecord(
            id=self._next_package_id,
            name=name,
            target=target,
            state=state,
            reason=reason,
            requested_by=requested_by,
            requested_at=requested_at,
            decided_by=decided_by,
            decided_at=decided_at,
            reject_reason=None,
        )
        self._packages[pkg.id] = pkg
        self._next_package_id += 1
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
        p = self._packages[package_id]
        updated = PackageRecord(
            id=p.id,
            name=p.name,
            target=target if target is not None else p.target,
            state=state if state is not None else p.state,
            reason=p.reason,
            requested_by=p.requested_by,
            requested_at=p.requested_at,
            decided_by=decided_by if decided_by is not None else p.decided_by,
            decided_at=decided_at if decided_at is not None else p.decided_at,
            reject_reason=(
                reject_reason if reject_reason is not None else p.reject_reason
            ),
            admin_message_id=(
                admin_message_id if admin_message_id is not None else p.admin_message_id
            ),
            reminded_at=(reminded_at if reminded_at is not None else p.reminded_at),
        )
        self._packages[package_id] = updated
        return updated

    def add_package_requester(self, package_id: int, user_id: int) -> None:
        reqs = self._package_requesters.setdefault(package_id, [])
        if user_id not in reqs:
            reqs.append(user_id)

    def list_package_requesters(self, package_id: int) -> list[int]:
        return list(self._package_requesters.get(package_id, []))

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
        rec = PackageStatusRecord(
            package_id=package_id,
            machine=machine,
            state=state,
            version=version,
            message=message,
            updated_at=updated_at,
        )
        self._package_statuses[(package_id, machine)] = rec
        return rec

    def list_package_statuses(
        self, *, package_id: int | None = None, machine: str | None = None
    ) -> list[PackageStatusRecord]:
        return [
            r
            for r in self._package_statuses.values()
            if (package_id is None or r.package_id == package_id)
            and (machine is None or r.machine == machine)
        ]

    def delete_package_statuses_for_machine(
        self, package_id: int, machine: str
    ) -> None:
        self._package_statuses.pop((package_id, machine), None)

    def get_status_message(
        self, channel_id: str, page_index: int
    ) -> StatusMessageRecord | None:
        return self._status_messages.get((channel_id, page_index))

    def list_status_messages(self, channel_id: str) -> list[StatusMessageRecord]:
        return [r for r in self._status_messages.values() if r.channel_id == channel_id]

    def upsert_status_message(self, record: StatusMessageRecord) -> None:
        self._status_messages[(record.channel_id, record.page_index)] = record

    def delete_status_message(self, channel_id: str, page_index: int) -> None:
        self._status_messages.pop((channel_id, page_index), None)

    def get_bot_state(self, key: str) -> str | None:
        return self._bot_state.get(key)

    def set_bot_state(self, key: str, value: str | None) -> None:
        if value is None:
            self._bot_state.pop(key, None)
        else:
            self._bot_state[key] = value


class FakeMachineAgent:
    """Controllable in-memory ``MachineAgent`` recording calls and simulating state."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.calls: list[tuple[str, str, object]] = []
        self.fail_methods: set[tuple[str, str]] = set()
        self.machine_accounts: dict[str, dict[str, int]] = {}
        self.machine_keys: dict[tuple[str, str], list[str]] = {}
        self.machine_admins: dict[str, list[str]] = {}
        self.machine_configs: dict[str, dict[str, object]] = {}
        self.holders: dict[str, tuple[str, datetime, bool]] = {}
        self.queues: dict[str, list[tuple[str, int, bool]]] = {}
        self.maintenance_flags: dict[str, bool] = {}
        self.leftovers: dict[str, list[str]] = {}
        self.events_by_machine: dict[str, list[AgentEvent]] = {}
        self.next_seq: dict[str, int] = {}
        self.pkg_catalog: dict[str, tuple[str, str, bool]] = {
            "tmux": ("3.4-1", "terminal multiplexer", True),
            "ripgrep": ("14.1.0-1", "fast grep", False),
            "htop-extra": ("1.0-1", "extra monitor", False),
        }
        self.pkg_remove_blocked: dict[str, tuple[str, ...]] = {}
        self.pkg_apply_failures: dict[tuple[str, str], str] = {}

    def _check_fail(self, method: str, machine: str) -> None:
        if (method, machine) in self.fail_methods:
            raise RuntimeError(f"Simulated {method} failure on {machine}")

    def _emit(
        self,
        machine: str,
        kind: str,
        user: str | None,
        payload: dict[str, object],
    ) -> int:
        seq = self.next_seq.get(machine, 1)
        self.next_seq[machine] = seq + 1
        self.events_by_machine.setdefault(machine, []).append(
            AgentEvent(
                seq=seq,
                at=self._clock.now(),
                kind=kind,
                user=user,
                payload=payload,
            )
        )
        return seq

    async def account_create(
        self, machine: Machine, username: str, uid: int, keys: Sequence[str]
    ) -> AccountCreateResult:
        self._check_fail("account_create", machine.name)
        self.calls.append(("account_create", machine.name, (username, uid, list(keys))))
        accts = self.machine_accounts.setdefault(machine.name, {})
        created = username not in accts
        accts[username] = uid
        self.machine_keys[(machine.name, username)] = list(keys)
        return AccountCreateResult(user=username, uid=uid, created=created)

    async def keys_set(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult:
        self._check_fail("keys_set", machine.name)
        self.calls.append(("keys_set", machine.name, (username, list(keys))))
        self.machine_keys[(machine.name, username)] = list(keys)
        return KeysSetResult(user=username, count=len(keys))

    async def admins_set(
        self, machine: Machine, admins: Sequence[str]
    ) -> AdminsSetResult:
        self._check_fail("admins_set", machine.name)
        self.calls.append(("admins_set", machine.name, list(admins)))
        self.machine_admins[machine.name] = list(admins)
        return AdminsSetResult(count=len(admins))

    async def account_disable(
        self, machine: Machine, username: str
    ) -> AccountDisableResult:
        self._check_fail("account_disable", machine.name)
        self.calls.append(("account_disable", machine.name, username))
        self.machine_keys.pop((machine.name, username), None)
        seqs: list[int] = []
        released = False
        holder = self.holders.get(machine.name)
        if holder is not None and holder[0] == username:
            released = True
            q = self.queues.get(machine.name, [])
            if q:
                nxt_user, nxt_dur, nxt_desk = q.pop(0)
                exp = self._clock.now() + timedelta(seconds=nxt_dur)
                self.holders[machine.name] = (nxt_user, exp, nxt_desk)
                payload: dict[str, object] = {
                    "old_user": username,
                    "new_user": nxt_user,
                    "expires": exp.isoformat(),
                }
                if nxt_desk:
                    payload["desktop_credentials"] = {
                        "user": nxt_user,
                        "rdp_port": 3389,
                        "sunshine_port": 47990,
                        "password": f"pw-{nxt_user}",
                    }
                seqs.append(
                    self._emit(
                        machine.name,
                        "handover",
                        nxt_user,
                        payload,
                    )
                )
            else:
                self.holders.pop(machine.name, None)
                seqs.append(
                    self._emit(machine.name, "released", username, {"user": username})
                )
        q = self.queues.get(machine.name, [])
        self.queues[machine.name] = [item for item in q if item[0] != username]
        return AccountDisableResult(
            user=username, released=released, emitted_seqs=tuple(seqs)
        )

    async def account_enable(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult:
        self._check_fail("account_enable", machine.name)
        self.calls.append(("account_enable", machine.name, (username, list(keys))))
        self.machine_keys[(machine.name, username)] = list(keys)
        return KeysSetResult(user=username, count=len(keys))

    async def account_purge(
        self, machine: Machine, username: str
    ) -> AccountPurgeResult:
        self._check_fail("account_purge", machine.name)
        self.calls.append(("account_purge", machine.name, username))
        existed = username in self.machine_accounts.get(machine.name, {})
        self.machine_accounts.get(machine.name, {}).pop(username, None)
        self.machine_keys.pop((machine.name, username), None)
        return AccountPurgeResult(user=username, purged=existed, emitted_seqs=())

    async def accounts(self, machine: Machine) -> list[MachineAccountInfo]:
        self._check_fail("accounts", machine.name)
        self.calls.append(("accounts", machine.name, None))
        return [
            MachineAccountInfo(user=u, uid=uid)
            for u, uid in self.machine_accounts.get(machine.name, {}).items()
        ]

    async def config_set(self, machine: Machine, payload: dict[str, object]) -> None:
        self._check_fail("config_set", machine.name)
        self.calls.append(("config_set", machine.name, dict(payload)))
        self.machine_configs[machine.name] = dict(payload)

    async def request(
        self,
        machine: Machine,
        username: str,
        duration_s: int,
        *,
        desktop: bool = False,
    ) -> AgentRequestResult:
        self._check_fail("request", machine.name)
        self.calls.append(("request", machine.name, (username, duration_s, desktop)))
        if self.maintenance_flags.get(machine.name):
            return AgentRequestResult(
                ok=False,
                status="error",
                error_code="maintenance",
                message="メンテナンス中です",
            )
        holder = self.holders.get(machine.name)
        if holder is not None:
            if holder[0] == username:
                return AgentRequestResult(
                    ok=False,
                    status="error",
                    error_code="already_holder",
                    message="すでに占有中です",
                )
            q = self.queues.setdefault(machine.name, [])
            for idx, item in enumerate(q, start=1):
                if item[0] == username:
                    return AgentRequestResult(
                        ok=False,
                        status="error",
                        error_code="already_queued",
                        position=idx,
                        message=f"すでに予約済みです（{idx}番目）",
                    )
            q.append((username, duration_s, desktop))
            pos = len(q)
            seq = self._emit(
                machine.name,
                "booked",
                username,
                {"holder": holder[0], "user": username, "position": pos},
            )
            return AgentRequestResult(
                ok=True,
                status="queued",
                position=pos,
                emitted_seqs=(seq,),
            )

        killed = tuple(self.leftovers.pop(machine.name, []))
        seqs: list[int] = []
        for k_user in killed:
            seqs.append(
                self._emit(
                    machine.name,
                    "leftover_killed",
                    k_user,
                    {"user": k_user, "by_user": username},
                )
            )
        expires = self._clock.now() + timedelta(seconds=duration_s)
        self.holders[machine.name] = (username, expires, desktop)
        creds = (
            DesktopCredentials(
                user=username,
                rdp_port=3389,
                sunshine_port=47990,
                password=f"pw-{username}",
            )
            if desktop
            else None
        )
        return AgentRequestResult(
            ok=True,
            status="acquired",
            expires=expires,
            leftover_killed=killed,
            desktop=creds,
            emitted_seqs=tuple(seqs),
        )

    async def release(
        self, machine: Machine, username: str, *, admin: bool = False
    ) -> AgentReleaseResult:
        self._check_fail("release", machine.name)
        self.calls.append(("release", machine.name, (username, admin)))
        holder = self.holders.get(machine.name)
        if holder is not None and (holder[0] == username or admin):
            old_user = holder[0]
            q = self.queues.get(machine.name, [])
            if q:
                nxt_user, nxt_dur, nxt_desk = q.pop(0)
                exp = self._clock.now() + timedelta(seconds=nxt_dur)
                self.holders[machine.name] = (nxt_user, exp, nxt_desk)
                creds = (
                    DesktopCredentials(
                        user=nxt_user,
                        rdp_port=3389,
                        sunshine_port=47990,
                        password=f"pw-{nxt_user}",
                    )
                    if nxt_desk
                    else None
                )
                payload: dict[str, object] = {
                    "old_user": old_user,
                    "new_user": nxt_user,
                    "expires": exp.isoformat(),
                }
                if nxt_desk:
                    payload["desktop_credentials"] = {
                        "user": nxt_user,
                        "rdp_port": 3389,
                        "sunshine_port": 47990,
                        "password": f"pw-{nxt_user}",
                    }
                seq = self._emit(
                    machine.name,
                    "handover",
                    nxt_user,
                    payload,
                )
                return AgentReleaseResult(
                    status="handover",
                    previous_holder=old_user,
                    new_holder=nxt_user,
                    new_expires=exp,
                    desktop=creds,
                    emitted_seqs=(seq,),
                )
            self.holders.pop(machine.name, None)
            seq = self._emit(machine.name, "released", old_user, {"user": old_user})
            return AgentReleaseResult(
                status="released",
                previous_holder=old_user,
                emitted_seqs=(seq,),
            )
        q = self.queues.get(machine.name, [])
        before = len(q)
        self.queues[machine.name] = [item for item in q if item[0] != username]
        if len(self.queues[machine.name]) < before:
            return AgentReleaseResult(status="unbooked")
        return AgentReleaseResult(status="noop")

    async def wipe(self, machine: Machine, username: str) -> AgentWipeResult:
        self._check_fail("wipe", machine.name)
        self.calls.append(("wipe", machine.name, username))
        rel = await self.release(machine, username, admin=False)
        self.machine_accounts.get(machine.name, {}).pop(username, None)
        self.machine_keys.pop((machine.name, username), None)
        return AgentWipeResult(user=username, emitted_seqs=rel.emitted_seqs)

    async def maintenance(self, machine: Machine, enabled: bool) -> bool:
        self._check_fail("maintenance", machine.name)
        self.calls.append(("maintenance", machine.name, enabled))
        self.maintenance_flags[machine.name] = enabled
        return enabled

    async def desktop(
        self,
        machine: Machine,
        action: Literal["on", "off"],
        username: str,
        *,
        admin: bool = False,
    ) -> AgentDesktopResult:
        self._check_fail("desktop", machine.name)
        self.calls.append(("desktop", machine.name, (action, username, admin)))
        holder = self.holders.get(machine.name)
        if holder is None or (holder[0] != username and not admin):
            raise RuntimeError("占有者ではないためデスクトップを操作できません")
        if action == "on":
            self.holders[machine.name] = (holder[0], holder[1], True)
            creds = DesktopCredentials(
                user=holder[0],
                rdp_port=3389,
                sunshine_port=47990,
                password=f"pw-{holder[0]}-on",
            )
            return AgentDesktopResult(state="on", user=holder[0], credentials=creds)
        self.holders[machine.name] = (holder[0], holder[1], False)
        return AgentDesktopResult(state="off", user=holder[0], credentials=None)

    async def events(self, machine: Machine, since: int) -> AgentEventsResult:
        self._check_fail("events", machine.name)
        evs = [
            ev for ev in self.events_by_machine.get(machine.name, []) if ev.seq > since
        ]
        last_seq = evs[-1].seq if evs else since
        return AgentEventsResult(events=tuple(evs), last_seq=last_seq)

    async def pkg_check(self, machine: Machine, name: str) -> AgentPkgCheckResult:
        self._check_fail("pkg_check", machine.name)
        info = self.pkg_catalog.get(name)
        if info is None:
            return AgentPkgCheckResult(
                name=name, found=False, version=None, description=None, is_base=False
            )
        return AgentPkgCheckResult(
            name=name,
            found=True,
            version=info[0],
            description=info[1],
            is_base=info[2],
        )

    async def pkg_check_remove(
        self, machine: Machine, name: str
    ) -> AgentPkgCheckRemoveResult:
        self._check_fail("pkg_check_remove", machine.name)
        blocked = self.pkg_remove_blocked.get(name, ())
        return AgentPkgCheckRemoveResult(
            name=name, safe=len(blocked) == 0, blocked_by_base=blocked
        )

    async def pkg_apply(
        self, machine: Machine, base: Sequence[str], extra: Sequence[str]
    ) -> AgentPkgApplyResult:
        self._check_fail("pkg_apply", machine.name)
        self.calls.append(("pkg_apply", machine.name, (list(base), list(extra))))
        items: list[AgentPkgApplyItem] = []
        for pkg in extra:
            fail_msg = self.pkg_apply_failures.get((machine.name, pkg))
            if fail_msg is not None:
                items.append(
                    AgentPkgApplyItem(
                        name=pkg, state="failed", version=None, message=fail_msg
                    )
                )
            else:
                ver = self.pkg_catalog.get(pkg, ("1.0", "", False))[0]
                items.append(
                    AgentPkgApplyItem(
                        name=pkg, state="installed", version=ver, message=None
                    )
                )
        return AgentPkgApplyResult(results=tuple(items))

    async def status(self, machine: Machine) -> AgentStatusResult:
        self._check_fail("status", machine.name)
        holder = self.holders.get(machine.name)
        q = tuple(u for u, _, _ in self.queues.get(machine.name, []))
        return AgentStatusResult(
            holder=holder[0] if holder else None,
            holder_expires=holder[1] if holder else None,
            queue=q,
            maintenance=self.maintenance_flags.get(machine.name, False),
        )


class FakeTailscaleClient:
    """In-memory ``TailscaleClient`` tracking invites and key-expiry calls."""

    def __init__(self) -> None:
        self.invites: dict[str, list[TailscaleInvite]] = {}
        self.key_expiry_disabled: list[str] = []
        self.deleted_devices: list[str] = []
        self.deleted_invites: list[str] = []
        self._next_id = 1

    async def list_device_invites(self, device_id: str) -> list[TailscaleInvite]:
        return list(self.invites.get(device_id, []))

    async def create_device_invite(self, device_id: str, email: str) -> TailscaleInvite:
        inv = TailscaleInvite(
            id=f"inv-{self._next_id}",
            email=email,
            invite_url=f"https://login.tailscale.com/invite/{self._next_id}",
            accepted=False,
        )
        self._next_id += 1
        self.invites.setdefault(device_id, []).append(inv)
        return inv

    async def resend_device_invite(self, invite_id: str) -> TailscaleInvite:
        for inv_list in self.invites.values():
            for inv in inv_list:
                if inv.id == invite_id:
                    return inv
        raise KeyError(invite_id)

    async def delete_device_invite(self, invite_id: str) -> None:
        self.deleted_invites.append(invite_id)
        for dev_id, inv_list in self.invites.items():
            self.invites[dev_id] = [i for i in inv_list if i.id != invite_id]

    async def disable_key_expiry(self, device_id: str) -> None:
        self.key_expiry_disabled.append(device_id)

    async def delete_device(self, device_id: str) -> None:
        self.deleted_devices.append(device_id)


class FakeMetricsClient:
    """In-memory ``MetricsClient``."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.metrics_by_machine: dict[str, MachineMetrics] = {}
        self.synced_targets: list[list[str]] = []
        self.synced_alerts: list[list[AlertRuleFile]] = []

    async def query_cluster_status(
        self, machines: Sequence[Machine]
    ) -> ClusterSnapshot:
        return ClusterSnapshot(
            collected_at=self._clock.now(),
            machines={
                m.name: self.metrics_by_machine[m.name]
                for m in machines
                if m.name in self.metrics_by_machine
            },
        )

    async def sync_targets(self, machines: Sequence[Machine]) -> None:
        self.synced_targets.append([m.name for m in machines])

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None:
        self.synced_alerts.append(list(alerts))


class MemoryNotifier:
    """In-memory ``Notifier`` capturing sent and edited messages."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []
        self.edited: list[tuple[str, str, DiscordMessage]] = []
        self.dm_allowed: dict[str, bool] = {}
        self.deleted_messages: set[str] = set()
        self._next_msg_id = 1

    async def send(self, notification: Notification) -> str | None:
        if notification.destination.startswith("dm:"):
            target_id = notification.destination.removeprefix("dm:")
            if not self.dm_allowed.get(target_id, True):
                if notification.fallback_on_dm_block:
                    self.sent.append(
                        Notification(
                            destination="channel:general",
                            kind="dm_blocked_fallback",
                            message=DiscordMessage(
                                content=f"<@{target_id}> DM を受け取れる設定にしてください",
                                ephemeral=False,
                            ),
                            target_user_discord_id=target_id,
                        )
                    )
                    self._next_msg_id += 1
                return None
        self.sent.append(notification)
        msg_id = f"msg-{self._next_msg_id}"
        self._next_msg_id += 1
        return msg_id

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        if message_id in self.deleted_messages:
            return False
        self.edited.append((channel, message_id, message))
        return True

    async def test_dm(self, discord_id: str) -> bool:
        return self.dm_allowed.get(discord_id, True)


class FakeKeyInspector:
    """Deterministic ``KeyInspector`` parsing key type, bits, and fingerprint."""

    def inspect(self, key_line: str) -> InspectedKey:
        parts = key_line.strip().split()
        if len(parts) < 2:
            raise ValueError("Invalid key line")
        algo, b64 = parts[0], parts[1]
        if b64 == "INVALID":
            raise ValueError("Invalid base64 key data")
        bits = 256
        if algo == "ssh-rsa":
            bits = 2048 if "2048" in b64 else 4096
        comment = " ".join(parts[2:]) if len(parts) >= 3 else None
        fp = f"SHA256:{b64[:16]}"
        return InspectedKey(
            algorithm=algo,
            bits=bits,
            base64_data=b64,
            comment=comment,
            fingerprint=fp,
        )


class FakeNasManager:
    """In-memory ``NasManager`` tracking created and removed user folders."""

    def __init__(self) -> None:
        self.dirs: dict[str, int] = {}
        self.fail_remove = False

    def ensure_user_dir(self, username: str, uid: int) -> None:
        self.dirs[username] = uid

    def remove_user_dir(self, username: str) -> None:
        if self.fail_remove:
            raise RuntimeError("NAS unavailable")
        self.dirs.pop(username, None)


class FakeGitSource:
    """Controllable ``GitSource``."""

    def __init__(self, state: GitSyncState) -> None:
        self.state = state

    def fetch_and_check(self) -> GitSyncState:
        return self.state


class FakeProvisionRunner:
    """Controllable ``ProvisionRunner``."""

    def __init__(self) -> None:
        self.inventory: dict[str, object] = {"gpu": "nvidia", "gpus": 2}
        self.ts_login_url: str | None = "https://login.tailscale.com/a/1234"
        self.os_match = True
        self.fail_onboard: str | None = None
        self.deployed_agents: list[list[str]] = []

    async def run_onboard_steps(
        self,
        machine: MachineDef,
        *,
        admin_user: str,
        base_packages: BasePackages,
        nvidia_driver_branch: str,
        ssh_public_key: str,
        admins: tuple[str, ...],
        config_payload: dict[str, object],
        on_step: Callable[[str], None] | None = None,
    ) -> OnboardProvisionResult:
        for step in (
            "1_connect",
            "2_os_check",
            "3_inventory",
            "4_base",
            "5_gpu_driver",
            "6_software",
            "7_mlgate_agent",
            "8_tailscale",
        ):
            if on_step:
                on_step(step)
            if self.fail_onboard == step:
                raise RuntimeError(f"failed at {step}")
        return OnboardProvisionResult(
            inventory=dict(self.inventory),
            ts_login_url=self.ts_login_url,
            os_match=self.os_match,
        )

    async def deploy_agent(
        self, machines: Sequence[Machine], *, admin_user: str
    ) -> dict[str, bool]:
        self.deployed_agents.append([m.name for m in machines])
        return {m.name: True for m in machines}

    async def upgrade_driver(
        self, machine: Machine, *, admin_user: str, nvidia_driver_branch: str
    ) -> bool:
        return True


class FakeBackupRunner:
    """In-memory ``BackupRunner`` counting executions."""

    def __init__(self) -> None:
        self.runs = 0
        self.next_result = BackupResult(local_ok=True, remote_ok=True)

    async def run_backup(self) -> BackupResult:
        self.runs += 1
        return self.next_result


class FakeSelfUpdater:
    """In-memory ``SelfUpdater`` recording calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        agent_changed: bool,
        active_machines: Sequence[Machine],
    ) -> UpdateResult:
        self.calls.append(commit_sha)
        return UpdateResult(updated=True, new_sha=commit_sha)


def make_machine(
    name: str = "gpu-a",
    *,
    ip: str = "192.168.250.21",
    ts_device_id: str = "dev-1",
    tags: tuple[str, ...] = ("nvidia", "debian"),
    state: MachineState = "active",
    os_name: str = "debian",
    gpu: str = "nvidia",
    gpus: int = 1,
    shared: bool = True,
    sort_order: int = 0,
) -> Machine:
    """Create a test ``Machine`` record."""
    return Machine(
        name=name,
        ip=ip,
        ts_device_id=ts_device_id,
        tags=tags,
        state=state,
        onboard_step="10_publish" if state == "active" else None,
        inventory=None,
        enabled=state == "active",
        events_seq=0,
        config_synced=True,
        packages_synced=True,
        admins_synced=True,
        os=os_name,
        gpu=gpu,
        gpus=gpus,
        shared=shared,
        display="nvidia",
        sort_order=sort_order,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def registry() -> InMemoryRegistry:
    return InMemoryRegistry()


@pytest.fixture
def machine_agent(clock: FakeClock) -> FakeMachineAgent:
    return FakeMachineAgent(clock)


@pytest.fixture
def tailscale() -> FakeTailscaleClient:
    return FakeTailscaleClient()


@pytest.fixture
def metrics(clock: FakeClock) -> FakeMetricsClient:
    return FakeMetricsClient(clock)


@pytest.fixture
def notifier() -> MemoryNotifier:
    return MemoryNotifier()


@pytest.fixture
def key_inspector() -> FakeKeyInspector:
    return FakeKeyInspector()


@pytest.fixture
def nas() -> FakeNasManager:
    return FakeNasManager()


@pytest.fixture
def provision() -> FakeProvisionRunner:
    return FakeProvisionRunner()


@pytest.fixture
def backup() -> FakeBackupRunner:
    return FakeBackupRunner()


@pytest.fixture
def core_config() -> CoreConfig:
    return CoreConfig(
        admin_user="gop",
        tailnet="test.ts.net",
        user_guide_url="https://discord.com/channels/1/2/3",
        env_tag="[test]",
        admin_role_id="999",
    )


@pytest.fixture
def base_packages() -> BasePackages:
    return BasePackages(
        all=("git", "tmux"),
        tags={"remote-desktop": ("obs-studio",)},
    )
