"""Pure domain models, port payloads, UI specs, and use-case results."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

type MachineState = Literal["onboarding", "active", "retiring", "retired"]
type PackageState = Literal["pending", "approved", "rejected", "removed"]
type PackageInstallState = Literal["installed", "failed", "removed"]
type UserStatus = Literal["active", "pending_deletion", "deleted"]
type MachineVisualStatus = Literal[
    "down", "maintenance", "occupied", "idle_leftover", "idle"
]
type AccountState = Literal["active", "purged"]
type ConfigScopeKind = Literal["global", "tag", "machine"]
type ButtonStyle = Literal["primary", "secondary", "success", "danger"]


@dataclass(frozen=True, slots=True)
class CoreConfig:
    """Non-secret core behavior parameters injected by adapters."""

    admin_user: str = "gop"
    tailnet: str = "dev.example.ts.net"
    user_guide_url: str | None = None
    env_tag: str = ""
    admin_role_id: str | None = None
    nvidia_driver_branch: str = "580"
    onboard_ssh_public_key: str = ""


@dataclass(frozen=True, slots=True)
class Actor:
    """Caller identity and role assertions supplied by Discord or CLI adapters."""

    discord_id: str
    has_user_role: bool
    has_admin_role: bool
    username: str | None = None


@dataclass(frozen=True, slots=True)
class User:
    """Registered ML cluster user."""

    id: int
    discord_id: str
    username: str
    uid: int
    ts_email: str
    is_admin: bool
    created_at: datetime
    delete_at: datetime | None = None
    deleted: bool = False
    deleted_at: datetime | None = None

    @property
    def status(self) -> UserStatus:
        """Compute lifecycle status from deletion flags."""
        if self.deleted:
            return "deleted"
        if self.delete_at is not None:
            return "pending_deletion"
        return "active"


@dataclass(frozen=True, slots=True)
class SshKey:
    """Normalized SSH public key owned by a user."""

    id: int
    user_id: int
    key: str
    comment: str | None
    fingerprint: str
    added_at: datetime


@dataclass(frozen=True, slots=True)
class InspectedKey:
    """Metadata extracted from an SSH public key by ``KeyInspector``."""

    algorithm: str
    bits: int
    base64_data: str
    comment: str | None
    fingerprint: str


@dataclass(frozen=True, slots=True)
class Account:
    """Per-machine Linux account tracking record."""

    user_id: int
    machine: str
    state: AccountState
    keys_synced: bool
    ts_invite_id: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class StorageHomeDef:
    """Declarative secondary disk definition for ``/home``."""

    device: str
    fstype: str = "ext4"


@dataclass(frozen=True, slots=True)
class StorageVolumeDef:
    """Declarative per-machine extra storage volume exposed as ``~/<name>``."""

    name: str
    device: str
    mountpoint: str
    fstype: str = "ext4"


@dataclass(frozen=True, slots=True)
class StorageConfigDef:
    """Optional per-machine disk storage layout."""

    home: StorageHomeDef | None = None
    volumes: tuple[StorageVolumeDef, ...] = ()


@dataclass(frozen=True, slots=True)
class MachineDef:
    """Declarative machine entry parsed from ``machines.yaml``."""

    name: str
    ip: str
    os: str
    gpu: str
    gpus: int
    shared: bool
    manual_tags: tuple[str, ...] = ()
    display: str = "nvidia"
    sort_order: int = 0
    state: Literal["active", "retire"] = "active"
    nvidia_driver_branch: str | None = None
    storage: StorageConfigDef | None = None

    @property
    def all_tags(self) -> tuple[str, ...]:
        """Compute deduplicated auto-tags union manual tags."""
        auto: list[str] = []
        if self.gpu == "nvidia":
            auto.append("nvidia")
        elif self.gpu == "amd":
            auto.append("amd")
        else:
            auto.append("cpu-only")
        if self.gpus >= 2:
            auto.append("multigpu")
        auto.append(self.os)

        seen: set[str] = set()
        merged: list[str] = []
        for tag in (*auto, *self.manual_tags):
            if tag not in seen:
                seen.add(tag)
                merged.append(tag)
        return tuple(merged)


@dataclass(frozen=True, slots=True)
class Machine:
    """Managed ML machine state stored in the registry."""

    name: str
    ip: str
    ts_device_id: str
    tags: tuple[str, ...]
    state: MachineState
    onboard_step: str | None
    inventory: dict[str, object] | None
    enabled: bool
    events_seq: int
    config_synced: bool
    packages_synced: bool
    admins_synced: bool
    os: str
    gpu: str
    gpus: int
    shared: bool
    display: str
    sort_order: int


@dataclass(frozen=True, slots=True)
class GpuMetric:
    """Point-in-time metrics for a single GPU device."""

    index: int
    name: str
    utilization_ratio: float
    memory_used_bytes: int
    memory_total_bytes: int
    temperature_celsius: float
    power_watts: float
    user_memories: tuple[tuple[str, str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class MachineMetrics:
    """Prometheus snapshot for one machine."""

    machine: str
    up: bool
    tick_timestamp: datetime | None
    down_since_seconds: int | None
    cpu_cores: int
    load1: float
    mem_used_bytes: int
    mem_total_bytes: int
    disk_root_ratio: float
    disk_home_ratio: float
    nas_mounted: bool
    maintenance: bool
    holder: str | None
    holder_expires: datetime | None
    queue: tuple[tuple[str, int], ...]
    last_holder: str | None
    leftovers: tuple[tuple[str, str], ...]
    logged_in_users: tuple[str, ...]
    gpus: tuple[GpuMetric, ...]
    reboot_required_days: int = 0


@dataclass(frozen=True, slots=True)
class ClusterSnapshot:
    """Cluster-wide Prometheus scrape snapshot."""

    collected_at: datetime
    machines: dict[str, MachineMetrics]


@dataclass(frozen=True, slots=True)
class SettingRecord:
    """Scoped configuration override stored in ``settings``."""

    key: str
    scope: str
    value: str
    updated_by: int | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class PackageRecord:
    """Extra OS package request/approval record."""

    id: int
    name: str
    target: str
    state: PackageState
    reason: str | None
    requested_by: int | None
    requested_at: datetime
    decided_by: int | None
    decided_at: datetime | None
    reject_reason: str | None
    admin_message_id: str | None = None
    reminded_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class PackageStatusRecord:
    """Per-machine installation status for an extra package."""

    package_id: int
    machine: str
    state: PackageInstallState
    version: str | None
    message: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Recorded machine or control-plane event."""

    id: int
    at: datetime
    machine: str | None
    seq: int | None
    kind: str
    user_id: int | None
    payload: dict[str, object] | None
    notified: bool


@dataclass(frozen=True, slots=True)
class StatusMessageRecord:
    """Persisted Discord message ID and content hash for ``#ml-status``."""

    channel_id: str
    page_index: int
    message_id: str
    content_hash: str
    updated_at: datetime


# ---------------------------------------------------------------------------
# Port I/O DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """Single event read from ``mlgate events --since``."""

    seq: int
    at: datetime
    kind: str
    user: str | None
    payload: dict[str, object]


@dataclass(frozen=True, slots=True)
class AccountCreateResult:
    """Result from ``mlgate account-create``."""

    user: str
    uid: int
    created: bool


@dataclass(frozen=True, slots=True)
class KeysSetResult:
    """Result from ``mlgate keys-set`` or ``mlgate account-enable``."""

    user: str
    count: int


@dataclass(frozen=True, slots=True)
class AdminsSetResult:
    """Result from ``mlgate admins-set``."""

    count: int


@dataclass(frozen=True, slots=True)
class AccountDisableResult:
    """Result from ``mlgate account-disable``."""

    user: str
    released: bool
    emitted_seqs: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class AccountPurgeResult:
    """Result from ``mlgate account-purge``."""

    user: str
    purged: bool
    emitted_seqs: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class MachineAccountInfo:
    """Existing ``mlusers`` account returned by ``mlgate accounts``."""

    user: str
    uid: int


@dataclass(frozen=True, slots=True)
class DesktopCredentials:
    """Remote desktop connection details generated by ``mlgate``."""

    user: str
    rdp_port: int
    sunshine_port: int
    password: str


@dataclass(frozen=True, slots=True)
class AgentRequestResult:
    """Result from ``mlgate request``."""

    ok: bool
    status: Literal["acquired", "queued", "error"]
    expires: datetime | None = None
    position: int | None = None
    leftover_killed: tuple[str, ...] = ()
    desktop: DesktopCredentials | None = None
    desktop_error: str | None = None
    emitted_seqs: tuple[int, ...] = ()
    error_code: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class AgentReleaseResult:
    """Result from ``mlgate release``."""

    status: Literal["handover", "released", "unbooked", "noop"]
    previous_holder: str | None = None
    new_holder: str | None = None
    new_expires: datetime | None = None
    desktop: DesktopCredentials | None = None
    desktop_error: str | None = None
    emitted_seqs: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentWipeResult:
    """Result from ``mlgate wipe``."""

    user: str
    emitted_seqs: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentDesktopResult:
    """Result from ``mlgate desktop <on|off>``."""

    state: Literal["on", "off"]
    user: str
    credentials: DesktopCredentials | None = None


@dataclass(frozen=True, slots=True)
class AgentEventsResult:
    """Result from ``mlgate events --since``."""

    events: tuple[AgentEvent, ...]
    last_seq: int


@dataclass(frozen=True, slots=True)
class AgentPkgCheckResult:
    """Result from ``mlgate pkg-check``."""

    name: str
    found: bool
    version: str | None
    description: str | None
    is_base: bool


@dataclass(frozen=True, slots=True)
class AgentPkgCheckRemoveResult:
    """Result from ``mlgate pkg-check-remove``."""

    name: str
    safe: bool
    blocked_by_base: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AgentPkgApplyItem:
    """Per-package outcome from ``mlgate pkg-apply``."""

    name: str
    state: PackageInstallState
    version: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class AgentPkgApplyResult:
    """Result from ``mlgate pkg-apply``."""

    results: tuple[AgentPkgApplyItem, ...]


@dataclass(frozen=True, slots=True)
class AgentStatusResult:
    """Summary returned by ``mlgate status``."""

    holder: str | None
    holder_expires: datetime | None
    queue: tuple[str, ...]
    maintenance: bool


@dataclass(frozen=True, slots=True)
class TailscaleInvite:
    """Tailscale device sharing invite."""

    id: str
    email: str
    invite_url: str | None
    accepted: bool


@dataclass(frozen=True, slots=True)
class BasePackages:
    """Parsed ``packages/base.yaml`` contents."""

    all: tuple[str, ...]
    tags: dict[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class AlertRuleFile:
    """Prometheus alert rule file read from ``alerts/``."""

    filename: str
    content: str


@dataclass(frozen=True, slots=True)
class GitSyncState:
    """Snapshot produced by ``GitSource.fetch_and_check``."""

    commit_sha: str
    machines: tuple[MachineDef, ...]
    base_packages: BasePackages
    alerts: tuple[AlertRuleFile, ...]
    machines_yaml_hash: str
    base_packages_hash: str
    alerts_hash: str
    ci_passed: bool | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class OnboardProvisionResult:
    """Result returned by ``ProvisionRunner.run_onboard_steps``."""

    inventory: dict[str, object]
    ts_login_url: str | None = None
    os_match: bool = True
    os_detail: str | None = None


@dataclass(frozen=True, slots=True)
class BackupResult:
    """Result returned by ``BackupRunner.run_backup``."""

    local_ok: bool
    remote_ok: bool
    local_error: str | None = None
    remote_error: str | None = None


@dataclass(frozen=True, slots=True)
class UpdateResult:
    """Result returned by ``SelfUpdater.check_and_update``."""

    updated: bool
    skipped: bool = False
    rolled_back: bool = False
    old_sha: str | None = None
    new_sha: str | None = None
    agent_deployed: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# Pure Discord UI specification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EmbedFieldSpec:
    """Embed field specification."""

    name: str
    value: str
    inline: bool = False


@dataclass(frozen=True, slots=True)
class EmbedSpec:
    """Embed specification translated by the Discord adapter."""

    title: str | None = None
    description: str | None = None
    color: int | None = None
    fields: tuple[EmbedFieldSpec, ...] = ()
    footer: str | None = None


@dataclass(frozen=True, slots=True)
class ButtonSpec:
    """Interactive button specification."""

    label: str
    custom_id: str
    style: ButtonStyle = "secondary"
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class SelectOptionSpec:
    """Option item inside a select menu."""

    label: str
    value: str
    description: str | None = None
    default: bool = False


@dataclass(frozen=True, slots=True)
class SelectMenuSpec:
    """Interactive string select menu specification."""

    custom_id: str
    placeholder: str
    options: tuple[SelectOptionSpec, ...]


@dataclass(frozen=True, slots=True)
class ActionRowSpec:
    """Row of Discord message components."""

    components: tuple[ButtonSpec | SelectMenuSpec, ...]


@dataclass(frozen=True, slots=True)
class DiscordMessage:
    """Pure UI message description rendered by ``render.py``."""

    content: str = ""
    embeds: tuple[EmbedSpec, ...] = ()
    components: tuple[ActionRowSpec, ...] = ()
    ephemeral: bool = True
    suppress_mentions: bool = False


@dataclass(frozen=True, slots=True)
class Notification:
    """Logical notification emitted by core use cases."""

    destination: str
    kind: str
    message: DiscordMessage
    target_user_discord_id: str | None = None
    fallback_on_dm_block: bool = True


# ---------------------------------------------------------------------------
# Use-case structured results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class KeyLineResult:
    """Per-line SSH public key validation outcome."""

    line_number: int
    ok: bool
    fingerprint: str | None = None
    comment: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RegisterResult:
    """Outcome of ``register``."""

    is_update: bool
    user: User
    key_results: tuple[KeyLineResult, ...]
    dm_ok: bool
    ts_email_changed: bool = False
    invites_cleared: int = 0


@dataclass(frozen=True, slots=True)
class DeleteUserResult:
    """Outcome of ``delete_user``."""

    user: User
    delete_at: datetime
    machine_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class RestoreUserResult:
    """Outcome of ``restore_user``."""

    user: User
    machine_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class PurgedUserSummary:
    """Per-user outcome of ``process_due_deletions``."""

    user: User
    machine_results: tuple[tuple[str, bool, str | None], ...]
    nas_removed: bool
    manual_revoke_machines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DueDeletionsResult:
    """Outcome of ``process_due_deletions``."""

    processed: tuple[PurgedUserSummary, ...]


@dataclass(frozen=True, slots=True)
class AddKeysResult:
    """Outcome of ``add_keys``."""

    user: User
    key_results: tuple[KeyLineResult, ...]
    added_count: int
    machine_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class RemoveKeyResult:
    """Outcome of ``remove_key``."""

    user: User
    removed_key: SshKey
    machine_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class ListKeysResult:
    """Outcome of ``list_keys``."""

    user: User
    keys: tuple[SshKey, ...]


@dataclass(frozen=True, slots=True)
class RequestMachineOutcome:
    """Per-machine outcome of ``request_machines``."""

    machine: str
    ok: bool
    status: Literal["acquired", "queued", "error"]
    expires: datetime | None = None
    position: int | None = None
    first_time_machine: bool = False
    ts_invite_sent: bool = False
    desktop_credentials: DesktopCredentials | None = None
    desktop_error: str | None = None
    dm_blocked: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RequestMachinesResult:
    """Outcome of ``request_machines``."""

    user: User
    duration_s: int | None
    desktop: bool
    outcomes: tuple[RequestMachineOutcome, ...]


@dataclass(frozen=True, slots=True)
class ReleaseMachineOutcome:
    """Per-machine outcome of ``release_machines``."""

    machine: str
    ok: bool
    status: Literal["handover", "released", "unbooked", "noop", "error"]
    new_holder: str | None = None
    dm_blocked: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReleaseMachinesResult:
    """Outcome of ``release_machines``."""

    actor_username: str | None
    is_admin: bool
    outcomes: tuple[ReleaseMachineOutcome, ...]


@dataclass(frozen=True, slots=True)
class WipeMachineOutcome:
    """Per-machine outcome of ``wipe_machines``."""

    machine: str
    ok: bool
    account_purged: bool = False
    ts_invite_deleted: bool = False
    manual_revoke_required: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class WipeMachinesResult:
    """Outcome of ``wipe_machines``."""

    user: User
    outcomes: tuple[WipeMachineOutcome, ...]


@dataclass(frozen=True, slots=True)
class DesktopMachineOutcome:
    """Per-machine outcome of ``desktop_control``."""

    machine: str
    ok: bool
    state: Literal["on", "off"]
    credentials: DesktopCredentials | None = None
    dm_blocked: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DesktopControlResult:
    """Outcome of ``desktop_control``."""

    state: Literal["on", "off"]
    outcomes: tuple[DesktopMachineOutcome, ...]


@dataclass(frozen=True, slots=True)
class MaintenanceMachineOutcome:
    """Per-machine outcome of ``maintenance_control``."""

    machine: str
    ok: bool
    maintenance: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class MaintenanceControlResult:
    """Outcome of ``maintenance_control``."""

    maintenance: bool
    outcomes: tuple[MaintenanceMachineOutcome, ...]


@dataclass(frozen=True, slots=True)
class MachineStatusEntry:
    """Combined machine metadata, Prometheus metrics, and computed visual state."""

    machine: Machine
    metrics: MachineMetrics | None
    visual_status: MachineVisualStatus


@dataclass(frozen=True, slots=True)
class StatusListResult:
    """Paginated status list returned by ``get_status_list``."""

    entries: tuple[MachineStatusEntry, ...]
    collected_at: datetime
    tailnet: str
    page: int = 0
    total_pages: int = 1
    selector: str = "all"


@dataclass(frozen=True, slots=True)
class StatusDetailResult:
    """Detailed machine status returned by ``get_status_detail``."""

    machine: Machine
    metrics: MachineMetrics | None
    visual_status: MachineVisualStatus
    collected_at: datetime
    tailnet: str
    package_statuses: tuple[tuple[str, PackageStatusRecord], ...]


@dataclass(frozen=True, slots=True)
class StatusBoardSyncResult:
    """Outcome of ``sync_status_board``."""

    pages_synced: int
    reposted: int
    edited: int
    unchanged: int


@dataclass(frozen=True, slots=True)
class PackageRequestResult:
    """Outcome of ``request_package``."""

    package: PackageRecord
    merged_with_existing: bool
    candidate_version: str | None
    description: str | None
    target_machines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PackageDecisionResult:
    """Outcome of ``approve_package`` / ``reject_package``."""

    package: PackageRecord
    approved: bool
    decided_by: str
    apply_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class PackageAddResult:
    """Outcome of ``add_package``."""

    package: PackageRecord
    updated_existing: bool
    apply_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class PackageRemoveResult:
    """Outcome of ``remove_package``."""

    package: PackageRecord
    full_removal: bool
    apply_results: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class PackageListItem:
    """Joined package row for ``list_packages``."""

    package: PackageRecord
    requester_usernames: tuple[str, ...]
    decider_username: str | None
    statuses: tuple[PackageStatusRecord, ...]


@dataclass(frozen=True, slots=True)
class PackageListResult:
    """Outcome of ``list_packages``."""

    items: tuple[PackageListItem, ...]
    target: str | None = None


@dataclass(frozen=True, slots=True)
class PackageSyncResult:
    """Outcome of ``sync_packages``."""

    machines_synced: int
    failed_machines: tuple[str, ...]
    alerts_sent: int


@dataclass(frozen=True, slots=True)
class ResolvedSetting:
    """Resolved setting entry for ``list_config``."""

    key: str
    value: str
    default_value: str
    source_scope: str
    updated_by_username: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ConfigListResult:
    """Outcome of ``list_config``."""

    scope: str | None
    items: tuple[ResolvedSetting, ...]


@dataclass(frozen=True, slots=True)
class ConfigSetResult:
    """Outcome of ``set_config``."""

    key: str
    scope: str
    old_value: str
    new_value: str
    machines_pushed: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class ConfigResetResult:
    """Outcome of ``reset_config``."""

    key: str
    scope: str
    previous_value: str | None
    effective_value: str
    machines_pushed: tuple[tuple[str, bool, str | None], ...]


@dataclass(frozen=True, slots=True)
class MachineSyncResult:
    """Outcome of ``sync_machines_from_yaml``."""

    added: tuple[str, ...]
    updated: tuple[str, ...]
    retiring: tuple[str, ...]
    tag_conflicts: tuple[str, ...]
    base_packages_synced: bool
    alerts_synced: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class OnboardMachineResult:
    """Outcome of ``onboard_machine``."""

    machine: Machine
    completed_steps: tuple[str, ...]
    ts_login_url: str | None = None
    inventory_warnings: tuple[str, ...] = ()
    failed_step: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class RetireMachineResult:
    """Outcome of ``retire_machine``."""

    machine: Machine
    completed: bool
    waiting_for_release: bool
    wiped_users: tuple[str, ...] = ()
    manual_revoke_users: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReconcileAccountsResult:
    """Outcome of ``reconcile_accounts``."""

    max_uid_found: int
    uid_floor_updated: bool
    unmanaged_accounts: tuple[tuple[str, str, int], ...]


@dataclass(frozen=True, slots=True)
class AdminRoleSyncResult:
    """Outcome of ``sync_admin_roles``."""

    updated_users: tuple[str, ...]
    pushed_machines: tuple[tuple[str, bool], ...]


@dataclass(frozen=True, slots=True)
class PollEventsResult:
    """Outcome of ``poll_events_1m``."""

    events_processed: int
    notifications_sent: int
    errors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Periodic1mResult:
    """Outcome of ``run_1m_tasks``."""

    events: PollEventsResult
    status_sync: StatusBoardSyncResult | None
    backup_ran: bool


@dataclass(frozen=True, slots=True)
class Periodic5mResult:
    """Outcome of ``run_5m_tasks``."""

    git_synced: bool
    self_update: UpdateResult | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Periodic1hResult:
    """Outcome of ``run_1h_tasks``."""

    due_deletions: DueDeletionsResult
    retried_keys: int
    retried_admins: int
    retried_config: int
    retried_packages: int
    backup: BackupResult | None


@dataclass(frozen=True, slots=True)
class Reminder7dResult:
    """Outcome of ``run_7d_reminders``."""

    reminded_packages: tuple[str, ...]
