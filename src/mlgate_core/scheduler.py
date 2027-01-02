"""Pure Best-Fit GPU scheduler, strict FIFO queue planner, and Proxmox helpers."""

import ipaddress
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from mlgate_core.errors import StateError, ValidationError
from mlgate_core.machines import (
    FlavorDef,
    GpuTypeDef,
    normalize_pci_address,
    resolve_effective_flavor,
)
from mlgate_core.types import CoreConfig, Node, NodeGpuInfo, SettingRecord, Vm, VmImage
from mlgate_core.validation import resolve_setting

_MIN_VMID = 100
_MAX_VMID = 8999
LAST_1H_RUN_AT_KEY = "last_1h_run_at"
COMPUTE_RESOURCE_BLOCK_KEY = "*"


@dataclass(frozen=True, slots=True)
class QueueDispatchAction:
    """Single queued VM scheduled for immediate provisioning or startup."""

    vm: Vm
    kind: Literal["create", "start"]
    node: Node
    assigned_gpus: tuple[NodeGpuInfo, ...]


@dataclass(frozen=True, slots=True)
class VmPassthroughPlan:
    """Ordered PCI passthrough devices and optional desktop display GPU index."""

    gpus: tuple[NodeGpuInfo, ...]
    display_gpu_index: int | None = None


def _safe_norm_pci(addr: str) -> str:
    try:
        return normalize_pci_address(addr)
    except ValidationError:
        return addr.strip().lower()


def _auxiliary_desktop_display_gpu(node: Node) -> NodeGpuInfo | None:
    """Return ``node``'s auxiliary desktop display GPU when separate from compute GPUs."""
    if not node.desktop_display_pci:
        return None
    inv = node.inventory
    if inv is None or inv.desktop_display_gpu is None:
        return None
    configured_pci = _safe_norm_pci(node.desktop_display_pci)
    display_pci = _safe_norm_pci(inv.desktop_display_gpu.pci_address)
    if display_pci != configured_pci:
        return None
    if any(_safe_norm_pci(g.pci_address) == display_pci for g in inv.gpus):
        return None
    return inv.desktop_display_gpu


def plan_vm_passthrough_gpus(
    node: Node,
    assigned_gpus: Sequence[NodeGpuInfo],
    image: VmImage,
) -> VmPassthroughPlan:
    """Order passthrough GPUs so compute GPUs come first and display GPU sits last."""
    base = tuple(assigned_gpus)
    if not node.desktop_display_pci:
        return VmPassthroughPlan(gpus=base, display_gpu_index=None)

    display_pci = _safe_norm_pci(node.desktop_display_pci)
    matching = [g for g in base if _safe_norm_pci(g.pci_address) == display_pci]
    if matching:
        non_display = [g for g in base if _safe_norm_pci(g.pci_address) != display_pci]
        ordered = tuple([*non_display, *matching])
        return VmPassthroughPlan(
            gpus=ordered,
            display_gpu_index=len(ordered) - 1 if image == "desktop" else None,
        )

    aux_gpu = _auxiliary_desktop_display_gpu(node)
    if image == "desktop" and aux_gpu is not None:
        ordered = (*base, aux_gpu)
        return VmPassthroughPlan(gpus=ordered, display_gpu_index=len(ordered) - 1)

    return VmPassthroughPlan(gpus=base, display_gpu_index=None)


def allocate_vm_ip(
    used_ips: AbstractSet[str],
    *,
    range_start: str,
    range_end: str,
) -> str:
    """Allocate lowest free IPv4 in ``[range_start, range_end]`` skipping ``.0``/``.255``."""
    try:
        start_addr = ipaddress.IPv4Address(range_start)
        end_addr = ipaddress.IPv4Address(range_end)
    except ipaddress.AddressValueError as exc:
        raise ValidationError(f"VM IP レンジ指定が不正です: {exc}") from exc

    start_int = int(start_addr)
    end_int = int(end_addr)
    if start_int > end_int:
        raise ValidationError("VM IP レンジの開始が終了より大きいです")

    for ip_int in range(start_int, end_int + 1):
        last_octet = ip_int & 0xFF
        if last_octet in {0, 255}:
            continue
        candidate = str(ipaddress.IPv4Address(ip_int))
        if candidate not in used_ips:
            return candidate

    raise StateError("割り当て可能な VM 用 IP アドレスが不足しています")


def allocate_vmid(used_vmids: AbstractSet[int]) -> int:
    """Allocate lowest free Proxmox VMID in ``100..8999``."""
    for vmid in range(_MIN_VMID, _MAX_VMID + 1):
        if vmid not in used_vmids:
            return vmid
    raise StateError("割り当て可能な VMID（100〜8999）が不足しています")


def vm_effective_flavor(
    vm: Vm,
    flavors: Mapping[str, FlavorDef],
) -> FlavorDef | None:
    """Return ``vm``'s effective ``FlavorDef`` with custom ``vcpus`` / ``ram_gb`` applied."""
    base = flavors.get(vm.flavor)
    if base is None:
        return None
    return resolve_effective_flavor(base, vcpus=vm.vcpus, ram_gb=vm.ram_gb)


def node_within_resource_limits(
    settings: Sequence[SettingRecord],
    *,
    node: str | None,
    flavor: FlavorDef,
) -> bool:
    """Return True if ``flavor`` fits within configured ``vm.max_vcpus`` / ``vm.max_ram_gb``."""
    if not settings:
        return True
    max_vcpus_raw, _ = resolve_setting(
        "vm.max_vcpus", settings, node=node, flavor=flavor.name
    )
    max_ram_raw, _ = resolve_setting(
        "vm.max_ram_gb", settings, node=node, flavor=flavor.name
    )
    max_vcpus = int(max_vcpus_raw)
    max_ram_gb = int(max_ram_raw)
    if max_vcpus > 0 and flavor.vcpus > max_vcpus:
        return False
    if max_ram_gb > 0 and flavor.ram_gb > max_ram_gb:
        return False
    return True


def node_allocatable_limits(
    node: Node,
    settings: Sequence[SettingRecord] = (),
    *,
    flavor: str | None = None,
    host_reserved_ram_gb: int = 4,
) -> tuple[int, int]:
    """Return single-VM allocatable ``(max_vcpus, max_ram_gb)`` on ``node``.

    Subtracts ``host_reserved_ram_gb`` from physical RAM and clamps against any
    configured ``vm.max_vcpus`` / ``vm.max_ram_gb`` settings for ``(node, flavor)``.
    Returns ``(0, 0)`` when ``node.inventory`` is not yet known.
    """
    inv = node.inventory
    if inv is None:
        return 0, 0
    max_vcpus = max(0, inv.cpu_cores)
    max_ram_gb = max(0, inv.ram_gb - host_reserved_ram_gb)
    if settings:
        cfg_vcpus = int(
            resolve_setting("vm.max_vcpus", settings, node=node.name, flavor=flavor)[0]
        )
        cfg_ram_gb = int(
            resolve_setting("vm.max_ram_gb", settings, node=node.name, flavor=flavor)[0]
        )
        if cfg_vcpus > 0:
            max_vcpus = min(max_vcpus, cfg_vcpus)
        if cfg_ram_gb > 0:
            max_ram_gb = min(max_ram_gb, cfg_ram_gb)
    return max_vcpus, max_ram_gb


def node_free_allocatable_resources(
    node: Node,
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    settings: Sequence[SettingRecord] = (),
    *,
    flavor: str | None = None,
    host_reserved_ram_gb: int = 4,
) -> tuple[int, int]:
    """Return currently free single-VM allocatable ``(free_vcpus, free_ram_gb)`` on ``node``."""
    inv = node.inventory
    if inv is None:
        return 0, 0
    used_vcpus, used_ram_gb, _ = _used_node_resources(node.name, running_vms, flavors)
    free_vcpus = max(0, inv.cpu_cores - used_vcpus)
    free_ram_gb = max(0, inv.ram_gb - host_reserved_ram_gb - used_ram_gb)
    max_vcpus, max_ram_gb = node_allocatable_limits(
        node, settings, flavor=flavor, host_reserved_ram_gb=host_reserved_ram_gb
    )
    return min(free_vcpus, max_vcpus), min(free_ram_gb, max_ram_gb)


def flavor_max_allocatable_resources(
    flavor: FlavorDef,
    nodes: Sequence[Node],
    settings: Sequence[SettingRecord] = (),
    *,
    host_reserved_ram_gb: int = 4,
) -> tuple[int, int] | None:
    """Return cluster-wide maximum single-VM ``(max_vcpus, max_ram_gb)`` for ``flavor``."""
    best_vcpus = 0
    best_ram_gb = 0
    matched = False
    for node in nodes:
        if node.state in {"retired", "retiring"}:
            continue
        if node.allow_flavors and flavor.name not in node.allow_flavors:
            continue
        inv = node.inventory
        if inv is None or not inv.iommu_isolated:
            continue
        gpu_counts = Counter(g.gpu_type for g in inv.gpus)
        if not all(gpu_counts.get(gt, 0) >= cnt for gt, cnt in flavor.gpus.items()):
            continue
        mv, mr = node_allocatable_limits(
            node,
            settings,
            flavor=flavor.name,
            host_reserved_ram_gb=host_reserved_ram_gb,
        )
        if mv <= 0 or mr <= 0:
            continue
        matched = True
        best_vcpus = max(best_vcpus, mv)
        best_ram_gb = max(best_ram_gb, mr)
    return (best_vcpus, best_ram_gb) if matched else None


def is_node_blocked_for_flavor(
    node_name: str,
    flavor: FlavorDef,
    blocked_pairs: AbstractSet[tuple[str, str]],
) -> bool:
    """Return True if ``node_name`` is queue-blocked for ``flavor``'s compute or GPUs."""
    if (node_name, COMPUTE_RESOURCE_BLOCK_KEY) in blocked_pairs:
        return True
    return any((node_name, gt) in blocked_pairs for gt in flavor.gpus)


def _used_node_resources(
    node_name: str,
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
) -> tuple[int, int, set[str]]:
    used_vcpus = 0
    used_ram_gb = 0
    used_gpu_ids: set[str] = set()
    for vm in running_vms:
        if vm.state != "running" or vm.node != node_name:
            continue
        flavor = vm_effective_flavor(vm, flavors)
        if flavor is not None:
            used_vcpus += flavor.vcpus
            used_ram_gb += flavor.ram_gb
        if vm.assigned_gpus:
            used_gpu_ids.update(vm.assigned_gpus)
    return used_vcpus, used_ram_gb, used_gpu_ids


def _node_has_free_gpus(
    node: Node,
    flavor: FlavorDef,
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
) -> bool:
    inv = node.inventory
    if inv is None:
        return False
    _, _, used_gpu_ids = _used_node_resources(node.name, running_vms, flavors)
    free_counts = Counter(g.gpu_type for g in inv.gpus if g.gpu_id not in used_gpu_ids)
    return all(free_counts.get(gt, 0) >= need for gt, need in flavor.gpus.items())


def node_can_ever_host_flavor(
    node: Node,
    flavor: FlavorDef,
    *,
    host_reserved_ram_gb: int = 4,
) -> bool:
    """Return True if an active non-maintenance node can host ``flavor`` when empty."""
    if node.state != "active" or node.maintenance:
        return False
    if node.allow_flavors and flavor.name not in node.allow_flavors:
        return False
    inv = node.inventory
    if inv is None or not inv.iommu_isolated:
        return False
    if inv.cpu_cores < flavor.vcpus:
        return False
    if (inv.ram_gb - host_reserved_ram_gb) < flavor.ram_gb:
        return False
    gpu_counts = Counter(g.gpu_type for g in inv.gpus)
    for gpu_type, needed in flavor.gpus.items():
        if gpu_counts.get(gpu_type, 0) < needed:
            return False
    return True


def select_gpu_slice(
    node: Node,
    flavor: FlavorDef,
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    *,
    host_reserved_ram_gb: int = 4,
    image: VmImage = "default",
) -> tuple[NodeGpuInfo, ...] | None:
    """Select an unallocated GPU slice and compute fit on ``node`` for ``flavor``."""
    if node.state != "active" or node.maintenance:
        return None
    if node.allow_flavors and flavor.name not in node.allow_flavors:
        return None
    inv = node.inventory
    if inv is None or not inv.iommu_isolated:
        return None

    if image == "desktop" and _auxiliary_desktop_display_gpu(node) is not None:
        if any(
            vm.state == "running" and vm.node == node.name and vm.image == "desktop"
            for vm in running_vms
        ):
            return None

    used_vcpus, used_ram_gb, used_gpu_ids = _used_node_resources(
        node.name, running_vms, flavors
    )
    if (inv.cpu_cores - used_vcpus) < flavor.vcpus:
        return None
    if (inv.ram_gb - host_reserved_ram_gb - used_ram_gb) < flavor.ram_gb:
        return None

    selected: list[NodeGpuInfo] = []
    for gpu_type in sorted(flavor.gpus):
        needed = flavor.gpus[gpu_type]
        candidates = sorted(
            (
                g
                for g in inv.gpus
                if g.gpu_type == gpu_type and g.gpu_id not in used_gpu_ids
            ),
            key=lambda g: g.gpu_id,
        )
        if len(candidates) < needed:
            return None
        chosen = candidates[:needed]
        selected.extend(chosen)
        used_gpu_ids.update(g.gpu_id for g in chosen)

    return tuple(selected)


def select_best_fit_node(
    nodes: Sequence[Node],
    flavor: FlavorDef,
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    *,
    host_reserved_ram_gb: int = 4,
    blocked_pairs: AbstractSet[tuple[str, str]] = frozenset(),
    image: VmImage = "default",
) -> tuple[Node, tuple[NodeGpuInfo, ...]] | None:
    """Choose the Best-Fit active node with fewest remaining GPUs and compute after placement."""
    best_score: tuple[int, int, int, int, str] | None = None
    best_result: tuple[Node, tuple[NodeGpuInfo, ...]] | None = None

    for node in nodes:
        if is_node_blocked_for_flavor(node.name, flavor, blocked_pairs):
            continue
        gpu_slice = select_gpu_slice(
            node,
            flavor,
            running_vms,
            flavors,
            host_reserved_ram_gb=host_reserved_ram_gb,
            image=image,
        )
        if gpu_slice is None or node.inventory is None:
            continue

        used_vcpus, used_ram_gb, used_gpu_ids = _used_node_resources(
            node.name, running_vms, flavors
        )
        chosen_ids = {g.gpu_id for g in gpu_slice}
        remaining = [
            g
            for g in node.inventory.gpus
            if g.gpu_id not in used_gpu_ids and g.gpu_id not in chosen_ids
        ]
        remaining_requested = sum(1 for g in remaining if g.gpu_type in flavor.gpus)
        remaining_vcpus = node.inventory.cpu_cores - used_vcpus - flavor.vcpus
        remaining_ram_gb = (
            node.inventory.ram_gb - host_reserved_ram_gb - used_ram_gb - flavor.ram_gb
        )
        score = (
            remaining_requested,
            len(remaining),
            remaining_vcpus,
            remaining_ram_gb,
            node.name,
        )
        if best_score is None or score < best_score:
            best_score = score
            best_result = (node, gpu_slice)

    return best_result


def _mark_node_blocked(
    blocked: set[tuple[str, str]],
    node: Node,
    flavor: FlavorDef,
    virtual_running: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
) -> None:
    if not flavor.gpus:
        blocked.add((node.name, COMPUTE_RESOURCE_BLOCK_KEY))
        return
    for gt in flavor.gpus:
        blocked.add((node.name, gt))
    if _node_has_free_gpus(node, flavor, virtual_running, flavors):
        blocked.add((node.name, COMPUTE_RESOURCE_BLOCK_KEY))


def _evaluate_queue(
    queued_vms: Sequence[Vm],
    nodes: Sequence[Node],
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    *,
    host_reserved_ram_gb: int = 4,
    settings: Sequence[SettingRecord] = (),
) -> tuple[list[QueueDispatchAction], set[tuple[str, str]]]:
    virtual_running: list[Vm] = [vm for vm in running_vms if vm.state == "running"]
    blocked: set[tuple[str, str]] = set()
    actions: list[QueueDispatchAction] = []
    nodes_by_name = {n.name: n for n in nodes}

    ordered_queue = sorted(
        (vm for vm in queued_vms if vm.state in {"create_queued", "start_queued"}),
        key=lambda vm: (vm.queued_at or vm.created_at, vm.id),
    )

    for vm in ordered_queue:
        flavor = vm_effective_flavor(vm, flavors)
        if flavor is None:
            continue

        if vm.state == "start_queued":
            if vm.node is None:
                continue
            node = nodes_by_name.get(vm.node)
            if node is None:
                if not flavor.gpus:
                    blocked.add((vm.node, COMPUTE_RESOURCE_BLOCK_KEY))
                else:
                    for gt in flavor.gpus:
                        blocked.add((vm.node, gt))
                continue
            if not node_within_resource_limits(settings, node=node.name, flavor=flavor):
                continue

            is_blocked = is_node_blocked_for_flavor(node.name, flavor, blocked)
            gpu_slice = (
                None
                if is_blocked
                else select_gpu_slice(
                    node,
                    flavor,
                    virtual_running,
                    flavors,
                    host_reserved_ram_gb=host_reserved_ram_gb,
                    image=vm.image,
                )
            )
            if gpu_slice is not None:
                actions.append(
                    QueueDispatchAction(
                        vm=vm,
                        kind="start",
                        node=node,
                        assigned_gpus=gpu_slice,
                    )
                )
                virtual_running.append(
                    replace(
                        vm,
                        state="running",
                        node=node.name,
                        assigned_gpus=tuple(g.gpu_id for g in gpu_slice),
                    )
                )
            else:
                _mark_node_blocked(blocked, node, flavor, virtual_running, flavors)
        else:
            if vm.requested_node is not None:
                pinned_node = nodes_by_name.get(vm.requested_node)
                if pinned_node is None:
                    continue
                if not node_within_resource_limits(
                    settings, node=pinned_node.name, flavor=flavor
                ):
                    continue
                candidates = (
                    [pinned_node]
                    if node_can_ever_host_flavor(
                        pinned_node, flavor, host_reserved_ram_gb=host_reserved_ram_gb
                    )
                    else []
                )
            else:
                candidates = [
                    n
                    for n in nodes
                    if node_can_ever_host_flavor(
                        n, flavor, host_reserved_ram_gb=host_reserved_ram_gb
                    )
                    and node_within_resource_limits(
                        settings, node=n.name, flavor=flavor
                    )
                ]
            best = select_best_fit_node(
                candidates,
                flavor,
                virtual_running,
                flavors,
                host_reserved_ram_gb=host_reserved_ram_gb,
                blocked_pairs=blocked,
                image=vm.image,
            )
            if best is not None:
                best_node, best_slice = best
                actions.append(
                    QueueDispatchAction(
                        vm=vm,
                        kind="create",
                        node=best_node,
                        assigned_gpus=best_slice,
                    )
                )
                virtual_running.append(
                    replace(
                        vm,
                        state="running",
                        node=best_node.name,
                        assigned_gpus=tuple(g.gpu_id for g in best_slice),
                    )
                )
            else:
                for cand in candidates:
                    _mark_node_blocked(blocked, cand, flavor, virtual_running, flavors)

    return actions, blocked


def compute_blocked_gpu_pairs(
    queued_vms: Sequence[Vm],
    nodes: Sequence[Node],
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    *,
    host_reserved_ram_gb: int = 4,
    settings: Sequence[SettingRecord] = (),
) -> set[tuple[str, str]]:
    """Return ``(node_name, gpu_type)`` pairs currently blocked by waiting queue items."""
    _, blocked = _evaluate_queue(
        queued_vms,
        nodes,
        running_vms,
        flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
        settings=settings,
    )
    return blocked


def plan_queue_dispatch(
    queued_vms: Sequence[Vm],
    nodes: Sequence[Node],
    running_vms: Sequence[Vm],
    flavors: Mapping[str, FlavorDef],
    *,
    host_reserved_ram_gb: int = 4,
    settings: Sequence[SettingRecord] = (),
) -> list[QueueDispatchAction]:
    """Plan strict FIFO queue dispatch actions with anti-starvation GPU blocking."""
    actions, _ = _evaluate_queue(
        queued_vms,
        nodes,
        running_vms,
        flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
        settings=settings,
    )
    return actions


def template_slot_key(image: VmImage, vendor: str) -> str:
    """Return canonical slot key ``'<image>:<vendor>'`` for active template VMID maps."""
    return f"{image}:{vendor}"


def resolve_template_vmid(
    image: VmImage,
    flavor: FlavorDef,
    gpu_types: Mapping[str, GpuTypeDef],
    *,
    active_vmids: Mapping[str, int] | None = None,
    node_gpus: Mapping[str, int] | None = None,
) -> int:
    """Resolve active Proxmox template VMID for ``(image, flavor)``.

    For CPU-only flavors (``flavor.gpus == {}``), reuses the target node's
    GPU-vendor template (or an active rotated template) so no separate CPU
    template image is required and the VM can later switch to GPU flavors on
    the same node seamlessly.
    """
    vendors: set[str] = set()
    for gt in flavor.gpus:
        gdef = gpu_types.get(gt)
        if gdef is None:
            raise ValidationError(f"未定義の GPU 種別 '{gt}' です")
        vendors.add(gdef.vendor)

    if not vendors:
        node_vendors: set[str] = set()
        if node_gpus:
            for gt, cnt in node_gpus.items():
                if cnt <= 0:
                    continue
                gdef = gpu_types.get(gt)
                if gdef is not None:
                    node_vendors.add(gdef.vendor)
        if "nvidia" in node_vendors:
            vendor = "nvidia"
        elif "amd" in node_vendors:
            vendor = "amd"
        elif active_vmids is not None:
            if template_slot_key(image, "nvidia") in active_vmids:
                vendor = "nvidia"
            elif template_slot_key(image, "amd") in active_vmids:
                vendor = "amd"
            else:
                vendor = "nvidia"
        else:
            vendor = "nvidia"
    elif len(vendors) != 1:
        raise ValidationError(
            f"Flavor '{flavor.name}' に複数ベンダーの GPU が混在しています"
        )
    else:
        vendor = next(iter(vendors))

    if active_vmids is not None:
        override = active_vmids.get(template_slot_key(image, vendor))
        if override is not None:
            return override
    if image == "default":
        return 9001 if vendor == "nvidia" else 9011
    return 9002 if vendor == "nvidia" else 9012


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC ``datetime``."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def compute_initial_tick_delay(
    *,
    interval_s: float,
    last_run_at: datetime | None,
    now: datetime,
    min_delay_s: float = 0.0,
) -> float:
    """Return initial delay in seconds before the next periodic run after startup.

    Preserves the remaining schedule across daemon restarts: if ``last_run_at``
    is missing or at least ``interval_s`` has already elapsed, return
    ``min(interval_s, max(0.0, min_delay_s))``; if the clock moved backwards
    (``elapsed_s < 0``), wait a full ``interval_s``; otherwise wait the
    remaining interval clamped to ``[floor_s, interval_s]``.
    """
    floor_s = max(0.0, min(interval_s, min_delay_s))
    if last_run_at is None:
        return floor_s
    elapsed_s = (now - last_run_at).total_seconds()
    if elapsed_s < 0:
        return interval_s
    return max(floor_s, min(interval_s, interval_s - elapsed_s))


def is_template_rebuild_due(
    node: Node,
    now: datetime,
    *,
    interval_s: int,
    rebuild_hour_utc: int | None,
    last_failed_at: datetime | None = None,
    retry_cooldown_s: int = 82800,
) -> bool:
    """Return whether ``node`` is due for a scheduled VM template rebuild."""
    if node.state != "active" or interval_s <= 0:
        return False
    now_utc = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    if rebuild_hour_utc is not None and now_utc.hour != rebuild_hour_utc:
        return False
    if last_failed_at is not None:
        failed_utc = (
            last_failed_at.astimezone(UTC)
            if last_failed_at.tzinfo is not None
            else last_failed_at.replace(tzinfo=UTC)
        )
        cooldown = min(interval_s, retry_cooldown_s)
        if (now_utc - failed_utc).total_seconds() < cooldown:
            return False

    last_built = parse_iso_utc(node.templates_rev)
    if last_built is None:
        return True
    return (now_utc - last_built).total_seconds() >= interval_s


def normalize_peer_ips(
    peer_ips: Iterable[str],
    *,
    self_ip: str | None = None,
) -> tuple[str, ...]:
    """Deduplicate, strip, exclude ``self_ip``, and deterministically sort peer IPs."""
    excluded = self_ip.strip() if self_ip is not None else ""
    unique: set[str] = set()
    for raw in peer_ips:
        cleaned = raw.strip()
        if cleaned and cleaned != excluded:
            unique.add(cleaned)

    def _sort_key(ip: str) -> tuple[int, int, str]:
        try:
            return (0, int(ipaddress.IPv4Address(ip)), ip)
        except ValueError:
            return (1, 0, ip)

    return tuple(sorted(unique, key=_sort_key))


def build_vm_firewall_rules(
    core_config: CoreConfig,
    *,
    peer_ips: Iterable[str] = (),
    self_ip: str | None = None,
) -> list[dict[str, object]]:
    """Build Proxmox host-side VM firewall rules allowing same-user peers only."""
    peers = normalize_peer_ips(peer_ips, self_ip=self_ip)
    rules: list[dict[str, object]] = [
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": core_config.gateway_ip,
            "enable": 1,
            "comment": "Allow gateway and DNS",
        },
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": core_config.smb_ip,
            "proto": "tcp",
            "dport": "445",
            "enable": 1,
            "comment": "Allow ml-smb SMB",
        },
    ]
    for peer_ip in peers:
        rules.append(
            {
                "type": "out",
                "action": "ACCEPT",
                "dest": peer_ip,
                "enable": 1,
                "comment": "Allow same-user VM peer",
            }
        )
    rules.extend(
        [
            {
                "type": "out",
                "action": "DROP",
                "dest": core_config.vm_subnet_cidr,
                "enable": 1,
                "comment": "Block ML cluster subnet lateral access",
            },
            {
                "type": "out",
                "action": "DROP",
                "dest": core_config.corp_subnet_cidr,
                "enable": 1,
                "comment": "Block corporate subnet",
            },
            {
                "type": "in",
                "action": "ACCEPT",
                "source": core_config.ml_gate_ip,
                "enable": 1,
                "comment": "Allow ml-gate Subnet Router and Prometheus",
            },
            {
                "type": "in",
                "action": "ACCEPT",
                "source": "100.64.0.0/10",
                "enable": 1,
                "comment": "Allow Tailscale CGNAT",
            },
        ]
    )
    for peer_ip in peers:
        rules.append(
            {
                "type": "in",
                "action": "ACCEPT",
                "source": peer_ip,
                "enable": 1,
                "comment": "Allow same-user VM peer",
            }
        )
    rules.extend(
        [
            {
                "type": "in",
                "action": "DROP",
                "source": core_config.vm_subnet_cidr,
                "enable": 1,
                "comment": "Block inbound from ML subnet",
            },
            {
                "type": "in",
                "action": "DROP",
                "source": core_config.corp_subnet_cidr,
                "enable": 1,
                "comment": "Block inbound from corporate subnet",
            },
        ]
    )
    return rules
