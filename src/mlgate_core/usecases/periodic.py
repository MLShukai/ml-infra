"""Periodic 1m, 5m, and 1h background orchestration use cases."""

from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    Hypervisor,
    MetricsClient,
    Notifier,
    Registry,
    SelfUpdater,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_vm_expired,
    render_activity_vm_poweroff,
    render_admin_vm_missing,
    render_backup_failed_alert,
    render_expired_dm,
    render_expiring_dm,
    render_git_sync_admin,
    render_node_sync_admin,
    render_poweroff_dm,
    render_self_update_failed,
    render_self_updated,
)
from mlgate_core.scheduler import compute_blocked_gpu_pairs
from mlgate_core.types import (
    CoreConfig,
    NodeStorageMetric,
    Notification,
    Periodic1hResult,
    Periodic1mResult,
    Periodic5mResult,
    ReadmeSyncResult,
    StatusBoardSyncResult,
    SyncMachinesResult,
    UpdateResult,
    Vm,
)
from mlgate_core.usecases._common import (
    LAST_ALERTS_HASH_KEY,
    LAST_FAILED_COMMIT_KEY,
    LAST_GIT_SHA_KEY,
    LAST_UPDATED_COMMIT_KEY,
    effective_config,
    get_machines_config,
    rebuild_tailscale_acl,
    send_background_dm,
    sync_prometheus_targets,
)
from mlgate_core.usecases.nodes import retire_node, sync_machines_from_yaml
from mlgate_core.usecases.status import sync_readme_channel, sync_status_board
from mlgate_core.usecases.users import process_due_deletions
from mlgate_core.usecases.vms import dispatch_queue
from mlgate_core.validation import parse_setting_seconds, resolve_setting


async def run_1m_tasks(
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    status_channel_id: str = "channel:status",
    config: CoreConfig | None = None,
) -> Periodic1mResult:
    """Run 1m periodic tasks: expiring DMs, expiry shutdown, VM status sync, queue, storage, status board."""
    cfg = effective_config(config)
    now = clock.now()
    settings = registry.list_settings()
    machines_cfg = get_machines_config(registry)
    errors: list[tuple[str, str]] = []

    expiring_notified = 0
    expired_shutdown = 0
    poweroff_synced = 0
    missing_synced = 0

    all_live_vms = registry.list_vms()
    active_nodes = registry.list_nodes(states=frozenset({"active"}))
    running_vms = [v for v in all_live_vms if v.state == "running"]
    queued_vms = [
        v for v in all_live_vms if v.state in {"create_queued", "start_queued"}
    ]
    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        active_nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )

    # 1. Expiring DMs
    for vm in running_vms:
        if vm.expires_at is None or vm.expiring_notified or vm.expires_at <= now:
            continue
        exp_raw, _ = resolve_setting(
            "notify.expiring_before", settings, node=vm.node, flavor=vm.flavor
        )
        exp_s = parse_setting_seconds("notify.expiring_before", exp_raw)
        if exp_s <= 0 or (vm.expires_at - now).total_seconds() > exp_s:
            continue
        owner = registry.get_user_by_id(vm.user_id)
        if owner is None or owner.deleted:
            continue
        flavor = machines_cfg.flavors.get(vm.flavor)
        has_queue = (
            flavor is not None
            and vm.node is not None
            and any((vm.node, gt) in blocked for gt in flavor.gpus)
        )
        await send_background_dm(
            notifier,
            owner,
            "expiring",
            render_expiring_dm(vm, has_queue=has_queue, env_tag=cfg.env_tag),
        )
        registry.update_vm(vm.id, expiring_notified=True)
        expiring_notified += 1

    # 2. Expired auto-shutdown
    expired_ids: set[int] = set()
    for vm in running_vms:
        if vm.expires_at is None or vm.expires_at > now:
            continue
        if vm.node is None or vm.vmid is None:
            continue
        node = registry.get_node(vm.node)
        if node is None:
            continue
        try:
            await rebuild_tailscale_acl(
                registry, tailscale, cfg, exclude_vm_ids=frozenset({vm.id})
            )
            await sync_prometheus_targets(
                registry, metrics, exclude_vm_ids=frozenset({vm.id})
            )
            timeout_raw, _ = resolve_setting(
                "shutdown.timeout", settings, node=node.name
            )
            timeout_s = parse_setting_seconds("shutdown.timeout", timeout_raw)
            await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)
            updated = registry.update_vm(
                vm.id,
                state="stopped",
                assigned_gpus=None,
                started_at=None,
                expires_at=None,
                expiring_notified=False,
            )
            expired_ids.add(vm.id)
            expired_shutdown += 1

            owner = registry.get_user_by_id(vm.user_id)
            owner_name = owner.username if owner else str(vm.user_id)
            if owner is not None and not owner.deleted:
                await send_background_dm(
                    notifier,
                    owner,
                    "expired_shutdown",
                    render_expired_dm(updated, env_tag=cfg.env_tag),
                )
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="expired_shutdown",
                    message=render_activity_vm_expired(
                        updated.name, owner_name, env_tag=cfg.env_tag
                    ),
                )
            )
            registry.record_event(
                at=now,
                kind="vm_expired_shutdown",
                user_id=vm.user_id,
                vm_id=vm.id,
                node=node.name,
            )
        except Exception as exc:
            errors.append((node.name, str(exc)))

    # 3. Per-node isolated get_vm_status (guest sudo poweroff & missing sync)
    vms_by_node: dict[str, list[Vm]] = {}
    for vm in running_vms:
        if vm.id in expired_ids or vm.node is None or vm.vmid is None:
            continue
        vms_by_node.setdefault(vm.node, []).append(vm)

    acl_dirty = False
    for node_name, node_vms in vms_by_node.items():
        node = registry.get_node(node_name)
        if node is None:
            continue
        for vm in node_vms:
            assert vm.vmid is not None
            try:
                status = await hypervisor.get_vm_status(node, vmid=vm.vmid)
            except Exception as exc:
                errors.append((node.name, str(exc)))
                break

            if status == "stopped":
                updated = registry.update_vm(
                    vm.id,
                    state="stopped",
                    assigned_gpus=None,
                    started_at=None,
                    expires_at=None,
                    expiring_notified=False,
                )
                acl_dirty = True
                poweroff_synced += 1
                owner = registry.get_user_by_id(vm.user_id)
                owner_name = owner.username if owner else str(vm.user_id)
                if owner is not None and not owner.deleted:
                    await send_background_dm(
                        notifier,
                        owner,
                        "guest_poweroff",
                        render_poweroff_dm(updated, env_tag=cfg.env_tag),
                    )
                await notifier.send(
                    Notification(
                        destination="channel:activity",
                        kind="guest_poweroff",
                        message=render_activity_vm_poweroff(
                            updated.name, owner_name, env_tag=cfg.env_tag
                        ),
                    )
                )
                registry.record_event(
                    at=now,
                    kind="vm_guest_poweroff",
                    user_id=vm.user_id,
                    vm_id=vm.id,
                    node=node.name,
                )
            elif status == "missing":
                updated = registry.update_vm(
                    vm.id,
                    state="stopped",
                    assigned_gpus=None,
                    started_at=None,
                    expires_at=None,
                    expiring_notified=False,
                )
                acl_dirty = True
                missing_synced += 1
                await notifier.send(
                    Notification(
                        destination="channel:admin",
                        kind="vm_missing",
                        message=render_admin_vm_missing(updated, env_tag=cfg.env_tag),
                    )
                )
                registry.record_event(
                    at=now,
                    kind="vm_missing",
                    user_id=vm.user_id,
                    vm_id=vm.id,
                    node=node.name,
                )

    if acl_dirty:
        await rebuild_tailscale_acl(registry, tailscale, cfg)
        await sync_prometheus_targets(registry, metrics)

    # 4. Dispatch freed queue
    dispatched_vms = await dispatch_queue(
        registry=registry,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )

    # 5. Per-node isolated storage collection
    storage_metrics: list[NodeStorageMetric] = []
    for node in registry.list_nodes(states=frozenset({"active", "retiring"})):
        try:
            storage_metrics.extend(await hypervisor.get_node_storage(node))
        except Exception as exc:
            errors.append((node.name, str(exc)))

    storage_published = 0
    if storage_metrics:
        try:
            await metrics.publish_node_storage(storage_metrics)
            storage_published = len(storage_metrics)
        except Exception as exc:
            errors.append(("metrics", str(exc)))

    # 6. Status board sync
    status_res: StatusBoardSyncResult | None = None
    try:
        status_res = await sync_status_board(
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            channel_id=status_channel_id,
            config=cfg,
        )
    except Exception as exc:
        errors.append(("status_board", str(exc)))

    return Periodic1mResult(
        expiring_notified=expiring_notified,
        expired_shutdown=expired_shutdown,
        poweroff_synced=poweroff_synced,
        missing_synced=missing_synced,
        dispatched=len(dispatched_vms),
        storage_published=storage_published,
        status_sync=status_res,
        errors=tuple(errors),
    )


async def run_5m_tasks(
    *,
    git_source: GitSource,
    registry: Registry,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    self_updater: SelfUpdater | None = None,
    config: CoreConfig | None = None,
) -> Periodic5mResult:
    """Run 5-minute git sync (``machines.yaml`` / ``alerts/``) and optional self-update."""
    cfg = effective_config(config)
    git_state = git_source.fetch_and_check()

    if git_state.error:
        last_failed = registry.get_bot_state(LAST_FAILED_COMMIT_KEY)
        if last_failed != git_state.commit_sha:
            registry.set_bot_state(LAST_FAILED_COMMIT_KEY, git_state.commit_sha)
            err_msg = render_node_sync_admin(
                SyncMachinesResult(error=git_state.error),
                env_tag=cfg.env_tag,
            )
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="git_sync_failed",
                    message=err_msg,
                )
            )
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="git_sync_failed",
                    message=err_msg,
                )
            )
        return Periodic5mResult(git_synced=False, error=git_state.error)

    prev_sha = registry.get_bot_state(LAST_GIT_SHA_KEY)
    prev_alerts_hash = registry.get_bot_state(LAST_ALERTS_HASH_KEY)
    sha_changed = prev_sha != git_state.commit_sha
    alerts_changed = prev_alerts_hash != git_state.alerts_hash
    sync_result: SyncMachinesResult | None = None
    git_synced = False

    if (sha_changed or alerts_changed) and git_state.machines_config is not None:
        sync_result = await sync_machines_from_yaml(
            git_state.machines_config,
            git_state.alerts if alerts_changed else (),
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
            notify_admin=False,
        )
        registry.set_bot_state(LAST_GIT_SHA_KEY, git_state.commit_sha)
        registry.set_bot_state(LAST_ALERTS_HASH_KEY, git_state.alerts_hash)
        git_synced = True

    readme_sync: ReadmeSyncResult | None = None
    if git_state.readme_markdown is not None:
        readme_sync = await sync_readme_channel(
            git_state.readme_markdown,
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )

    has_sync_diff = sync_result is not None and bool(
        sync_result.added
        or sync_result.updated
        or sync_result.retiring
        or sync_result.alerts_synced
    )
    if git_synced and (sha_changed or has_sync_diff):
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="git_synced",
                message=render_git_sync_admin(
                    branch=git_state.branch,
                    old_sha=prev_sha,
                    new_sha=git_state.commit_sha,
                    commit_subject=git_state.commit_subject,
                    sync_result=sync_result,
                    readme_sync=readme_sync,
                    ci_passed=git_state.ci_passed,
                    env_tag=cfg.env_tag,
                ),
            )
        )

    update_res: UpdateResult | None = None
    last_updated = registry.get_bot_state(LAST_UPDATED_COMMIT_KEY)
    if (
        self_updater is not None
        and last_updated != git_state.commit_sha
        and git_state.ci_passed is not False
    ):
        active_nodes = registry.list_nodes(states=frozenset({"active"}))
        update_res = await self_updater.check_and_update(
            commit_sha=git_state.commit_sha,
            active_nodes=active_nodes,
        )
        if not update_res.skipped:
            registry.set_bot_state(LAST_UPDATED_COMMIT_KEY, git_state.commit_sha)
            if not update_res.notified:
                if update_res.rolled_back or update_res.error:
                    msg = render_self_update_failed(
                        update_res.error, env_tag=cfg.env_tag
                    )
                    await notifier.send(
                        Notification(
                            destination="channel:admin",
                            kind="self_update_failed",
                            message=msg,
                        )
                    )
                    await notifier.send(
                        Notification(
                            destination="channel:alerts",
                            kind="self_update_failed",
                            message=msg,
                        )
                    )
                elif update_res.updated:
                    msg = render_self_updated(
                        update_res.new_sha,
                        old_sha=update_res.old_sha,
                        env_tag=cfg.env_tag,
                    )
                    await notifier.send(
                        Notification(
                            destination="channel:admin",
                            kind="self_updated",
                            message=msg,
                        )
                    )

    return Periodic5mResult(
        git_synced=git_synced,
        sync_result=sync_result,
        readme_sync=readme_sync,
        self_update=update_res,
    )


async def run_1h_tasks(
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    backup: BackupRunner,
    clock: Clock,
    config: CoreConfig | None = None,
) -> Periodic1hResult:
    """Run 1-hour due deletions, retiring node completion, reconcile, and restic backup."""
    cfg = effective_config(config)

    due_res = await process_due_deletions(
        registry=registry,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )

    retried_retired = 0
    for node in registry.list_nodes(states=frozenset({"retiring"})):
        res = await retire_node(
            node.name,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        if res.completed:
            retried_retired += 1

    await rebuild_tailscale_acl(registry, tailscale, cfg)
    await sync_prometheus_targets(registry, metrics)
    reconciled_vms = len(registry.list_vms(states=frozenset({"running"})))

    backup_res = await backup.run_backup()
    if not backup_res.local_ok or not backup_res.remote_ok:
        await notifier.send(
            Notification(
                destination="channel:alerts",
                kind="backup_failed",
                message=render_backup_failed_alert(backup_res, env_tag=cfg.env_tag),
            )
        )

    return Periodic1hResult(
        due_deletions=due_res,
        retried_retired_nodes=retried_retired,
        reconciled_vms=reconciled_vms,
        backup=backup_res,
    )
