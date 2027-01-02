"""Periodic 1m, 5m, and 1h background orchestration use cases."""

import asyncio
import json
import logging
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast

from mlgate_core.errors import NotFoundError, StateError
from mlgate_core.machines import MachinesConfig, resolve_gpu_power_limits
from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    Hypervisor,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
    SelfUpdater,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_vm_auto_restarted,
    render_activity_vm_expired,
    render_activity_vm_poweroff,
    render_admin_vm_auto_restart_failed,
    render_admin_vm_missing,
    render_backup_failed_alert,
    render_expired_dm,
    render_expiring_dm,
    render_git_sync_admin,
    render_gpu_power_limit_check_failed_alert,
    render_gpu_power_limit_reset_alert,
    render_gpu_power_limit_reset_dm,
    render_node_reboot_restarted_dm,
    render_node_sync_admin,
    render_poweroff_dm,
    render_self_update_failed,
    render_self_updated,
)
from mlgate_core.scheduler import (
    LAST_1H_RUN_AT_KEY,
    build_vm_firewall_rules,
    compute_blocked_gpu_pairs,
    is_node_blocked_for_flavor,
    is_template_rebuild_due,
    parse_iso_utc,
    plan_vm_passthrough_gpus,
    vm_effective_flavor,
)
from mlgate_core.types import (
    BackupResult,
    CoreConfig,
    DueDeletionsResult,
    GpuPowerLimitEntry,
    Node,
    NodeStorageMetric,
    Notification,
    Periodic1hResult,
    Periodic1mResult,
    Periodic5mResult,
    PeriodicTemplateRebuildResult,
    ReadmeSyncResult,
    RebuildNodeTemplatesResult,
    StatusBoardSyncResult,
    SyncMachinesResult,
    UpdateResult,
    User,
    Vm,
)
from mlgate_core.usecases._common import (
    LAST_ALERTS_HASH_KEY,
    LAST_GIT_SHA_KEY,
    LAST_GIT_SYNC_FAILED_COMMIT_KEY,
    LAST_UPDATED_COMMIT_KEY,
    clear_vm_auto_restart_state,
    clear_vm_firewall_state,
    clear_vm_power_limit_state,
    effective_config,
    encode_power_limits,
    ensure_smb_secret,
    get_machines_config,
    node_template_rebuild_failed_at_key,
    power_limit_fail_state_key,
    power_limit_target_state_key,
    rebuild_tailscale_acl,
    record_vm_auto_restart_at,
    record_vm_firewall_peers,
    record_vm_power_limit_target,
    resolve_same_user_peer_ips,
    resolve_shutdown_timeout_s,
    resolve_vm_gpu_slice,
    send_background_dm,
    sync_prometheus_targets,
    sync_user_vm_firewalls,
    vm_auto_restart_at_state_key,
    vm_auto_restart_fail_state_key,
)
from mlgate_core.usecases.nodes import (
    rebuild_node_templates,
    retire_node,
    sync_machines_from_yaml,
)
from mlgate_core.usecases.status import sync_readme_channel, sync_status_board
from mlgate_core.usecases.users import process_due_deletions
from mlgate_core.usecases.vms import dispatch_queue
from mlgate_core.validation import parse_setting_seconds, resolve_setting

_LOGGER = logging.getLogger(__name__)
_NODE_REBOOT_CLOCK_TOLERANCE_S = 5


def _was_stopped_after_node_reboot(
    vm: Vm,
    *,
    node_boot_at: datetime,
    registry: Registry,
) -> bool:
    """Return True if ``node_boot_at`` is strictly after ``vm``'s latest boot/recovery."""
    recovered_at = parse_iso_utc(
        registry.get_bot_state(vm_auto_restart_at_state_key(vm.id))
    )
    if vm.started_at is not None and recovered_at is not None:
        active_since = max(vm.started_at, recovered_at)
    else:
        active_since = vm.started_at or recovered_at
    if active_since is None:
        return False
    return node_boot_at > active_since + timedelta(
        seconds=_NODE_REBOOT_CLOCK_TOLERANCE_S
    )


async def _emit_auto_restart_failure(
    *,
    node: Node,
    vm: Vm,
    owner_name: str,
    error_text: str,
    node_uptime_s: int,
    registry: Registry,
    notifier: Notifier,
    now: datetime,
    cfg: CoreConfig,
    errors: list[tuple[str, str]],
) -> None:
    errors.append((node.name, f"auto_restart:{vm.name}: {error_text}"))
    fail_key = vm_auto_restart_fail_state_key(vm.id)
    if registry.get_bot_state(fail_key) == "failed":
        return
    msg_id = await notifier.send(
        Notification(
            destination="channel:alerts",
            kind="vm_auto_restart_failed",
            message=render_admin_vm_auto_restart_failed(
                vm, owner_name, error_text, env_tag=cfg.env_tag
            ),
        )
    )
    if msg_id is not None:
        registry.set_bot_state(fail_key, "failed")
    registry.record_event(
        at=now,
        kind="vm_auto_restart_failed",
        user_id=vm.user_id,
        vm_id=vm.id,
        node=node.name,
        payload={"error": error_text, "node_uptime_s": node_uptime_s},
    )


async def _auto_restart_vm_after_node_reboot(
    *,
    node: Node,
    vm: Vm,
    owner: User,
    node_uptime_s: int,
    machines_cfg: MachinesConfig,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    notifier: Notifier,
    now: datetime,
    cfg: CoreConfig,
    errors: list[tuple[str, str]],
) -> bool:
    """Restart a VM that was ``running`` before a physical node reboot."""
    assert vm.vmid is not None
    flavor = vm_effective_flavor(vm, machines_cfg.flavors)
    if flavor is None:
        await _emit_auto_restart_failure(
            node=node,
            vm=vm,
            owner_name=owner.username,
            error_text=f"不明な Flavor です: '{vm.flavor}'",
            node_uptime_s=node_uptime_s,
            registry=registry,
            notifier=notifier,
            now=now,
            cfg=cfg,
            errors=errors,
        )
        return False

    gpu_slice = resolve_vm_gpu_slice(
        node,
        vm,
        flavor,
        registry=registry,
        flavors=machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )
    if gpu_slice is None:
        await _emit_auto_restart_failure(
            node=node,
            vm=vm,
            owner_name=owner.username,
            error_text=f"ノード '{node.name}' で GPU 割り当てを解決できませんでした",
            node_uptime_s=node_uptime_s,
            registry=registry,
            notifier=notifier,
            now=now,
            cfg=cfg,
            errors=errors,
        )
        return False

    pci_plan = plan_vm_passthrough_gpus(node, gpu_slice, vm.image)
    gpu_power_limits = resolve_gpu_power_limits(node, machines_cfg.gpu_types, flavor)
    peer_ips = resolve_same_user_peer_ips(
        registry,
        owner.id,
        exclude_vm_ids=frozenset({vm.id}),
        self_ip=vm.ip,
    )
    firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm.ip)
    start_attempted = False
    try:
        smb_secret = await ensure_smb_secret(smb, owner)
        start_attempted = True
        await hypervisor.start_vm(
            node,
            vmid=vm.vmid,
            flavor=flavor,
            assigned_gpus=pci_plan.gpus,
            firewall_rules=firewall_rules,
        )
        await hypervisor.configure_guest(
            node,
            vmid=vm.vmid,
            username=owner.username,
            uid=owner.uid,
            image=vm.image,
            smb_ip=cfg.smb_ip,
            smb_secret=smb_secret,
            regenerate_identity=vm.needs_identity_regen,
            gpu_power_limits=gpu_power_limits or None,
        )
        if vm.image == "desktop":
            await hypervisor.setup_desktop(
                node,
                vmid=vm.vmid,
                username=owner.username,
                display_gpu_index=pci_plan.display_gpu_index,
                reset_password=False,
            )
    except Exception as exc:
        if start_attempted:
            try:
                timeout_s = resolve_shutdown_timeout_s(registry, node.name)
                await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)
            except Exception:
                pass
        await _emit_auto_restart_failure(
            node=node,
            vm=vm,
            owner_name=owner.username,
            error_text=str(exc),
            node_uptime_s=node_uptime_s,
            registry=registry,
            notifier=notifier,
            now=now,
            cfg=cfg,
            errors=errors,
        )
        return False

    resolved_gpu_ids = tuple(g.gpu_id for g in gpu_slice)
    updated = vm
    if vm.assigned_gpus != resolved_gpu_ids or vm.needs_identity_regen:
        updated = registry.update_vm(
            vm.id,
            assigned_gpus=resolved_gpu_ids,
            needs_identity_regen=False,
        )
    record_vm_power_limit_target(registry, updated.id, gpu_power_limits)
    record_vm_auto_restart_at(registry, updated.id, now)
    record_vm_firewall_peers(registry, updated.id, peer_ips)

    await send_background_dm(
        notifier,
        owner,
        "node_reboot_restarted",
        render_node_reboot_restarted_dm(updated, env_tag=cfg.env_tag),
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="node_reboot_restarted",
            message=render_activity_vm_auto_restarted(
                updated, owner.username, env_tag=cfg.env_tag
            ),
        )
    )
    registry.record_event(
        at=now,
        kind="vm_auto_restarted",
        user_id=owner.id,
        vm_id=updated.id,
        node=node.name,
        payload={"flavor": updated.flavor, "node_uptime_s": node_uptime_s},
    )
    return True


def _decode_saved_limits(raw_json: str | None) -> dict[str, int] | None:
    if not raw_json:
        return None
    try:
        loaded = cast(object, json.loads(raw_json))
    except ValueError:
        return None
    if not isinstance(loaded, Mapping):
        return None
    out: dict[str, int] = {}
    for k, v in cast(Mapping[object, object], loaded).items():
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    return out


def _validate_power_limit_result(
    check_res_gpus: tuple[GpuPowerLimitEntry, ...],
    *,
    expected_gpu_count: int,
    gpu_limits: Mapping[str, int],
) -> str | None:
    if len(check_res_gpus) < expected_gpu_count or not check_res_gpus:
        return (
            f"GPU 検出数が不足しています（期待 {expected_gpu_count} 基 / "
            f"応答 {len(check_res_gpus)} 基）"
        )
    allowed_targets = set(gpu_limits.values())
    for entry in check_res_gpus:
        if entry.target_watts not in allowed_targets:
            return f"応答の目標電力上限（{entry.target_watts}W）が定義値と一致しません"
        if entry.reset_ok and (
            entry.applied_watts is None
            or entry.applied_watts > entry.target_watts + 1.0
        ):
            return f"適用後の電力上限（{entry.applied_watts}W）が目標（{entry.target_watts}W）を満たしていません"
    return None


async def _emit_power_limit_exec_failure(
    *,
    node: Node,
    vm: Vm,
    owner_name: str,
    error_text: str,
    fail_key: str,
    registry: Registry,
    notifier: Notifier,
    now: datetime,
    cfg: CoreConfig,
    errors: list[tuple[str, str]],
) -> bool:
    errors.append((node.name, f"power_limit:{vm.name}: {error_text}"))
    if registry.get_bot_state(fail_key) == "exec_error":
        return False
    msg_id = await notifier.send(
        Notification(
            destination="channel:alerts",
            kind="gpu_power_limit_check_failed",
            message=render_gpu_power_limit_check_failed_alert(
                vm, owner_name, error_text, env_tag=cfg.env_tag
            ),
        )
    )
    if msg_id is not None:
        registry.set_bot_state(fail_key, "exec_error")
    registry.record_event(
        at=now,
        kind="vm_gpu_power_limit_check_failed",
        user_id=vm.user_id,
        vm_id=vm.id,
        node=node.name,
        payload={"error": error_text},
    )
    return True


async def _enforce_vm_gpu_power_limit(
    *,
    node: Node,
    vm: Vm,
    gpu_limits: Mapping[str, int],
    expected_gpu_count: int,
    registry: Registry,
    hypervisor: Hypervisor,
    notifier: Notifier,
    now: datetime,
    cfg: CoreConfig,
    errors: list[tuple[str, str]],
) -> tuple[bool, bool]:
    """Enforce GPU power limits on one running VM; return ``(was_reset, warned)``."""
    assert vm.vmid is not None
    fail_key = power_limit_fail_state_key(vm.id)
    target_key = power_limit_target_state_key(vm.id)
    prev_target_json = registry.get_bot_state(target_key)
    new_target_json = encode_power_limits(gpu_limits)

    owner = registry.get_user_by_id(vm.user_id)
    owner_name = owner.username if owner else str(vm.user_id)

    try:
        check_res = await hypervisor.enforce_gpu_power_limits(
            node,
            vmid=vm.vmid,
            gpu_power_limits=gpu_limits,
        )
    except Exception as exc:
        warned = await _emit_power_limit_exec_failure(
            node=node,
            vm=vm,
            owner_name=owner_name,
            error_text=str(exc),
            fail_key=fail_key,
            registry=registry,
            notifier=notifier,
            now=now,
            cfg=cfg,
            errors=errors,
        )
        return False, warned

    validation_err = _validate_power_limit_result(
        check_res.gpus,
        expected_gpu_count=expected_gpu_count,
        gpu_limits=gpu_limits,
    )
    if validation_err is not None:
        warned = await _emit_power_limit_exec_failure(
            node=node,
            vm=vm,
            owner_name=owner_name,
            error_text=validation_err,
            fail_key=fail_key,
            registry=registry,
            notifier=notifier,
            now=now,
            cfg=cfg,
            errors=errors,
        )
        return False, warned

    any_reset_failed = any(not g.reset_ok for g in check_res.gpus)
    if any_reset_failed:
        failed_summary = "; ".join(
            f"GPU {g.index}: {g.error or 'reset failed'}"
            for g in check_res.gpus
            if not g.reset_ok
        )
        errors.append((node.name, f"power_limit_reset:{vm.name}: {failed_summary}"))
        if registry.get_bot_state(fail_key) == "reset_failed":
            return False, False
        msg_id = await notifier.send(
            Notification(
                destination="channel:alerts",
                kind="gpu_power_limit_changed",
                message=render_gpu_power_limit_reset_alert(
                    vm, owner_name, check_res, env_tag=cfg.env_tag
                ),
            )
        )
        if msg_id is not None:
            registry.set_bot_state(fail_key, "reset_failed")
        registry.record_event(
            at=now,
            kind="vm_gpu_power_limit_changed",
            user_id=vm.user_id,
            vm_id=vm.id,
            node=node.name,
            payload={
                "config_tampered": check_res.config_tampered,
                "reset_ok": False,
            },
        )
        return False, True

    record_vm_power_limit_target(registry, vm.id, gpu_limits)

    # First-time enforcement on a pre-existing VM (e.g. after rollout or new limit):
    # apply silently without false-positive tamper warnings.
    if prev_target_json is None:
        return False, False

    if prev_target_json != new_target_json:
        prev_limits = _decode_saved_limits(prev_target_json) or {}
        prev_values = tuple(prev_limits.values())
        drifted_before_update = any(
            g.previous_watts is None
            or not any(abs(g.previous_watts - float(pv)) <= 1.0 for pv in prev_values)
            for g in check_res.gpus
        )
        if not drifted_before_update:
            return False, False

    any_changed = any(g.changed for g in check_res.gpus)
    if not any_changed and not check_res.config_tampered:
        return False, False

    was_reset = any(g.changed and g.reset_ok for g in check_res.gpus)
    await notifier.send(
        Notification(
            destination="channel:alerts",
            kind="gpu_power_limit_changed",
            message=render_gpu_power_limit_reset_alert(
                vm, owner_name, check_res, env_tag=cfg.env_tag
            ),
        )
    )
    if owner is not None and not owner.deleted:
        await send_background_dm(
            notifier,
            owner,
            "gpu_power_limit_changed",
            render_gpu_power_limit_reset_dm(vm, check_res, env_tag=cfg.env_tag),
        )
    registry.record_event(
        at=now,
        kind="vm_gpu_power_limit_changed",
        user_id=vm.user_id,
        vm_id=vm.id,
        node=node.name,
        payload={
            "config_tampered": check_res.config_tampered,
            "gpus": [
                {
                    "index": g.index,
                    "name": g.name,
                    "target_watts": g.target_watts,
                    "previous_watts": g.previous_watts,
                    "applied_watts": g.applied_watts,
                    "changed": g.changed,
                }
                for g in check_res.gpus
                if g.changed
            ],
        },
    )
    return was_reset, True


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
    node_reboot_restarted = 0
    missing_synced = 0
    power_limits_checked = 0
    power_limits_reset = 0
    power_limit_warnings = 0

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
        settings=settings,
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
        flavor = vm_effective_flavor(vm, machines_cfg.flavors)
        has_queue = (
            flavor is not None
            and vm.node is not None
            and is_node_blocked_for_flavor(vm.node, flavor, blocked)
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
            errors.extend(
                await sync_user_vm_firewalls(
                    registry,
                    hypervisor,
                    cfg,
                    user_ids=frozenset({vm.user_id}),
                    exclude_vm_ids=frozenset({vm.id}),
                )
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
            clear_vm_power_limit_state(registry, vm.id)
            clear_vm_auto_restart_state(registry, vm.id)
            clear_vm_firewall_state(registry, vm.id)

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
        uptime_probed = False
        node_uptime_s: int | None = None
        for vm in node_vms:
            assert vm.vmid is not None
            try:
                status = await hypervisor.get_vm_status(node, vmid=vm.vmid)
            except Exception as exc:
                errors.append((node.name, str(exc)))
                break

            if status == "stopped":
                if not uptime_probed:
                    try:
                        node_uptime_s = await hypervisor.get_node_uptime(node)
                    except Exception as exc:
                        errors.append((node.name, str(exc)))
                        break
                    uptime_probed = True

                if node_uptime_s is not None and _was_stopped_after_node_reboot(
                    vm,
                    node_boot_at=now - timedelta(seconds=node_uptime_s),
                    registry=registry,
                ):
                    if node.maintenance:
                        continue
                    owner = registry.get_user_by_id(vm.user_id)
                    if (
                        owner is not None
                        and not owner.deleted
                        and owner.delete_at is None
                    ):
                        restarted = await _auto_restart_vm_after_node_reboot(
                            node=node,
                            vm=vm,
                            owner=owner,
                            node_uptime_s=node_uptime_s,
                            machines_cfg=machines_cfg,
                            registry=registry,
                            hypervisor=hypervisor,
                            smb=smb,
                            notifier=notifier,
                            now=now,
                            cfg=cfg,
                            errors=errors,
                        )
                        if restarted:
                            node_reboot_restarted += 1
                        continue

                clear_vm_power_limit_state(registry, vm.id)
                clear_vm_auto_restart_state(registry, vm.id)
                clear_vm_firewall_state(registry, vm.id)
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
                clear_vm_power_limit_state(registry, vm.id)
                clear_vm_auto_restart_state(registry, vm.id)
                clear_vm_firewall_state(registry, vm.id)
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
            elif status == "running":
                flavor = vm_effective_flavor(vm, machines_cfg.flavors)
                if flavor is None:
                    continue
                gpu_limits = resolve_gpu_power_limits(
                    node, machines_cfg.gpu_types, flavor
                )
                if not gpu_limits:
                    continue
                power_limits_checked += 1
                was_reset, warned = await _enforce_vm_gpu_power_limit(
                    node=node,
                    vm=vm,
                    gpu_limits=gpu_limits,
                    expected_gpu_count=sum(flavor.gpus.values()),
                    registry=registry,
                    hypervisor=hypervisor,
                    notifier=notifier,
                    now=now,
                    cfg=cfg,
                    errors=errors,
                )
                if was_reset:
                    power_limits_reset += 1
                if warned:
                    power_limit_warnings += 1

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

    # 4.5 Reconcile any drifted same-user VM firewalls (e.g. post-upgrade, poweroff, retry)
    errors.extend(
        await sync_user_vm_firewalls(
            registry,
            hypervisor,
            cfg,
            only_if_drifted=True,
        )
    )

    # 5. Per-node isolated storage collection (and one-shot cpu_model backfill)
    storage_metrics: list[NodeStorageMetric] = []
    for node in registry.list_nodes(states=frozenset({"active", "retiring"})):
        try:
            storage_metrics.extend(await hypervisor.get_node_storage(node))
        except Exception as exc:
            errors.append((node.name, str(exc)))
            continue
        if (
            node.state == "active"
            and node.inventory is not None
            and not node.inventory.cpu_model
        ):
            try:
                probed = await hypervisor.probe_node_inventory(
                    node,
                    pci_devices=node.pci_devices,
                    desktop_display_pci=node.desktop_display_pci,
                    gpu_types=machines_cfg.gpu_types,
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Skipping cpu_model backfill for reachable node %s: %s",
                    node.name,
                    exc,
                )
            else:
                if probed.cpu_model:
                    registry.update_node_inventory(
                        node.name,
                        replace(node.inventory, cpu_model=probed.cpu_model),
                    )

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
        node_reboot_restarted=node_reboot_restarted,
        missing_synced=missing_synced,
        dispatched=len(dispatched_vms),
        storage_published=storage_published,
        power_limits_checked=power_limits_checked,
        power_limits_reset=power_limits_reset,
        power_limit_warnings=power_limit_warnings,
        status_sync=status_res,
        errors=tuple(errors),
    )


async def _maybe_run_self_update(
    *,
    commit_sha: str,
    ci_passed: bool | None,
    require_ci_passed: bool,
    registry: Registry,
    notifier: Notifier,
    self_updater: SelfUpdater | None,
    cfg: CoreConfig,
) -> UpdateResult | None:
    if self_updater is None or not commit_sha:
        return None
    if require_ci_passed:
        if ci_passed is not True:
            return None
    elif ci_passed is False:
        return None

    last_updated = registry.get_bot_state(LAST_UPDATED_COMMIT_KEY)
    if last_updated == commit_sha:
        return None

    active_nodes = registry.list_nodes(states=frozenset({"active"}))
    update_res = await self_updater.check_and_update(
        commit_sha=commit_sha,
        active_nodes=active_nodes,
    )
    if not update_res.skipped:
        registry.set_bot_state(LAST_UPDATED_COMMIT_KEY, commit_sha)
        if not update_res.notified:
            if update_res.rolled_back or update_res.error:
                msg = render_self_update_failed(update_res.error, env_tag=cfg.env_tag)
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
    return update_res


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
    git_state = await asyncio.to_thread(git_source.fetch_and_check)

    if git_state.error:
        # When an older running process fails to parse a newer machines.yaml
        # schema on a CI-verified commit, allow self-update to upgrade first.
        update_res = await _maybe_run_self_update(
            commit_sha=git_state.commit_sha,
            ci_passed=git_state.ci_passed,
            require_ci_passed=True,
            registry=registry,
            notifier=notifier,
            self_updater=self_updater,
            cfg=cfg,
        )
        if update_res is not None and update_res.updated:
            return Periodic5mResult(
                git_synced=False,
                error=None,
                self_update=update_res,
            )

        last_failed = registry.get_bot_state(LAST_GIT_SYNC_FAILED_COMMIT_KEY)
        if last_failed != git_state.commit_sha:
            registry.set_bot_state(
                LAST_GIT_SYNC_FAILED_COMMIT_KEY, git_state.commit_sha
            )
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
        return Periodic5mResult(
            git_synced=False,
            error=git_state.error,
            self_update=update_res,
        )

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
            notifier=notifier,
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

    update_res = await _maybe_run_self_update(
        commit_sha=git_state.commit_sha,
        ci_passed=git_state.ci_passed,
        require_ci_passed=False,
        registry=registry,
        notifier=notifier,
        self_updater=self_updater,
        cfg=cfg,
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
    errors: list[str] = []

    try:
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
    except Exception as exc:
        _LOGGER.exception("1h periodic task failed during due deletions")
        errors.append(f"due_deletions: {exc}")
        due_res = DueDeletionsResult(processed=())

    retried_retired = 0
    for node in registry.list_nodes(states=frozenset({"retiring"})):
        try:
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
        except Exception as exc:
            _LOGGER.exception("1h periodic task failed retiring node %s", node.name)
            errors.append(f"retire_node({node.name}): {exc}")

    try:
        await rebuild_tailscale_acl(registry, tailscale, cfg)
    except Exception as exc:
        _LOGGER.exception("1h periodic task failed rebuilding Tailscale ACL")
        errors.append(f"rebuild_tailscale_acl: {exc}")

    try:
        await sync_prometheus_targets(registry, metrics)
    except Exception as exc:
        _LOGGER.exception("1h periodic task failed syncing Prometheus targets")
        errors.append(f"sync_prometheus_targets: {exc}")

    reconciled_vms = len(registry.list_vms(states=frozenset({"running"})))

    try:
        backup_res = await backup.run_backup()
    except Exception as exc:
        _LOGGER.exception("1h periodic task failed running restic backup")
        errors.append(f"backup: {exc}")
        backup_res = BackupResult(
            local_ok=False,
            remote_ok=False,
            local_error=str(exc),
            remote_error=str(exc),
        )

    if not backup_res.local_ok or not backup_res.remote_ok:
        try:
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="backup_failed",
                    message=render_backup_failed_alert(backup_res, env_tag=cfg.env_tag),
                )
            )
        except Exception as exc:
            _LOGGER.exception("1h periodic task failed sending backup alert")
            errors.append(f"backup_alert: {exc}")

    registry.set_bot_state(LAST_1H_RUN_AT_KEY, clock.now().isoformat())

    return Periodic1hResult(
        due_deletions=due_res,
        retried_retired_nodes=retried_retired,
        reconciled_vms=reconciled_vms,
        backup=backup_res,
        errors=tuple(errors),
    )


async def run_template_rebuild_tasks(
    *,
    registry: Registry,
    provisioner: NodeProvisioner,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
    force: bool = False,
    state_lock: AbstractAsyncContextManager[object] | None = None,
) -> PeriodicTemplateRebuildResult:
    """Check active nodes and sequentially rebuild VM templates for due nodes."""
    cfg = effective_config(config)
    lock_cm: AbstractAsyncContextManager[object] = (
        state_lock if state_lock is not None else nullcontext()
    )

    async with lock_cm:
        now = clock.now()
        active_nodes = registry.list_nodes(states=frozenset({"active"}))
        settings = registry.list_settings(key="templates.rebuild_interval")
        due_node_names: list[str] = []
        for node in sorted(active_nodes, key=lambda n: n.name):
            if force:
                due_node_names.append(node.name)
                continue
            raw_interval, _ = resolve_setting(
                "templates.rebuild_interval", settings, node=node.name
            )
            interval_s = parse_setting_seconds(
                "templates.rebuild_interval", raw_interval
            )
            last_failed_at = parse_iso_utc(
                registry.get_bot_state(node_template_rebuild_failed_at_key(node.name))
            )
            if is_template_rebuild_due(
                node,
                now,
                interval_s=interval_s,
                rebuild_hour_utc=cfg.templates_rebuild_hour_utc,
                last_failed_at=last_failed_at,
            ):
                due_node_names.append(node.name)

    rebuilt: list[RebuildNodeTemplatesResult] = []
    failed: list[RebuildNodeTemplatesResult] = []
    for node_name in due_node_names:
        try:
            res = await rebuild_node_templates(
                node_name,
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=cfg,
                state_lock=state_lock,
            )
        except (NotFoundError, StateError):
            # Node retired or removed while an earlier node was rebuilding; skip safely.
            continue
        if res.error is not None:
            failed.append(res)
        else:
            rebuilt.append(res)

    return PeriodicTemplateRebuildResult(
        checked_nodes=len(active_nodes),
        due_nodes=tuple(due_node_names),
        rebuilt=tuple(rebuilt),
        failed=tuple(failed),
    )
