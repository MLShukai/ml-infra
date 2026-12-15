"""Status query and persistent ``#ml-status`` board synchronization."""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta

from mlgate_core.errors import NotFoundError, PermissionDeniedError
from mlgate_core.ports import Clock, MachineAgent, MetricsClient, Notifier, Registry
from mlgate_core.render import STATUS_PAGE_SIZE, render_status_board_page
from mlgate_core.types import (
    Actor,
    ButtonSpec,
    CoreConfig,
    DiscordMessage,
    Machine,
    MachineMetrics,
    MachineStatusEntry,
    MachineVisualStatus,
    Notification,
    PackageStatusRecord,
    StatusBoardSyncResult,
    StatusDetailResult,
    StatusListResult,
    StatusMessageRecord,
)
from mlgate_core.usecases._common import (
    effective_config,
    require_actor_user,
    sync_actor_admin_flag,
)
from mlgate_core.validation import expand_target_selector

_TICK_STALE_THRESHOLD = timedelta(minutes=3)


def classify_visual_status(
    metrics: MachineMetrics | None, now: datetime
) -> MachineVisualStatus:
    """Classify machine visual state according to ``specs/04_status_spec.md`` §4."""
    if metrics is None or not metrics.up or metrics.tick_timestamp is None:
        return "down"
    if (now - metrics.tick_timestamp) >= _TICK_STALE_THRESHOLD:
        return "down"
    if metrics.maintenance:
        return "maintenance"
    if metrics.holder is not None:
        return "occupied"
    if metrics.leftovers:
        return "idle_leftover"
    return "idle"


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


async def _require_status_actor(
    actor: Actor,
    registry: Registry,
    machine_agent: MachineAgent,
    *,
    require_username: bool = False,
) -> str | None:
    if require_username:
        user = await require_actor_user(actor, registry, machine_agent)
        return user.username
    if actor.has_admin_role:
        user = registry.get_user_by_discord_id(actor.discord_id)
        if user is not None and not user.deleted:
            if user.delete_at is not None:
                raise PermissionDeniedError(
                    "現在アカウント削除予定のため操作できません"
                )
            user = await sync_actor_admin_flag(actor, user, registry, machine_agent)
            return user.username if user else None
        return actor.username
    user = await require_actor_user(actor, registry, machine_agent)
    return user.username


async def get_status_list(
    actor: Actor,
    selector: str = "all",
    *,
    page: int = 0,
    registry: Registry,
    machine_agent: MachineAgent,
    metrics: MetricsClient,
    clock: Clock,
    config: CoreConfig | None = None,
) -> StatusListResult:
    """Return paginated cluster status list for ``/status``."""
    cfg = effective_config(config)
    cleaned = selector.strip() or "all"
    is_mine = cleaned.lower() == "mine"
    username = await _require_status_actor(
        actor, registry, machine_agent, require_username=is_mine
    )

    all_machines = sorted(
        registry.list_machines(states=frozenset({"active", "retiring"})),
        key=lambda m: (m.sort_order, m.name),
    )

    if is_mine:
        target_machines = all_machines
    else:
        target_machines = expand_target_selector(
            cleaned,
            all_machines,
            require_shared=False,
            shared_only_for_all=False,
            allowed_states=frozenset({"active", "retiring"}),
        )

    snapshot = await metrics.query_cluster_status(target_machines)
    now = clock.now()

    entries: list[MachineStatusEntry] = []
    for machine in target_machines:
        m_metrics = snapshot.machines.get(machine.name)
        if is_mine and username is not None:
            if m_metrics is None:
                continue
            in_holder = m_metrics.holder == username
            in_queue = any(u == username for u, _ in m_metrics.queue)
            in_leftover = any(u == username for u, _ in m_metrics.leftovers)
            if not (in_holder or in_queue or in_leftover):
                continue
        entries.append(
            MachineStatusEntry(
                machine=machine,
                metrics=m_metrics,
                visual_status=classify_visual_status(m_metrics, now),
            )
        )

    total_pages = max(1, (len(entries) + STATUS_PAGE_SIZE - 1) // STATUS_PAGE_SIZE)
    clamped_page = max(0, min(page, total_pages - 1))
    start = clamped_page * STATUS_PAGE_SIZE
    page_entries = tuple(entries[start : start + STATUS_PAGE_SIZE])

    return StatusListResult(
        entries=page_entries,
        collected_at=snapshot.collected_at,
        tailnet=cfg.tailnet,
        page=clamped_page,
        total_pages=total_pages,
        selector=cleaned,
    )


async def get_status_detail(
    actor: Actor,
    machine_name: str,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    metrics: MetricsClient,
    clock: Clock,
    config: CoreConfig | None = None,
) -> StatusDetailResult:
    """Return detailed status for a single machine."""
    cfg = effective_config(config)
    await _require_status_actor(actor, registry, machine_agent)

    machine = registry.get_machine(machine_name.strip())
    if machine is None:
        raise NotFoundError(f"マシン '{machine_name}' が見つかりません")

    snapshot = await metrics.query_cluster_status([machine])
    m_metrics = snapshot.machines.get(machine.name)
    visual = classify_visual_status(m_metrics, clock.now())

    pkg_by_id = {p.id: p.name for p in registry.list_packages()}
    pkg_statuses: list[tuple[str, PackageStatusRecord]] = []
    for st in registry.list_package_statuses(machine=machine.name):
        pkg_name = pkg_by_id.get(st.package_id, f"#{st.package_id}")
        pkg_statuses.append((pkg_name, st))

    return StatusDetailResult(
        machine=machine,
        metrics=m_metrics,
        visual_status=visual,
        collected_at=snapshot.collected_at,
        tailnet=cfg.tailnet,
        package_statuses=tuple(pkg_statuses),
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
    """Synchronize persistent 20-machine ``#ml-status`` board messages."""
    cfg = effective_config(config)
    machines: Sequence[Machine] = sorted(
        registry.list_machines(states=frozenset({"active", "retiring"})),
        key=lambda m: (m.sort_order, m.name),
    )
    snapshot = await metrics.query_cluster_status(machines)
    now = clock.now()

    entries = [
        MachineStatusEntry(
            machine=m,
            metrics=snapshot.machines.get(m.name),
            visual_status=classify_visual_status(snapshot.machines.get(m.name), now),
        )
        for m in machines
    ]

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
