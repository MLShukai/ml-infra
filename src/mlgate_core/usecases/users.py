"""User registration, scheduled deletion, restoration, and purge use cases."""

from datetime import datetime, timedelta

from mlgate_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    ValidationError,
)
from mlgate_core.ports import (
    Clock,
    KeyInspector,
    MachineAgent,
    NasManager,
    Notifier,
    Registry,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_handover,
    render_activity_released,
    render_admin_delete_scheduled,
    render_admin_user_purged,
    render_admin_user_registered,
    render_admin_user_restored,
    render_desktop_credentials_dm,
    render_handover_new_dm,
    render_handover_old_dm,
    render_tailscale_revoke_notice,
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
    User,
)
from mlgate_core.usecases._common import (
    effective_config,
    extract_desktop_creds,
    parse_iso_dt,
    payload_str,
    push_admins_to_active_machines,
    record_inline_seqs,
    require_admin_actor,
    schedule_debounced_backup,
    send_dm_by_username,
    sync_actor_admin_flag,
)
from mlgate_core.validation import (
    CONFIG_SPECS,
    parse_ssh_keys,
    validate_ts_email,
    validate_username,
)


def _resolve_global_int(registry: Registry, key: str) -> int:
    for rec in registry.list_settings(key=key, scope="*"):
        return int(rec.value)
    return int(CONFIG_SPECS[key].default_value)


async def register(
    actor: Actor,
    username: str,
    raw_keys: str,
    ts_email: str,
    *,
    registry: Registry,
    key_inspector: KeyInspector,
    nas: NasManager,
    tailscale: TailscaleClient,
    machine_agent: MachineAgent,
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
        existing = await sync_actor_admin_flag(actor, existing, registry, machine_agent)
        assert existing is not None
        cleaned_name = username.strip()
        if cleaned_name and cleaned_name != existing.username:
            raise ValidationError(
                f"ユーザー名は変更できません（登録済み: '{existing.username}'）"
            )
        ts_email_changed = normalized_email != existing.ts_email
        invites_cleared = 0
        updated_user = existing
        if ts_email_changed:
            updated_user = registry.update_user_ts_email(existing.id, normalized_email)
            for account in registry.list_accounts_for_user(existing.id):
                if account.ts_invite_id:
                    try:
                        await tailscale.delete_device_invite(account.ts_invite_id)
                    except Exception:
                        pass
                    registry.set_account_ts_invite_id(
                        existing.id, account.machine, None
                    )
                    invites_cleared += 1
            registry.record_event(
                at=now,
                machine=None,
                seq=None,
                kind="user_email_updated",
                user_id=existing.id,
                payload={
                    "ts_email": normalized_email,
                    "invites_cleared": invites_cleared,
                },
                notified=True,
            )
            schedule_debounced_backup(registry, clock)

        dm_ok = await notifier.test_dm(actor.discord_id)
        return RegisterResult(
            is_update=True,
            user=updated_user,
            key_results=(),
            dm_ok=dm_ok,
            ts_email_changed=ts_email_changed,
            invites_cleared=invites_cleared,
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

    nas.ensure_user_dir(user.username, user.uid)

    if user.is_admin:
        await push_admins_to_active_machines(registry, machine_agent)

    dm_ok = await notifier.test_dm(actor.discord_id)

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="user_registered",
        user_id=user.id,
        payload={"username": user.username, "uid": user.uid},
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="user_registered",
            message=render_admin_user_registered(user, env_tag=cfg.env_tag),
        )
    )
    schedule_debounced_backup(registry, clock)

    return RegisterResult(
        is_update=False,
        user=user,
        key_results=tuple(line_results),
        dm_ok=dm_ok,
    )


async def delete_user(
    actor: Actor,
    target_username: str,
    grace_days: int | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> DeleteUserResult:
    """Schedule user deletion, disable machine accounts immediately, notify admin."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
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

    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    machine_results: list[tuple[str, bool, str | None]] = []

    for machine in machines:
        try:
            prev_seq = machine.events_seq
            res = await machine_agent.account_disable(machine, target.username)
            if res.emitted_seqs:
                try:
                    ev_batch = await machine_agent.events(machine, since=prev_seq)
                    for ev in ev_batch.events:
                        if ev.seq not in res.emitted_seqs:
                            continue
                        if ev.kind == "released":
                            released_u = (
                                payload_str(ev.payload, "user")
                                or ev.user
                                or target.username
                            )
                            await notifier.send(
                                Notification(
                                    destination="channel:activity",
                                    kind="released",
                                    message=render_activity_released(
                                        machine.name, released_u, env_tag=cfg.env_tag
                                    ),
                                )
                            )
                        elif ev.kind == "handover":
                            new_u = (
                                payload_str(ev.payload, "new_user")
                                or payload_str(ev.payload, "to_user")
                                or ev.user
                                or ""
                            )
                            expires_dt = parse_iso_dt(ev.payload.get("expires"))
                            if new_u:
                                await send_dm_by_username(
                                    registry,
                                    notifier,
                                    new_u,
                                    "handover",
                                    render_handover_new_dm(
                                        machine.name,
                                        expires_dt,
                                        tailnet=cfg.tailnet,
                                        env_tag=cfg.env_tag,
                                    ),
                                )
                                creds = extract_desktop_creds(
                                    ev.payload.get("desktop_credentials")
                                )
                                if creds is not None:
                                    await send_dm_by_username(
                                        registry,
                                        notifier,
                                        new_u,
                                        "desktop_credentials",
                                        render_desktop_credentials_dm(
                                            machine.name,
                                            creds,
                                            tailnet=cfg.tailnet,
                                            env_tag=cfg.env_tag,
                                        ),
                                    )
                                await send_dm_by_username(
                                    registry,
                                    notifier,
                                    target.username,
                                    "handover",
                                    render_handover_old_dm(
                                        machine.name, new_u, env_tag=cfg.env_tag
                                    ),
                                )
                                await notifier.send(
                                    Notification(
                                        destination="channel:activity",
                                        kind="handover",
                                        message=render_activity_handover(
                                            machine.name,
                                            target.username,
                                            new_u,
                                            env_tag=cfg.env_tag,
                                        ),
                                    )
                                )
                except Exception:
                    pass
                record_inline_seqs(
                    registry,
                    machine,
                    res.emitted_seqs,
                    now,
                    kind="account_disable",
                    user_id=target.id,
                )
            machine_results.append((machine.name, True, None))
        except Exception as exc:
            machine_results.append((machine.name, False, str(exc)))

    if target.is_admin:
        await push_admins_to_active_machines(registry, machine_agent)

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="delete_scheduled",
        user_id=admin_user.id if admin_user else None,
        payload={
            "target_user": target.username,
            "delete_at": delete_at.isoformat(),
        },
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="delete_scheduled",
            message=render_admin_delete_scheduled(
                updated_target, delete_at, env_tag=cfg.env_tag
            ),
        )
    )
    schedule_debounced_backup(registry, clock)

    return DeleteUserResult(
        user=updated_target,
        delete_at=delete_at,
        machine_results=tuple(machine_results),
    )


async def restore_user(
    actor: Actor,
    target_username: str,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RestoreUserResult:
    """Cancel scheduled deletion and re-enable machine keyfiles."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    target = registry.get_user_by_username(target_username.strip())
    if target is None or target.deleted:
        raise NotFoundError(f"利用者 '{target_username}' が見つかりません")
    if target.delete_at is None:
        raise StateError(f"利用者 '{target.username}' は削除予定ではありません")

    restored = registry.restore_user(target.id)
    keys = [k.key for k in registry.list_ssh_keys(restored.id)]
    now = clock.now()

    machine_results: list[tuple[str, bool, str | None]] = []
    for account in registry.list_accounts_for_user(restored.id):
        if account.state != "active":
            continue
        machine = registry.get_machine(account.machine)
        if machine is None or machine.state not in {"active", "retiring"}:
            continue
        try:
            await machine_agent.account_enable(machine, restored.username, keys)
            registry.set_account_keys_synced(restored.id, machine.name, True)
            machine_results.append((machine.name, True, None))
        except Exception as exc:
            registry.set_account_keys_synced(restored.id, machine.name, False)
            machine_results.append((machine.name, False, str(exc)))

    if restored.is_admin:
        await push_admins_to_active_machines(registry, machine_agent)

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="user_restored",
        user_id=admin_user.id if admin_user else None,
        payload={"target_user": restored.username},
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="user_restored",
            message=render_admin_user_restored(restored, env_tag=cfg.env_tag),
        )
    )
    schedule_debounced_backup(registry, clock)

    return RestoreUserResult(
        user=restored,
        machine_results=tuple(machine_results),
    )


async def purge_user_accounts_on_machines(
    user: User,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    notifier: Notifier,
    now: datetime,
    config: CoreConfig,
) -> tuple[list[tuple[str, bool, str | None]], list[str]]:
    """Purge remaining active accounts for a deleted user; safe for 1h retries."""
    machine_results: list[tuple[str, bool, str | None]] = []
    manual_revoke_machines: list[str] = []

    for account in registry.list_accounts_for_user(user.id):
        if account.state == "purged":
            continue
        machine = registry.get_machine(account.machine)
        if machine is None or machine.state == "retired":
            registry.upsert_account(
                user_id=user.id,
                machine=account.machine,
                state="purged",
                keys_synced=True,
                ts_invite_id=None,
                created_at=account.created_at,
            )
            continue

        if account.ts_invite_id:
            try:
                await tailscale.delete_device_invite(account.ts_invite_id)
            except Exception:
                pass
            registry.set_account_ts_invite_id(user.id, machine.name, None)

        try:
            res = await machine_agent.account_purge(machine, user.username)
            if res.emitted_seqs:
                record_inline_seqs(
                    registry,
                    machine,
                    res.emitted_seqs,
                    now,
                    kind="account_purge",
                    user_id=user.id,
                )
            registry.upsert_account(
                user_id=user.id,
                machine=machine.name,
                state="purged",
                keys_synced=True,
                ts_invite_id=None,
                created_at=account.created_at,
            )
            machine_results.append((machine.name, True, None))
            manual_revoke_machines.append(machine.name)
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="tailscale_revoke",
                    message=render_tailscale_revoke_notice(
                        user.username,
                        user.ts_email,
                        machine.name,
                        user.id,
                        env_tag=config.env_tag,
                    ),
                )
            )
        except Exception as exc:
            machine_results.append((machine.name, False, str(exc)))

    return machine_results, manual_revoke_machines


async def process_due_deletions(
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    nas: NasManager,
    tailscale: TailscaleClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> DueDeletionsResult:
    """Execute permanent deletion for all users whose ``delete_at`` has arrived."""
    cfg = effective_config(config)
    now = clock.now()
    due_users = registry.list_due_deletions(now)
    summaries: list[PurgedUserSummary] = []

    for user in due_users:
        marked = registry.mark_user_deleted(user.id, now)
        machine_results, manual_revokes = await purge_user_accounts_on_machines(
            marked,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            now=now,
            config=cfg,
        )

        nas_removed = True
        try:
            nas.remove_user_dir(marked.username)
        except Exception:
            nas_removed = False

        registry.delete_user_ssh_keys(marked.id)
        registry.record_event(
            at=now,
            machine=None,
            seq=None,
            kind="user_purged",
            user_id=marked.id,
            payload={
                "username": marked.username,
                "nas_removed": nas_removed,
            },
            notified=True,
        )
        summary = PurgedUserSummary(
            user=marked,
            machine_results=tuple(machine_results),
            nas_removed=nas_removed,
            manual_revoke_machines=tuple(manual_revokes),
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="user_purged",
                message=render_admin_user_purged(summary, env_tag=cfg.env_tag),
            )
        )
        summaries.append(summary)

    return DueDeletionsResult(processed=tuple(summaries))
