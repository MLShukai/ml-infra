"""User registration, scheduled deletion, restoration, and purge use cases."""

from datetime import timedelta

from mlgate_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    ValidationError,
)
from mlgate_core.ports import (
    Clock,
    Hypervisor,
    KeyInspector,
    MetricsClient,
    Notifier,
    Registry,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_vms_stopped_for_delete,
    render_admin_delete_scheduled,
    render_admin_user_purged,
    render_admin_user_registered,
    render_admin_user_restored,
)
from mlgate_core.types import (
    Actor,
    CoreConfig,
    DeleteUserResult,
    DueDeletionsResult,
    KeyLineResult,
    Notification,
    PurgedUserSummary,
    RegisterResult,
    RestoreUserResult,
)
from mlgate_core.usecases._common import (
    clear_ts_member_confirmed,
    clear_vm_auto_restart_state,
    clear_vm_firewall_state,
    clear_vm_power_limit_state,
    effective_config,
    rebuild_tailscale_acl,
    record_ts_member_confirmed,
    require_admin_actor,
    sync_actor_admin_flag,
    sync_prometheus_targets,
)
from mlgate_core.usecases.vms import dispatch_queue
from mlgate_core.validation import (
    parse_setting_seconds,
    parse_ssh_keys,
    resolve_setting,
    validate_ts_email,
    validate_username,
)


def _resolve_global_int(registry: Registry, key: str) -> int:
    val, _ = resolve_setting(key, registry.list_settings(key=key))
    return int(val)


async def register(
    actor: Actor,
    username: str,
    raw_keys: str,
    ts_email: str,
    *,
    registry: Registry,
    key_inspector: KeyInspector,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RegisterResult:
    """Register a new user or update ``ts_email`` for an existing user."""
    cfg = effective_config(config)
    if not actor.has_user_role and not actor.has_admin_role:
        raise PermissionDeniedError("権限がありません（ml-user ロールが必要です）")

    normalized_email = validate_ts_email(ts_email)
    existing = registry.get_user_by_discord_id(actor.discord_id)
    now = clock.now()

    if existing is not None and not existing.deleted:
        if existing.delete_at is not None:
            raise PermissionDeniedError("現在アカウント削除予定のため操作できません")
        synced, admin_changed = sync_actor_admin_flag(actor, existing, registry)
        assert synced is not None
        cleaned_name = username.strip()
        if cleaned_name and cleaned_name != synced.username:
            raise ValidationError(
                f"ユーザー名は変更できません（登録済み: '{synced.username}'）"
            )
        ts_email_changed = normalized_email != synced.ts_email
        ts_invite_sent = False
        ts_already_member = False
        ts_manual_invite_required = False
        updated_user = synced
        if ts_email_changed:
            updated_user = registry.update_user_ts_email(synced.id, normalized_email)
            invite = await tailscale.invite_user(normalized_email)
            ts_already_member = invite.accepted
            ts_manual_invite_required = invite.manual_invite_required
            ts_invite_sent = not invite.accepted and not invite.manual_invite_required
            if ts_already_member:
                record_ts_member_confirmed(registry, updated_user.id, normalized_email)
            else:
                clear_ts_member_confirmed(registry, updated_user.id)
            await rebuild_tailscale_acl(registry, tailscale, cfg)
            registry.record_event(
                at=now,
                kind="user_email_updated",
                user_id=synced.id,
                payload={"ts_email": normalized_email},
            )
            if ts_manual_invite_required:
                await notifier.send(
                    Notification(
                        destination="channel:admin",
                        kind="user_email_updated",
                        message=render_admin_user_registered(
                            updated_user,
                            manual_invite_required=True,
                            is_email_update=True,
                            env_tag=cfg.env_tag,
                        ),
                    )
                )
        elif admin_changed:
            await rebuild_tailscale_acl(registry, tailscale, cfg)

        dm_ok = await notifier.test_dm(actor.discord_id)
        return RegisterResult(
            is_update=True,
            user=updated_user,
            key_results=(),
            dm_ok=dm_ok,
            ts_email_changed=ts_email_changed,
            ts_invite_sent=ts_invite_sent,
            ts_already_member=ts_already_member,
            ts_manual_invite_required=ts_manual_invite_required,
        )

    validated_username = validate_username(username, admin_user=cfg.admin_user)
    if registry.get_user_by_username(validated_username) is not None:
        raise ConflictError(
            f"ユーザー名 '{validated_username}' はすでに使用されています"
        )

    parsed_lines = parse_ssh_keys(raw_keys, key_inspector)
    if not parsed_lines:
        raise ValidationError("有効な SSH 公開鍵を 1 本以上入力してください")

    max_keys = _resolve_global_int(registry, "keys.max_per_user")
    seen_fps: set[str] = set()
    accepted: list[tuple[str, str | None, str]] = []
    line_results: list[KeyLineResult] = []

    for parsed in parsed_lines:
        if not parsed.ok or not parsed.normalized_key or not parsed.fingerprint:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    error=parsed.error,
                )
            )
            continue
        if parsed.fingerprint in seen_fps:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    error="同じ公開鍵が入力内で重複しています",
                )
            )
            continue
        if len(accepted) >= max_keys:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    error=f"鍵の上限（{max_keys} 本）を超えています",
                )
            )
            continue
        seen_fps.add(parsed.fingerprint)
        accepted.append((parsed.normalized_key, parsed.comment, parsed.fingerprint))
        line_results.append(
            KeyLineResult(
                line_number=parsed.line_number,
                ok=True,
                fingerprint=parsed.fingerprint,
                comment=parsed.comment,
            )
        )

    if not accepted:
        errors = "; ".join(
            f"{lr.line_number}行目: {lr.error}" for lr in line_results if lr.error
        )
        raise ValidationError(f"有効な SSH 公開鍵がありません（{errors}）")

    uid = registry.allocate_next_uid()
    if uid > 59999:
        raise StateError("割り当て可能な UID の上限（59999）に達しました")

    await smb.ensure_user(validated_username, uid)

    user = registry.create_user(
        discord_id=actor.discord_id,
        username=validated_username,
        uid=uid,
        ts_email=normalized_email,
        is_admin=actor.has_admin_role,
        created_at=now,
    )
    for norm_key, comment, fp in accepted:
        registry.add_ssh_key(
            user_id=user.id,
            key=norm_key,
            comment=comment,
            fingerprint=fp,
            added_at=now,
        )

    invite = await tailscale.invite_user(normalized_email)
    ts_already_member = invite.accepted
    ts_manual_invite_required = invite.manual_invite_required
    ts_invite_sent = not invite.accepted and not invite.manual_invite_required
    if ts_already_member:
        record_ts_member_confirmed(registry, user.id, normalized_email)
    else:
        clear_ts_member_confirmed(registry, user.id)
    if user.is_admin:
        await rebuild_tailscale_acl(registry, tailscale, cfg)

    dm_ok = await notifier.test_dm(actor.discord_id)

    registry.record_event(
        at=now,
        kind="user_registered",
        user_id=user.id,
        payload={"username": user.username, "uid": user.uid},
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="user_registered",
            message=render_admin_user_registered(
                user,
                manual_invite_required=ts_manual_invite_required,
                env_tag=cfg.env_tag,
            ),
        )
    )

    return RegisterResult(
        is_update=False,
        user=user,
        key_results=tuple(line_results),
        dm_ok=dm_ok,
        ts_invite_sent=ts_invite_sent,
        ts_already_member=ts_already_member,
        ts_manual_invite_required=ts_manual_invite_required,
    )


async def delete_user(
    actor: Actor,
    target_username: str,
    grace_days: int | None = None,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> DeleteUserResult:
    """Schedule user deletion, stop running VMs, cancel queues, disable SMB, sync ACL."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    target = registry.get_user_by_username(target_username.strip())
    if target is None or target.deleted:
        raise NotFoundError(f"利用者 '{target_username}' が見つかりません")
    if target.delete_at is not None:
        raise ConflictError(f"利用者 '{target.username}' はすでに削除予定です")

    days = (
        grace_days
        if grace_days is not None
        else _resolve_global_int(registry, "delete.grace_days")
    )
    if days < 1:
        raise ValidationError("猶予日数は 1 以上を指定してください")

    now = clock.now()
    delete_at = now + timedelta(days=days)
    updated_target = registry.schedule_user_deletion(target.id, delete_at)

    settings = registry.list_settings()
    stopped_vms: list[str] = []
    cancelled_queues: list[str] = []

    for vm in registry.list_vms(user_id=target.id):
        if vm.state == "create_queued":
            registry.update_vm(
                vm.id,
                state="destroyed",
                destroyed_at=now,
                queued_at=None,
            )
            cancelled_queues.append(vm.name)
        elif vm.state == "start_queued":
            registry.update_vm(vm.id, state="stopped", queued_at=None)
            cancelled_queues.append(vm.name)
        elif vm.state == "running":
            node = registry.get_node(vm.node) if vm.node else None
            if node is not None and vm.vmid is not None:
                timeout_raw, _ = resolve_setting(
                    "shutdown.timeout", settings, node=node.name
                )
                timeout_s = parse_setting_seconds("shutdown.timeout", timeout_raw)
                await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)
            registry.update_vm(
                vm.id,
                state="stopped",
                assigned_gpus=None,
                started_at=None,
                expires_at=None,
                expiring_notified=False,
            )
            clear_vm_power_limit_state(registry, vm.id)
            clear_vm_auto_restart_state(registry, vm.id)
            clear_vm_firewall_state(registry, vm.id)
            stopped_vms.append(vm.name)

    smb_disabled = True
    try:
        await smb.disable_user(target.username)
    except Exception:
        smb_disabled = False

    await rebuild_tailscale_acl(registry, tailscale, cfg)
    await sync_prometheus_targets(registry, metrics)

    if stopped_vms:
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vms_stopped_for_delete",
                message=render_activity_vms_stopped_for_delete(
                    target.username, stopped_vms, env_tag=cfg.env_tag
                ),
            )
        )
        await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )

    registry.record_event(
        at=now,
        kind="delete_scheduled",
        user_id=admin_user.id if admin_user else None,
        payload={
            "target_user": target.username,
            "delete_at": delete_at.isoformat(),
            "stopped_vms": stopped_vms,
            "cancelled_queues": cancelled_queues,
        },
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="delete_scheduled",
            message=render_admin_delete_scheduled(
                updated_target,
                delete_at,
                stopped_vms=stopped_vms,
                cancelled_queues=cancelled_queues,
                env_tag=cfg.env_tag,
            ),
        )
    )

    return DeleteUserResult(
        user=updated_target,
        delete_at=delete_at,
        stopped_vms=tuple(stopped_vms),
        cancelled_queues=tuple(cancelled_queues),
        smb_disabled=smb_disabled,
    )


async def restore_user(
    actor: Actor,
    target_username: str,
    *,
    registry: Registry,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RestoreUserResult:
    """Cancel scheduled deletion, re-enable SMB account, and resync Tailscale ACL."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    target = registry.get_user_by_username(target_username.strip())
    if target is None or target.deleted:
        raise NotFoundError(f"利用者 '{target_username}' が見つかりません")
    if target.delete_at is None:
        raise StateError(f"利用者 '{target.username}' は削除予定ではありません")

    restored = registry.restore_user(target.id)
    now = clock.now()

    smb_enabled = True
    try:
        await smb.enable_user(restored.username)
    except Exception:
        smb_enabled = False

    await rebuild_tailscale_acl(registry, tailscale, cfg)

    registry.record_event(
        at=now,
        kind="user_restored",
        user_id=admin_user.id if admin_user else None,
        payload={"target_user": restored.username},
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="user_restored",
            message=render_admin_user_restored(restored, env_tag=cfg.env_tag),
        )
    )

    return RestoreUserResult(user=restored, smb_enabled=smb_enabled)


async def process_due_deletions(
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> DueDeletionsResult:
    """Permanently purge users whose ``delete_at`` has arrived."""
    cfg = effective_config(config)
    now = clock.now()
    due_users = registry.list_due_deletions(now)
    summaries: list[PurgedUserSummary] = []

    for user in due_users:
        destroyed_vms: list[str] = []
        failed_vms: list[tuple[str, str]] = []

        for vm in registry.list_vms(user_id=user.id):
            if vm.state == "create_queued":
                registry.update_vm(
                    vm.id,
                    state="destroyed",
                    destroyed_at=now,
                    queued_at=None,
                )
                destroyed_vms.append(vm.name)
                continue

            node = registry.get_node(vm.node) if vm.node else None
            try:
                if node is not None and vm.vmid is not None:
                    await hypervisor.destroy_vm(node, vmid=vm.vmid)
                registry.update_vm(
                    vm.id,
                    state="destroyed",
                    destroyed_at=now,
                    assigned_gpus=None,
                    queued_at=None,
                    started_at=None,
                    expires_at=None,
                )
                clear_vm_power_limit_state(registry, vm.id)
                clear_vm_auto_restart_state(registry, vm.id)
                clear_vm_firewall_state(registry, vm.id)
                destroyed_vms.append(vm.name)
            except Exception as exc:
                failed_vms.append((vm.name, str(exc)))

        smb_deleted = True
        try:
            await smb.delete_user(user.username)
        except Exception:
            smb_deleted = False

        registry.delete_user_ssh_keys(user.id)
        clear_ts_member_confirmed(registry, user.id)
        marked = registry.mark_user_deleted(user.id, now)
        registry.record_event(
            at=now,
            kind="user_purged",
            user_id=marked.id,
            payload={
                "username": marked.username,
                "destroyed_vms": destroyed_vms,
                "smb_deleted": smb_deleted,
            },
        )
        summary = PurgedUserSummary(
            user=marked,
            destroyed_vms=tuple(destroyed_vms),
            failed_vms=tuple(failed_vms),
            smb_deleted=smb_deleted,
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="user_purged",
                message=render_admin_user_purged(summary, env_tag=cfg.env_tag),
            )
        )
        summaries.append(summary)

    if summaries:
        await rebuild_tailscale_acl(registry, tailscale, cfg)
        await sync_prometheus_targets(registry, metrics)

    return DueDeletionsResult(processed=tuple(summaries))
