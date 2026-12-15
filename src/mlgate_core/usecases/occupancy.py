"""Machine occupancy, queue, release, wipe, remote desktop, and maintenance."""

from typing import Literal

from mlgate_core.errors import StateError, ValidationError
from mlgate_core.ports import Clock, MachineAgent, Notifier, Registry, TailscaleClient
from mlgate_core.render import (
    render_activity_acquired,
    render_activity_booked,
    render_activity_handover,
    render_activity_maintenance,
    render_activity_released,
    render_booked_dm,
    render_desktop_credentials_dm,
    render_handover_new_dm,
    render_handover_old_dm,
    render_leftover_killed_dm,
    render_tailscale_invite_dm,
    render_tailscale_revoke_notice,
)
from mlgate_core.types import (
    Actor,
    CoreConfig,
    DesktopControlResult,
    DesktopMachineOutcome,
    DiscordMessage,
    Machine,
    MaintenanceControlResult,
    MaintenanceMachineOutcome,
    Notification,
    ReleaseMachineOutcome,
    ReleaseMachinesResult,
    RequestMachineOutcome,
    RequestMachinesResult,
    WipeMachineOutcome,
    WipeMachinesResult,
)
from mlgate_core.usecases._common import (
    actor_display_name,
    effective_config,
    extract_desktop_creds,
    parse_iso_dt,
    payload_str,
    record_inline_seqs,
    require_actor_user,
    require_admin_actor,
    send_dm_by_username,
)
from mlgate_core.validation import (
    expand_target_selector,
    parse_request_duration,
    parse_setting_seconds,
    resolve_setting_for_machine,
)


def _resolve_duration_bounds(
    machine: Machine, registry: Registry
) -> tuple[int, int, int]:
    settings = registry.list_settings()
    min_raw, _ = resolve_setting_for_machine(
        machine, "request.min_duration", settings, strict_tag_conflict=False
    )
    def_raw, _ = resolve_setting_for_machine(
        machine, "request.default_duration", settings, strict_tag_conflict=False
    )
    max_raw, _ = resolve_setting_for_machine(
        machine, "request.max_duration", settings, strict_tag_conflict=False
    )
    return (
        parse_setting_seconds("request.min_duration", min_raw),
        parse_setting_seconds("request.default_duration", def_raw),
        parse_setting_seconds("request.max_duration", max_raw),
    )


async def request_machines(
    actor: Actor,
    target_selector: str,
    duration_str: str | None = None,
    *,
    desktop: bool = False,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RequestMachinesResult:
    """Acquire or queue one or more machines with account and Tailscale setup."""
    cfg = effective_config(config)
    user = await require_actor_user(actor, registry, machine_agent)
    keys = [k.key for k in registry.list_ssh_keys(user.id)]
    if not keys:
        raise StateError("SSH 公開鍵が登録されていません。/key add で追加してください")

    machines = registry.list_machines()
    targets = expand_target_selector(
        target_selector,
        machines,
        require_shared=True,
        shared_only_for_all=True,
        allowed_states=frozenset({"active"}),
    )

    bounds_by_machine = {m.name: _resolve_duration_bounds(m, registry) for m in targets}
    explicit_duration_s: int | None = None
    if duration_str is not None:
        allow_minutes = any(bounds[0] < 3600 for bounds in bounds_by_machine.values())
        explicit_duration_s = parse_request_duration(
            duration_str, allow_minutes=allow_minutes
        )

    now = clock.now()
    outcomes: list[RequestMachineOutcome] = []

    for machine in targets:
        if desktop and "remote-desktop" not in machine.tags:
            outcomes.append(
                RequestMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    status="error",
                    error="このマシンはリモートデスクトップに対応していません（remote-desktop タグがありません）",
                )
            )
            continue

        min_s, default_s, max_s = bounds_by_machine[machine.name]
        duration_s = (
            explicit_duration_s if explicit_duration_s is not None else default_s
        )
        if not (min_s <= duration_s <= max_s):
            min_label = f"{min_s // 60}m" if min_s < 3600 else f"{min_s // 3600}h"
            max_label = f"{max_s // 60}m" if max_s < 3600 else f"{max_s // 3600}h"
            outcomes.append(
                RequestMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    status="error",
                    error=f"指定された期間は許可範囲外です（{min_label}〜{max_label}）",
                )
            )
            continue

        first_time = False
        ts_invite_sent = False
        dm_blocked = False
        try:
            acct = registry.get_account(user.id, machine.name)
            if acct is None or acct.state == "purged":
                await machine_agent.account_create(
                    machine, user.username, user.uid, keys
                )
                acct = registry.upsert_account(
                    user_id=user.id,
                    machine=machine.name,
                    state="active",
                    keys_synced=True,
                    ts_invite_id=None,
                    created_at=now,
                )

            if machine.ts_device_id:
                invites = await tailscale.list_device_invites(machine.ts_device_id)
                matching = next(
                    (
                        inv
                        for inv in invites
                        if inv.email.lower() == user.ts_email.lower()
                    ),
                    None,
                )
                if matching is None:
                    created_inv = await tailscale.create_device_invite(
                        machine.ts_device_id, user.ts_email
                    )
                    registry.set_account_ts_invite_id(
                        user.id, machine.name, created_inv.id
                    )
                    first_time = True
                    ts_invite_sent = True
                    inv_msg_id = await notifier.send(
                        Notification(
                            destination=f"dm:{user.discord_id}",
                            kind="tailscale_invite",
                            message=render_tailscale_invite_dm(
                                machine.name,
                                created_inv.invite_url,
                                user.ts_email,
                                user_guide_url=cfg.user_guide_url,
                                env_tag=cfg.env_tag,
                            ),
                            target_user_discord_id=user.discord_id,
                            fallback_on_dm_block=False,
                        )
                    )
                    if inv_msg_id is None:
                        dm_blocked = True
                elif not matching.accepted:
                    resent = await tailscale.resend_device_invite(matching.id)
                    registry.set_account_ts_invite_id(user.id, machine.name, resent.id)
                    first_time = True
                    ts_invite_sent = True
                    inv_msg_id = await notifier.send(
                        Notification(
                            destination=f"dm:{user.discord_id}",
                            kind="tailscale_invite",
                            message=render_tailscale_invite_dm(
                                machine.name,
                                resent.invite_url,
                                user.ts_email,
                                user_guide_url=cfg.user_guide_url,
                                env_tag=cfg.env_tag,
                            ),
                            target_user_discord_id=user.discord_id,
                            fallback_on_dm_block=False,
                        )
                    )
                    if inv_msg_id is None:
                        dm_blocked = True

            current_holder_before: str | None = None
            try:
                st = await machine_agent.status(machine)
                current_holder_before = st.holder
            except Exception:
                pass

            res = await machine_agent.request(
                machine, user.username, duration_s, desktop=desktop
            )
            if not res.ok:
                outcomes.append(
                    RequestMachineOutcome(
                        machine=machine.name,
                        ok=False,
                        status="error",
                        first_time_machine=first_time,
                        ts_invite_sent=ts_invite_sent,
                        dm_blocked=dm_blocked,
                        error=res.message or res.error_code or "申請が拒否されました",
                    )
                )
                continue

            if res.emitted_seqs:
                record_inline_seqs(
                    registry,
                    machine,
                    res.emitted_seqs,
                    now,
                    kind=f"request_{res.status}",
                    user_id=user.id,
                    payload={"user": user.username},
                )

            if res.status == "acquired":
                await notifier.send(
                    Notification(
                        destination="channel:activity",
                        kind="acquired",
                        message=render_activity_acquired(
                            machine.name,
                            user.username,
                            res.expires,
                            env_tag=cfg.env_tag,
                        ),
                    )
                )
                if res.desktop is not None:
                    desk_msg_id = await notifier.send(
                        Notification(
                            destination=f"dm:{user.discord_id}",
                            kind="desktop_credentials",
                            message=render_desktop_credentials_dm(
                                machine.name,
                                res.desktop,
                                tailnet=cfg.tailnet,
                                env_tag=cfg.env_tag,
                            ),
                            target_user_discord_id=user.discord_id,
                            fallback_on_dm_block=False,
                        )
                    )
                    if desk_msg_id is None:
                        dm_blocked = True
                for killed_user in res.leftover_killed:
                    await send_dm_by_username(
                        registry,
                        notifier,
                        killed_user,
                        "leftover_killed",
                        render_leftover_killed_dm(
                            machine.name, user.username, env_tag=cfg.env_tag
                        ),
                    )
            elif res.status == "queued":
                pos = res.position or 1
                await notifier.send(
                    Notification(
                        destination="channel:activity",
                        kind="booked",
                        message=render_activity_booked(
                            machine.name,
                            user.username,
                            pos,
                            env_tag=cfg.env_tag,
                        ),
                    )
                )
                if current_holder_before and current_holder_before != user.username:
                    await send_dm_by_username(
                        registry,
                        notifier,
                        current_holder_before,
                        "booked",
                        render_booked_dm(
                            machine.name, user.username, env_tag=cfg.env_tag
                        ),
                    )

            outcomes.append(
                RequestMachineOutcome(
                    machine=machine.name,
                    ok=True,
                    status=res.status,
                    expires=res.expires,
                    position=res.position,
                    first_time_machine=first_time,
                    ts_invite_sent=ts_invite_sent,
                    desktop_credentials=res.desktop,
                    desktop_error=res.desktop_error,
                    dm_blocked=dm_blocked,
                )
            )
        except Exception as exc:
            outcomes.append(
                RequestMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    status="error",
                    first_time_machine=first_time,
                    ts_invite_sent=ts_invite_sent,
                    dm_blocked=dm_blocked,
                    error=str(exc),
                )
            )

    return RequestMachinesResult(
        user=user,
        duration_s=explicit_duration_s,
        desktop=desktop,
        outcomes=tuple(outcomes),
    )


async def release_machines(
    actor: Actor,
    target_selector: str,
    *,
    admin: bool = False,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ReleaseMachinesResult:
    """Release active occupancy or cancel queue booking across target machines."""
    cfg = effective_config(config)
    if admin:
        actor_user = await require_admin_actor(actor, registry, machine_agent)
        actor_username = actor_display_name(actor, actor_user)
    else:
        actor_user = await require_actor_user(actor, registry, machine_agent)
        actor_username = actor_user.username

    machines = registry.list_machines()
    targets = expand_target_selector(
        target_selector,
        machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active", "retiring"}),
    )

    now = clock.now()
    outcomes: list[ReleaseMachineOutcome] = []

    for machine in targets:
        try:
            res = await machine_agent.release(machine, actor_username, admin=admin)
            if res.emitted_seqs:
                record_inline_seqs(
                    registry,
                    machine,
                    res.emitted_seqs,
                    now,
                    kind=res.status,
                    user_id=actor_user.id if actor_user else None,
                    payload={"actor": actor_username, "admin": admin},
                )

            dm_blocked = False
            if res.status == "handover":
                old_user = res.previous_holder
                new_user = res.new_holder or ""
                await notifier.send(
                    Notification(
                        destination="channel:activity",
                        kind="handover",
                        message=render_activity_handover(
                            machine.name, old_user, new_user, env_tag=cfg.env_tag
                        ),
                    )
                )
                if old_user:
                    old_dm = render_handover_old_dm(
                        machine.name, new_user, env_tag=cfg.env_tag
                    )
                    if actor_user is not None and old_user == actor_user.username:
                        sent_id = await notifier.send(
                            Notification(
                                destination=f"dm:{actor_user.discord_id}",
                                kind="handover",
                                message=old_dm,
                                target_user_discord_id=actor_user.discord_id,
                                fallback_on_dm_block=False,
                            )
                        )
                        dm_blocked = sent_id is None
                    else:
                        await send_dm_by_username(
                            registry,
                            notifier,
                            old_user,
                            "handover",
                            old_dm,
                        )
                if new_user:
                    await send_dm_by_username(
                        registry,
                        notifier,
                        new_user,
                        "handover",
                        render_handover_new_dm(
                            machine.name,
                            res.new_expires,
                            tailnet=cfg.tailnet,
                            env_tag=cfg.env_tag,
                        ),
                    )
                    if res.desktop is not None:
                        await send_dm_by_username(
                            registry,
                            notifier,
                            new_user,
                            "desktop_credentials",
                            render_desktop_credentials_dm(
                                machine.name,
                                res.desktop,
                                tailnet=cfg.tailnet,
                                env_tag=cfg.env_tag,
                            ),
                        )
            elif res.status == "released":
                released_user = res.previous_holder or actor_username
                await notifier.send(
                    Notification(
                        destination="channel:activity",
                        kind="released",
                        message=render_activity_released(
                            machine.name, released_user, env_tag=cfg.env_tag
                        ),
                    )
                )

            if admin and res.status in {"handover", "released"}:
                registry.record_event(
                    at=now,
                    machine=machine.name,
                    seq=None,
                    kind="admin_release",
                    user_id=actor_user.id if actor_user else None,
                    payload={
                        "actor": actor_username,
                        "status": res.status,
                        "previous_holder": res.previous_holder,
                        "new_holder": res.new_holder,
                    },
                    notified=True,
                )
                await notifier.send(
                    Notification(
                        destination="channel:admin",
                        kind="admin_release",
                        message=DiscordMessage(
                            content=(
                                f"🔓 管理者 `{actor_username}` が `{machine.name}` の占有を解放しました"
                                f"（結果: {res.status}）"
                                + (f" {cfg.env_tag}" if cfg.env_tag else "")
                            ),
                            ephemeral=False,
                        ),
                    )
                )

            outcomes.append(
                ReleaseMachineOutcome(
                    machine=machine.name,
                    ok=True,
                    status=res.status,
                    new_holder=res.new_holder,
                    dm_blocked=dm_blocked,
                )
            )
        except Exception as exc:
            outcomes.append(
                ReleaseMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    status="error",
                    error=str(exc),
                )
            )

    return ReleaseMachinesResult(
        actor_username=actor_username,
        is_admin=admin,
        outcomes=tuple(outcomes),
    )


async def wipe_machines(
    actor: Actor,
    target_selector: str,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    tailscale: TailscaleClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> WipeMachinesResult:
    """Wipe caller's account/home on target machines and revoke Tailscale sharing."""
    cfg = effective_config(config)
    user = await require_actor_user(actor, registry, machine_agent)
    machines = registry.list_machines()
    targets = expand_target_selector(
        target_selector,
        machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active", "retiring"}),
    )

    now = clock.now()
    outcomes: list[WipeMachineOutcome] = []

    for machine in targets:
        try:
            prev_seq = machine.events_seq
            st_before = None
            try:
                st_before = await machine_agent.status(machine)
            except Exception:
                pass

            res = await machine_agent.wipe(machine, user.username)
            if res.emitted_seqs:
                try:
                    ev_batch = await machine_agent.events(machine, since=prev_seq)
                    for ev in ev_batch.events:
                        if ev.seq not in res.emitted_seqs:
                            continue
                        if ev.kind == "released":
                            await notifier.send(
                                Notification(
                                    destination="channel:activity",
                                    kind="released",
                                    message=render_activity_released(
                                        machine.name, user.username, env_tag=cfg.env_tag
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
                                await notifier.send(
                                    Notification(
                                        destination="channel:activity",
                                        kind="handover",
                                        message=render_activity_handover(
                                            machine.name,
                                            user.username,
                                            new_u,
                                            env_tag=cfg.env_tag,
                                        ),
                                    )
                                )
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
                except Exception:
                    if st_before is not None and st_before.holder == user.username:
                        await notifier.send(
                            Notification(
                                destination="channel:activity",
                                kind="released",
                                message=render_activity_released(
                                    machine.name, user.username, env_tag=cfg.env_tag
                                ),
                            )
                        )
                record_inline_seqs(
                    registry,
                    machine,
                    res.emitted_seqs,
                    now,
                    kind="wipe",
                    user_id=user.id,
                )

            acct = registry.get_account(user.id, machine.name)
            ts_deleted = False
            if acct is not None and acct.ts_invite_id:
                try:
                    await tailscale.delete_device_invite(acct.ts_invite_id)
                    ts_deleted = True
                except Exception:
                    ts_deleted = False

            had_account = acct is not None
            registry.delete_account(user.id, machine.name)
            manual_revoke = had_account or bool(machine.ts_device_id)
            if manual_revoke:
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

            outcomes.append(
                WipeMachineOutcome(
                    machine=machine.name,
                    ok=True,
                    account_purged=True,
                    ts_invite_deleted=ts_deleted,
                    manual_revoke_required=manual_revoke,
                )
            )
        except Exception as exc:
            outcomes.append(
                WipeMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    error=str(exc),
                )
            )

    return WipeMachinesResult(user=user, outcomes=tuple(outcomes))


async def desktop_control(
    actor: Actor,
    target_selector: str,
    action: Literal["on", "off"],
    *,
    admin: bool = False,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    config: CoreConfig | None = None,
) -> DesktopControlResult:
    """Toggle remote desktop on occupied ``remote-desktop`` machines."""
    cfg = effective_config(config)
    if action not in {"on", "off"}:
        raise ValidationError("action は 'on' または 'off' を指定してください")

    if admin:
        actor_user = await require_admin_actor(actor, registry, machine_agent)
        actor_username = actor_display_name(actor, actor_user)
    else:
        actor_user = await require_actor_user(actor, registry, machine_agent)
        actor_username = actor_user.username

    machines = registry.list_machines()
    targets = expand_target_selector(
        target_selector,
        machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active", "retiring"}),
    )

    outcomes: list[DesktopMachineOutcome] = []
    for machine in targets:
        if "remote-desktop" not in machine.tags:
            outcomes.append(
                DesktopMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    state=action,
                    error="このマシンは remote-desktop タグがありません",
                )
            )
            continue
        try:
            res = await machine_agent.desktop(
                machine, action, actor_username, admin=admin
            )
            dm_blocked = False
            if action == "on" and res.credentials is not None:
                creds_msg = render_desktop_credentials_dm(
                    machine.name,
                    res.credentials,
                    tailnet=cfg.tailnet,
                    env_tag=cfg.env_tag,
                )
                if (
                    actor_user is not None
                    and res.credentials.user == actor_user.username
                ):
                    sent_id = await notifier.send(
                        Notification(
                            destination=f"dm:{actor_user.discord_id}",
                            kind="desktop_credentials",
                            message=creds_msg,
                            target_user_discord_id=actor_user.discord_id,
                            fallback_on_dm_block=False,
                        )
                    )
                    dm_blocked = sent_id is None
                else:
                    await send_dm_by_username(
                        registry,
                        notifier,
                        res.credentials.user,
                        "desktop_credentials",
                        creds_msg,
                    )
            outcomes.append(
                DesktopMachineOutcome(
                    machine=machine.name,
                    ok=True,
                    state=res.state,
                    credentials=res.credentials,
                    dm_blocked=dm_blocked,
                )
            )
        except Exception as exc:
            outcomes.append(
                DesktopMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    state=action,
                    error=str(exc),
                )
            )

    return DesktopControlResult(state=action, outcomes=tuple(outcomes))


async def maintenance_control(
    actor: Actor,
    target_selector: str,
    enabled: bool,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> MaintenanceControlResult:
    """Toggle maintenance mode on target machines (admin only)."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    actor_name = actor_display_name(actor, admin_user)

    machines = registry.list_machines()
    targets = expand_target_selector(
        target_selector,
        machines,
        require_shared=False,
        shared_only_for_all=False,
        allowed_states=frozenset({"active", "retiring"}),
    )

    now = clock.now()
    outcomes: list[MaintenanceMachineOutcome] = []
    for machine in targets:
        try:
            await machine_agent.maintenance(machine, enabled)
            registry.record_event(
                at=now,
                machine=machine.name,
                seq=None,
                kind="maintenance",
                user_id=admin_user.id if admin_user else None,
                payload={"enabled": enabled, "actor": actor_name},
                notified=True,
            )
            await notifier.send(
                Notification(
                    destination="channel:activity",
                    kind="maintenance",
                    message=render_activity_maintenance(
                        machine.name, enabled, actor_name, env_tag=cfg.env_tag
                    ),
                )
            )
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="maintenance_audit",
                    message=DiscordMessage(
                        content=(
                            f"🛠️ メンテナンス{'開始' if enabled else '終了'} by `{actor_name}`: "
                            f"`{machine.name}`"
                            + (f" {cfg.env_tag}" if cfg.env_tag else "")
                        ),
                        ephemeral=False,
                    ),
                )
            )
            outcomes.append(
                MaintenanceMachineOutcome(
                    machine=machine.name,
                    ok=True,
                    maintenance=enabled,
                )
            )
        except Exception as exc:
            outcomes.append(
                MaintenanceMachineOutcome(
                    machine=machine.name,
                    ok=False,
                    maintenance=enabled,
                    error=str(exc),
                )
            )

    return MaintenanceControlResult(maintenance=enabled, outcomes=tuple(outcomes))
