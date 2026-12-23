"""Deterministic in-memory fakes and fixtures for ``tests/mlgate_core``."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest

from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    MachinesConfig,
    NodeDef,
)
from mlgate_core.render import render_dm_blocked_fallback
from mlgate_core.types import (
    UNSET,
    AlertRuleFile,
    AuditEvent,
    BackupResult,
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
    SettingRecord,
    SmbAccountCredentials,
    SshKey,
    StatusMessageRecord,
    TailscaleInvite,
    UnsetType,
    UpdateResult,
    User,
    Vm,
    VmDiskUsage,
    VmImage,
    VmMetrics,
    VmState,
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


class FakeRegistry:
    """In-memory ``Registry`` implementation mirroring v2 SQLite constraints."""

    def __init__(self) -> None:
        self._users: dict[int, User] = {}
        self._next_user_id = 1
        self._next_uid = 20000
        self._ssh_keys: dict[int, SshKey] = {}
        self._next_key_id = 1
        self._nodes: dict[str, Node] = {}
        self._vms: dict[int, Vm] = {}
        self._next_vm_id = 1
        self._settings: dict[tuple[str, str], SettingRecord] = {}
        self._events: list[AuditEvent] = []
        self._next_event_id = 1
        self._status_messages: dict[tuple[str, int], StatusMessageRecord] = {}
        self._bot_state: dict[str, str] = {}

    # Users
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
        self.ensure_uid_floor(uid + 1)
        return user

    def update_user_ts_email(self, user_id: int, ts_email: str) -> User:
        updated = replace(self._users[user_id], ts_email=ts_email)
        self._users[user_id] = updated
        return updated

    def update_user_admin(self, user_id: int, is_admin: bool) -> User:
        updated = replace(self._users[user_id], is_admin=is_admin)
        self._users[user_id] = updated
        return updated

    def schedule_user_deletion(self, user_id: int, delete_at: datetime) -> User:
        updated = replace(self._users[user_id], delete_at=delete_at)
        self._users[user_id] = updated
        return updated

    def restore_user(self, user_id: int) -> User:
        updated = replace(
            self._users[user_id], delete_at=None, deleted=False, deleted_at=None
        )
        self._users[user_id] = updated
        return updated

    def mark_user_deleted(self, user_id: int, deleted_at: datetime) -> User:
        updated = replace(self._users[user_id], deleted=True, deleted_at=deleted_at)
        self._users[user_id] = updated
        return updated

    # SSH keys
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

    # Nodes
    def get_node(self, name: str) -> Node | None:
        return self._nodes.get(name)

    def get_node_by_mac(self, mac: str) -> Node | None:
        cleaned = mac.strip().lower()
        for node in self._nodes.values():
            if node.mac and node.mac.lower() == cleaned:
                return node
        return None

    def list_nodes(self, *, states: frozenset[NodeState] | None = None) -> list[Node]:
        items = list(self._nodes.values())
        if states is not None:
            items = [n for n in items if n.state in states]
        return sorted(items, key=lambda n: n.name)

    def upsert_node(self, node: Node) -> Node:
        self._nodes[node.name] = node
        return node

    def update_node_state(
        self,
        name: str,
        state: NodeState,
        *,
        onboard_step: str | None = None,
    ) -> Node:
        n = self._nodes[name]
        updated = replace(
            n,
            state=state,
            onboard_step=onboard_step,
        )
        self._nodes[name] = updated
        return updated

    def set_node_install_locked(self, name: str, locked: bool) -> Node:
        updated = replace(self._nodes[name], install_locked=locked)
        self._nodes[name] = updated
        return updated

    def set_node_maintenance(self, name: str, maintenance: bool) -> Node:
        updated = replace(self._nodes[name], maintenance=maintenance)
        self._nodes[name] = updated
        return updated

    def update_node_inventory(self, name: str, inventory: NodeInventory) -> Node:
        updated = replace(self._nodes[name], inventory=inventory)
        self._nodes[name] = updated
        return updated

    def update_node_templates_rev(self, name: str, templates_rev: str) -> Node:
        updated = replace(self._nodes[name], templates_rev=templates_rev)
        self._nodes[name] = updated
        return updated

    def atomic_lock_node_for_install(
        self, mac: str
    ) -> tuple[Literal["ok", "locked", "unknown"], Node | None]:
        node = self.get_node_by_mac(mac)
        if node is None:
            return "unknown", None
        if node.install_locked:
            return "locked", node
        updated = replace(node, install_locked=True, state="installing")
        self._nodes[node.name] = updated
        return "ok", updated

    # VMs
    def get_vm_by_id(self, vm_id: int) -> Vm | None:
        return self._vms.get(vm_id)

    def get_vm_by_name(self, name: str) -> Vm | None:
        for vm in self._vms.values():
            if vm.name == name and vm.state != "destroyed":
                return vm
        return None

    def list_vms(
        self,
        *,
        user_id: int | None = None,
        node: str | None = None,
        states: frozenset[VmState] | None = None,
        include_destroyed: bool = False,
    ) -> list[Vm]:
        items = list(self._vms.values())
        if not include_destroyed:
            items = [v for v in items if v.state != "destroyed"]
        if user_id is not None:
            items = [v for v in items if v.user_id == user_id]
        if node is not None:
            items = [v for v in items if v.node == node]
        if states is not None:
            items = [v for v in items if v.state in states]
        return sorted(items, key=lambda v: v.id)

    def list_live_vm_ips(self) -> set[str]:
        return {v.ip for v in self._vms.values() if v.state != "destroyed"}

    def list_live_vmids(self, node: str) -> set[int]:
        return {
            v.vmid
            for v in self._vms.values()
            if v.state != "destroyed" and v.node == node and v.vmid is not None
        }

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
    ) -> Vm:
        vm = Vm(
            id=self._next_vm_id,
            name=name,
            user_id=user_id,
            node=node,
            vmid=vmid,
            ip=ip,
            flavor=flavor,
            image=image,
            state=state,
            assigned_gpus=assigned_gpus,
            requested_duration_s=requested_duration_s,
            queued_at=queued_at,
            started_at=started_at,
            expires_at=expires_at,
            expiring_notified=False,
            created_at=created_at,
            destroyed_at=None,
            needs_identity_regen=needs_identity_regen,
        )
        self._vms[vm.id] = vm
        self._next_vm_id += 1
        return vm

    def update_vm(
        self,
        vm_id: int,
        *,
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
    ) -> Vm:
        vm = self._vms[vm_id]
        updated = Vm(
            id=vm.id,
            name=vm.name,
            user_id=vm.user_id,
            node=vm.node if isinstance(node, UnsetType) else node,
            vmid=vm.vmid if isinstance(vmid, UnsetType) else vmid,
            ip=vm.ip,
            flavor=vm.flavor if isinstance(flavor, UnsetType) else flavor,
            image=vm.image,
            state=vm.state if isinstance(state, UnsetType) else state,
            assigned_gpus=(
                vm.assigned_gpus
                if isinstance(assigned_gpus, UnsetType)
                else assigned_gpus
            ),
            requested_duration_s=(
                vm.requested_duration_s
                if isinstance(requested_duration_s, UnsetType)
                else requested_duration_s
            ),
            queued_at=vm.queued_at if isinstance(queued_at, UnsetType) else queued_at,
            started_at=(
                vm.started_at if isinstance(started_at, UnsetType) else started_at
            ),
            expires_at=(
                vm.expires_at if isinstance(expires_at, UnsetType) else expires_at
            ),
            expiring_notified=(
                vm.expiring_notified
                if isinstance(expiring_notified, UnsetType)
                else expiring_notified
            ),
            created_at=vm.created_at,
            destroyed_at=(
                vm.destroyed_at if isinstance(destroyed_at, UnsetType) else destroyed_at
            ),
            needs_identity_regen=(
                vm.needs_identity_regen
                if isinstance(needs_identity_regen, UnsetType)
                else needs_identity_regen
            ),
        )
        self._vms[vm_id] = updated
        return updated

    def delete_vm_record(self, vm_id: int) -> None:
        self._vms.pop(vm_id, None)

    # Settings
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
    ) -> AuditEvent:
        ev = AuditEvent(
            id=self._next_event_id,
            at=at,
            kind=kind,
            user_id=user_id,
            vm_id=vm_id,
            node=node,
            payload=payload,
        )
        self._events.append(ev)
        self._next_event_id += 1
        return ev

    def list_events(self, *, limit: int = 100) -> list[AuditEvent]:
        return list(reversed(self._events))[:limit]

    # Status messages & bot state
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


class FakeHypervisor:
    """In-memory ``Hypervisor`` recording calls and simulating Proxmox VMs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.vms: dict[tuple[str, int], dict[str, object]] = {}
        self.vm_statuses: dict[
            tuple[str, int], Literal["running", "stopped", "missing"]
        ] = {}
        self.node_storage: dict[str, tuple[NodeStorageMetric, ...]] = {}
        self.vm_disks: dict[tuple[str, int], VmDiskUsage] = {}
        self.probed_inventories: dict[str, NodeInventory] = {}
        self.power_limit_results: dict[tuple[str, int], GpuPowerLimitCheckResult] = {}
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
                    "image": image,
                    "ip_cidr": ip_cidr,
                    "gateway": gateway,
                    "username": username,
                    "ssh_keys": list(ssh_keys),
                    "assigned_gpus": [g.gpu_id for g in assigned_gpus],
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
        self.vm_statuses[(node.name, vmid)] = "running"

    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
    ) -> None:
        self.calls.append(
            (
                "start_vm",
                node.name,
                {
                    "vmid": vmid,
                    "flavor": flavor.name,
                    "assigned_gpus": [g.gpu_id for g in assigned_gpus],
                },
            )
        )
        self._maybe_fail("start_vm", node.name, vmid)
        entry = self.vms.setdefault((node.name, vmid), {})
        entry["flavor"] = flavor.name
        entry["gpus"] = [g.gpu_id for g in assigned_gpus]
        self.vm_statuses[(node.name, vmid)] = "running"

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
        self.vm_statuses[(node.name, new_vmid)] = "stopped"

    async def destroy_vm(self, node: Node, *, vmid: int) -> None:
        self.calls.append(("destroy_vm", node.name, {"vmid": vmid}))
        self._maybe_fail("destroy_vm", node.name, vmid)
        self.vms.pop((node.name, vmid), None)
        self.vm_statuses.pop((node.name, vmid), None)

    async def get_vm_status(
        self, node: Node, *, vmid: int
    ) -> Literal["running", "stopped", "missing"]:
        self._maybe_fail("get_vm_status", node.name, vmid)
        return self.vm_statuses.get((node.name, vmid), "missing")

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
    ) -> DesktopCredentials:
        self.calls.append(
            ("setup_desktop", node.name, {"vmid": vmid, "username": username})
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
            password=f"pw-{username}-{vmid}",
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
    ) -> NodeInventory:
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
        self.manual_invite_only: bool = False
        self._next_id = 1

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
        self.fail_publish_storage = False

    async def query_cluster_metrics(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> ClusterMetricsSnapshot:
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
    """Controllable ``NodeProvisioner`` simulating onboarding steps and inventory."""

    def __init__(self) -> None:
        self.inventories: dict[str, NodeInventory] = {}
        self.fail_at_step: str | None = None
        self.calls: list[tuple[str, tuple[str, ...]]] = []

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


class FakeNotifier:
    """In-memory ``Notifier`` with configurable DM-block simulation and `#ml-general` fallback."""

    def __init__(self) -> None:
        self.sent: list[Notification] = []
        self.edited: list[tuple[str, str, DiscordMessage]] = []
        self.dm_allowed: dict[str, bool] = {}
        self.deleted_messages: set[str] = set()
        self.deleted: list[tuple[str, str]] = []
        self.unconfigured_channels: set[str] = set()
        self._next_msg_id = 1

    async def send(self, notification: Notification) -> str | None:
        if notification.destination in self.unconfigured_channels:
            return None
        if notification.destination.startswith("dm:"):
            target_id = notification.destination.removeprefix("dm:")
            if not self.dm_allowed.get(target_id, True):
                if notification.fallback_on_dm_block:
                    fallback_id = notification.fallback_discord_id or target_id
                    self.sent.append(
                        Notification(
                            destination="channel:general",
                            kind="dm_blocked_fallback",
                            message=render_dm_blocked_fallback(fallback_id),
                            target_user_discord_id=fallback_id,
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

    async def delete_message(self, channel: str, message_id: str) -> bool:
        if message_id in self.deleted_messages:
            return False
        self.deleted_messages.add(message_id)
        self.deleted.append((channel, message_id))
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
    registry: FakeRegistry, cfg: MachinesConfig | None = None
) -> MachinesConfig:
    """Persist ``MachinesConfig`` JSON into ``registry`` ``bot_state``."""
    resolved = cfg or sample_machines_config()
    registry.set_bot_state(MACHINES_CONFIG_STATE_KEY, resolved.to_json())
    return resolved


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def registry() -> FakeRegistry:
    return FakeRegistry()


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


@pytest.fixture
def nodes() -> dict[str, Node]:
    return {
        "gpu-01": make_node(
            "gpu-01",
            ip="192.168.250.21",
            mac="aa:bb:cc:dd:ee:01",
            gpus={"rtx4090": 2},
            extra_pools={
                "fast": ExtraPoolDef(
                    name="fast", device="/dev/nvme1n1", kind="zfs", vm_quota_gb=200
                )
            },
        ),
        "gpu-02": make_node(
            "gpu-02",
            ip="192.168.250.22",
            mac="aa:bb:cc:dd:ee:02",
            gpus={"rtx4090": 4},
            cpu_cores=64,
            ram_gb=256,
        ),
        "amd-set": make_node(
            "amd-set",
            ip="192.168.250.23",
            mac="aa:bb:cc:dd:ee:03",
            install_disk="/dev/sda",
            gpus={"radeon-pro": 1, "mi100": 1},
            allow_flavors=("radeon-set",),
        ),
    }
