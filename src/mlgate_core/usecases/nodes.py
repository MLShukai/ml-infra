"""Proxmox node lifecycle use cases: sync, onboard, retire, and maintenance."""

from collections import Counter
from collections.abc import Sequence

from mlgate_core.errors import NotFoundError, StateError
from mlgate_core.machines import MachinesConfig, NodeDef
from mlgate_core.ports import (
    Clock,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
)
from mlgate_core.render import (
    render_activity_maintenance,
    render_activity_node_published,
    render_admin_maintenance,
    render_node_sync_admin,
    render_onboard_result,
    render_retire_completed,
    render_retire_notice_dm,
)
from mlgate_core.types import (
    Actor,
    AlertRuleFile,
    CoreConfig,
    MaintenanceResult,
    Node,
    Notification,
    OnboardNodeResult,
    RetireNodeResult,
    SyncMachinesResult,
)
from mlgate_core.usecases._common import (
    MACHINES_CONFIG_STATE_KEY,
    actor_display_name,
    effective_config,
    get_machines_config,
    require_admin_actor,
    send_background_dm,
    sync_prometheus_targets,
)


def _node_spec_changed(existing: Node, spec: NodeDef) -> bool:
    return (
        existing.ip != spec.ip
        or existing.mac != spec.mac
        or existing.install_disk != spec.install_disk
        or existing.gpus != spec.gpus
        or existing.extra_pools != spec.extra_pools
        or existing.allow_flavors != spec.allow_flavors
        or existing.pci_devices != spec.pci_devices
        or existing.power_limit_watts != spec.power_limit_watts
    )


async def retire_node(
    node_name: str,
    *,
    registry: Registry,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RetireNodeResult:
    """Transition a node to ``retiring`` (or ``retired`` once all VMs are destroyed)."""
    cfg = effective_config(config)
    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    now = clock.now()
    if node.state == "retired":
        return RetireNodeResult(
            node=node,
            completed=True,
            waiting_for_destroy=False,
            remaining_vms=0,
        )

    if node.state != "retiring":
        node = registry.update_node_state(node.name, "retiring")

    live_vms = registry.list_vms(node=node.name)
    for vm in live_vms:
        if vm.state == "start_queued":
            registry.update_vm(vm.id, state="stopped", queued_at=None)

    remaining = registry.list_vms(node=node.name)
    if not remaining:
        node = registry.update_node_state(node.name, "retired")
        await sync_prometheus_targets(registry, metrics)
        registry.record_event(
            at=now,
            kind="node_retired",
            node=node.name,
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="node_retired",
                message=render_retire_completed(node.name, env_tag=cfg.env_tag),
            )
        )
        return RetireNodeResult(
            node=node,
            completed=True,
            waiting_for_destroy=False,
            remaining_vms=0,
        )

    notified_users: list[str] = []
    seen_uids: set[int] = set()
    for vm in remaining:
        if vm.user_id in seen_uids:
            continue
        seen_uids.add(vm.user_id)
        owner = registry.get_user_by_id(vm.user_id)
        if owner is not None and not owner.deleted:
            await send_background_dm(
                notifier,
                owner,
                "node_retiring",
                render_retire_notice_dm(node.name, env_tag=cfg.env_tag),
            )
            notified_users.append(owner.username)

    return RetireNodeResult(
        node=node,
        completed=False,
        waiting_for_destroy=True,
        remaining_vms=len(remaining),
        notified_users=tuple(notified_users),
    )


async def sync_machines_from_yaml(
    machines_cfg: MachinesConfig,
    alerts: Sequence[AlertRuleFile] = (),
    *,
    registry: Registry,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
    notify_admin: bool = True,
) -> SyncMachinesResult:
    """Reconcile ``machines.yaml`` and alert rules into registry and Prometheus."""
    cfg = effective_config(config)
    registry.set_bot_state(MACHINES_CONFIG_STATE_KEY, machines_cfg.to_json())

    existing_nodes = {n.name: n for n in registry.list_nodes()}
    added: list[str] = []
    updated: list[str] = []
    retiring: list[str] = []

    for name, spec in machines_cfg.nodes.items():
        existing = existing_nodes.get(name)
        if existing is None:
            if spec.retire:
                continue
            registry.upsert_node(
                Node(
                    name=name,
                    ip=spec.ip,
                    mac=spec.mac,
                    state="pending_install",
                    install_locked=False,
                    maintenance=False,
                    onboard_step=None,
                    inventory=None,
                    templates_rev=None,
                    install_disk=spec.install_disk,
                    gpus=dict(spec.gpus),
                    extra_pools=dict(spec.extra_pools),
                    allow_flavors=spec.allow_flavors,
                    pci_devices=spec.pci_devices,
                    power_limit_watts=dict(spec.power_limit_watts),
                )
            )
            added.append(name)
            continue

        if spec.retire and existing.state not in {"retiring", "retired"}:
            await retire_node(
                name,
                registry=registry,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            retiring.append(name)
            continue

        if _node_spec_changed(existing, spec):
            registry.upsert_node(
                Node(
                    name=existing.name,
                    ip=spec.ip,
                    mac=spec.mac,
                    state=existing.state,
                    install_locked=existing.install_locked,
                    maintenance=existing.maintenance,
                    onboard_step=existing.onboard_step,
                    inventory=existing.inventory,
                    templates_rev=existing.templates_rev,
                    install_disk=spec.install_disk,
                    gpus=dict(spec.gpus),
                    extra_pools=dict(spec.extra_pools),
                    allow_flavors=spec.allow_flavors,
                    pci_devices=spec.pci_devices,
                    power_limit_watts=dict(spec.power_limit_watts),
                )
            )
            updated.append(name)

    for name, existing in existing_nodes.items():
        if name not in machines_cfg.nodes and existing.state not in {
            "retiring",
            "retired",
        }:
            await retire_node(
                name,
                registry=registry,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            retiring.append(name)

    alerts_synced = False
    if alerts:
        await metrics.sync_alerts(alerts)
        alerts_synced = True

    if updated:
        await sync_prometheus_targets(registry, metrics)

    result = SyncMachinesResult(
        added=tuple(added),
        updated=tuple(updated),
        retiring=tuple(retiring),
        alerts_synced=alerts_synced,
    )
    if notify_admin and (added or updated or retiring or alerts_synced):
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="machines_synced",
                message=render_node_sync_admin(result, env_tag=cfg.env_tag),
            )
        )

    return result


async def onboard_node(
    node_name: str,
    *,
    registry: Registry,
    provisioner: NodeProvisioner,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> OnboardNodeResult:
    """Run automated onboarding steps for a Proxmox node and publish it as ``active``."""
    cfg = effective_config(config)
    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    machines_cfg = get_machines_config(registry)
    node_def = machines_cfg.nodes.get(node.name)
    if node_def is None:
        node_def = NodeDef(
            name=node.name,
            ip=node.ip,
            mac=node.mac or "00:00:00:00:00:00",
            install_disk=node.install_disk or "/dev/sda",
            gpus=dict(node.gpus),
            extra_pools=dict(node.extra_pools),
            allow_flavors=node.allow_flavors,
            pci_devices=node.pci_devices,
            power_limit_watts=dict(node.power_limit_watts),
        )

    target_name = node.name
    now = clock.now()
    node = registry.update_node_state(
        target_name, "onboarding", onboard_step="starting"
    )
    completed_steps: list[str] = []
    current_step = "starting"

    def _on_step(step: str) -> None:
        nonlocal current_step
        current_step = step
        completed_steps.append(step)
        registry.update_node_state(target_name, "onboarding", onboard_step=step)

    try:
        inventory = await provisioner.onboard_node(
            node,
            node_def,
            machines_cfg.gpu_types,
            machines_cfg.flavors,
            on_step=_on_step,
        )
        if not inventory.iommu_isolated:
            raise StateError("IOMMU グループが他のデバイスと分離されていません")

        detected_counts = Counter(g.gpu_type for g in inventory.gpus)
        for gpu_type, expected_count in node_def.gpus.items():
            actual = detected_counts.get(gpu_type, 0)
            if actual < expected_count:
                raise StateError(
                    f"GPU '{gpu_type}' の検出枚数（{actual}）が定義（{expected_count}）より少ないです"
                )

        registry.update_node_inventory(node.name, inventory)
        node = registry.update_node_state(node.name, "active", onboard_step="completed")
        await sync_prometheus_targets(registry, metrics)
    except Exception as exc:
        registry.record_event(
            at=now,
            kind="node_onboard_failed",
            node=node.name,
            payload={"step": current_step, "error": str(exc)},
        )
        failed_res = OnboardNodeResult(
            node=node,
            completed_steps=tuple(completed_steps),
            failed_step=current_step,
            error=str(exc),
        )
        msg = render_onboard_result(failed_res, env_tag=cfg.env_tag)
        await notifier.send(
            Notification(
                destination="channel:admin", kind="onboard_failed", message=msg
            )
        )
        await notifier.send(
            Notification(
                destination="channel:alerts", kind="onboard_failed", message=msg
            )
        )
        return failed_res

    registry.record_event(
        at=now,
        kind="node_onboarded",
        node=node.name,
        payload={"steps": completed_steps},
    )
    result = OnboardNodeResult(
        node=node,
        completed_steps=tuple(completed_steps),
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="node_onboarded",
            message=render_onboard_result(result, env_tag=cfg.env_tag),
        )
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="node_published",
            message=render_activity_node_published(node.name, env_tag=cfg.env_tag),
        )
    )
    return result


async def maintenance_control(
    actor: Actor,
    node_name: str,
    enabled: bool,
    *,
    registry: Registry,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> MaintenanceResult:
    """Toggle maintenance mode on a node and update Prometheus targets immediately."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    admin_name = actor_display_name(actor, admin_user)

    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    updated = registry.set_node_maintenance(node.name, enabled)
    await sync_prometheus_targets(registry, metrics)

    now = clock.now()
    registry.record_event(
        at=now,
        kind="node_maintenance",
        user_id=admin_user.id if admin_user else None,
        node=updated.name,
        payload={"maintenance": enabled},
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="node_maintenance",
            message=render_activity_maintenance(
                updated.name, enabled, admin_name, env_tag=cfg.env_tag
            ),
        )
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="node_maintenance",
            message=render_admin_maintenance(
                updated.name, enabled, admin_name, env_tag=cfg.env_tag
            ),
        )
    )
    return MaintenanceResult(node=updated, maintenance=enabled)
