"""Pure domain models, port payloads, UI specs, and use-case results."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, cast, override

from mlgate_core.errors import ValidationError
from mlgate_core.machines import ExtraPoolDef, ExtraPoolName, MachinesConfig

type NodeState = Literal[
    "pending_install",
    "installing",
    "onboarding",
    "active",
    "retiring",
    "retired",
]
type VmState = Literal[
    "create_queued",
    "running",
    "stopped",
    "start_queued",
    "destroyed",
]
type VmImage = Literal["default", "desktop"]
type UserStatus = Literal["active", "pending_deletion", "deleted"]
type NodeVisualStatus = Literal["down", "maintenance", "free", "partial", "full"]
type ConfigScopeKind = Literal["global", "flavor", "node"]
type ButtonStyle = Literal["primary", "secondary", "success", "danger"]


class UnsetType:
    """Sentinel type distinguishing omitted keyword arguments from ``None``."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return "UNSET"


UNSET = UnsetType()


@dataclass(frozen=True, slots=True)
class CoreConfig:
    """Non-secret core behavior parameters injected by adapters."""

    admin_user: str = "gop"
    tailnet: str = "dev.example.ts.net"
    user_guide_url: str | None = None
    env_tag: str = ""
    admin_role_id: str | None = None
    onboard_ssh_public_key: str = ""
    extra_admin_ssh_public_keys: tuple[str, ...] = ()
    ml_gate_ip: str = "192.168.200.2"
    http_install_port: int = 8880
    smb_ip: str = "192.168.200.3"
    gateway_ip: str = "192.168.200.1"
    vm_subnet_cidr: str = "192.168.200.0/22"
    corp_subnet_cidr: str = "192.168.100.0/23"
    vm_ip_range_start: str = "192.168.201.1"
    vm_ip_range_end: str = "192.168.203.254"
    host_reserved_ram_gb: int = 4
    templates_auto_rebuild_enabled: bool = False
    templates_rebuild_hour_utc: int | None = 19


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
class NodeGpuInfo:
    """Discovered passthrough GPU entry inside a Proxmox node's inventory."""

    gpu_id: str
    gpu_type: str
    pci_address: str
    iommu_group: int
    vram_gb: int

    def to_dict(self) -> dict[str, object]:
        """Serialize GPU entry to JSON-compatible dict."""
        return {
            "gpu_id": self.gpu_id,
            "gpu_type": self.gpu_type,
            "pci_address": self.pci_address,
            "iommu_group": self.iommu_group,
            "vram_gb": self.vram_gb,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "NodeGpuInfo":
        """Deserialize GPU entry from JSON dict."""
        gpu_id = raw.get("gpu_id")
        gpu_type = raw.get("gpu_type")
        pci_address = raw.get("pci_address")
        iommu_group = raw.get("iommu_group")
        vram_gb = raw.get("vram_gb")
        if (
            not isinstance(gpu_id, str)
            or not isinstance(gpu_type, str)
            or not isinstance(pci_address, str)
            or not isinstance(iommu_group, int)
            or isinstance(iommu_group, bool)
            or not isinstance(vram_gb, int)
            or isinstance(vram_gb, bool)
        ):
            raise ValidationError("NodeGpuInfo の JSON 形式が不正です")
        return cls(
            gpu_id=gpu_id,
            gpu_type=gpu_type,
            pci_address=pci_address,
            iommu_group=iommu_group,
            vram_gb=vram_gb,
        )


@dataclass(frozen=True, slots=True)
class NodeInventory:
    """Probed hardware and storage inventory for a Proxmox node."""

    cpu_cores: int
    ram_gb: int
    gpus: tuple[NodeGpuInfo, ...]
    pools: dict[str, dict[str, int]] = field(default_factory=dict[str, dict[str, int]])
    iommu_isolated: bool = True
    desktop_display_gpu: NodeGpuInfo | None = None
    cpu_model: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize inventory to JSON-compatible dict."""
        result: dict[str, object] = {
            "cpu_cores": self.cpu_cores,
            "ram_gb": self.ram_gb,
            "gpus": [g.to_dict() for g in self.gpus],
            "pools": {k: dict(v) for k, v in self.pools.items()},
            "iommu_isolated": self.iommu_isolated,
        }
        if self.desktop_display_gpu is not None:
            result["desktop_display_gpu"] = self.desktop_display_gpu.to_dict()
        if self.cpu_model is not None:
            result["cpu_model"] = self.cpu_model
        return result

    def to_json(self) -> str:
        """Serialize inventory into JSON string."""
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "NodeInventory":
        """Deserialize inventory from JSON dict."""
        cpu_cores = raw.get("cpu_cores")
        ram_gb = raw.get("ram_gb")
        raw_gpus = raw.get("gpus", [])
        raw_pools = raw.get("pools", {})
        iommu_isolated = raw.get("iommu_isolated", True)
        raw_display = raw.get("desktop_display_gpu")
        raw_cpu_model = raw.get("cpu_model")
        if (
            not isinstance(cpu_cores, int)
            or isinstance(cpu_cores, bool)
            or not isinstance(ram_gb, int)
            or isinstance(ram_gb, bool)
            or not isinstance(raw_gpus, list)
            or not isinstance(raw_pools, Mapping)
            or not isinstance(iommu_isolated, bool)
        ):
            raise ValidationError("NodeInventory の JSON 形式が不正です")
        cpu_model: str | None = None
        if raw_cpu_model is not None:
            if not isinstance(raw_cpu_model, str):
                raise ValidationError("NodeInventory.cpu_model が不正です")
            stripped_cpu = raw_cpu_model.strip()
            cpu_model = stripped_cpu or None

        gpus: list[NodeGpuInfo] = []
        for item in cast(list[object], raw_gpus):
            if not isinstance(item, Mapping):
                raise ValidationError("NodeInventory.gpus 要素が不正です")
            gpus.append(NodeGpuInfo.from_dict(cast(Mapping[str, object], item)))

        desktop_display_gpu: NodeGpuInfo | None = None
        if raw_display is not None:
            if not isinstance(raw_display, Mapping):
                raise ValidationError("NodeInventory.desktop_display_gpu が不正です")
            desktop_display_gpu = NodeGpuInfo.from_dict(
                cast(Mapping[str, object], raw_display)
            )

        pools: dict[str, dict[str, int]] = {}
        for pname, pstats in cast(Mapping[object, object], raw_pools).items():
            if not isinstance(pname, str) or not isinstance(pstats, Mapping):
                raise ValidationError("NodeInventory.pools 形式が不正です")
            inner: dict[str, int] = {}
            for skey, sval in cast(Mapping[object, object], pstats).items():
                if (
                    not isinstance(skey, str)
                    or not isinstance(sval, int)
                    or isinstance(sval, bool)
                ):
                    raise ValidationError("NodeInventory.pools 値が不正です")
                inner[skey] = sval
            pools[pname] = inner

        return cls(
            cpu_cores=cpu_cores,
            ram_gb=ram_gb,
            gpus=tuple(gpus),
            pools=pools,
            iommu_isolated=iommu_isolated,
            desktop_display_gpu=desktop_display_gpu,
            cpu_model=cpu_model,
        )

    @classmethod
    def from_json(cls, raw_json: str) -> "NodeInventory":
        """Deserialize inventory from JSON string."""
        loaded = cast(object, json.loads(raw_json))
        if not isinstance(loaded, Mapping):
            raise ValidationError(
                "NodeInventory JSON はオブジェクトである必要があります"
            )
        return cls.from_dict(cast(Mapping[str, object], loaded))


@dataclass(frozen=True, slots=True)
class Node:
    """Standalone Proxmox VE physical node record stored in the registry."""

    name: str
    ip: str
    mac: str | None
    state: NodeState
    install_locked: bool
    maintenance: bool
    onboard_step: str | None
    inventory: NodeInventory | None
    templates_rev: str | None
    install_disk: str = ""
    gpus: dict[str, int] = field(default_factory=dict[str, int])
    extra_pools: dict[ExtraPoolName, ExtraPoolDef] = field(
        default_factory=dict[ExtraPoolName, ExtraPoolDef]
    )
    allow_flavors: tuple[str, ...] = ()
    pci_devices: tuple[str, ...] = ()
    power_limit_watts: dict[str, int] = field(default_factory=dict[str, int])
    desktop_display_pci: str | None = None
    cpu_label: str | None = None


@dataclass(frozen=True, slots=True)
class Vm:
    """Tenant GPU VM lifecycle record stored in the registry."""

    id: int
    name: str
    user_id: int
    node: str | None
    vmid: int | None
    ip: str
    flavor: str
    image: VmImage
    state: VmState
    assigned_gpus: tuple[str, ...] | None
    requested_duration_s: int
    queued_at: datetime | None
    started_at: datetime | None
    expires_at: datetime | None
    expiring_notified: bool
    created_at: datetime
    destroyed_at: datetime | None = None
    needs_identity_regen: bool = False
    vcpus: int | None = None
    ram_gb: int | None = None
    requested_node: str | None = None


@dataclass(frozen=True, slots=True)
class DesktopCredentials:
    """Remote desktop connection details generated inside a ``desktop`` VM."""

    username: str
    ip: str
    rdp_port: int = 3389
    sunshine_port: int = 47989
    sunshine_web_port: int = 47990
    password: str = ""


@dataclass(frozen=True, slots=True)
class GpuPowerLimitEntry:
    """Enforcement result for a single GPU inside a running guest VM."""

    index: int
    name: str
    target_watts: int
    previous_watts: float | None
    applied_watts: float | None
    changed: bool
    reset_ok: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class GpuPowerLimitCheckResult:
    """Outcome of checking and enforcing GPU power limits on one running VM."""

    gpus: tuple[GpuPowerLimitEntry, ...] = ()
    config_tampered: bool = False


@dataclass(frozen=True, slots=True)
class SmbAccountCredentials:
    """POSIX/Samba credentials managed on ``ml-smb``."""

    username: str
    uid: int
    secret: str


@dataclass(frozen=True, slots=True)
class TailscaleInvite:
    """Tailscale tailnet membership invitation."""

    id: str
    email: str
    invite_url: str | None
    accepted: bool
    manual_invite_required: bool = False


@dataclass(frozen=True, slots=True)
class NodeStorageMetric:
    """Storage pool capacity/usage for a Proxmox node."""

    node: str
    pool: str
    used_bytes: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class GpuMetric:
    """Point-in-time GPU metrics reported by a running guest VM."""

    index: int
    name: str
    utilization_ratio: float
    memory_used_bytes: int
    memory_total_bytes: int
    temperature_celsius: float
    power_watts: float


@dataclass(frozen=True, slots=True)
class NodeHostMetrics:
    """Prometheus host metrics snapshot for one Proxmox node."""

    node: str
    up: bool
    down_since_seconds: int | None
    cpu_cores: int
    load1: float
    mem_used_bytes: int
    mem_total_bytes: int
    storage_pools: tuple[NodeStorageMetric, ...] = ()


@dataclass(frozen=True, slots=True)
class VmMetrics:
    """Prometheus metrics snapshot for one running guest VM."""

    vm_name: str
    ip: str
    up: bool
    gpus: tuple[GpuMetric, ...] = ()


@dataclass(frozen=True, slots=True)
class ClusterMetricsSnapshot:
    """Cluster-wide Prometheus scrape snapshot across nodes and running VMs."""

    collected_at: datetime
    nodes: dict[str, NodeHostMetrics]
    vms: dict[str, VmMetrics]


@dataclass(frozen=True, slots=True)
class SettingRecord:
    """Scoped configuration override stored in ``settings``."""

    key: str
    scope: str
    value: str
    updated_by: int | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Recorded control-plane audit event."""

    id: int
    at: datetime
    kind: str
    user_id: int | None
    vm_id: int | None
    node: str | None
    payload: dict[str, object] | None


@dataclass(frozen=True, slots=True)
class StatusMessageRecord:
    """Persisted Discord message ID and content hash for ``#status``."""

    channel_id: str
    page_index: int
    message_id: str
    content_hash: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AlertRuleFile:
    """Prometheus alert rule file read from ``alerts/``."""

    filename: str
    content: str


@dataclass(frozen=True, slots=True)
class GitSyncState:
    """Snapshot produced by ``GitSource.fetch_and_check``."""

    commit_sha: str
    machines_config: MachinesConfig | None
    alerts: tuple[AlertRuleFile, ...]
    machines_yaml_hash: str
    alerts_hash: str
    branch: str = "main"
    commit_subject: str | None = None
    readme_markdown: str | None = None
    readme_hash: str = ""
    ci_passed: bool | None = None
    error: str | None = None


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
    error: str | None = None
    notified: bool = False


@dataclass(frozen=True, slots=True)
class PveInstallDisk:
    """Disk entry reported by Proxmox auto-installer HTTP probe."""

    devpath: str
    model: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class PveInstallProbe:
    """Hardware probe payload sent by ``POST /pve-install``."""

    macs: tuple[str, ...]
    dmi_product: str | None = None
    dmi_manufacturer: str | None = None
    disks: tuple[PveInstallDisk, ...] = ()


@dataclass(frozen=True, slots=True)
class PveInstallResponse:
    """Outcome of ``handle_pve_install``."""

    status_code: int
    answer_toml: str | None = None
    locked_node: str | None = None
    reason: str | None = None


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
    fallback_on_dm_block: bool = False
    fallback_discord_id: str | None = None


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
    ts_invite_sent: bool = False
    ts_already_member: bool = False
    ts_manual_invite_required: bool = False


@dataclass(frozen=True, slots=True)
class AddKeysResult:
    """Outcome of ``add_keys``."""

    user: User
    key_results: tuple[KeyLineResult, ...]
    added_count: int
    vm_results: tuple[tuple[str, bool, str | None], ...] = ()


@dataclass(frozen=True, slots=True)
class RemoveKeyResult:
    """Outcome of ``remove_key``."""

    user: User
    removed_key: SshKey
    vm_results: tuple[tuple[str, bool, str | None], ...] = ()


@dataclass(frozen=True, slots=True)
class ListKeysResult:
    """Outcome of ``list_keys``."""

    user: User
    keys: tuple[SshKey, ...]


@dataclass(frozen=True, slots=True)
class RequestVmResult:
    """Outcome of ``request_vm``."""

    vm: Vm
    user: User
    status: Literal["running", "create_queued"]
    queue_position: int | None = None
    desktop_credentials: DesktopCredentials | None = None
    desktop_error: str | None = None
    dm_blocked: bool = False
    user_guide_url: str | None = None
    is_first_request: bool = False


@dataclass(frozen=True, slots=True)
class ShutdownVmResult:
    """Outcome of ``shutdown_vm``."""

    vm: Vm
    previous_state: VmState
    dispatched: tuple[Vm, ...] = ()


@dataclass(frozen=True, slots=True)
class StartVmResult:
    """Outcome of ``start_vm``."""

    vm: Vm
    status: Literal["running", "start_queued"]
    queue_position: int | None = None
    flavor_changed: bool = False
    desktop_credentials: DesktopCredentials | None = None
    desktop_error: str | None = None
    dm_blocked: bool = False


@dataclass(frozen=True, slots=True)
class RestartVmResult:
    """Outcome of ``restart_vm``."""

    vm: Vm
    desktop_credentials: DesktopCredentials | None = None
    dm_blocked: bool = False


@dataclass(frozen=True, slots=True)
class ChangeVmResult:
    """Outcome of ``change_vm``."""

    vm: Vm
    old_flavor: str
    old_vcpus: int | None
    old_ram_gb: int | None
    effective_vcpus: int
    effective_ram_gb: int
    restarted: bool = False
    dispatched: tuple[Vm, ...] = ()
    desktop_credentials: DesktopCredentials | None = None
    dm_blocked: bool = False


@dataclass(frozen=True, slots=True)
class ExtendVmResult:
    """Outcome of ``extend_vm``."""

    vm: Vm
    old_expires_at: datetime | None
    new_expires_at: datetime


@dataclass(frozen=True, slots=True)
class CloneVmResult:
    """Outcome of ``clone_vm``."""

    source_vm: Vm
    cloned_vm: Vm


@dataclass(frozen=True, slots=True)
class RenameVmResult:
    """Outcome of ``rename_vm``."""

    vm: Vm
    old_name: str
    new_name: str


@dataclass(frozen=True, slots=True)
class DestroyVmResult:
    """Outcome of ``destroy_vm``."""

    vm: Vm
    previous_state: VmState
    ip_released: str
    dispatched: tuple[Vm, ...] = ()


@dataclass(frozen=True, slots=True)
class DesktopInfoResult:
    """Outcome of ``desktop_control``."""

    vm: Vm
    credentials: DesktopCredentials
    dm_blocked: bool = False


@dataclass(frozen=True, slots=True)
class VmDiskPoolUsage:
    """Per-storage-pool thin-provisioned disk usage for a single VM."""

    pool: str
    used_bytes: int | None
    allocated_bytes: int


@dataclass(frozen=True, slots=True)
class VmDiskUsage:
    """Aggregated disk usage across tracked pools for one Proxmox VM."""

    node: str
    vmid: int
    used_bytes: int | None
    allocated_bytes: int
    pools: tuple[VmDiskPoolUsage, ...] = ()
    used_partial: bool = False


@dataclass(frozen=True, slots=True)
class VmStatusEntry:
    """VM entry paired with live metrics, disk usage, and optional queue position."""

    vm: Vm
    owner_username: str | None = None
    metrics: VmMetrics | None = None
    queue_position: int | None = None
    disk: VmDiskUsage | None = None


@dataclass(frozen=True, slots=True)
class UserStatusSummary:
    """Per-user VM count and disk usage summary for admin ``/status users``."""

    username: str
    vm_limit: int
    vms: tuple[VmStatusEntry, ...] = ()
    running_count: int = 0
    stopped_count: int = 0
    queued_count: int = 0
    total_disk_used_bytes: int = 0
    total_disk_allocated_bytes: int = 0
    disk_known_count: int = 0


@dataclass(frozen=True, slots=True)
class NodeStatusEntry:
    """Combined Proxmox node metadata, Prometheus metrics, and GPU occupancy."""

    node: Node
    metrics: NodeHostMetrics | None
    visual_status: NodeVisualStatus
    running_vms: tuple[VmStatusEntry, ...] = ()
    stopped_count: int = 0
    queued_start_count: int = 0
    free_gpus: dict[str, int] = field(default_factory=dict[str, int])
    total_gpus: dict[str, int] = field(default_factory=dict[str, int])
    set_flavor_gpus: dict[str, int] | None = None
    free_vcpus: int = 0
    max_vcpus: int = 0
    free_ram_gb: int = 0
    max_ram_gb: int = 0


@dataclass(frozen=True, slots=True)
class FlavorResourceLimit:
    """Default and maximum allocatable vCPU/RAM summary for a flavor."""

    name: str
    vram_gb: int | None
    default_vcpus: int
    default_ram_gb: int
    max_vcpus: int | None
    max_ram_gb: int | None


@dataclass(frozen=True, slots=True)
class QueueSummaryEntry:
    """Queued VM summary item shown on cluster status board."""

    gpu_label: str
    username: str
    flavor: str


@dataclass(frozen=True, slots=True)
class StatusListResult:
    """Result returned by ``get_status_list`` for cluster, ``mine``, ``users``, or ``config``."""

    mode: Literal["cluster", "mine", "users", "config"]
    entries: tuple[NodeStatusEntry, ...]
    collected_at: datetime
    tailnet: str
    my_vms: tuple[VmStatusEntry, ...] = ()
    vm_limit: int = 5
    queue_items: tuple[QueueSummaryEntry, ...] = ()
    available_flavors: tuple[str, ...] = ()
    available_flavor_vram_gb: dict[str, int] = field(default_factory=dict[str, int])
    page: int = 0
    total_pages: int = 1
    user_summaries: tuple[UserStatusSummary, ...] = ()
    cluster_storage_pools: tuple[NodeStorageMetric, ...] = ()
    total_disk_used_bytes: int = 0
    total_disk_allocated_bytes: int = 0
    total_vm_count: int = 0
    total_running_count: int = 0
    total_stopped_count: int = 0
    total_queued_count: int = 0
    config_items: tuple["ResolvedSetting", ...] = ()
    config_overrides: tuple[SettingRecord, ...] = ()
    flavor_limits: tuple[FlavorResourceLimit, ...] = ()


@dataclass(frozen=True, slots=True)
class StatusDetailResult:
    """Detailed single-node status returned by ``get_status_detail``."""

    node: Node
    metrics: NodeHostMetrics | None
    visual_status: NodeVisualStatus
    running_vms: tuple[VmStatusEntry, ...]
    stopped_vms: tuple[Vm, ...]
    start_queued_vms: tuple[Vm, ...]
    free_gpus: dict[str, int]
    total_gpus: dict[str, int]
    used_vcpus: int
    total_vcpus: int
    used_ram_gb: int
    total_ram_gb: int
    collected_at: datetime
    allow_flavor_vram_gb: dict[str, int] = field(default_factory=dict[str, int])
    free_vcpus: int = 0
    max_vcpus: int = 0
    free_ram_gb: int = 0
    max_ram_gb: int = 0


@dataclass(frozen=True, slots=True)
class StatusBoardSyncResult:
    """Outcome of ``sync_status_board``."""

    pages_synced: int
    reposted: int
    edited: int
    unchanged: int


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    """Outcome of ``maintenance_control``."""

    node: Node
    maintenance: bool


@dataclass(frozen=True, slots=True)
class RebootNodeResult:
    """Outcome of ``reboot_node``."""

    node: Node
    running_vms: tuple[str, ...] = ()
    notified_users: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteUserResult:
    """Outcome of ``delete_user``."""

    user: User
    delete_at: datetime
    stopped_vms: tuple[str, ...] = ()
    cancelled_queues: tuple[str, ...] = ()
    smb_disabled: bool = True


@dataclass(frozen=True, slots=True)
class RestoreUserResult:
    """Outcome of ``restore_user``."""

    user: User
    smb_enabled: bool = True


@dataclass(frozen=True, slots=True)
class PurgedUserSummary:
    """Per-user outcome of ``process_due_deletions``."""

    user: User
    destroyed_vms: tuple[str, ...] = ()
    failed_vms: tuple[tuple[str, str], ...] = ()
    smb_deleted: bool = True


@dataclass(frozen=True, slots=True)
class DueDeletionsResult:
    """Outcome of ``process_due_deletions``."""

    processed: tuple[PurgedUserSummary, ...]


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


@dataclass(frozen=True, slots=True)
class ConfigResetResult:
    """Outcome of ``reset_config``."""

    key: str
    scope: str
    previous_value: str | None
    effective_value: str


@dataclass(frozen=True, slots=True)
class OnboardNodeResult:
    """Outcome of ``onboard_node``."""

    node: Node
    completed_steps: tuple[str, ...]
    failed_step: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PveFirstbootResult:
    """Outcome of ``handle_pve_firstboot``."""

    node: Node
    triggered: bool
    onboard_result: OnboardNodeResult | None = None


@dataclass(frozen=True, slots=True)
class PveRescueNic:
    """Network interface reported by the SSH rescue live environment."""

    name: str
    mac: str | None = None
    ipv4: str | None = None
    link_up: bool | None = None


@dataclass(frozen=True, slots=True)
class PveRescueDisk:
    """Block device reported by the SSH rescue live environment."""

    devpath: str
    by_id_paths: tuple[str, ...] = ()
    model: str | None = None
    size_bytes: int | None = None
    fstypes: tuple[str, ...] = ()
    has_partitions: bool = False


@dataclass(frozen=True, slots=True)
class PveRescueGpu:
    """PCI display/GPU controller reported by the SSH rescue live environment."""

    pci_address: str
    description: str
    iommu_group: int | None = None


@dataclass(frozen=True, slots=True)
class PveRescueReport:
    """Hardware and SSH readiness report posted by the SystemRescue live ISO."""

    ipv4_addresses: tuple[str, ...] = ()
    nics: tuple[PveRescueNic, ...] = ()
    dmi_manufacturer: str | None = None
    dmi_product: str | None = None
    disks: tuple[PveRescueDisk, ...] = ()
    gpus: tuple[PveRescueGpu, ...] = ()


@dataclass(frozen=True, slots=True)
class WipeExtraPoolResult:
    """Outcome of ``wipe_node_extra_pool``."""

    node: Node
    pool: ExtraPoolName
    device: str
    resolved_device: str


@dataclass(frozen=True, slots=True)
class RetireNodeResult:
    """Outcome of ``retire_node``."""

    node: Node
    completed: bool
    waiting_for_destroy: bool
    remaining_vms: int = 0
    notified_users: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncMachinesResult:
    """Outcome of ``sync_machines_from_yaml``."""

    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    retiring: tuple[str, ...] = ()
    alerts_synced: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Periodic1mResult:
    """Outcome of ``run_1m_tasks``."""

    expiring_notified: int = 0
    expired_shutdown: int = 0
    poweroff_synced: int = 0
    node_reboot_restarted: int = 0
    missing_synced: int = 0
    dispatched: int = 0
    storage_published: int = 0
    power_limits_checked: int = 0
    power_limits_reset: int = 0
    power_limit_warnings: int = 0
    status_sync: StatusBoardSyncResult | None = None
    errors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ChannelMessage:
    """Existing message read back from a channel for live reconciliation."""

    message_id: str
    content: str


@dataclass(frozen=True, slots=True)
class ReadmeSyncResult:
    """Outcome of ``sync_readme_channel``."""

    pages_synced: int
    reposted: int
    edited: int
    unchanged: int
    deleted: int = 0


@dataclass(frozen=True, slots=True)
class Periodic5mResult:
    """Outcome of ``run_5m_tasks``."""

    git_synced: bool
    sync_result: SyncMachinesResult | None = None
    readme_sync: ReadmeSyncResult | None = None
    self_update: UpdateResult | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class BuiltTemplateInfo:
    """Metadata for a single built Proxmox VM template generation."""

    vmid: int
    name: str
    image: VmImage
    vendor: str


@dataclass(frozen=True, slots=True)
class TemplateRebuildOutcome:
    """Result returned by ``NodeProvisioner.rebuild_templates``."""

    revision: str
    active_vmids: dict[str, int]
    built_templates: tuple[BuiltTemplateInfo, ...] = ()


@dataclass(frozen=True, slots=True)
class TemplateCleanupOutcome:
    """Result returned by ``NodeProvisioner.cleanup_unused_templates``."""

    removed_vmids: tuple[int, ...] = ()
    retained_vmids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class RebuildNodeTemplatesResult:
    """Outcome of rebuilding VM templates on a single Proxmox node."""

    node: Node
    revision: str
    active_vmids: dict[str, int] = field(default_factory=dict[str, int])
    built_templates: tuple[BuiltTemplateInfo, ...] = ()
    removed_vmids: tuple[int, ...] = ()
    retained_vmids: tuple[int, ...] = ()
    cleanup_error: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PeriodicTemplateRebuildResult:
    """Outcome of ``run_template_rebuild_tasks``."""

    checked_nodes: int = 0
    due_nodes: tuple[str, ...] = ()
    rebuilt: tuple[RebuildNodeTemplatesResult, ...] = ()
    failed: tuple[RebuildNodeTemplatesResult, ...] = ()


@dataclass(frozen=True, slots=True)
class Periodic1hResult:
    """Outcome of ``run_1h_tasks``."""

    due_deletions: DueDeletionsResult
    retried_retired_nodes: int = 0
    reconciled_vms: int = 0
    backup: BackupResult | None = None
    errors: tuple[str, ...] = ()
