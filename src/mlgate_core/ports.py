"""Port protocols decoupling ``mlgate_core`` from external infrastructure."""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Literal, Protocol

from mlgate_core.types import (
    Account,
    AccountCreateResult,
    AccountDisableResult,
    AccountPurgeResult,
    AccountState,
    AdminsSetResult,
    AgentDesktopResult,
    AgentEventsResult,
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
    DiscordMessage,
    GitSyncState,
    InspectedKey,
    KeysSetResult,
    Machine,
    MachineAccountInfo,
    MachineDef,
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


class Clock(Protocol):
    """Source of UTC timestamps."""

    def now(self) -> datetime: ...


class Registry(Protocol):
    """Persistent state repository for users, keys, machines, packages, and settings."""

    # Users
    def get_user_by_discord_id(self, discord_id: str) -> User | None: ...

    def get_user_by_username(self, username: str) -> User | None: ...

    def get_user_by_id(self, user_id: int) -> User | None: ...

    def list_users(self, *, include_deleted: bool = False) -> list[User]: ...

    def list_due_deletions(self, now: datetime) -> list[User]: ...

    def allocate_next_uid(self) -> int: ...

    def ensure_uid_floor(self, min_next_uid: int) -> None: ...

    def create_user(
        self,
        *,
        discord_id: str,
        username: str,
        uid: int,
        ts_email: str,
        is_admin: bool,
        created_at: datetime,
    ) -> User: ...

    def update_user_ts_email(self, user_id: int, ts_email: str) -> User: ...

    def update_user_admin(self, user_id: int, is_admin: bool) -> User: ...

    def schedule_user_deletion(self, user_id: int, delete_at: datetime) -> User: ...

    def restore_user(self, user_id: int) -> User: ...

    def mark_user_deleted(self, user_id: int, deleted_at: datetime) -> User: ...

    # SSH keys
    def list_ssh_keys(self, user_id: int) -> list[SshKey]: ...

    def add_ssh_key(
        self,
        *,
        user_id: int,
        key: str,
        comment: str | None,
        fingerprint: str,
        added_at: datetime,
    ) -> SshKey: ...

    def delete_ssh_key(self, key_id: int) -> None: ...

    def delete_user_ssh_keys(self, user_id: int) -> None: ...

    # Machine accounts
    def get_account(self, user_id: int, machine: str) -> Account | None: ...

    def list_accounts_for_user(self, user_id: int) -> list[Account]: ...

    def list_accounts_for_machine(self, machine: str) -> list[Account]: ...

    def list_unsynced_key_accounts(self) -> list[Account]: ...

    def upsert_account(
        self,
        *,
        user_id: int,
        machine: str,
        state: AccountState,
        keys_synced: bool,
        ts_invite_id: str | None,
        created_at: datetime,
    ) -> Account: ...

    def set_account_keys_synced(
        self, user_id: int, machine: str, synced: bool
    ) -> None: ...

    def set_account_ts_invite_id(
        self, user_id: int, machine: str, ts_invite_id: str | None
    ) -> None: ...

    def delete_account(self, user_id: int, machine: str) -> None: ...

    # Machines
    def get_machine(self, name: str) -> Machine | None: ...

    def list_machines(
        self, *, states: frozenset[MachineState] | None = None
    ) -> list[Machine]: ...

    def upsert_machine(self, machine: Machine) -> Machine: ...

    def update_machine_state(
        self,
        name: str,
        state: MachineState,
        *,
        onboard_step: str | None = None,
        enabled: bool | None = None,
    ) -> Machine: ...

    def update_machine_inventory(
        self, name: str, inventory: dict[str, object]
    ) -> None: ...

    def update_machine_ts_device_id(self, name: str, ts_device_id: str) -> None: ...

    def update_machine_events_seq(self, name: str, seq: int) -> None: ...

    def set_machine_sync_flags(
        self,
        name: str,
        *,
        config_synced: bool | None = None,
        packages_synced: bool | None = None,
        admins_synced: bool | None = None,
    ) -> None: ...

    # Settings
    def list_settings(
        self, *, key: str | None = None, scope: str | None = None
    ) -> list[SettingRecord]: ...

    def set_setting(
        self,
        *,
        key: str,
        scope: str,
        value: str,
        updated_by: int | None,
        updated_at: datetime,
    ) -> SettingRecord: ...

    def delete_setting(self, key: str, scope: str) -> bool: ...

    # Events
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
    ) -> tuple[AuditEvent, bool]: ...

    def has_machine_event(self, machine: str, seq: int) -> bool: ...

    def mark_event_notified(self, event_id: int) -> None: ...

    # Packages
    def get_package_by_id(self, package_id: int) -> PackageRecord | None: ...

    def get_live_package_by_name(self, name: str) -> PackageRecord | None: ...

    def list_packages(
        self, *, states: frozenset[PackageState] | None = None
    ) -> list[PackageRecord]: ...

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
    ) -> PackageRecord: ...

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
    ) -> PackageRecord: ...

    def add_package_requester(self, package_id: int, user_id: int) -> None: ...

    def list_package_requesters(self, package_id: int) -> list[int]: ...

    def upsert_package_status(
        self,
        *,
        package_id: int,
        machine: str,
        state: PackageInstallState,
        version: str | None,
        message: str | None,
        updated_at: datetime,
    ) -> PackageStatusRecord: ...

    def list_package_statuses(
        self, *, package_id: int | None = None, machine: str | None = None
    ) -> list[PackageStatusRecord]: ...

    def delete_package_statuses_for_machine(
        self, package_id: int, machine: str
    ) -> None: ...

    # Status messages & bot state
    def get_status_message(
        self, channel_id: str, page_index: int
    ) -> StatusMessageRecord | None: ...

    def list_status_messages(self, channel_id: str) -> list[StatusMessageRecord]: ...

    def upsert_status_message(self, record: StatusMessageRecord) -> None: ...

    def delete_status_message(self, channel_id: str, page_index: int) -> None: ...

    def get_bot_state(self, key: str) -> str | None: ...

    def set_bot_state(self, key: str, value: str | None) -> None: ...


class MachineAgent(Protocol):
    """Remote ``mlgate`` CLI operations executed over SSH."""

    async def account_create(
        self, machine: Machine, username: str, uid: int, keys: Sequence[str]
    ) -> AccountCreateResult: ...

    async def keys_set(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult: ...

    async def admins_set(
        self, machine: Machine, admins: Sequence[str]
    ) -> AdminsSetResult: ...

    async def account_disable(
        self, machine: Machine, username: str
    ) -> AccountDisableResult: ...

    async def account_enable(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult: ...

    async def account_purge(
        self, machine: Machine, username: str
    ) -> AccountPurgeResult: ...

    async def accounts(self, machine: Machine) -> list[MachineAccountInfo]: ...

    async def config_set(
        self, machine: Machine, payload: dict[str, object]
    ) -> None: ...

    async def request(
        self,
        machine: Machine,
        username: str,
        duration_s: int,
        *,
        desktop: bool = False,
    ) -> AgentRequestResult: ...

    async def release(
        self, machine: Machine, username: str, *, admin: bool = False
    ) -> AgentReleaseResult: ...

    async def wipe(self, machine: Machine, username: str) -> AgentWipeResult: ...

    async def maintenance(self, machine: Machine, enabled: bool) -> bool: ...

    async def desktop(
        self,
        machine: Machine,
        action: Literal["on", "off"],
        username: str,
        *,
        admin: bool = False,
    ) -> AgentDesktopResult: ...

    async def events(self, machine: Machine, since: int) -> AgentEventsResult: ...

    async def pkg_check(self, machine: Machine, name: str) -> AgentPkgCheckResult: ...

    async def pkg_check_remove(
        self, machine: Machine, name: str
    ) -> AgentPkgCheckRemoveResult: ...

    async def pkg_apply(
        self, machine: Machine, base: Sequence[str], extra: Sequence[str]
    ) -> AgentPkgApplyResult: ...

    async def status(self, machine: Machine) -> AgentStatusResult: ...


class TailscaleClient(Protocol):
    """Tailscale device-invite and device management API."""

    async def list_device_invites(self, device_id: str) -> list[TailscaleInvite]: ...

    async def create_device_invite(
        self, device_id: str, email: str
    ) -> TailscaleInvite: ...

    async def resend_device_invite(self, invite_id: str) -> TailscaleInvite: ...

    async def delete_device_invite(self, invite_id: str) -> None: ...

    async def disable_key_expiry(self, device_id: str) -> None: ...

    async def delete_device(self, device_id: str) -> None: ...


class MetricsClient(Protocol):
    """Prometheus query and file_sd / rules management."""

    async def query_cluster_status(
        self, machines: Sequence[Machine]
    ) -> ClusterSnapshot: ...

    async def sync_targets(self, machines: Sequence[Machine]) -> None: ...

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None: ...


class Notifier(Protocol):
    """Notification delivery adapter (Discord, Console, or Memory)."""

    async def send(self, notification: Notification) -> str | None: ...

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool: ...

    async def test_dm(self, discord_id: str) -> bool: ...


class KeyInspector(Protocol):
    """SSH public key inspector (``ssh-keygen -l -f -``)."""

    def inspect(self, key_line: str) -> InspectedKey: ...


class NasManager(Protocol):
    """NAS personal directory lifecycle manager."""

    def ensure_user_dir(self, username: str, uid: int) -> None: ...

    def remove_user_dir(self, username: str) -> None: ...


class GitSource(Protocol):
    """Git repository synchronization and YAML loader."""

    def fetch_and_check(self) -> GitSyncState: ...


class ProvisionRunner(Protocol):
    """Provisioning and agent deployment runner (pyinfra / inventory_probe)."""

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
    ) -> OnboardProvisionResult: ...

    async def deploy_agent(
        self, machines: Sequence[Machine], *, admin_user: str
    ) -> dict[str, bool]: ...

    async def upgrade_driver(
        self,
        machine: Machine,
        *,
        admin_user: str,
        nvidia_driver_branch: str,
    ) -> bool: ...


class BackupRunner(Protocol):
    """Restic backup execution port."""

    async def run_backup(self) -> BackupResult: ...


class SelfUpdater(Protocol):
    """Control-plane self-update execution port."""

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        agent_changed: bool,
        active_machines: Sequence[Machine],
    ) -> UpdateResult: ...
