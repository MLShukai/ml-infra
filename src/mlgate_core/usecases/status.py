"""Cluster status query and persistent ``#status`` board synchronization."""

import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Mapping, Sequence

from mlgate_core.errors import NotFoundError
from mlgate_core.machines import FlavorDef, MachinesConfig, flavor_total_vram_gb
from mlgate_core.ports import (
    Clock,
    Hypervisor,
    MetricsClient,
    Notifier,
    Registry,
    TailscaleClient,
)
from mlgate_core.render import (
    STATUS_PAGE_SIZE,
    USERS_PAGE_SIZE,
    format_vm_flavor_spec,
    render_readme_pages,
    render_status_board_page,
)
from mlgate_core.scheduler import (
    compute_blocked_gpu_pairs,
    flavor_max_allocatable_resources,
    node_allocatable_limits,
    node_free_allocatable_resources,
    node_within_resource_limits,
    select_best_fit_node,
    vm_effective_flavor,
)
from mlgate_core.types import (
    Actor,
    ButtonSpec,
    ClusterMetricsSnapshot,
    CoreConfig,
    DiscordMessage,
    FlavorResourceLimit,
    Node,
    NodeHostMetrics,
    NodeStatusEntry,
    NodeStorageMetric,
    NodeVisualStatus,
    Notification,
    QueueSummaryEntry,
    ReadmeSyncResult,
    ResolvedSetting,
    SettingRecord,
    StatusBoardSyncResult,
    StatusDetailResult,
    StatusListResult,
    StatusMessageRecord,
    UserStatusSummary,
    Vm,
    VmDiskUsage,
    VmMetrics,
    VmStatusEntry,
)
from mlgate_core.usecases._common import (
    effective_config,
    get_machines_config,
    max_vms_per_user,
    require_actor_user,
    require_admin_actor,
)
from mlgate_core.validation import CONFIG_SPECS, resolve_setting


def classify_node_visual_status(
    node: Node,
    metrics: NodeHostMetrics | None,
    free_gpus: Mapping[str, int],
    total_gpus: Mapping[str, int],
) -> NodeVisualStatus:
    """Classify node visual icon state according to ``specs/04_status_spec.md`` §4."""
    if metrics is None or not metrics.up:
        return "down"
    if node.maintenance:
        return "maintenance"
    total_count = sum(total_gpus.values())
    free_count = sum(free_gpus.values())
    if total_count > 0 and free_count == 0:
        return "full"
    if free_count < total_count:
        return "partial"
    return "free"


def _node_gpu_totals_and_free(
    node: Node, running_vms: Sequence[Vm]
) -> tuple[dict[str, int], dict[str, int]]:
    if node.inventory is not None and node.inventory.gpus:
        totals = dict(Counter(g.gpu_type for g in node.inventory.gpus))
        used_ids = {
            gid
            for vm in running_vms
            if vm.node == node.name and vm.state == "running" and vm.assigned_gpus
            for gid in vm.assigned_gpus
        }
        free_counts = Counter(
            g.gpu_type for g in node.inventory.gpus if g.gpu_id not in used_ids
        )
        free = {gt: free_counts.get(gt, 0) for gt in totals}
        return totals, free

    totals = dict(node.gpus)
    free = dict(node.gpus)
    return totals, free


def _build_flavor_vram_map(
    flavor_names: Sequence[str],
    machines_cfg: MachinesConfig,
) -> dict[str, int]:
    vram_map: dict[str, int] = {}
    for fname in flavor_names:
        fdef = machines_cfg.flavors.get(fname)
        if fdef is None:
            continue
        total = flavor_total_vram_gb(fdef, machines_cfg.gpu_types)
        if total is not None:
            vram_map[fname] = total
    return vram_map


def _build_queue_and_available(
    registry: Registry,
    nodes: Sequence[Node],
    all_live_vms: Sequence[Vm],
    *,
    host_reserved_ram_gb: int,
) -> tuple[tuple[QueueSummaryEntry, ...], tuple[str, ...], dict[str, int]]:
    machines_cfg = get_machines_config(registry)
    running_vms = [v for v in all_live_vms if v.state == "running"]
    queued_vms = sorted(
        (v for v in all_live_vms if v.state in {"create_queued", "start_queued"}),
        key=lambda v: (v.queued_at or v.created_at, v.id),
    )

    users_by_id = {u.id: u.username for u in registry.list_users(include_deleted=True)}
    queue_entries: list[QueueSummaryEntry] = []
    for qvm in queued_vms:
        flavor = machines_cfg.flavors.get(qvm.flavor)
        if flavor is None:
            gpu_label = qvm.flavor
        elif not flavor.gpus:
            gpu_label = "CPU"
        else:
            gpu_label = "+".join(sorted(flavor.gpus.keys()))
        uname = users_by_id.get(qvm.user_id, str(qvm.user_id))
        fl_spec = format_vm_flavor_spec(qvm.flavor, qvm.vcpus, qvm.ram_gb)
        pinned = qvm.node or qvm.requested_node
        queue_flavor = f"{fl_spec} [{pinned}]" if pinned else fl_spec
        queue_entries.append(
            QueueSummaryEntry(
                gpu_label=gpu_label,
                username=uname,
                flavor=queue_flavor,
            )
        )

    settings = registry.list_settings()
    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
        settings=settings,
    )
    available_flavors: list[str] = []
    for fname, flavor in machines_cfg.flavors.items():
        eligible_nodes = [
            n
            for n in nodes
            if node_within_resource_limits(settings, node=n.name, flavor=flavor)
        ]
        if (
            select_best_fit_node(
                eligible_nodes,
                flavor,
                running_vms,
                machines_cfg.flavors,
                host_reserved_ram_gb=host_reserved_ram_gb,
                blocked_pairs=blocked,
            )
            is not None
        ):
            available_flavors.append(fname)

    return (
        tuple(queue_entries),
        tuple(available_flavors),
        _build_flavor_vram_map(available_flavors, machines_cfg),
    )


def _resolve_set_flavor_gpus(
    node: Node,
    flavors: Mapping[str, FlavorDef] | None,
) -> dict[str, int] | None:
    if not flavors or not node.allow_flavors:
        return None
    gpu_flavors = [
        flavors[fname]
        for fname in node.allow_flavors
        if fname in flavors and sum(flavors[fname].gpus.values()) > 0
    ]
    if len(gpu_flavors) != 1:
        return None
    flavor = gpu_flavors[0]
    if sum(flavor.gpus.values()) <= 1:
        return None
    if any(need <= 0 for need in flavor.gpus.values()):
        return None
    return dict(flavor.gpus)


def _build_node_entries(
    nodes: Sequence[Node],
    all_live_vms: Sequence[Vm],
    node_metrics: Mapping[str, NodeHostMetrics],
    vm_metrics: Mapping[str, VmMetrics],
    users_by_id: Mapping[int, str],
    flavors: Mapping[str, FlavorDef] | None = None,
    *,
    settings: Sequence[SettingRecord] = (),
    host_reserved_ram_gb: int = 4,
) -> list[NodeStatusEntry]:
    entries: list[NodeStatusEntry] = []
    flavor_map = flavors or {}
    for node in nodes:
        node_vms = [v for v in all_live_vms if v.node == node.name]
        running = [v for v in node_vms if v.state == "running"]
        stopped_count = sum(1 for v in node_vms if v.state == "stopped")
        queued_start_count = sum(1 for v in node_vms if v.state == "start_queued")
        totals, free = _node_gpu_totals_and_free(node, running)
        metrics = node_metrics.get(node.name)
        visual = classify_node_visual_status(node, metrics, free, totals)
        max_vcpus, max_ram_gb = node_allocatable_limits(
            node, settings, host_reserved_ram_gb=host_reserved_ram_gb
        )
        free_vcpus, free_ram_gb = node_free_allocatable_resources(
            node,
            running,
            flavor_map,
            settings,
            host_reserved_ram_gb=host_reserved_ram_gb,
        )
        running_entries = tuple(
            VmStatusEntry(
                vm=v,
                owner_username=users_by_id.get(v.user_id),
                metrics=vm_metrics.get(v.name),
            )
            for v in running
        )
        entries.append(
            NodeStatusEntry(
                node=node,
                metrics=metrics,
                visual_status=visual,
                running_vms=running_entries,
                stopped_count=stopped_count,
                queued_start_count=queued_start_count,
                free_gpus=free,
                total_gpus=totals,
                set_flavor_gpus=_resolve_set_flavor_gpus(node, flavors),
                free_vcpus=free_vcpus,
                max_vcpus=max_vcpus,
                free_ram_gb=free_ram_gb,
                max_ram_gb=max_ram_gb,
            )
        )
    return entries


def _board_message_hash(msg: DiscordMessage) -> str:
    payload = {
        "content": msg.content,
        "embeds": [
            {
                "title": e.title,
                "description": e.description,
                "footer": e.footer,
            }
            for e in msg.embeds
        ],
        "components": [
            [
                {
                    "kind": "button",
                    "label": comp.label,
                    "custom_id": comp.custom_id,
                    "style": comp.style,
                    "disabled": comp.disabled,
                }
                if isinstance(comp, ButtonSpec)
                else {
                    "kind": "select",
                    "custom_id": comp.custom_id,
                    "placeholder": comp.placeholder,
                    "options": [
                        {
                            "label": opt.label,
                            "value": opt.value,
                            "description": opt.description,
                            "default": opt.default,
                        }
                        for opt in comp.options
                    ],
                }
                for comp in row.components
            ]
            for row in msg.components
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _fetch_vm_disks_for_nodes(
    nodes: Sequence[Node],
    vms: Sequence[Vm],
    hypervisor: Hypervisor | None,
) -> dict[tuple[str, int], VmDiskUsage]:
    """Query per-VM disk usage only for nodes hosting at least one relevant VM."""
    if hypervisor is None:
        return {}
    needed_names = {v.node for v in vms if v.node is not None and v.vmid is not None}
    target_nodes = [n for n in nodes if n.name in needed_names]
    if not target_nodes:
        return {}

    results = await asyncio.gather(
        *(hypervisor.get_node_vm_disks(n) for n in target_nodes),
        return_exceptions=True,
    )
    disks: dict[tuple[str, int], VmDiskUsage] = {}
    for node, res in zip(target_nodes, results, strict=True):
        if isinstance(res, BaseException):
            continue
        for vmid, usage in res.items():
            disks[(node.name, vmid)] = usage
    return disks


async def _collect_cluster_storage_pools(
    nodes: Sequence[Node],
    node_metrics: Mapping[str, NodeHostMetrics],
    hypervisor: Hypervisor | None,
) -> tuple[NodeStorageMetric, ...]:
    """Return tracked storage pools across nodes, falling back to hypervisor API."""
    pools: list[NodeStorageMetric] = []
    missing_nodes: list[Node] = []
    for node in nodes:
        hm = node_metrics.get(node.name)
        if hm is not None and hm.storage_pools:
            pools.extend(hm.storage_pools)
        else:
            missing_nodes.append(node)

    if missing_nodes and hypervisor is not None:
        fetched = await asyncio.gather(
            *(hypervisor.get_node_storage(n) for n in missing_nodes),
            return_exceptions=True,
        )
        for res in fetched:
            if isinstance(res, BaseException):
                continue
            pools.extend(res)

    pool_order = {"local-zfs": 0, "fast": 1, "hdd": 2}
    pools.sort(key=lambda m: (m.node, pool_order.get(m.pool, 99), m.pool))
    return tuple(pools)


_LOGGER = logging.getLogger(__name__)


async def _query_metrics_optional(
    metrics: MetricsClient,
    nodes: Sequence[Node],
    running_vms: Sequence[Vm],
    clock: Clock,
) -> ClusterMetricsSnapshot:
    """Query Prometheus best-effort, falling back to an empty snapshot on outage."""
    if not nodes and not running_vms:
        return ClusterMetricsSnapshot(collected_at=clock.now(), nodes={}, vms={})
    try:
        return await metrics.query_cluster_metrics(nodes, running_vms)
    except Exception as exc:
        _LOGGER.warning(
            "Prometheus metrics query failed; continuing without metrics: %s", exc
        )
        return ClusterMetricsSnapshot(collected_at=clock.now(), nodes={}, vms={})


def _summarize_vm_entries(
    entries: Sequence[VmStatusEntry],
) -> tuple[int, int, int, int, int, int]:
    """Return ``(running, stopped, queued, used_bytes, alloc_bytes, disk_known)``."""
    running = 0
    stopped = 0
    queued = 0
    used_bytes = 0
    alloc_bytes = 0
    disk_known = 0
    for item in entries:
        state = item.vm.state
        if state == "running":
            running += 1
        elif state == "stopped":
            stopped += 1
        elif state in {"create_queued", "start_queued"}:
            queued += 1
        if item.disk is not None:
            disk_known += 1
            if item.disk.used_bytes is not None:
                used_bytes += item.disk.used_bytes
            alloc_bytes += item.disk.allocated_bytes
    return running, stopped, queued, used_bytes, alloc_bytes, disk_known


async def get_status_list(
    actor: Actor,
    selector: str = "all",
    *,
    page: int = 0,
    registry: Registry,
    metrics: MetricsClient,
    clock: Clock,
    hypervisor: Hypervisor | None = None,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> StatusListResult:
    """Return cluster status overview, caller's own VM list (``mine``), config view, or admin ``users`` view."""
    cfg = effective_config(config)
    cleaned = selector.strip() or "all"
    lowered = cleaned.lower()
    is_mine = lowered == "mine"
    is_users = lowered == "users"
    is_config = lowered == "config"

    if is_users:
        require_admin_actor(actor, registry)
        user = None
    elif is_mine:
        user = await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/status mine",
            config=cfg,
        )
    elif actor.has_admin_role:
        require_admin_actor(actor, registry)
        user = None
    else:
        user = await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/status config" if is_config else "/status",
            config=cfg,
        )

    if is_config:
        settings = registry.list_settings()
        config_items: list[ResolvedSetting] = []
        vm_limit = 5
        for key, spec in CONFIG_SPECS.items():
            val, src_scope = resolve_setting(key, settings)
            if key == "vm.max_per_user":
                vm_limit = int(val)
            config_items.append(
                ResolvedSetting(
                    key=key,
                    value=val,
                    default_value=spec.default_value,
                    source_scope=src_scope,
                )
            )
        config_overrides = tuple(
            sorted(
                (r for r in settings if r.scope != "*" and r.key in CONFIG_SPECS),
                key=lambda r: (r.scope, r.key),
            )
        )
        machines_cfg = get_machines_config(registry)
        all_nodes = registry.list_nodes()
        flavor_limits: list[FlavorResourceLimit] = []
        for fname, fdef in machines_cfg.flavors.items():
            max_pair = flavor_max_allocatable_resources(
                fdef,
                all_nodes,
                settings,
                host_reserved_ram_gb=cfg.host_reserved_ram_gb,
            )
            flavor_limits.append(
                FlavorResourceLimit(
                    name=fname,
                    vram_gb=flavor_total_vram_gb(fdef, machines_cfg.gpu_types),
                    default_vcpus=fdef.vcpus,
                    default_ram_gb=fdef.ram_gb,
                    max_vcpus=max_pair[0] if max_pair is not None else None,
                    max_ram_gb=max_pair[1] if max_pair is not None else None,
                )
            )
        return StatusListResult(
            mode="config",
            entries=(),
            collected_at=clock.now(),
            tailnet=cfg.tailnet,
            vm_limit=vm_limit,
            config_items=tuple(config_items),
            config_overrides=config_overrides,
            flavor_limits=tuple(flavor_limits),
        )

    nodes = sorted(
        registry.list_nodes(states=frozenset({"active", "retiring"})),
        key=lambda n: n.name,
    )
    all_live_vms = registry.list_vms()
    running_vms = [v for v in all_live_vms if v.state == "running"]

    queued_order = {
        v.id: idx
        for idx, v in enumerate(
            sorted(
                (
                    v
                    for v in all_live_vms
                    if v.state in {"create_queued", "start_queued"}
                ),
                key=lambda v: (v.queued_at or v.created_at, v.id),
            ),
            start=1,
        )
    }

    if is_mine:
        assert user is not None
        user_vms = [v for v in all_live_vms if v.user_id == user.id]
        my_running_vms = [v for v in user_vms if v.state == "running"]
        snapshot = await _query_metrics_optional(metrics, [], my_running_vms, clock)
        vm_disks = await _fetch_vm_disks_for_nodes(nodes, user_vms, hypervisor)
        my_vms = tuple(
            VmStatusEntry(
                vm=v,
                owner_username=user.username,
                metrics=snapshot.vms.get(v.name),
                queue_position=queued_order.get(v.id),
                disk=(
                    vm_disks.get((v.node, v.vmid))
                    if v.node is not None and v.vmid is not None
                    else None
                ),
            )
            for v in user_vms
        )
        run_c, stop_c, q_c, used_b, alloc_b, _ = _summarize_vm_entries(my_vms)
        return StatusListResult(
            mode="mine",
            entries=(),
            collected_at=snapshot.collected_at,
            tailnet=cfg.tailnet,
            my_vms=my_vms,
            vm_limit=max_vms_per_user(registry),
            total_disk_used_bytes=used_b,
            total_disk_allocated_bytes=alloc_b,
            total_vm_count=len(my_vms),
            total_running_count=run_c,
            total_stopped_count=stop_c,
            total_queued_count=q_c,
        )

    if is_users:
        snapshot = await _query_metrics_optional(metrics, nodes, [], clock)
        vm_disks = await _fetch_vm_disks_for_nodes(nodes, all_live_vms, hypervisor)
        storage_pools = await _collect_cluster_storage_pools(
            nodes, snapshot.nodes, hypervisor
        )
        vm_limit = max_vms_per_user(registry)
        all_users = registry.list_users(include_deleted=True)
        vms_by_user: dict[int, list[Vm]] = {}
        for v in all_live_vms:
            vms_by_user.setdefault(v.user_id, []).append(v)

        summaries: list[UserStatusSummary] = []
        total_run = 0
        total_stop = 0
        total_q = 0
        total_used = 0
        total_alloc = 0
        total_vms = 0

        for u in all_users:
            u_vms = vms_by_user.get(u.id, [])
            if u.deleted and not u_vms:
                continue
            vm_entries = tuple(
                VmStatusEntry(
                    vm=v,
                    owner_username=u.username,
                    metrics=snapshot.vms.get(v.name),
                    queue_position=queued_order.get(v.id),
                    disk=(
                        vm_disks.get((v.node, v.vmid))
                        if v.node is not None and v.vmid is not None
                        else None
                    ),
                )
                for v in u_vms
            )
            run_c, stop_c, q_c, used_b, alloc_b, disk_known = _summarize_vm_entries(
                vm_entries
            )
            total_run += run_c
            total_stop += stop_c
            total_q += q_c
            total_used += used_b
            total_alloc += alloc_b
            total_vms += len(vm_entries)
            summaries.append(
                UserStatusSummary(
                    username=u.username,
                    vm_limit=vm_limit,
                    vms=vm_entries,
                    running_count=run_c,
                    stopped_count=stop_c,
                    queued_count=q_c,
                    total_disk_used_bytes=used_b,
                    total_disk_allocated_bytes=alloc_b,
                    disk_known_count=disk_known,
                )
            )

        summaries.sort(
            key=lambda s: (
                -len(s.vms),
                -s.total_disk_used_bytes,
                -s.total_disk_allocated_bytes,
                s.username,
            )
        )
        total_pages = max(1, (len(summaries) + USERS_PAGE_SIZE - 1) // USERS_PAGE_SIZE)
        clamped_page = max(0, min(page, total_pages - 1))
        start = clamped_page * USERS_PAGE_SIZE
        page_summaries = tuple(summaries[start : start + USERS_PAGE_SIZE])

        return StatusListResult(
            mode="users",
            entries=(),
            collected_at=snapshot.collected_at,
            tailnet=cfg.tailnet,
            vm_limit=vm_limit,
            page=clamped_page,
            total_pages=total_pages,
            user_summaries=page_summaries,
            cluster_storage_pools=storage_pools,
            total_disk_used_bytes=total_used,
            total_disk_allocated_bytes=total_alloc,
            total_vm_count=total_vms,
            total_running_count=total_run,
            total_stopped_count=total_stop,
            total_queued_count=total_q,
        )

    snapshot = await metrics.query_cluster_metrics(nodes, running_vms)
    users_by_id = {u.id: u.username for u in registry.list_users(include_deleted=True)}
    machines_cfg = get_machines_config(registry)
    settings = registry.list_settings()
    entries = _build_node_entries(
        nodes,
        all_live_vms,
        snapshot.nodes,
        snapshot.vms,
        users_by_id,
        machines_cfg.flavors,
        settings=settings,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )
    queue_items, available_flavors, available_flavor_vram_gb = (
        _build_queue_and_available(
            registry,
            nodes,
            all_live_vms,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )
    )

    total_pages = max(1, (len(entries) + STATUS_PAGE_SIZE - 1) // STATUS_PAGE_SIZE)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * STATUS_PAGE_SIZE
    page_entries = tuple(entries[start : start + STATUS_PAGE_SIZE])

    return StatusListResult(
        mode="cluster",
        entries=page_entries,
        collected_at=snapshot.collected_at,
        tailnet=cfg.tailnet,
        queue_items=queue_items,
        available_flavors=available_flavors,
        available_flavor_vram_gb=available_flavor_vram_gb,
        page=clamped_page,
        total_pages=total_pages,
    )


async def get_status_detail(
    actor: Actor,
    node_name: str,
    *,
    registry: Registry,
    metrics: MetricsClient,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> StatusDetailResult:
    """Return detailed status for a single Proxmox node."""
    cfg = effective_config(config)
    _ = clock
    if actor.has_admin_role:
        require_admin_actor(actor, registry)
    else:
        await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/status",
            config=cfg,
        )

    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    machines_cfg = get_machines_config(registry)
    node_vms = registry.list_vms(node=node.name)
    running = [v for v in node_vms if v.state == "running"]
    stopped = tuple(v for v in node_vms if v.state == "stopped")
    start_queued = tuple(v for v in node_vms if v.state == "start_queued")

    snapshot = await metrics.query_cluster_metrics([node], running)
    host_metrics = snapshot.nodes.get(node.name)
    totals, free = _node_gpu_totals_and_free(node, running)
    visual = classify_node_visual_status(node, host_metrics, free, totals)

    users_by_id = {u.id: u.username for u in registry.list_users(include_deleted=True)}
    running_entries = tuple(
        VmStatusEntry(
            vm=v,
            owner_username=users_by_id.get(v.user_id),
            metrics=snapshot.vms.get(v.name),
        )
        for v in running
    )

    used_vcpus = 0
    used_ram_gb = 0
    for v in running:
        fl = vm_effective_flavor(v, machines_cfg.flavors)
        if fl is not None:
            used_vcpus += fl.vcpus
            used_ram_gb += fl.ram_gb

    total_vcpus = node.inventory.cpu_cores if node.inventory else 0
    total_ram_gb = node.inventory.ram_gb if node.inventory else 0
    settings = registry.list_settings()
    max_vcpus, max_ram_gb = node_allocatable_limits(
        node, settings, host_reserved_ram_gb=cfg.host_reserved_ram_gb
    )
    free_vcpus, free_ram_gb = node_free_allocatable_resources(
        node,
        running,
        machines_cfg.flavors,
        settings,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )

    return StatusDetailResult(
        node=node,
        metrics=host_metrics,
        visual_status=visual,
        running_vms=running_entries,
        stopped_vms=stopped,
        start_queued_vms=start_queued,
        free_gpus=free,
        total_gpus=totals,
        used_vcpus=used_vcpus,
        total_vcpus=total_vcpus,
        used_ram_gb=used_ram_gb,
        total_ram_gb=total_ram_gb,
        collected_at=snapshot.collected_at,
        allow_flavor_vram_gb=_build_flavor_vram_map(node.allow_flavors, machines_cfg),
        free_vcpus=free_vcpus,
        max_vcpus=max_vcpus,
        free_ram_gb=free_ram_gb,
        max_ram_gb=max_ram_gb,
    )


async def sync_status_board(
    *,
    registry: Registry,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    channel_id: str = "channel:status",
    config: CoreConfig | None = None,
) -> StatusBoardSyncResult:
    """Synchronize persistent ``#status`` board messages."""
    cfg = effective_config(config)
    nodes = sorted(
        registry.list_nodes(states=frozenset({"active", "retiring"})),
        key=lambda n: n.name,
    )
    all_live_vms = registry.list_vms()
    running_vms = [v for v in all_live_vms if v.state == "running"]
    snapshot = await metrics.query_cluster_metrics(nodes, running_vms)
    now = clock.now()

    users_by_id = {u.id: u.username for u in registry.list_users(include_deleted=True)}
    machines_cfg = get_machines_config(registry)
    settings = registry.list_settings()
    entries = _build_node_entries(
        nodes,
        all_live_vms,
        snapshot.nodes,
        snapshot.vms,
        users_by_id,
        machines_cfg.flavors,
        settings=settings,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )
    queue_items, available_flavors, available_flavor_vram_gb = (
        _build_queue_and_available(
            registry,
            nodes,
            all_live_vms,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )
    )

    total_pages = max(1, (len(entries) + STATUS_PAGE_SIZE - 1) // STATUS_PAGE_SIZE)
    reposted = 0
    edited = 0
    unchanged = 0

    for page_idx in range(total_pages):
        start = page_idx * STATUS_PAGE_SIZE
        chunk = entries[start : start + STATUS_PAGE_SIZE]
        rendered = render_status_board_page(
            chunk,
            snapshot.collected_at,
            queue_items=queue_items,
            available_flavors=available_flavors,
            available_flavor_vram_gb=available_flavor_vram_gb,
            page=page_idx,
            total_pages=total_pages,
            env_tag=cfg.env_tag,
        )
        content_hash = _board_message_hash(rendered)
        existing = registry.get_status_message(channel_id, page_idx)

        if existing is None:
            msg_id = await notifier.send(
                Notification(
                    destination=channel_id,
                    kind="status_board",
                    message=rendered,
                )
            )
            if msg_id is not None:
                registry.upsert_status_message(
                    StatusMessageRecord(
                        channel_id=channel_id,
                        page_index=page_idx,
                        message_id=msg_id,
                        content_hash=content_hash,
                        updated_at=now,
                    )
                )
            reposted += 1
            continue

        if existing.content_hash == content_hash:
            unchanged += 1
            continue

        ok = await notifier.edit(channel_id, existing.message_id, rendered)
        if ok:
            registry.upsert_status_message(
                StatusMessageRecord(
                    channel_id=channel_id,
                    page_index=page_idx,
                    message_id=existing.message_id,
                    content_hash=content_hash,
                    updated_at=now,
                )
            )
            edited += 1
        else:
            msg_id = await notifier.send(
                Notification(
                    destination=channel_id,
                    kind="status_board",
                    message=rendered,
                )
            )
            if msg_id is not None:
                registry.upsert_status_message(
                    StatusMessageRecord(
                        channel_id=channel_id,
                        page_index=page_idx,
                        message_id=msg_id,
                        content_hash=content_hash,
                        updated_at=now,
                    )
                )
            reposted += 1

    for existing_rec in registry.list_status_messages(channel_id):
        if existing_rec.page_index >= total_pages:
            registry.delete_status_message(channel_id, existing_rec.page_index)

    return StatusBoardSyncResult(
        pages_synced=total_pages,
        reposted=reposted,
        edited=edited,
        unchanged=unchanged,
    )


async def sync_readme_channel(
    markdown_text: str,
    *,
    notifier: Notifier,
    channel_id: str = "channel:readme",
    config: CoreConfig | None = None,
) -> ReadmeSyncResult:
    """Reconcile persistent ``#readme`` messages directly against live channel state."""
    cfg = effective_config(config)
    pages = render_readme_pages(markdown_text, env_tag=cfg.env_tag)

    actual = await notifier.list_channel_messages(channel_id)
    if actual is None:
        return ReadmeSyncResult(
            pages_synced=len(pages),
            reposted=0,
            edited=0,
            unchanged=0,
            deleted=0,
        )

    reposted = 0
    edited = 0
    unchanged = 0
    deleted = 0

    for page_idx, rendered in enumerate(pages):
        if page_idx < len(actual):
            existing = actual[page_idx]
            if existing.content.strip() == rendered.content.strip():
                unchanged += 1
                continue
            ok = await notifier.edit(channel_id, existing.message_id, rendered)
            if ok:
                edited += 1
                continue

        msg_id = await notifier.send(
            Notification(
                destination=channel_id,
                kind="readme",
                message=rendered,
            )
        )
        if msg_id is not None:
            reposted += 1

    total_pages = len(pages)
    for extra in actual[total_pages:]:
        if await notifier.delete_message(channel_id, extra.message_id):
            deleted += 1

    return ReadmeSyncResult(
        pages_synced=total_pages,
        reposted=reposted,
        edited=edited,
        unchanged=unchanged,
        deleted=deleted,
    )
