"""Deterministic in-memory fakes and fixtures for ``tests/mlgate_core``."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_core.errors import ExternalServiceError
from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    MachinesConfig,
    NodeDef,
)
from mlgate_core.ports import Registry
from mlgate_core.types import (
    AlertRuleFile,
    BackupResult,
    BuiltTemplateInfo,
    ChannelMessage,
    ClusterMetricsSnapshot,
    CoreConfig,
    DesktopCredentials,
    DiscordMessage,
    GitSyncState,
    GpuPowerLimitCheckResult,
    GpuPowerLimitEntry,
    InspectedKey,
    Node,
    NodeGpuInfo,
    NodeHostMetrics,
    NodeInventory,
    NodeState,
    NodeStorageMetric,
    Notification,
    SmbAccountCredentials,
    TailscaleInvite,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
    UpdateResult,
    Vm,
    VmDiskUsage,
    VmImage,
    VmMetrics,
)
from mlgate_core.usecases._common import MACHINES_CONFIG_STATE_KEY


class FakeClock:
    """Advanceable deterministic UTC clock."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class FakeHypervisor:
    """In-memory ``Hypervisor`` recording calls and simulating Proxmox VMs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.vms: dict[tuple[str, int], dict[str, object]] = {}
        self.vm_statuses: dict[
            tuple[str, int], Literal["running", "stopped", "missing"]
        ] = {}
        self.node_uptimes: dict[str, int | None] = {}
        self.node_storage: dict[str, tuple[NodeStorageMetric, ...]] = {}
        self.vm_disks: dict[tuple[str, int], VmDiskUsage] = {}
        self.probed_inventories: dict[str, NodeInventory] = {}
        self.power_limit_results: dict[tuple[str, int], GpuPowerLimitCheckResult] = {}
        self.vm_firewalls: dict[tuple[str, int], list[dict[str, object]]] = {}
        self.fail_methods: set[tuple[str, str]] = set()
        self.fail_vmids: set[tuple[str, str, int]] = set()

    def _maybe_fail(self, method: str, node_name: str, vmid: int | None = None) -> None:
        if (method, node_name) in self.fail_methods:
            raise RuntimeError(f"Simulated {method} failure on {node_name}")
        if vmid is not None and (method, node_name, vmid) in self.fail_vmids:
            raise RuntimeError(f"Simulated {method} failure on {node_name}:{vmid}")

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
    ) -> None:
        self.calls.append(
            (
                "create_vm",
                node.name,
                {
                    "vmid": vmid,
                    "name": name,
                    "template_vmid": template_vmid,
                    "flavor": flavor.name,
                    "vcpus": flavor.vcpus,
                    "ram_gb": flavor.ram_gb,
                    "image": image,
                    "ip_cidr": ip_cidr,
                    "gateway": gateway,
                    "username": username,
                    "ssh_keys": list(ssh_keys),
                    "assigned_gpus": [g.gpu_id for g in assigned_gpus],
                    "assigned_pci": [g.pci_address for g in assigned_gpus],
                    "extra_pools": list(extra_pools.keys()),
                    "firewall_rules_count": len(firewall_rules),
                },
            )
        )
        self._maybe_fail("create_vm", node.name, vmid)
        self.vms[(node.name, vmid)] = {
            "name": name,
            "flavor": flavor.name,
            "image": image,
            "ip_cidr": ip_cidr,
            "ssh_keys": list(ssh_keys),
            "gpus": [g.gpu_id for g in assigned_gpus],
        }
        self.vm_firewalls[(node.name, vmid)] = [dict(r) for r in firewall_rules]
        self.vm_statuses[(node.name, vmid)] = "running"

    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
        firewall_rules: Sequence[dict[str, object]] | None = None,
    ) -> None:
        self.calls.append(
            (
                "start_vm",
                node.name,
                {
                    "vmid": vmid,
                    "flavor": flavor.name,
                    "vcpus": flavor.vcpus,
                    "ram_gb": flavor.ram_gb,
                    "assigned_gpus": [g.gpu_id for g in assigned_gpus],
                    "assigned_pci": [g.pci_address for g in assigned_gpus],
                    "firewall_rules_count": (
                        len(firewall_rules) if firewall_rules is not None else None
                    ),
                },
            )
        )
        self._maybe_fail("start_vm", node.name, vmid)
        entry = self.vms.setdefault((node.name, vmid), {})
        entry["flavor"] = flavor.name
        entry["gpus"] = [g.gpu_id for g in assigned_gpus]
        if firewall_rules is not None:
            self.vm_firewalls[(node.name, vmid)] = [dict(r) for r in firewall_rules]
        self.vm_statuses[(node.name, vmid)] = "running"

    async def sync_firewall_rules(
        self,
        node: Node,
        *,
        vmid: int,
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        self.calls.append(
            (
                "sync_firewall_rules",
                node.name,
                {
                    "vmid": vmid,
                    "firewall_rules_count": len(firewall_rules),
                },
            )
        )
        self._maybe_fail("sync_firewall_rules", node.name, vmid)
        self.vm_firewalls[(node.name, vmid)] = [dict(r) for r in firewall_rules]

    async def shutdown_vm(
        self,
        node: Node,
        *,
        vmid: int,
        timeout_s: int,
    ) -> None:
        self.calls.append(
            ("shutdown_vm", node.name, {"vmid": vmid, "timeout_s": timeout_s})
        )
        self._maybe_fail("shutdown_vm", node.name, vmid)
        entry = self.vms.get((node.name, vmid))
        if entry is not None:
            entry["gpus"] = []
        self.vm_statuses[(node.name, vmid)] = "stopped"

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
    ) -> None:
        self.calls.append(
            (
                "clone_vm",
                node.name,
                {
                    "source_vmid": source_vmid,
                    "new_vmid": new_vmid,
                    "new_name": new_name,
                    "ip_cidr": ip_cidr,
                    "gateway": gateway,
                    "username": username,
                    "ssh_keys": list(ssh_keys),
                    "extra_pools": list(extra_pools.keys()),
                    "firewall_rules_count": len(firewall_rules),
                },
            )
        )
        self._maybe_fail("clone_vm", node.name, new_vmid)
        self.vms[(node.name, new_vmid)] = {
            "name": new_name,
            "ip_cidr": ip_cidr,
            "ssh_keys": list(ssh_keys),
            "gpus": [],
            "cloned_from": source_vmid,
        }
        self.vm_firewalls[(node.name, new_vmid)] = [dict(r) for r in firewall_rules]
        self.vm_statuses[(node.name, new_vmid)] = "stopped"

    async def destroy_vm(self, node: Node, *, vmid: int) -> None:
        self.calls.append(("destroy_vm", node.name, {"vmid": vmid}))
        self._maybe_fail("destroy_vm", node.name, vmid)
        self.vms.pop((node.name, vmid), None)
        self.vm_firewalls.pop((node.name, vmid), None)
        self.vm_statuses.pop((node.name, vmid), None)

    async def rename_vm(self, node: Node, *, vmid: int, new_name: str) -> None:
        self.calls.append(
            ("rename_vm", node.name, {"vmid": vmid, "new_name": new_name})
        )
        self._maybe_fail("rename_vm", node.name, vmid)
        entry = self.vms.setdefault((node.name, vmid), {})
        entry["name"] = new_name

    async def get_vm_status(
        self, node: Node, *, vmid: int
    ) -> Literal["running", "stopped", "missing"]:
        self._maybe_fail("get_vm_status", node.name, vmid)
        return self.vm_statuses.get((node.name, vmid), "missing")

    async def get_node_uptime(self, node: Node) -> int | None:
        self.calls.append(("get_node_uptime", node.name, {}))
        self._maybe_fail("get_node_uptime", node.name)
        return self.node_uptimes.get(node.name)

    async def reboot_node(self, node: Node) -> None:
        self.calls.append(("reboot_node", node.name, {}))
        self._maybe_fail("reboot_node", node.name)

    async def sync_ssh_keys(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        ssh_keys: Sequence[str],
        is_running: bool,
    ) -> None:
        self.calls.append(
            (
                "sync_ssh_keys",
                node.name,
                {
                    "vmid": vmid,
                    "username": username,
                    "ssh_keys": list(ssh_keys),
                    "is_running": is_running,
                },
            )
        )
        self._maybe_fail("sync_ssh_keys", node.name, vmid)
        entry = self.vms.setdefault((node.name, vmid), {})
        entry["ssh_keys"] = list(ssh_keys)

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
    ) -> None:
        self.calls.append(
            (
                "configure_guest",
                node.name,
                {
                    "vmid": vmid,
                    "username": username,
                    "uid": uid,
                    "image": image,
                    "smb_ip": smb_ip,
                    "smb_secret": smb_secret,
                    "regenerate_identity": regenerate_identity,
                    "gpu_power_limits": (
                        dict(gpu_power_limits) if gpu_power_limits is not None else None
                    ),
                },
            )
        )
        self._maybe_fail("configure_guest", node.name, vmid)

    async def enforce_gpu_power_limits(
        self,
        node: Node,
        *,
        vmid: int,
        gpu_power_limits: Mapping[str, int],
    ) -> GpuPowerLimitCheckResult:
        self.calls.append(
            (
                "enforce_gpu_power_limits",
                node.name,
                {
                    "vmid": vmid,
                    "gpu_power_limits": dict(gpu_power_limits),
                },
            )
        )
        self._maybe_fail("enforce_gpu_power_limits", node.name, vmid)
        if (node.name, vmid) in self.power_limit_results:
            return self.power_limit_results[(node.name, vmid)]
        vm_entry = self.vms.get((node.name, vmid), {})
        raw_gpus = vm_entry.get("gpus")
        count = len(raw_gpus) if isinstance(raw_gpus, list) and raw_gpus else 1
        default_w = next(iter(gpu_power_limits.values()), 300)
        return GpuPowerLimitCheckResult(
            gpus=tuple(
                GpuPowerLimitEntry(
                    index=i,
                    name=f"Fake GPU {i}",
                    target_watts=default_w,
                    previous_watts=float(default_w),
                    applied_watts=float(default_w),
                    changed=False,
                    reset_ok=True,
                )
                for i in range(count)
            )
        )

    async def setup_desktop(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        display_gpu_index: int | None = None,
        reset_password: bool = False,
    ) -> DesktopCredentials:
        self.calls.append(
            (
                "setup_desktop",
                node.name,
                {
                    "vmid": vmid,
                    "username": username,
                    "display_gpu_index": display_gpu_index,
                    "reset_password": reset_password,
                },
            )
        )
        self._maybe_fail("setup_desktop", node.name, vmid)
        ip_cidr = str(
            self.vms.get((node.name, vmid), {}).get("ip_cidr", "192.168.249.1/22")
        )
        ip = ip_cidr.split("/", 1)[0]
        return DesktopCredentials(
            username=username,
            ip=ip,
            rdp_port=3389,
            sunshine_port=47989,
            sunshine_web_port=47990,
            password=f"pw-{username}-{vmid}" if reset_password else "",
        )

    async def get_node_storage(self, node: Node) -> tuple[NodeStorageMetric, ...]:
        self._maybe_fail("get_node_storage", node.name)
        return self.node_storage.get(node.name, ())

    async def get_node_vm_disks(self, node: Node) -> dict[int, VmDiskUsage]:
        self._maybe_fail("get_node_vm_disks", node.name)
        return {
            vmid: usage for (n, vmid), usage in self.vm_disks.items() if n == node.name
        }

    async def probe_node_inventory(
        self,
        node: Node,
        *,
        pci_devices: tuple[str, ...] = (),
        desktop_display_pci: str | None = None,
        gpu_types: Mapping[str, GpuTypeDef] | None = None,
    ) -> NodeInventory:
        _ = (pci_devices, desktop_display_pci, gpu_types)
        self.calls.append(("probe_node_inventory", node.name, {}))
        self._maybe_fail("probe_node_inventory", node.name)
        if node.name in self.probed_inventories:
            return self.probed_inventories[node.name]
        return node.inventory or NodeInventory(cpu_cores=16, ram_gb=64, gpus=())


class FakeSmbGateway:
    """In-memory ``SmbGateway`` tracking enabled/disabled/deleted accounts."""

    def __init__(self) -> None:
        self.users: dict[str, SmbAccountCredentials] = {}
        self.disabled: set[str] = set()
        self.fail_methods: set[str] = set()

    async def ensure_user(self, username: str, uid: int) -> SmbAccountCredentials:
        if "ensure_user" in self.fail_methods:
            raise RuntimeError("SMB ensure_user failure")
        creds = SmbAccountCredentials(
            username=username, uid=uid, secret=f"smb-secret-{username}-{uid}"
        )
        self.users[username] = creds
        self.disabled.discard(username)
        return creds

    async def get_user_secret(self, username: str) -> str | None:
        creds = self.users.get(username)
        return creds.secret if creds else None

    async def disable_user(self, username: str) -> None:
        if "disable_user" in self.fail_methods:
            raise RuntimeError("SMB disable_user failure")
        self.disabled.add(username)

    async def enable_user(self, username: str) -> None:
        if "enable_user" in self.fail_methods:
            raise RuntimeError("SMB enable_user failure")
        self.disabled.discard(username)

    async def delete_user(self, username: str) -> None:
        if "delete_user" in self.fail_methods:
            raise RuntimeError("SMB delete_user failure")
        self.users.pop(username, None)
        self.disabled.discard(username)


class FakeTailscaleClient:
    """In-memory ``TailscaleClient`` tracking invitations and ACL sync snapshots."""

    def __init__(self) -> None:
        self.invites: list[TailscaleInvite] = []
        self.acl_syncs: list[dict[str, object]] = []
        self.existing_members: set[str] = set()
        self.pending_members: set[str] = set()
        self.strict_membership: bool = False
        self.member_checks: list[str] = []
        self.manual_invite_only: bool = False
        self._next_id = 1

    async def is_member(self, email: str) -> bool:
        cleaned = email.strip().lower()
        self.member_checks.append(cleaned)
        if self.strict_membership:
            return cleaned in self.existing_members
        return cleaned not in self.pending_members

    async def invite_user(self, email: str) -> TailscaleInvite:
        if email.strip().lower() in self.existing_members:
            inv = TailscaleInvite(
                id=f"ts-member-{self._next_id}",
                email=email,
                invite_url=None,
                accepted=True,
            )
        elif self.manual_invite_only:
            inv = TailscaleInvite(
                id="",
                email=email,
                invite_url=None,
                accepted=False,
                manual_invite_required=True,
            )
        else:
            inv = TailscaleInvite(
                id=f"ts-inv-{self._next_id}",
                email=email,
                invite_url=f"https://login.tailscale.com/invite/{self._next_id}",
                accepted=False,
            )
        self._next_id += 1
        self.invites.append(inv)
        return inv

    async def sync_acl(
        self,
        admin_emails: Sequence[str],
        user_vm_ips: Mapping[str, Sequence[str]],
        *,
        vm_subnet_cidr: str,
        infra_cidr: str,
    ) -> None:
        self.acl_syncs.append(
            {
                "admin_emails": list(admin_emails),
                "user_vm_ips": {k: list(v) for k, v in user_vm_ips.items()},
                "vm_subnet_cidr": vm_subnet_cidr,
                "infra_cidr": infra_cidr,
            }
        )


class FakeMetricsClient:
    """In-memory ``MetricsClient`` for Prometheus metrics, targets, alerts, storage."""

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self.node_metrics: dict[str, NodeHostMetrics] = {}
        self.vm_metrics: dict[str, VmMetrics] = {}
        self.synced_targets: list[tuple[list[str], list[str]]] = []
        self.synced_alerts: list[list[AlertRuleFile]] = []
        self.published_storage: list[list[NodeStorageMetric]] = []
        self.queried_targets: list[tuple[list[str], list[str]]] = []
        self.fail_query = False
        self.fail_publish_storage = False

    async def query_cluster_metrics(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> ClusterMetricsSnapshot:
        self.queried_targets.append(
            ([n.name for n in nodes], [v.name for v in running_vms])
        )
        if self.fail_query:
            raise ExternalServiceError("Prometheus unavailable")
        return ClusterMetricsSnapshot(
            collected_at=self._clock.now(),
            nodes={
                n.name: self.node_metrics[n.name]
                for n in nodes
                if n.name in self.node_metrics
            },
            vms={
                v.name: self.vm_metrics[v.name]
                for v in running_vms
                if v.name in self.vm_metrics
            },
        )

    async def sync_targets(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> None:
        self.synced_targets.append(
            ([n.name for n in nodes], [v.name for v in running_vms])
        )

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None:
        self.synced_alerts.append(list(alerts))

    async def publish_node_storage(self, metrics: Sequence[NodeStorageMetric]) -> None:
        if self.fail_publish_storage:
            raise RuntimeError("Storage publish failed")
        self.published_storage.append(list(metrics))


class FakeNodeProvisioner:
    """Controllable ``NodeProvisioner`` simulating onboarding and template rebuilds."""

    def __init__(self) -> None:
        self.inventories: dict[str, NodeInventory] = {}
        self.fail_at_step: str | None = None
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.wipe_calls: list[tuple[str, ExtraPoolName]] = []
        self.wipe_results: dict[tuple[str, ExtraPoolName], str] = {}
        self.fail_wipe_nodes: set[str] = set()
        self.rebuild_calls: list[tuple[str, dict[str, int], str]] = []
        self.cleanup_calls: list[tuple[str, dict[str, int]]] = []
        self.rebuild_outcomes: dict[str, TemplateRebuildOutcome] = {}
        self.cleanup_outcomes: dict[str, TemplateCleanupOutcome] = {}
        self.fail_rebuild_nodes: set[str] = set()
        self.fail_cleanup_nodes: set[str] = set()
        self.on_rebuild_hook: Callable[[Node], object] | None = None
        self._next_rotation_vmid = 9020

    async def onboard_node(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        flavors: Mapping[str, FlavorDef],
        *,
        on_step: Callable[[str], None] | None = None,
    ) -> NodeInventory:
        self.calls.append((node.name, node_def.pci_devices))
        for step in (
            "1_token",
            "2_storage",
            "3_vfio",
            "4_inventory",
            "5_firewall",
            "6_templates",
            "7_smoke",
        ):
            if on_step:
                on_step(step)
            if self.fail_at_step == step:
                raise RuntimeError(f"Simulated onboard failure at {step}")

        if node.name in self.inventories:
            return self.inventories[node.name]

        gpus: list[NodeGpuInfo] = []
        idx = 0
        for gt_name, count in sorted(node_def.gpus.items()):
            vram = gpu_types[gt_name].vram_gb if gt_name in gpu_types else 24
            for _ in range(count):
                pci = (
                    node_def.pci_devices[idx]
                    if idx < len(node_def.pci_devices)
                    else f"0000:{idx + 1:02x}:00.0"
                )
                gpus.append(
                    NodeGpuInfo(
                        gpu_id=f"gpu-{idx}",
                        gpu_type=gt_name,
                        pci_address=pci,
                        iommu_group=10 + idx,
                        vram_gb=vram,
                    )
                )
                idx += 1
        return NodeInventory(
            cpu_cores=32, ram_gb=128, gpus=tuple(gpus), iommu_isolated=True
        )

    async def rebuild_templates(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        *,
        active_vmids: Mapping[str, int],
        revision: str,
    ) -> TemplateRebuildOutcome:
        self.rebuild_calls.append((node.name, dict(active_vmids), revision))
        if self.on_rebuild_hook is not None:
            self.on_rebuild_hook(node)
        if node.name in self.fail_rebuild_nodes:
            raise RuntimeError(f"Simulated template rebuild failure on {node.name}")
        if node.name in self.rebuild_outcomes:
            return self.rebuild_outcomes[node.name]

        vendors = sorted(
            {gpu_types[gt].vendor for gt in node_def.gpus if gt in gpu_types}
        ) or ["nvidia"]
        new_vmids: dict[str, int] = {}
        built: list[BuiltTemplateInfo] = []
        for vendor in vendors:
            for image in ("default", "desktop"):
                vmid = self._next_rotation_vmid
                self._next_rotation_vmid += 1
                new_vmids[f"{image}:{vendor}"] = vmid
                built.append(
                    BuiltTemplateInfo(
                        vmid=vmid,
                        name=f"tpl-debian-{image}-{vendor}-rev",
                        image=image,
                        vendor=vendor,
                    )
                )
        return TemplateRebuildOutcome(
            revision=revision,
            active_vmids=new_vmids,
            built_templates=tuple(built),
        )

    async def cleanup_unused_templates(
        self,
        node: Node,
        *,
        active_vmids: Mapping[str, int],
    ) -> TemplateCleanupOutcome:
        self.cleanup_calls.append((node.name, dict(active_vmids)))
        if node.name in self.fail_cleanup_nodes:
            raise RuntimeError(f"Simulated template cleanup failure on {node.name}")
        return self.cleanup_outcomes.get(node.name, TemplateCleanupOutcome())

    async def wipe_extra_pool(
        self,
        node: Node,
        node_def: NodeDef,
        pool: ExtraPoolName,
    ) -> str:
        self.wipe_calls.append((node.name, pool))
        if node.name in self.fail_wipe_nodes:
            raise RuntimeError(f"Simulated wipe failure on {node.name}:{pool}")
        return self.wipe_results.get((node.name, pool), f"/dev/fake-{pool}")


class FakeNotifier:
    """In-memory ``Notifier`` recording deliveries and configurable DM-block rejections."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []
        self.blocked_dms: list[Notification] = []
        self.edited: list[tuple[str, str, DiscordMessage]] = []
        self.dm_allowed: dict[str, bool] = {}
        self.deleted_messages: set[str] = set()
        self.deleted: list[tuple[str, str]] = []
        self.unconfigured_channels: set[str] = set()
        self.channel_messages: dict[str, list[ChannelMessage]] = {}
        self._next_msg_id = 1

    async def send(self, notification: Notification) -> str | None:
        if notification.destination in self.unconfigured_channels:
            return None
        if notification.destination.startswith("dm:"):
            target_id = notification.destination.removeprefix("dm:")
            if not self.dm_allowed.get(target_id, True):
                self.blocked_dms.append(notification)
                return None
        self.sent.append(notification)
        msg_id = f"msg-{self._next_msg_id}"
        self._next_msg_id += 1
        if not notification.destination.startswith("dm:"):
            self.channel_messages.setdefault(notification.destination, []).append(
                ChannelMessage(message_id=msg_id, content=notification.message.content)
            )
        return msg_id

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        if message_id in self.deleted_messages:
            return False
        self.edited.append((channel, message_id, message))
        msgs = self.channel_messages.get(channel)
        if msgs is not None:
            for idx, existing in enumerate(msgs):
                if existing.message_id == message_id:
                    msgs[idx] = ChannelMessage(
                        message_id=message_id, content=message.content
                    )
                    break
        return True

    async def delete_message(self, channel: str, message_id: str) -> bool:
        if message_id in self.deleted_messages:
            return False
        self.deleted_messages.add(message_id)
        self.deleted.append((channel, message_id))
        msgs = self.channel_messages.get(channel)
        if msgs is not None:
            self.channel_messages[channel] = [
                m for m in msgs if m.message_id != message_id
            ]
        return True

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        if channel in self.unconfigured_channels:
            return None
        msgs = [
            m
            for m in self.channel_messages.get(channel, [])
            if m.message_id not in self.deleted_messages
        ]
        return tuple(msgs[:limit])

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
            if "1024" in b64:
                bits = 1024
            elif "2048" in b64:
                bits = 2048
            else:
                bits = 4096
        comment = " ".join(parts[2:]) if len(parts) >= 3 else None
        fp = f"SHA256:{b64[:16]}"
        return InspectedKey(
            algorithm=algo,
            bits=bits,
            base64_data=b64,
            comment=comment,
            fingerprint=fp,
        )


class FakeGitSource:
    """Controllable ``GitSource``."""

    def __init__(self, state: GitSyncState) -> None:
        self.state = state

    def fetch_and_check(self) -> GitSyncState:
        return self.state


class FakeBackupRunner:
    """In-memory ``BackupRunner`` counting executions."""

    def __init__(self) -> None:
        self.runs = 0
        self.next_result = BackupResult(local_ok=True, remote_ok=True)

    async def run_backup(self) -> BackupResult:
        self.runs += 1
        return self.next_result


class FakeSelfUpdater:
    """In-memory ``SelfUpdater`` recording calls and returning controllable results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.next_result: UpdateResult | None = None

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        active_nodes: Sequence[Node],
    ) -> UpdateResult:
        self.calls.append((commit_sha, [n.name for n in active_nodes]))
        if self.next_result is not None:
            return self.next_result
        return UpdateResult(updated=True, new_sha=commit_sha)


def make_inventory(
    gpu_counts: Mapping[str, int] | None = None,
    *,
    cpu_cores: int = 32,
    ram_gb: int = 128,
    iommu_isolated: bool = True,
    vram_map: Mapping[str, int] | None = None,
    desktop_display_gpu: NodeGpuInfo | None = None,
) -> NodeInventory:
    """Build a deterministic ``NodeInventory`` from ``{gpu_type: count}``."""
    counts = gpu_counts if gpu_counts is not None else {"rtx4090": 2}
    vrams = vram_map or {"rtx4090": 24, "rtx3090": 24, "radeon-pro": 48, "mi100": 32}
    gpus: list[NodeGpuInfo] = []
    idx = 0
    for gt, count in sorted(counts.items()):
        for _ in range(count):
            gpus.append(
                NodeGpuInfo(
                    gpu_id=f"gpu-{idx}",
                    gpu_type=gt,
                    pci_address=f"0000:{idx + 1:02x}:00.0",
                    iommu_group=10 + idx,
                    vram_gb=vrams.get(gt, 24),
                )
            )
            idx += 1
    return NodeInventory(
        cpu_cores=cpu_cores,
        ram_gb=ram_gb,
        gpus=tuple(gpus),
        pools={"local-zfs": {"used_bytes": 10 * 1024**3, "total_bytes": 200 * 1024**3}},
        iommu_isolated=iommu_isolated,
        desktop_display_gpu=desktop_display_gpu,
    )


def make_node(
    name: str = "gpu-01",
    *,
    ip: str = "192.168.250.21",
    mac: str | None = "aa:bb:cc:dd:ee:01",
    state: NodeState = "active",
    install_locked: bool = True,
    maintenance: bool = False,
    install_disk: str = "/dev/nvme0n1",
    gpus: dict[str, int] | None = None,
    extra_pools: dict[ExtraPoolName, ExtraPoolDef] | None = None,
    allow_flavors: tuple[str, ...] = (),
    pci_devices: tuple[str, ...] = (),
    power_limit_watts: Mapping[str, int] | None = None,
    desktop_display_pci: str | None = None,
    desktop_display_gpu: NodeGpuInfo | None = None,
    cpu_cores: int = 32,
    ram_gb: int = 128,
    iommu_isolated: bool = True,
    with_inventory: bool = True,
) -> Node:
    """Build a v2 ``Node`` record with populated inventory by default."""
    gpu_map = dict(gpus) if gpus is not None else {"rtx4090": 2}
    inv = (
        make_inventory(
            gpu_map,
            cpu_cores=cpu_cores,
            ram_gb=ram_gb,
            iommu_isolated=iommu_isolated,
            desktop_display_gpu=desktop_display_gpu,
        )
        if with_inventory and state in {"active", "retiring"}
        else None
    )
    return Node(
        name=name,
        ip=ip,
        mac=mac,
        state=state,
        install_locked=install_locked,
        maintenance=maintenance,
        onboard_step="completed" if state == "active" else None,
        inventory=inv,
        templates_rev="v2" if state == "active" else None,
        install_disk=install_disk,
        gpus=gpu_map,
        extra_pools=dict(extra_pools) if extra_pools else {},
        allow_flavors=allow_flavors,
        pci_devices=pci_devices,
        power_limit_watts=dict(power_limit_watts) if power_limit_watts else {},
        desktop_display_pci=desktop_display_pci,
    )


def sample_machines_config() -> MachinesConfig:
    """Build a representative v2 ``MachinesConfig`` with NVIDIA and heterogeneous AMD nodes."""
    gpu_types = {
        "rtx4090": GpuTypeDef(name="rtx4090", vendor="nvidia", vram_gb=24),
        "rtx3090": GpuTypeDef(name="rtx3090", vendor="nvidia", vram_gb=24),
        "radeon-pro": GpuTypeDef(name="radeon-pro", vendor="amd", vram_gb=48),
        "mi100": GpuTypeDef(name="mi100", vendor="amd", vram_gb=32),
    }
    flavors = {
        "4090-1": FlavorDef(
            name="4090-1", gpus={"rtx4090": 1}, vcpus=8, ram_gb=32, disk_gb=100
        ),
        "4090-2": FlavorDef(
            name="4090-2", gpus={"rtx4090": 2}, vcpus=16, ram_gb=64, disk_gb=200
        ),
        "3090-1": FlavorDef(
            name="3090-1", gpus={"rtx3090": 1}, vcpus=8, ram_gb=32, disk_gb=100
        ),
        "radeon-set": FlavorDef(
            name="radeon-set",
            gpus={"radeon-pro": 1, "mi100": 1},
            vcpus=16,
            ram_gb=64,
            disk_gb=200,
        ),
    }
    nodes = {
        "gpu-01": NodeDef(
            name="gpu-01",
            ip="192.168.250.21",
            mac="aa:bb:cc:dd:ee:01",
            install_disk="/dev/nvme0n1",
            gpus={"rtx4090": 2},
            extra_pools={
                "fast": ExtraPoolDef(
                    name="fast", device="/dev/nvme1n1", kind="zfs", vm_quota_gb=200
                ),
            },
        ),
        "gpu-02": NodeDef(
            name="gpu-02",
            ip="192.168.250.22",
            mac="aa:bb:cc:dd:ee:02",
            install_disk="/dev/nvme0n1",
            gpus={"rtx4090": 4},
        ),
        "amd-set": NodeDef(
            name="amd-set",
            ip="192.168.250.23",
            mac="aa:bb:cc:dd:ee:03",
            install_disk="/dev/sda",
            gpus={"radeon-pro": 1, "mi100": 1},
            allow_flavors=("radeon-set",),
        ),
    }
    return MachinesConfig(gpu_types=gpu_types, nodes=nodes, flavors=flavors)


def seed_machines_config(
    registry: Registry, cfg: MachinesConfig | None = None
) -> MachinesConfig:
    """Persist ``MachinesConfig`` JSON into ``registry`` ``bot_state``."""
    resolved = cfg or sample_machines_config()
    registry.set_bot_state(MACHINES_CONFIG_STATE_KEY, resolved.to_json())
    return resolved


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def registry() -> Iterator[SqliteRegistry]:
    reg = SqliteRegistry(":memory:")
    try:
        yield reg
    finally:
        reg.close()


@pytest.fixture
def hypervisor() -> FakeHypervisor:
    return FakeHypervisor()


@pytest.fixture
def smb() -> FakeSmbGateway:
    return FakeSmbGateway()


@pytest.fixture
def tailscale() -> FakeTailscaleClient:
    return FakeTailscaleClient()


@pytest.fixture
def metrics(clock: FakeClock) -> FakeMetricsClient:
    return FakeMetricsClient(clock)


@pytest.fixture
def provisioner() -> FakeNodeProvisioner:
    return FakeNodeProvisioner()


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


@pytest.fixture
def key_inspector() -> FakeKeyInspector:
    return FakeKeyInspector()


@pytest.fixture
def backup() -> FakeBackupRunner:
    return FakeBackupRunner()


@pytest.fixture
def self_updater() -> FakeSelfUpdater:
    return FakeSelfUpdater()


@pytest.fixture
def core_config() -> CoreConfig:
    return CoreConfig(
        admin_user="gop",
        tailnet="test.example.ts.net",
        user_guide_url="https://discord.com/channels/1/2/3",
        env_tag="[test]",
        admin_role_id="999",
        onboard_ssh_public_key="ssh-ed25519 AAAAC3OnboardKey onboard@gate",
        ml_gate_ip="192.168.250.2",
        http_install_port=8880,
        smb_ip="192.168.250.3",
        gateway_ip="192.168.250.1",
        vm_subnet_cidr="192.168.248.0/22",
        corp_subnet_cidr="192.168.100.0/23",
        vm_ip_range_start="192.168.249.1",
        vm_ip_range_end="192.168.249.254",
        host_reserved_ram_gb=4,
    )


@pytest.fixture
def machines_config() -> MachinesConfig:
    return sample_machines_config()


@pytest.fixture
def gpu_types(machines_config: MachinesConfig) -> dict[str, GpuTypeDef]:
    return machines_config.gpu_types


@pytest.fixture
def flavors(machines_config: MachinesConfig) -> dict[str, FlavorDef]:
    return machines_config.flavors
