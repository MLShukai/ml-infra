"""Periodic 1m, 5m, 1h, and 7d background orchestration use cases."""

from datetime import timedelta

from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    MachineAgent,
    MetricsClient,
    NasManager,
    Notifier,
    Registry,
    SelfUpdater,
    TailscaleClient,
)
from mlgate_core.render import (
    render_activity_booked,
    render_activity_expired,
    render_activity_handover,
    render_activity_released,
    render_activity_user_reboot,
    render_admin_unattended_reboot,
    render_booked_dm,
    render_desktop_credentials_dm,
    render_desktop_recover_failed_dm,
    render_expired_dm,
    render_expiring_dm,
    render_handover_new_dm,
    render_handover_old_dm,
    render_leftover_killed_dm,
    render_package_7d_reminder,
    render_state_corrupted_alert,
)
from mlgate_core.types import (
    AgentEvent,
    BasePackages,
    CoreConfig,
    Machine,
    Notification,
    Periodic1hResult,
    Periodic1mResult,
    Periodic5mResult,
    PollEventsResult,
    Reminder7dResult,
    UpdateResult,
)
from mlgate_core.usecases._common import (
    DEBOUNCE_BACKUP_KEY,
    LAST_GIT_SHA_KEY,
    LAST_UPDATED_COMMIT_KEY,
    advance_contiguous_events_seq,
    effective_config,
    extract_desktop_creds,
    parse_iso_dt,
    payload_int,
    payload_str,
    push_admins_to_active_machines,
    send_dm_by_username,
)
from mlgate_core.usecases.machines import retire_machine, sync_machines_from_yaml
from mlgate_core.usecases.packages import sync_packages
from mlgate_core.usecases.status import sync_status_board
from mlgate_core.usecases.users import (
    process_due_deletions,
    purge_user_accounts_on_machines,
)
from mlgate_core.validation import resolve_machine_config


async def _dispatch_agent_event(
    machine: Machine,
    ev: AgentEvent,
    *,
    registry: Registry,
    notifier: Notifier,
    config: CoreConfig,
) -> int:
    sent = 0
    kind = ev.kind
    payload = ev.payload

    if kind == "expired":
        old_user = ev.user or payload_str(payload, "user") or ""
        if old_user:
            if await send_dm_by_username(
                registry,
                notifier,
                old_user,
                "expired",
                render_expired_dm(machine.name, env_tag=config.env_tag),
            ):
                sent += 1
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="expired",
                    message=render_activity_expired(
                        machine.name, old_user, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1

    elif kind == "expiring":
        holder = ev.user or payload_str(payload, "user") or ""
        expires = parse_iso_dt(payload.get("expires"))
        has_queue = bool(payload.get("has_queue"))
        if holder:
            if await send_dm_by_username(
                registry,
                notifier,
                holder,
                "expiring",
                render_expiring_dm(
                    machine.name,
                    expires,
                    has_queue=has_queue,
                    env_tag=config.env_tag,
                ),
            ):
                sent += 1

    elif kind == "handover":
        old_user = payload_str(payload, "old_user") or payload_str(payload, "from_user")
        new_user = (
            payload_str(payload, "new_user")
            or payload_str(payload, "to_user")
            or ev.user
        )
        new_expires = parse_iso_dt(payload.get("expires"))
        if old_user:
            if await send_dm_by_username(
                registry,
                notifier,
                old_user,
                "handover",
                render_handover_old_dm(
                    machine.name, new_user or "", env_tag=config.env_tag
                ),
            ):
                sent += 1
        if new_user:
            if await send_dm_by_username(
                registry,
                notifier,
                new_user,
                "handover",
                render_handover_new_dm(
                    machine.name,
                    new_expires,
                    tailnet=config.tailnet,
                    env_tag=config.env_tag,
                ),
            ):
                sent += 1
            creds = extract_desktop_creds(payload.get("desktop_credentials"))
            if creds is not None:
                if await send_dm_by_username(
                    registry,
                    notifier,
                    new_user,
                    "desktop_credentials",
                    render_desktop_credentials_dm(
                        machine.name,
                        creds,
                        tailnet=config.tailnet,
                        env_tag=config.env_tag,
                    ),
                ):
                    sent += 1
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="handover",
                    message=render_activity_handover(
                        machine.name, old_user, new_user, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1

    elif kind == "booked":
        if "holder" in payload:
            holder = payload_str(payload, "holder")
            queued_user = payload_str(payload, "user") or ev.user or ""
        elif "requester" in payload:
            holder = ev.user
            queued_user = payload_str(payload, "requester") or ""
        else:
            holder = None
            queued_user = ev.user or payload_str(payload, "user") or ""
        pos = payload_int(payload, "position") or 1
        if holder and queued_user:
            if await send_dm_by_username(
                registry,
                notifier,
                holder,
                "booked",
                render_booked_dm(machine.name, queued_user, env_tag=config.env_tag),
            ):
                sent += 1
        if queued_user:
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="booked",
                    message=render_activity_booked(
                        machine.name, queued_user, pos, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1

    elif kind == "leftover_killed":
        killed_user = ev.user or payload_str(payload, "user") or ""
        new_holder = payload_str(payload, "by_user") or payload_str(payload, "by")
        if killed_user:
            if await send_dm_by_username(
                registry,
                notifier,
                killed_user,
                "leftover_killed",
                render_leftover_killed_dm(
                    machine.name, new_holder, env_tag=config.env_tag
                ),
            ):
                sent += 1

    elif kind == "released":
        released_user = ev.user or payload_str(payload, "user") or ""
        if released_user:
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="released",
                    message=render_activity_released(
                        machine.name, released_user, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1

    elif kind == "reboot":
        reason = payload_str(payload, "reason")
        if reason == "unattended_upgrade":
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="unattended_reboot",
                    message=render_admin_unattended_reboot(
                        machine.name, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1
        elif reason == "user_sudo" and ev.user:
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="user_reboot",
                    message=render_activity_user_reboot(
                        machine.name, ev.user, env_tag=config.env_tag
                    ),
                )
            )
            sent += 1

    elif kind == "desktop_recovered":
        creds = extract_desktop_creds(payload)
        target_user = payload_str(payload, "user") or ev.user
        if creds is not None and target_user:
            if await send_dm_by_username(
                registry,
                notifier,
                target_user,
                "desktop_recovered",
                render_desktop_credentials_dm(
                    machine.name,
                    creds,
                    tailnet=config.tailnet,
                    env_tag=config.env_tag,
                ),
            ):
                sent += 1

    elif kind == "desktop_recover_failed":
        target_user = payload_str(payload, "user") or ev.user
        err = payload_str(payload, "error") or "不明なエラー"
        if target_user:
            if await send_dm_by_username(
                registry,
                notifier,
                target_user,
                "desktop_recover_failed",
                render_desktop_recover_failed_dm(
                    machine.name, err, env_tag=config.env_tag
                ),
            ):
                sent += 1

    elif kind == "state_corrupted":
        alert_msg = render_state_corrupted_alert(machine.name, env_tag=config.env_tag)
        await notifier.send(
            Notification(
                destination="channel:alerts",
                kind="state_corrupted",
                message=alert_msg,
            )
        )
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="state_corrupted",
                message=alert_msg,
            )
        )
        sent += 2

    return sent


async def poll_events_1m(
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    config: CoreConfig | None = None,
) -> PollEventsResult:
    """Poll machine event logs since ``events_seq`` and dispatch deduplicated alerts."""
    cfg = effective_config(config)
    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    processed = 0
    notifications_sent = 0
    errors: list[tuple[str, str]] = []

    for machine in machines:
        try:
            batch = await machine_agent.events(machine, since=machine.events_seq)
        except Exception as exc:
            errors.append((machine.name, str(exc)))
            continue

        for ev in batch.events:
            user = registry.get_user_by_username(ev.user) if ev.user else None
            stored, inserted = registry.record_event(
                at=ev.at,
                machine=machine.name,
                seq=ev.seq,
                kind=ev.kind,
                user_id=user.id if user else None,
                payload=ev.payload,
                notified=False,
            )
            if not inserted:
                continue
            processed += 1
            notifications_sent += await _dispatch_agent_event(
                machine,
                ev,
                registry=registry,
                notifier=notifier,
                config=cfg,
            )
            registry.mark_event_notified(stored.id)

        advance_contiguous_events_seq(registry, machine)

    return PollEventsResult(
        events_processed=processed,
        notifications_sent=notifications_sent,
        errors=tuple(errors),
    )


async def run_1m_tasks(
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    metrics: MetricsClient,
    notifier: Notifier,
    backup: BackupRunner,
    clock: Clock,
    status_channel_id: str = "channel:status",
    config: CoreConfig | None = None,
) -> Periodic1mResult:
    """Run 1-minute periodic tasks: event poll, status board sync, debounced backup."""
    cfg = effective_config(config)
    events_res = await poll_events_1m(
        registry=registry,
        machine_agent=machine_agent,
        notifier=notifier,
        config=cfg,
    )
    status_res = await sync_status_board(
        registry=registry,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        channel_id=status_channel_id,
        config=cfg,
    )

    backup_ran = False
    due_raw = registry.get_bot_state(DEBOUNCE_BACKUP_KEY)
    if due_raw is not None:
        due_dt = parse_iso_dt(due_raw)
        if due_dt is None or clock.now() >= due_dt:
            registry.set_bot_state(DEBOUNCE_BACKUP_KEY, None)
            await backup.run_backup()
            backup_ran = True

    return Periodic1mResult(
        events=events_res,
        status_sync=status_res,
        backup_ran=backup_ran,
    )


async def run_5m_tasks(
    *,
    git_source: GitSource,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    self_updater: SelfUpdater | None = None,
    config: CoreConfig | None = None,
) -> Periodic5mResult:
    """Run 5-minute git sync and optional self-update check."""
    cfg = effective_config(config)
    git_state = git_source.fetch_and_check()
    prev_sha = registry.get_bot_state(LAST_GIT_SHA_KEY)

    if git_state.error:
        await sync_machines_from_yaml(
            git_state,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        return Periodic5mResult(git_synced=False, error=git_state.error)

    git_synced = False
    if prev_sha != git_state.commit_sha:
        await sync_machines_from_yaml(
            git_state,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        registry.set_bot_state(LAST_GIT_SHA_KEY, git_state.commit_sha)
        git_synced = True

    update_res: UpdateResult | None = None
    last_updated_sha = registry.get_bot_state(LAST_UPDATED_COMMIT_KEY)
    if (
        self_updater is not None
        and last_updated_sha != git_state.commit_sha
        and git_state.ci_passed is not False
    ):
        active_machines = registry.list_machines(states=frozenset({"active"}))
        update_res = await self_updater.check_and_update(
            commit_sha=git_state.commit_sha,
            agent_changed=True,
            active_machines=active_machines,
        )
        if not update_res.skipped:
            registry.set_bot_state(LAST_UPDATED_COMMIT_KEY, git_state.commit_sha)

    return Periodic5mResult(git_synced=git_synced, self_update=update_res)


async def run_1h_tasks(
    *,
    base_packages: BasePackages,
    registry: Registry,
    machine_agent: MachineAgent,
    nas: NasManager,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    backup: BackupRunner,
    clock: Clock,
    config: CoreConfig | None = None,
) -> Periodic1hResult:
    """Run 1-hour deletions, retiring machine checks, unsynced retries, and backup."""
    cfg = effective_config(config)
    now = clock.now()

    due_res = await process_due_deletions(
        registry=registry,
        machine_agent=machine_agent,
        nas=nas,
        tailscale=tailscale,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )

    # Retry any deleted user whose account purge failed on some machine previously
    for user in registry.list_users(include_deleted=True):
        if user.deleted:
            await purge_user_accounts_on_machines(
                user,
                registry=registry,
                machine_agent=machine_agent,
                tailscale=tailscale,
                notifier=notifier,
                now=now,
                config=cfg,
            )

    # Retry retiring machines waiting to become idle
    for m in registry.list_machines(states=frozenset({"retiring"})):
        await retire_machine(
            m.name,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )

    # Retry unsynced SSH keys
    retried_keys = 0
    for account in registry.list_unsynced_key_accounts():
        if account.state != "active":
            continue
        user = registry.get_user_by_id(account.user_id)
        machine = registry.get_machine(account.machine)
        if (
            user is None
            or user.deleted
            or user.delete_at is not None
            or machine is None
            or machine.state not in {"active", "retiring"}
        ):
            continue
        keys = [k.key for k in registry.list_ssh_keys(user.id)]
        try:
            await machine_agent.keys_set(machine, user.username, keys)
            registry.set_account_keys_synced(user.id, machine.name, True)
            retried_keys += 1
        except Exception:
            pass

    # Retry unsynced admins
    retried_admins = 0
    unsynced_admin_machines = [
        m
        for m in registry.list_machines(states=frozenset({"active", "retiring"}))
        if not m.admins_synced
    ]
    if unsynced_admin_machines:
        admin_res = await push_admins_to_active_machines(registry, machine_agent)
        retried_admins = sum(1 for _, ok in admin_res if ok)

    # Retry unsynced machine configs
    retried_config = 0
    settings = registry.list_settings()
    for machine in registry.list_machines(states=frozenset({"active", "retiring"})):
        if machine.config_synced:
            continue
        payload = resolve_machine_config(machine, settings)
        try:
            await machine_agent.config_set(machine, payload)
            registry.set_machine_sync_flags(machine.name, config_synced=True)
            retried_config += 1
        except Exception:
            pass

    # Retry unsynced packages
    unsynced_pkg_machines = [
        m
        for m in registry.list_machines(states=frozenset({"active"}))
        if not m.packages_synced
    ]
    retried_packages = 0
    if unsynced_pkg_machines:
        pkg_res = await sync_packages(
            unsynced_pkg_machines,
            base_packages,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        retried_packages = pkg_res.machines_synced

    backup_res = await backup.run_backup()

    return Periodic1hResult(
        due_deletions=due_res,
        retried_keys=retried_keys,
        retried_admins=retried_admins,
        retried_config=retried_config,
        retried_packages=retried_packages,
        backup=backup_res,
    )


async def run_7d_reminders(
    *,
    registry: Registry,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> Reminder7dResult:
    """Remind ``@ml-admin`` once per 7 days for pending package requests."""
    cfg = effective_config(config)
    now = clock.now()
    reminded: list[str] = []

    for pkg in registry.list_packages(states=frozenset({"pending"})):
        baseline = pkg.reminded_at if pkg.reminded_at is not None else pkg.requested_at
        if (now - baseline) >= timedelta(days=7):
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="package_7d_reminder",
                    message=render_package_7d_reminder(
                        pkg,
                        admin_role_id=cfg.admin_role_id,
                        env_tag=cfg.env_tag,
                    ),
                )
            )
            registry.update_package(pkg.id, reminded_at=now)
            reminded.append(pkg.name)

    return Reminder7dResult(reminded_packages=tuple(reminded))
