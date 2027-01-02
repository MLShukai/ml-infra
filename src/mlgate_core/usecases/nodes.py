"""Proxmox node lifecycle use cases: sync, onboard, retire, and maintenance."""

from collections import Counter
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext

from mlgate_core.errors import NotFoundError, StateError
from mlgate_core.machines import ExtraPoolName, MachinesConfig, NodeDef
from mlgate_core.ports import (
    Clock,
    Hypervisor,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
)
from mlgate_core.render import (
    render_activity_maintenance,
    render_activity_node_published,
    render_activity_node_reboot,
    render_admin_extra_pool_wiped,
    render_admin_maintenance,
    render_admin_node_reboot,
    render_node_rebooting_dm,
    render_node_sync_admin,
    render_onboard_result,
    render_retire_completed,
    render_retire_notice_dm,
    render_retire_queue_cancelled_dm,
    render_template_rebuild_result,
)
from mlgate_core.types import (
    Actor,
    AlertRuleFile,
    CoreConfig,
    MaintenanceResult,
    Node,
    NodeState,
    Notification,
    OnboardNodeResult,
    RebootNodeResult,
    RebuildNodeTemplatesResult,
    RetireNodeResult,
    SyncMachinesResult,
    WipeExtraPoolResult,
)
from mlgate_core.usecases._common import (
    MACHINES_CONFIG_STATE_KEY,
    actor_display_name,
    effective_config,
    get_machines_config,
    load_node_template_vmids,
    node_template_rebuild_failed_at_key,
    require_admin_actor,
    save_node_template_vmids,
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
        or existing.desktop_display_pci != spec.desktop_display_pci
        or existing.cpu_label != spec.cpu_label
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

    pinned_queued_vms = [
        vm
        for vm in registry.list_vms(states=frozenset({"create_queued"}))
        if vm.requested_node == node.name
    ]
    notified_users: list[str] = []
    notified_uids: set[int] = set()
    for qvm in pinned_queued_vms:
        registry.update_vm(
            qvm.id,
            state="destroyed",
            queued_at=None,
            destroyed_at=now,
        )
        registry.record_event(
            at=now,
            kind="vm_queue_cancelled_node_retiring",
            user_id=qvm.user_id,
            vm_id=qvm.id,
            node=node.name,
            payload={"flavor": qvm.flavor, "ip": qvm.ip},
        )
        owner = registry.get_user_by_id(qvm.user_id)
        if owner is not None and not owner.deleted:
            await send_background_dm(
                notifier,
                owner,
                "node_retiring_queue_cancelled",
                render_retire_queue_cancelled_dm(
                    node.name, qvm.name, env_tag=cfg.env_tag
                ),
            )
            if owner.id not in notified_uids:
                notified_uids.add(owner.id)
                notified_users.append(owner.username)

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
            notified_users=tuple(notified_users),
        )

    retire_notice_uids: set[int] = set()
    for vm in remaining:
        if vm.user_id in retire_notice_uids:
            continue
        retire_notice_uids.add(vm.user_id)
        owner = registry.get_user_by_id(vm.user_id)
        if owner is not None and not owner.deleted:
            await send_background_dm(
                notifier,
                owner,
                "node_retiring",
                render_retire_notice_dm(node.name, env_tag=cfg.env_tag),
            )
            if owner.id not in notified_uids:
                notified_uids.add(owner.id)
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
                    desktop_display_pci=spec.desktop_display_pci,
                    cpu_label=spec.cpu_label,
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
                    desktop_display_pci=spec.desktop_display_pci,
                    cpu_label=spec.cpu_label,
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
    node_def = _node_def_for_node(node, machines_cfg)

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
        save_node_template_vmids(registry, node.name, {})
        registry.update_node_templates_rev(node.name, clock.now().isoformat())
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


REBOOTABLE_NODE_STATES: frozenset[NodeState] = frozenset({"active", "retiring"})


async def reboot_node(
    actor: Actor,
    node_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RebootNodeResult:
    """Request a physical Proxmox VE node reboot (admin only)."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    admin_name = actor_display_name(actor, admin_user)

    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")
    if node.state not in REBOOTABLE_NODE_STATES:
        raise StateError(
            f"ノード '{node.name}' は現在 '{node.state}' のため再起動できません"
            "（active / retiring のみ実行可能）"
        )

    running_vms = registry.list_vms(node=node.name, states=frozenset({"running"}))
    running_vm_names = tuple(vm.name for vm in running_vms)

    await hypervisor.reboot_node(node)

    now = clock.now()
    registry.record_event(
        at=now,
        kind="node_reboot_requested",
        user_id=admin_user.id if admin_user is not None else None,
        node=node.name,
        payload={
            "running_vms": list(running_vm_names),
            "maintenance": node.maintenance,
        },
    )

    vms_by_owner: dict[int, list[str]] = {}
    for vm in running_vms:
        vms_by_owner.setdefault(vm.user_id, []).append(vm.name)

    notified_users: list[str] = []
    for owner_id, owner_vm_names in vms_by_owner.items():
        owner = registry.get_user_by_id(owner_id)
        if owner is not None and not owner.deleted:
            await send_background_dm(
                notifier,
                owner,
                "node_rebooting",
                render_node_rebooting_dm(
                    node.name,
                    owner_vm_names,
                    maintenance=node.maintenance,
                    env_tag=cfg.env_tag,
                ),
            )
            notified_users.append(owner.username)

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="node_reboot_requested",
            message=render_activity_node_reboot(
                node.name, admin_name, running_vm_names, env_tag=cfg.env_tag
            ),
        )
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="node_reboot_requested",
            message=render_admin_node_reboot(
                node.name, admin_name, running_vm_names, env_tag=cfg.env_tag
            ),
        )
    )
    return RebootNodeResult(
        node=node,
        running_vms=running_vm_names,
        notified_users=tuple(notified_users),
    )


def _node_def_for_node(node: Node, machines_cfg: MachinesConfig) -> NodeDef:
    existing = machines_cfg.nodes.get(node.name)
    if existing is not None:
        return existing
    return NodeDef(
        name=node.name,
        ip=node.ip,
        mac=node.mac or "00:00:00:00:00:00",
        install_disk=node.install_disk or "/dev/sda",
        gpus=dict(node.gpus),
        extra_pools=dict(node.extra_pools),
        allow_flavors=node.allow_flavors,
        pci_devices=node.pci_devices,
        power_limit_watts=dict(node.power_limit_watts),
        desktop_display_pci=node.desktop_display_pci,
        cpu_label=node.cpu_label,
    )


async def rebuild_node_templates(
    node_name: str,
    *,
    registry: Registry,
    provisioner: NodeProvisioner,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
    state_lock: AbstractAsyncContextManager[object] | None = None,
) -> RebuildNodeTemplatesResult:
    """Rebuild VM templates on an active node without holding ``state_lock`` during SSH builds."""
    cfg = effective_config(config)
    lock_cm: AbstractAsyncContextManager[object] = (
        state_lock if state_lock is not None else nullcontext()
    )

    async with lock_cm:
        node = registry.get_node(node_name.strip())
        if node is None:
            raise NotFoundError(f"ノード '{node_name}' が見つかりません")
        if node.state != "active":
            raise StateError(
                f"ノード '{node.name}' は active ではないためテンプレート再構築できません（現在: {node.state}）"
            )
        machines_cfg = get_machines_config(registry)
        node_def = _node_def_for_node(node, machines_cfg)
        current_vmids = load_node_template_vmids(registry, node.name)
        revision = clock.now().isoformat()

    # Slow remote template build executes completely outside state_lock.
    try:
        outcome = await provisioner.rebuild_templates(
            node,
            node_def,
            machines_cfg.gpu_types,
            active_vmids=current_vmids,
            revision=revision,
        )
    except Exception as exc:
        err_text = str(exc)
        async with lock_cm:
            fail_now = clock.now()
            registry.set_bot_state(
                node_template_rebuild_failed_at_key(node.name), fail_now.isoformat()
            )
            registry.record_event(
                at=fail_now,
                kind="node_templates_rebuild_failed",
                node=node.name,
                payload={"revision": revision, "error": err_text},
            )
            latest_node = registry.get_node(node.name) or node
            failed_res = RebuildNodeTemplatesResult(
                node=latest_node,
                revision=revision,
                active_vmids=dict(current_vmids),
                error=err_text,
            )
            msg = render_template_rebuild_result(failed_res, env_tag=cfg.env_tag)
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="templates_rebuild_failed",
                    message=msg,
                )
            )
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="templates_rebuild_failed",
                    message=msg,
                )
            )
        return failed_res

    merged_vmids = {**current_vmids, **outcome.active_vmids}
    aborted_res: RebuildNodeTemplatesResult | None = None
    updated_node: Node | None = None
    async with lock_cm:
        latest = registry.get_node(node.name)
        if latest is None or latest.state != "active":
            state_label = latest.state if latest is not None else "missing"
            abort_err = (
                f"テンプレート構築中にノード '{node.name}' の状態が '{state_label}' "
                "へ変化したため切替を中止しました"
            )
            registry.record_event(
                at=clock.now(),
                kind="node_templates_rebuild_failed",
                node=node.name,
                payload={"revision": outcome.revision, "error": abort_err},
            )
            aborted_res = RebuildNodeTemplatesResult(
                node=latest or node,
                revision=outcome.revision,
                active_vmids=dict(current_vmids),
                error=abort_err,
            )
        else:
            save_node_template_vmids(registry, node.name, merged_vmids)
            updated_node = registry.update_node_templates_rev(
                node.name, outcome.revision
            )
            registry.set_bot_state(node_template_rebuild_failed_at_key(node.name), None)

    if aborted_res is not None:
        try:
            await provisioner.cleanup_unused_templates(
                aborted_res.node, active_vmids=current_vmids
            )
        except Exception:
            pass
        return aborted_res
    assert updated_node is not None

    # Garbage-collect unreferenced old template generations outside state_lock.
    removed_vmids: tuple[int, ...] = ()
    retained_vmids: tuple[int, ...] = ()
    cleanup_error: str | None = None
    try:
        cleanup = await provisioner.cleanup_unused_templates(
            updated_node, active_vmids=merged_vmids
        )
        removed_vmids = cleanup.removed_vmids
        retained_vmids = cleanup.retained_vmids
    except Exception as exc:
        cleanup_error = str(exc)

    result = RebuildNodeTemplatesResult(
        node=updated_node,
        revision=outcome.revision,
        active_vmids=merged_vmids,
        built_templates=outcome.built_templates,
        removed_vmids=removed_vmids,
        retained_vmids=retained_vmids,
        cleanup_error=cleanup_error,
    )
    async with lock_cm:
        registry.record_event(
            at=clock.now(),
            kind="node_templates_rebuilt",
            node=updated_node.name,
            payload={
                "revision": outcome.revision,
                "active_vmids": merged_vmids,
                "removed_vmids": list(removed_vmids),
                "retained_vmids": list(retained_vmids),
                "cleanup_error": cleanup_error,
            },
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="templates_rebuilt",
                message=render_template_rebuild_result(result, env_tag=cfg.env_tag),
            )
        )
    return result


_WIPEABLE_NODE_STATES = frozenset({"pending_install", "installing", "onboarding"})


async def wipe_node_extra_pool(
    actor: Actor,
    node_name: str,
    pool_name: ExtraPoolName,
    *,
    registry: Registry,
    provisioner: NodeProvisioner,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> WipeExtraPoolResult:
    """Safely wipe an unmounted extra-pool disk on a non-active, VM-free node."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)

    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    if node.state not in _WIPEABLE_NODE_STATES:
        raise StateError(
            f"ノード '{node.name}' は現在 '{node.state}' のため追加プールを初期化できません"
            "（pending_install / installing / onboarding のみ実行可能）"
        )

    live_vms = registry.list_vms(node=node.name)
    if live_vms:
        raise StateError(
            f"ノード '{node.name}' には未破棄 VM が {len(live_vms)} 台残っているため初期化できません"
        )

    machines_cfg = get_machines_config(registry)
    node_def = _node_def_for_node(node, machines_cfg)

    pool_def = node_def.extra_pools.get(pool_name)
    if pool_def is None:
        raise NotFoundError(
            f"ノード '{node.name}' に追加プール '{pool_name}' は定義されていません"
        )

    resolved_device = await provisioner.wipe_extra_pool(node, node_def, pool_name)
    result = WipeExtraPoolResult(
        node=node,
        pool=pool_name,
        device=pool_def.device,
        resolved_device=resolved_device,
    )
    registry.record_event(
        at=clock.now(),
        kind="node_extra_pool_wiped",
        user_id=admin_user.id if admin_user is not None else None,
        node=node.name,
        payload={
            "pool": pool_name,
            "device": pool_def.device,
            "resolved_device": resolved_device,
        },
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="node_extra_pool_wiped",
            message=render_admin_extra_pool_wiped(result, env_tag=cfg.env_tag),
        )
    )
    return result
