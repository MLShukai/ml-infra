"""Port protocols decoupling ``mlgate_core`` from external infrastructure."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Literal, Protocol

from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    NodeDef,
)
from mlgate_core.types import (
    UNSET,
    AlertRuleFile,
    AuditEvent,
    BackupResult,
    ChannelMessage,
    ClusterMetricsSnapshot,
    DesktopCredentials,
    DiscordMessage,
    GitSyncState,
    GpuPowerLimitCheckResult,
    InspectedKey,
    Node,
    NodeGpuInfo,
    NodeInventory,
    NodeState,
    NodeStorageMetric,
    Notification,
    SettingRecord,
    SmbAccountCredentials,
    SshKey,
    StatusMessageRecord,
    TailscaleInvite,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
    UnsetType,
    UpdateResult,
    User,
    Vm,
    VmDiskUsage,
    VmImage,
    VmState,
)


class Clock(Protocol):
    """Source of UTC timestamps."""

    def now(self) -> datetime: ...


class Registry(Protocol):
    """Persistent state repository for users, keys, nodes, VMs, and settings."""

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

    # Nodes
    def get_node(self, name: str) -> Node | None: ...

    def get_node_by_mac(self, mac: str) -> Node | None: ...

    def list_nodes(
        self, *, states: frozenset[NodeState] | None = None
    ) -> list[Node]: ...

    def upsert_node(self, node: Node) -> Node: ...

    def update_node_state(
        self,
        name: str,
        state: NodeState,
        *,
        onboard_step: str | None = None,
    ) -> Node: ...

    def set_node_install_locked(self, name: str, locked: bool) -> Node: ...

    def set_node_maintenance(self, name: str, maintenance: bool) -> Node: ...

    def update_node_inventory(self, name: str, inventory: NodeInventory) -> Node: ...

    def update_node_templates_rev(self, name: str, templates_rev: str) -> Node: ...

    def atomic_lock_node_for_install(
        self, mac: str
    ) -> tuple[Literal["ok", "locked", "unknown"], Node | None]: ...

    # VMs
    def get_vm_by_id(self, vm_id: int) -> Vm | None: ...

    def get_vm_by_name(self, name: str) -> Vm | None: ...

    def list_vms(
        self,
        *,
        user_id: int | None = None,
        node: str | None = None,
        states: frozenset[VmState] | None = None,
        include_destroyed: bool = False,
    ) -> list[Vm]: ...

    def list_live_vm_ips(self) -> set[str]: ...

    def list_live_vmids(self, node: str) -> set[int]: ...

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
    ) -> Vm: ...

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
    ) -> Vm: ...

    def delete_vm_record(self, vm_id: int) -> None: ...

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
        kind: str,
        user_id: int | None = None,
        vm_id: int | None = None,
        node: str | None = None,
        payload: dict[str, object] | None = None,
    ) -> AuditEvent: ...

    def list_events(self, *, limit: int = 100) -> list[AuditEvent]: ...

    # Status messages & bot state
    def get_status_message(
        self, channel_id: str, page_index: int
    ) -> StatusMessageRecord | None: ...

    def list_status_messages(self, channel_id: str) -> list[StatusMessageRecord]: ...

    def upsert_status_message(self, record: StatusMessageRecord) -> None: ...

    def delete_status_message(self, channel_id: str, page_index: int) -> None: ...

    def get_bot_state(self, key: str) -> str | None: ...

    def set_bot_state(self, key: str, value: str | None) -> None: ...


class Hypervisor(Protocol):
    """Standalone Proxmox VE node REST API and QEMU Guest Agent operations."""

    async def create_vm(
        self,
        node: Node,
        *,
        vmid: int,
        name: str,
        template_vmid: int,
        flavor: FlavorDef,
        image: VmImage,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        assigned_gpus: Sequence[NodeGpuInfo],
        extra_pools: Mapping[ExtraPoolName, ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None: ...

    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
        firewall_rules: Sequence[dict[str, object]] | None = None,
    ) -> None: ...

    async def sync_firewall_rules(
        self,
        node: Node,
        *,
        vmid: int,
        firewall_rules: Sequence[dict[str, object]],
    ) -> None: ...

    async def shutdown_vm(
        self,
        node: Node,
        *,
        vmid: int,
        timeout_s: int,
    ) -> None: ...

    async def clone_vm(
        self,
        node: Node,
        *,
        source_vmid: int,
        new_vmid: int,
        new_name: str,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        extra_pools: Mapping[ExtraPoolName, ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None: ...

    async def destroy_vm(self, node: Node, *, vmid: int) -> None: ...

    async def rename_vm(
        self,
        node: Node,
        *,
        vmid: int,
        new_name: str,
    ) -> None: ...

    async def get_vm_status(
        self, node: Node, *, vmid: int
    ) -> Literal["running", "stopped", "missing"]: ...

    async def get_node_uptime(self, node: Node) -> int | None: ...

    async def reboot_node(self, node: Node) -> None: ...

    async def sync_ssh_keys(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        ssh_keys: Sequence[str],
        is_running: bool,
    ) -> None: ...

    async def configure_guest(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        uid: int,
        image: VmImage,
        smb_ip: str,
        smb_secret: str | None,
        regenerate_identity: bool = False,
        gpu_power_limits: Mapping[str, int] | None = None,
    ) -> None: ...

    async def enforce_gpu_power_limits(
        self,
        node: Node,
        *,
        vmid: int,
        gpu_power_limits: Mapping[str, int],
    ) -> GpuPowerLimitCheckResult: ...

    async def setup_desktop(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        display_gpu_index: int | None = None,
        reset_password: bool = False,
    ) -> DesktopCredentials: ...

    async def get_node_storage(self, node: Node) -> tuple[NodeStorageMetric, ...]: ...

    async def get_node_vm_disks(self, node: Node) -> dict[int, VmDiskUsage]: ...

    async def probe_node_inventory(
        self,
        node: Node,
        *,
        pci_devices: tuple[str, ...] = (),
        desktop_display_pci: str | None = None,
        gpu_types: Mapping[str, GpuTypeDef] | None = None,
    ) -> NodeInventory: ...


class SmbGateway(Protocol):
    """Samba gateway (``ml-smb``) user account and home directory manager."""

    async def ensure_user(self, username: str, uid: int) -> SmbAccountCredentials: ...

    async def get_user_secret(self, username: str) -> str | None: ...

    async def disable_user(self, username: str) -> None: ...

    async def enable_user(self, username: str) -> None: ...

    async def delete_user(self, username: str) -> None: ...


class TailscaleClient(Protocol):
    """Tailscale tailnet membership invitation and ACL policy API."""

    async def invite_user(self, email: str) -> TailscaleInvite: ...

    async def is_member(self, email: str) -> bool: ...

    async def sync_acl(
        self,
        admin_emails: Sequence[str],
        user_vm_ips: Mapping[str, Sequence[str]],
        *,
        vm_subnet_cidr: str,
        infra_cidr: str,
    ) -> None: ...


class MetricsClient(Protocol):
    """Prometheus query, separated node/VM file_sd targets, and rules sync."""

    async def query_cluster_metrics(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> ClusterMetricsSnapshot: ...

    async def sync_targets(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> None: ...

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None: ...

    async def publish_node_storage(
        self, metrics: Sequence[NodeStorageMetric]
    ) -> None: ...


class NodeProvisioner(Protocol):
    """Automated Proxmox node onboarding and template lifecycle runner."""

    async def onboard_node(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        flavors: Mapping[str, FlavorDef],
        *,
        on_step: Callable[[str], None] | None = None,
    ) -> NodeInventory: ...

    async def rebuild_templates(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        *,
        active_vmids: Mapping[str, int],
        revision: str,
    ) -> TemplateRebuildOutcome: ...

    async def cleanup_unused_templates(
        self,
        node: Node,
        *,
        active_vmids: Mapping[str, int],
    ) -> TemplateCleanupOutcome: ...

    async def wipe_extra_pool(
        self,
        node: Node,
        node_def: NodeDef,
        pool: ExtraPoolName,
    ) -> str: ...


class Notifier(Protocol):
    """Notification delivery adapter (Discord, Console, or Memory)."""

    async def send(self, notification: Notification) -> str | None: ...

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool: ...

    async def delete_message(self, channel: str, message_id: str) -> bool: ...

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None: ...

    async def test_dm(self, discord_id: str) -> bool: ...


class KeyInspector(Protocol):
    """SSH public key inspector (``ssh-keygen -l -f -``)."""

    def inspect(self, key_line: str) -> InspectedKey: ...


class GitSource(Protocol):
    """Git repository synchronization and ``machines.yaml`` loader."""

    def fetch_and_check(self) -> GitSyncState: ...


class BackupRunner(Protocol):
    """Restic backup execution port."""

    async def run_backup(self) -> BackupResult: ...


class SelfUpdater(Protocol):
    """Control-plane self-update execution port."""

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        active_nodes: Sequence[Node],
    ) -> UpdateResult: ...
