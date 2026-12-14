"""Machine lifecycle: YAML sync, onboarding, retirement, reconciliation, admin sync."""

from mlgate_core.errors import NotFoundError
from mlgate_core.ports import (
    Clock,
    MachineAgent,
    MetricsClient,
    Notifier,
    ProvisionRunner,
    Registry,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_package_changed,
    render_machine_sync_admin,
    render_onboard_progress,
    render_retire_completed,
    render_retire_notice_dm,
    render_tailscale_revoke_notice,
)
from mlgate_core.types import (
    AdminRoleSyncResult,
    BasePackages,
    CoreConfig,
    DiscordMessage,
    GitSyncState,
    Machine,
    MachineDef,
    MachineSyncResult,
    Notification,
    OnboardMachineResult,
    ReconcileAccountsResult,
    RetireMachineResult,
)
from mlgate_core.usecases._common import (
    LAST_ALERTS_HASH_KEY,
    LAST_BASE_PACKAGES_HASH_KEY,
    effective_config,
    push_admins_to_active_machines,
    send_dm_by_username,
)
from mlgate_core.usecases.packages import (
    compute_base_packages_for_machine,
    compute_extra_packages_for_machine,
    sync_packages,
)
from mlgate_core.validation import (
    find_config_tag_conflicts,
    resolve_machine_config,
    validate_tag_name,
)


async def sync_admin_roles(
    guild_admin_discord_ids: set[str] | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
) -> AdminRoleSyncResult:
    """Synchronize ``users.is_admin`` from Discord guild roles and push ``admins_set``."""
    updated_users: list[str] = []
    if guild_admin_discord_ids is not None:
        for user in registry.list_users():
            if user.deleted:
                continue
            should_be_admin = user.discord_id in guild_admin_discord_ids
            if user.is_admin != should_be_admin:
                registry.update_user_admin(user.id, should_be_admin)
                updated_users.append(user.username)

    machines_unsynced = any(
        not m.admins_synced
        for m in registry.list_machines(states=frozenset({"active", "retiring"}))
    )
    pushed: list[tuple[str, bool]] = []
    if updated_users or machines_unsynced:
        pushed = await push_admins_to_active_machines(registry, machine_agent)

    return AdminRoleSyncResult(
        updated_users=tuple(updated_users),
        pushed_machines=tuple(pushed),
    )


async def onboard_machine(
    machine_def: MachineDef,
    base_packages: BasePackages,
    *,
    ts_device_id: str | None = None,
    registry: Registry,
    machine_agent: MachineAgent,
    provision: ProvisionRunner,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> OnboardMachineResult:
    """Execute idempotent 11-step machine onboarding and publish when ready."""
    cfg = effective_config(config)
    now = clock.now()
    tags = machine_def.all_tags

    existing = registry.get_machine(machine_def.name)
    if existing is None:
        machine = registry.upsert_machine(
            Machine(
                name=machine_def.name,
                ip=machine_def.ip,
                ts_device_id=ts_device_id or "",
                tags=tags,
                state="onboarding",
                onboard_step="1_connect",
                inventory=None,
                enabled=False,
                events_seq=0,
                config_synced=False,
                packages_synced=False,
                admins_synced=False,
                os=machine_def.os,
                gpu=machine_def.gpu,
                gpus=machine_def.gpus,
                shared=machine_def.shared,
                display=machine_def.display,
                sort_order=machine_def.sort_order,
            )
        )
    else:
        effective_ts_id = ts_device_id or existing.ts_device_id
        machine = registry.upsert_machine(
            Machine(
                name=existing.name,
                ip=machine_def.ip,
                ts_device_id=effective_ts_id,
                tags=tags,
                state=existing.state if existing.state == "active" else "onboarding",
                onboard_step=existing.onboard_step or "1_connect",
                inventory=existing.inventory,
                enabled=existing.enabled,
                events_seq=existing.events_seq,
                config_synced=existing.config_synced,
                packages_synced=existing.packages_synced,
                admins_synced=existing.admins_synced,
                os=machine_def.os,
                gpu=machine_def.gpu,
                gpus=machine_def.gpus,
                shared=machine_def.shared,
                display=machine_def.display,
                sort_order=machine_def.sort_order,
            )
        )

    completed_steps: list[str] = []

    def _record_step(step: str) -> None:
        completed_steps.append(step)
        registry.update_machine_state(
            machine.name,
            machine.state,
            onboard_step=step,
        )

    admins = tuple(
        u.username
        for u in registry.list_users()
        if u.is_admin and u.delete_at is None and not u.deleted
    )
    settings = registry.list_settings()
    config_payload = resolve_machine_config(machine, settings)
    driver_branch = machine_def.nvidia_driver_branch or cfg.nvidia_driver_branch

    try:
        prov_res = await provision.run_onboard_steps(
            machine_def,
            admin_user=cfg.admin_user,
            base_packages=base_packages,
            nvidia_driver_branch=driver_branch,
            ssh_public_key=cfg.onboard_ssh_public_key,
            admins=admins,
            config_payload=config_payload,
            on_step=_record_step,
        )
    except Exception as exc:
        failed_step = completed_steps[-1] if completed_steps else "1_connect"
        result = OnboardMachineResult(
            machine=machine,
            completed_steps=tuple(completed_steps),
            failed_step=failed_step,
            error=str(exc),
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="onboard_failed",
                message=render_onboard_progress(result, env_tag=cfg.env_tag),
            )
        )
        return result

    for default_step in (
        "1_connect",
        "2_os_check",
        "3_inventory",
        "4_base",
        "5_gpu_driver",
        "6_software",
        "7_mlgate_agent",
        "8_tailscale",
    ):
        if default_step not in completed_steps:
            completed_steps.append(default_step)

    if not prov_res.os_match:
        result = OnboardMachineResult(
            machine=machine,
            completed_steps=tuple(completed_steps),
            failed_step="2_os_check",
            error=prov_res.os_detail
            or f"OS '{machine_def.os}' は未対応または不一致です",
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="onboard_failed",
                message=render_onboard_progress(result, env_tag=cfg.env_tag),
            )
        )
        return result

    registry.update_machine_inventory(machine.name, prov_res.inventory)

    warnings: list[str] = []
    inv_gpu = prov_res.inventory.get("gpu")
    inv_gpus = prov_res.inventory.get("gpus")
    if isinstance(inv_gpu, str) and inv_gpu != machine_def.gpu:
        warnings.append(f"GPU 種類不一致（定義: {machine_def.gpu}, 実機: {inv_gpu}）")
    if isinstance(inv_gpus, int) and inv_gpus != machine_def.gpus:
        warnings.append(f"GPU 枚数不一致（定義: {machine_def.gpus}, 実機: {inv_gpus}）")

    # Push admins, config, and packages via mlgate CLI (step 7/10 alignment)
    try:
        await machine_agent.admins_set(machine, admins)
        registry.set_machine_sync_flags(machine.name, admins_synced=True)
    except Exception:
        registry.set_machine_sync_flags(machine.name, admins_synced=False)

    try:
        await machine_agent.config_set(machine, config_payload)
        registry.set_machine_sync_flags(machine.name, config_synced=True)
    except Exception:
        registry.set_machine_sync_flags(machine.name, config_synced=False)

    all_machines = registry.list_machines()
    approved = registry.list_packages(states=frozenset({"approved"}))
    base_list = compute_base_packages_for_machine(machine, base_packages)
    extra_records = compute_extra_packages_for_machine(
        machine,
        approved,
        all_machines,
        allowed_states=frozenset({"onboarding", "active", "retiring"}),
    )
    extra_names = [p.name for p in extra_records]
    extra_by_name = {p.name: p for p in extra_records}
    try:
        pkg_res = await machine_agent.pkg_apply(machine, base_list, extra_names)
        registry.set_machine_sync_flags(machine.name, packages_synced=True)
        for item in pkg_res.results:
            pkg_rec = extra_by_name.get(item.name)
            if pkg_rec is not None:
                registry.upsert_package_status(
                    package_id=pkg_rec.id,
                    machine=machine.name,
                    state=item.state,
                    version=item.version,
                    message=item.message,
                    updated_at=now,
                )
    except Exception:
        registry.set_machine_sync_flags(machine.name, packages_synced=False)

    if "remote-desktop" in tags and "11_remote_desktop" not in completed_steps:
        completed_steps.append("11_remote_desktop")

    effective_ts_id = ts_device_id or machine.ts_device_id
    if effective_ts_id:
        registry.update_machine_ts_device_id(machine.name, effective_ts_id)
        try:
            await tailscale.disable_key_expiry(effective_ts_id)
        except Exception as exc:
            result = OnboardMachineResult(
                machine=machine,
                completed_steps=tuple(completed_steps),
                ts_login_url=prov_res.ts_login_url,
                inventory_warnings=tuple(warnings),
                failed_step="8_tailscale",
                error=f"Tailscale key expiry 無効化に失敗: {exc}",
            )
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="onboard_failed",
                    message=render_onboard_progress(result, env_tag=cfg.env_tag),
                )
            )
            return result
    elif prov_res.ts_login_url:
        # Waiting for admin Tailscale login before step 9/10
        pending_machine = registry.update_machine_state(
            machine.name,
            "onboarding",
            onboard_step="8_tailscale",
            enabled=False,
        )
        result = OnboardMachineResult(
            machine=pending_machine,
            completed_steps=tuple(completed_steps),
            ts_login_url=prov_res.ts_login_url,
            inventory_warnings=tuple(warnings),
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="onboard_ts_login",
                message=render_onboard_progress(result, env_tag=cfg.env_tag),
            )
        )
        return result

    # Step 9: verification
    try:
        await machine_agent.status(machine)
        await machine_agent.accounts(machine)
        _record_step("9_verify")
    except Exception as exc:
        result = OnboardMachineResult(
            machine=machine,
            completed_steps=tuple(completed_steps),
            ts_login_url=prov_res.ts_login_url,
            inventory_warnings=tuple(warnings),
            failed_step="9_verify",
            error=str(exc),
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="onboard_failed",
                message=render_onboard_progress(result, env_tag=cfg.env_tag),
            )
        )
        return result

    # Step 10: publish
    active_machine = registry.update_machine_state(
        machine.name,
        "active",
        onboard_step="10_publish",
        enabled=True,
    )
    completed_steps.append("10_publish")
    active_machines = registry.list_machines(states=frozenset({"active"}))
    await metrics.sync_targets(active_machines)

    registry.record_event(
        at=now,
        machine=active_machine.name,
        seq=None,
        kind="machine_onboarded",
        user_id=None,
        payload={"ip": active_machine.ip, "tags": list(active_machine.tags)},
        notified=True,
    )

    result = OnboardMachineResult(
        machine=active_machine,
        completed_steps=tuple(completed_steps),
        ts_login_url=prov_res.ts_login_url,
        inventory_warnings=tuple(warnings),
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="onboard_completed",
            message=render_onboard_progress(result, env_tag=cfg.env_tag),
        )
    )
    if active_machine.shared:
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="machine_published",
                message=DiscordMessage(
                    content=(
                        f"🆕 新しいマシン `{active_machine.name}` が利用可能になりました"
                        f"（タグ: `{' '.join(active_machine.tags)}`）"
                        + (f" {cfg.env_tag}" if cfg.env_tag else "")
                    ),
                    ephemeral=False,
                    suppress_mentions=True,
                ),
            )
        )
    return result


async def retire_machine(
    machine_name: str,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RetireMachineResult:
    """Transition machine through ``retiring`` -> ``retired`` once idle."""
    cfg = effective_config(config)
    machine = registry.get_machine(machine_name)
    if machine is None:
        raise NotFoundError(f"マシン '{machine_name}' が見つかりません")

    if machine.state == "retired":
        return RetireMachineResult(
            machine=machine,
            completed=True,
            waiting_for_release=False,
        )

    was_retiring = machine.state == "retiring"
    if not was_retiring:
        machine = registry.update_machine_state(machine.name, "retiring", enabled=False)

    try:
        st = await machine_agent.status(machine)
    except Exception:
        st = None

    if st is not None and (st.holder is not None or len(st.queue) > 0):
        if not was_retiring:
            users_to_notify = set(st.queue)
            if st.holder:
                users_to_notify.add(st.holder)
            for uname in sorted(users_to_notify):
                await send_dm_by_username(
                    registry,
                    notifier,
                    uname,
                    "machine_retiring",
                    render_retire_notice_dm(machine.name, env_tag=cfg.env_tag),
                )
        return RetireMachineResult(
            machine=machine,
            completed=False,
            waiting_for_release=True,
        )

    wiped_users: list[str] = []
    manual_revokes: list[str] = []

    for account in registry.list_accounts_for_machine(machine.name):
        if account.state == "purged":
            continue
        user = registry.get_user_by_id(account.user_id)
        if user is not None:
            try:
                await machine_agent.wipe(machine, user.username)
                wiped_users.append(user.username)
            except Exception:
                pass
            if account.ts_invite_id:
                try:
                    await tailscale.delete_device_invite(account.ts_invite_id)
                except Exception:
                    pass
            manual_revokes.append(user.username)
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="tailscale_revoke",
                    message=render_tailscale_revoke_notice(
                        user.username,
                        user.ts_email,
                        machine.name,
                        user.id,
                        env_tag=cfg.env_tag,
                    ),
                )
            )
        registry.delete_account(account.user_id, machine.name)

    if machine.ts_device_id:
        try:
            await tailscale.delete_device(machine.ts_device_id)
        except Exception:
            pass

    retired = registry.update_machine_state(machine.name, "retired", enabled=False)
    active_machines = registry.list_machines(states=frozenset({"active"}))
    await metrics.sync_targets(active_machines)

    registry.record_event(
        at=clock.now(),
        machine=retired.name,
        seq=None,
        kind="machine_retired",
        user_id=None,
        payload={"wiped_users": wiped_users},
        notified=True,
    )
    msg = render_retire_completed(retired.name, env_tag=cfg.env_tag)
    await notifier.send(
        Notification(destination="channel:admin", kind="machine_retired", message=msg)
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="machine_retired",
            message=DiscordMessage(
                content=msg.content,
                ephemeral=False,
                suppress_mentions=True,
            ),
        )
    )

    return RetireMachineResult(
        machine=retired,
        completed=True,
        waiting_for_release=False,
        wiped_users=tuple(wiped_users),
        manual_revoke_users=tuple(manual_revokes),
    )


async def sync_machines_from_yaml(
    git_state: GitSyncState,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> MachineSyncResult:
    """Reconcile ``machines.yaml``, ``packages/base.yaml``, and ``alerts/`` from git."""
    cfg = effective_config(config)
    if git_state.error:
        res = MachineSyncResult(
            added=(),
            updated=(),
            retiring=(),
            tag_conflicts=(),
            base_packages_synced=False,
            alerts_synced=False,
            error=git_state.error,
        )
        msg = render_machine_sync_admin(res, env_tag=cfg.env_tag)
        await notifier.send(
            Notification(
                destination="channel:alerts", kind="git_sync_error", message=msg
            )
        )
        await notifier.send(
            Notification(
                destination="channel:admin", kind="git_sync_error", message=msg
            )
        )
        return res

    machine_names = frozenset(m.name for m in git_state.machines)
    for mdef in git_state.machines:
        for tag in mdef.manual_tags:
            validate_tag_name(tag, machine_names=machine_names)

    added: list[str] = []
    updated: list[str] = []
    retiring: list[str] = []

    defined_active_names = {m.name for m in git_state.machines if m.state == "active"}

    for mdef in git_state.machines:
        if mdef.state == "retire":
            existing = registry.get_machine(mdef.name)
            if existing is not None and existing.state not in {"retiring", "retired"}:
                await retire_machine(
                    existing.name,
                    registry=registry,
                    machine_agent=machine_agent,
                    tailscale=tailscale,
                    metrics=metrics,
                    notifier=notifier,
                    clock=clock,
                    config=cfg,
                )
                retiring.append(existing.name)
            continue

        tags = mdef.all_tags
        existing = registry.get_machine(mdef.name)
        if existing is None:
            registry.upsert_machine(
                Machine(
                    name=mdef.name,
                    ip=mdef.ip,
                    ts_device_id="",
                    tags=tags,
                    state="onboarding",
                    onboard_step=None,
                    inventory=None,
                    enabled=False,
                    events_seq=0,
                    config_synced=False,
                    packages_synced=False,
                    admins_synced=False,
                    os=mdef.os,
                    gpu=mdef.gpu,
                    gpus=mdef.gpus,
                    shared=mdef.shared,
                    display=mdef.display,
                    sort_order=mdef.sort_order,
                )
            )
            added.append(mdef.name)
        else:
            changed = (
                existing.ip != mdef.ip
                or existing.tags != tags
                or existing.os != mdef.os
                or existing.gpu != mdef.gpu
                or existing.gpus != mdef.gpus
                or existing.shared != mdef.shared
                or existing.display != mdef.display
                or existing.sort_order != mdef.sort_order
            )
            if changed:
                tags_or_gpu_changed = existing.tags != tags or existing.gpu != mdef.gpu
                registry.upsert_machine(
                    Machine(
                        name=existing.name,
                        ip=mdef.ip,
                        ts_device_id=existing.ts_device_id,
                        tags=tags,
                        state=existing.state,
                        onboard_step=existing.onboard_step,
                        inventory=existing.inventory,
                        enabled=existing.enabled,
                        events_seq=existing.events_seq,
                        config_synced=(
                            False if tags_or_gpu_changed else existing.config_synced
                        ),
                        packages_synced=(
                            False if tags_or_gpu_changed else existing.packages_synced
                        ),
                        admins_synced=existing.admins_synced,
                        os=mdef.os,
                        gpu=mdef.gpu,
                        gpus=mdef.gpus,
                        shared=mdef.shared,
                        display=mdef.display,
                        sort_order=mdef.sort_order,
                    )
                )
                updated.append(mdef.name)

    for existing in registry.list_machines():
        if existing.name not in defined_active_names and existing.state in {
            "onboarding",
            "active",
        }:
            await retire_machine(
                existing.name,
                registry=registry,
                machine_agent=machine_agent,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            retiring.append(existing.name)

    active_machines = registry.list_machines(states=frozenset({"active"}))
    settings = registry.list_settings()
    raw_conflicts = find_config_tag_conflicts(active_machines, settings)
    conflict_msgs = tuple(
        f"{c.machine} / {c.key}: {', '.join(c.conflicting_tags)}" for c in raw_conflicts
    )

    for machine in active_machines:
        if not machine.config_synced:
            payload = resolve_machine_config(machine, settings)
            try:
                await machine_agent.config_set(machine, payload)
                registry.set_machine_sync_flags(machine.name, config_synced=True)
            except Exception:
                registry.set_machine_sync_flags(machine.name, config_synced=False)

    prev_base_hash = registry.get_bot_state(LAST_BASE_PACKAGES_HASH_KEY)
    base_changed = prev_base_hash != git_state.base_packages_hash
    pkg_targets = [m for m in active_machines if base_changed or not m.packages_synced]
    base_packages_synced = False
    if pkg_targets:
        await sync_packages(
            pkg_targets,
            git_state.base_packages,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        registry.set_bot_state(
            LAST_BASE_PACKAGES_HASH_KEY, git_state.base_packages_hash
        )
        base_packages_synced = True
        if base_changed:
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="base_packages_synced",
                    message=render_activity_package_changed(
                        "同期（基本パッケージ）",
                        "base.yaml",
                        "all",
                        env_tag=cfg.env_tag,
                    ),
                )
            )

    prev_alerts_hash = registry.get_bot_state(LAST_ALERTS_HASH_KEY)
    alerts_synced = False
    if prev_alerts_hash != git_state.alerts_hash:
        await metrics.sync_alerts(git_state.alerts)
        registry.set_bot_state(LAST_ALERTS_HASH_KEY, git_state.alerts_hash)
        alerts_synced = True

    await metrics.sync_targets(active_machines)

    result = MachineSyncResult(
        added=tuple(added),
        updated=tuple(updated),
        retiring=tuple(retiring),
        tag_conflicts=conflict_msgs,
        base_packages_synced=base_packages_synced,
        alerts_synced=alerts_synced,
    )
    if (
        added
        or updated
        or retiring
        or conflict_msgs
        or base_packages_synced
        or alerts_synced
    ):
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="git_sync",
                message=render_machine_sync_admin(result, env_tag=cfg.env_tag),
            )
        )
    return result


async def reconcile_accounts(
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    config: CoreConfig | None = None,
) -> ReconcileAccountsResult:
    """Compare machine ``mlusers`` accounts against registry after DB recovery."""
    cfg = effective_config(config)
    known_users = {u.username: u for u in registry.list_users() if not u.deleted}
    max_uid = 19999
    for u in registry.list_users(include_deleted=True):
        if u.uid > max_uid:
            max_uid = u.uid

    unmanaged: list[tuple[str, str, int]] = []
    for machine in registry.list_machines(states=frozenset({"active", "retiring"})):
        try:
            acct_list = await machine_agent.accounts(machine)
        except Exception:
            continue
        for item in acct_list:
            if item.uid > max_uid:
                max_uid = item.uid
            if item.user not in known_users:
                unmanaged.append((machine.name, item.user, item.uid))

    uid_floor_updated = False
    if max_uid >= 20000:
        registry.ensure_uid_floor(max_uid + 1)
        uid_floor_updated = True

    if unmanaged:
        lines = ["⚠️ レジストリに未登録のマシンアカウントを検出しました:"]
        for m_name, uname, uid in unmanaged:
            lines.append(f"- `{m_name}`: `{uname}` (UID: `{uid}`)")
        if cfg.env_tag:
            lines[-1] += f" {cfg.env_tag}"
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="reconcile_accounts",
                message=DiscordMessage(content="\n".join(lines), ephemeral=False),
            )
        )

    return ReconcileAccountsResult(
        max_uid_found=max_uid if max_uid >= 20000 else 0,
        uid_floor_updated=uid_floor_updated,
        unmanaged_accounts=tuple(unmanaged),
    )
