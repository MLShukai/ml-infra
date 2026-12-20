"""Cluster status query and persistent ``#ml-status`` board synchronization."""

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence

from mlgate_core.errors import NotFoundError
from mlgate_core.ports import Clock, MetricsClient, Notifier, Registry
from mlgate_core.render import (
    STATUS_PAGE_SIZE,
    render_readme_pages,
    render_status_board_page,
)
from mlgate_core.scheduler import compute_blocked_gpu_pairs, select_best_fit_node
from mlgate_core.types import (
    Actor,
    ButtonSpec,
    CoreConfig,
    DiscordMessage,
    Node,
    NodeHostMetrics,
    NodeStatusEntry,
    NodeVisualStatus,
    Notification,
    QueueSummaryEntry,
    ReadmeSyncResult,
    StatusBoardSyncResult,
    StatusDetailResult,
    StatusListResult,
    StatusMessageRecord,
    Vm,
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


def _build_queue_and_available(
    registry: Registry,
    nodes: Sequence[Node],
    all_live_vms: Sequence[Vm],
    *,
    host_reserved_ram_gb: int,
) -> tuple[tuple[QueueSummaryEntry, ...], tuple[str, ...]]:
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
        gpu_label = (
            "+".join(sorted(flavor.gpus.keys())) if flavor is not None else qvm.flavor
        )
        uname = users_by_id.get(qvm.user_id, str(qvm.user_id))
        queue_entries.append(
            QueueSummaryEntry(gpu_label=gpu_label, username=uname, flavor=qvm.flavor)
        )

    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
    )
    available_flavors: list[str] = []
    for fname, flavor in machines_cfg.flavors.items():
        if (
            select_best_fit_node(
                nodes,
                flavor,
                running_vms,
                machines_cfg.flavors,
                host_reserved_ram_gb=host_reserved_ram_gb,
                blocked_pairs=blocked,
            )
            is not None
        ):
            available_flavors.append(fname)

    return tuple(queue_entries), tuple(available_flavors)


def _build_node_entries(
    nodes: Sequence[Node],
    all_live_vms: Sequence[Vm],
    node_metrics: Mapping[str, NodeHostMetrics],
    vm_metrics: Mapping[str, VmMetrics],
    users_by_id: Mapping[int, str],
) -> list[NodeStatusEntry]:
    entries: list[NodeStatusEntry] = []
    for node in nodes:
        node_vms = [v for v in all_live_vms if v.node == node.name]
        running = [v for v in node_vms if v.state == "running"]
        stopped_count = sum(1 for v in node_vms if v.state == "stopped")
        queued_start_count = sum(1 for v in node_vms if v.state == "start_queued")
        totals, free = _node_gpu_totals_and_free(node, running)
        metrics = node_metrics.get(node.name)
        visual = classify_node_visual_status(node, metrics, free, totals)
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


async def get_status_list(
    actor: Actor,
    selector: str = "all",
    *,
    page: int = 0,
    registry: Registry,
    metrics: MetricsClient,
    clock: Clock,
    config: CoreConfig | None = None,
) -> StatusListResult:
    """Return cluster status overview or caller's own VM list (``selector='mine'``)."""
    cfg = effective_config(config)
    cleaned = selector.strip() or "all"
    is_mine = cleaned.lower() == "mine"

    if is_mine:
        user = require_actor_user(actor, registry)
    elif actor.has_admin_role:
        require_admin_actor(actor, registry)
        user = None
    else:
        user = require_actor_user(actor, registry)

    nodes = sorted(
        registry.list_nodes(states=frozenset({"active", "retiring"})),
        key=lambda n: n.name,
    )
    all_live_vms = registry.list_vms()
    running_vms = [v for v in all_live_vms if v.state == "running"]
    snapshot = await metrics.query_cluster_metrics(nodes, running_vms)

    if is_mine:
        assert user is not None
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
        my_vms = tuple(
            VmStatusEntry(
                vm=v,
                owner_username=user.username,
                metrics=snapshot.vms.get(v.name),
                queue_position=queued_order.get(v.id),
            )
            for v in all_live_vms
            if v.user_id == user.id
        )
        return StatusListResult(
            mode="mine",
            entries=(),
            collected_at=snapshot.collected_at,
            tailnet=cfg.tailnet,
            my_vms=my_vms,
            vm_limit=max_vms_per_user(registry),
        )

    users_by_id = {u.id: u.username for u in registry.list_users(include_deleted=True)}
    entries = _build_node_entries(
        nodes, all_live_vms, snapshot.nodes, snapshot.vms, users_by_id
    )
    queue_items, available_flavors = _build_queue_and_available(
        registry,
        nodes,
        all_live_vms,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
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
    config: CoreConfig | None = None,
) -> StatusDetailResult:
    """Return detailed status for a single Proxmox node."""
    _ = effective_config(config), clock
    if actor.has_admin_role:
        require_admin_actor(actor, registry)
    else:
        require_actor_user(actor, registry)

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
        fl = machines_cfg.flavors.get(v.flavor)
        if fl is not None:
            used_vcpus += fl.vcpus
            used_ram_gb += fl.ram_gb

    total_vcpus = node.inventory.cpu_cores if node.inventory else 0
    total_ram_gb = node.inventory.ram_gb if node.inventory else 0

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
    """Synchronize persistent ``#ml-status`` board messages."""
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
    entries = _build_node_entries(
        nodes, all_live_vms, snapshot.nodes, snapshot.vms, users_by_id
    )
    queue_items, available_flavors = _build_queue_and_available(
        registry,
        nodes,
        all_live_vms,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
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
    registry: Registry,
    notifier: Notifier,
    clock: Clock,
    channel_id: str = "channel:readme",
    config: CoreConfig | None = None,
) -> ReadmeSyncResult:
    """Post, edit, or trim persistent ``#ml-readme`` guide messages from Markdown."""
    cfg = effective_config(config)
    now = clock.now()
    pages = render_readme_pages(markdown_text, env_tag=cfg.env_tag)

    reposted = 0
    edited = 0
    unchanged = 0
    deleted = 0

    for page_idx, rendered in enumerate(pages):
        content_hash = _board_message_hash(rendered)
        existing = registry.get_status_message(channel_id, page_idx)

        if existing is None:
            msg_id = await notifier.send(
                Notification(
                    destination=channel_id,
                    kind="readme",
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
                    kind="readme",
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

    total_pages = len(pages)
    for existing_rec in registry.list_status_messages(channel_id):
        if existing_rec.page_index >= total_pages:
            await notifier.delete_message(channel_id, existing_rec.message_id)
            registry.delete_status_message(channel_id, existing_rec.page_index)
            deleted += 1

    return ReadmeSyncResult(
        pages_synced=total_pages,
        reposted=reposted,
        edited=edited,
        unchanged=unchanged,
        deleted=deleted,
    )
