"""OS package request, approval, addition, removal, listing, and sync."""

from collections.abc import Sequence

from mlgate_core.errors import ConflictError, NotFoundError, StateError, ValidationError
from mlgate_core.ports import Clock, MachineAgent, Notifier, Registry
from mlgate_core.render import (
    render_activity_package_changed,
    render_package_approval_request,
    render_package_approval_resolved,
    render_package_decision_dm,
    render_package_failed_alert,
)
from mlgate_core.types import (
    Actor,
    AgentPkgCheckResult,
    BasePackages,
    CoreConfig,
    DiscordMessage,
    Machine,
    MachineState,
    Notification,
    PackageAddResult,
    PackageDecisionResult,
    PackageListItem,
    PackageListResult,
    PackageRecord,
    PackageRemoveResult,
    PackageRequestResult,
    PackageSyncResult,
)
from mlgate_core.usecases._common import (
    actor_display_name,
    effective_config,
    require_actor_user,
    require_admin_actor,
)
from mlgate_core.validation import expand_target_selector, validate_package_name


def _target_machine_names(
    target_selector: str, machines: Sequence[Machine]
) -> list[str]:
    expanded = expand_target_selector(
        target_selector,
        machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active", "retiring"}),
    )
    return [m.name for m in expanded]


def compute_base_packages_for_machine(
    machine: Machine, base_packages: BasePackages
) -> list[str]:
    """Compute deduplicated base packages for ``machine`` from ``base.yaml``."""
    seen: set[str] = set()
    result: list[str] = []
    for pkg in base_packages.all:
        if pkg not in seen:
            seen.add(pkg)
            result.append(pkg)
    for tag in machine.tags:
        for pkg in base_packages.tags.get(tag, ()):
            if pkg not in seen:
                seen.add(pkg)
                result.append(pkg)
    return result


def compute_extra_packages_for_machine(
    machine: Machine,
    approved_packages: Sequence[PackageRecord],
    all_machines: Sequence[Machine],
    *,
    allowed_states: frozenset[MachineState] = frozenset({"active", "retiring"}),
) -> list[PackageRecord]:
    """Return approved extra packages whose target matches ``machine``."""
    matched: list[PackageRecord] = []
    for pkg in approved_packages:
        try:
            targets = expand_target_selector(
                pkg.target,
                all_machines,
                require_shared=False,
                shared_only_for_all=True,
                allowed_states=allowed_states,
            )
        except Exception:
            continue
        if any(t.name == machine.name for t in targets):
            matched.append(pkg)
    return matched


async def _check_package_on_targets(
    name: str,
    target_machines: Sequence[Machine],
    machine_agent: MachineAgent,
) -> AgentPkgCheckResult:
    last_exc: Exception | None = None
    for machine in target_machines:
        try:
            return await machine_agent.pkg_check(machine, name)
        except Exception as exc:
            last_exc = exc
    raise StateError(f"パッケージ確認を実行できるマシンがありません: {last_exc}")


async def sync_packages(
    machines: Sequence[Machine],
    base_packages: BasePackages,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageSyncResult:
    """Apply desired base + approved extra packages to ``machines``."""
    cfg = effective_config(config)
    all_machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    approved = registry.list_packages(states=frozenset({"approved"}))
    now = clock.now()

    machines_synced = 0
    failed_machines: list[str] = []
    alerts_sent = 0

    for machine in machines:
        base_list = compute_base_packages_for_machine(machine, base_packages)
        extra_records = compute_extra_packages_for_machine(
            machine, approved, all_machines
        )
        extra_names = [pkg.name for pkg in extra_records]
        extra_by_name = {pkg.name: pkg for pkg in extra_records}

        try:
            res = await machine_agent.pkg_apply(machine, base_list, extra_names)
            registry.set_machine_sync_flags(machine.name, packages_synced=True)
            machines_synced += 1

            for item in res.results:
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
                if item.state == "failed":
                    await notifier.send(
                        Notification(
                            destination="channel:alerts",
                            kind="package_failed",
                            message=render_package_failed_alert(
                                machine.name,
                                item.name,
                                item.message,
                                env_tag=cfg.env_tag,
                            ),
                        )
                    )
                    alerts_sent += 1
        except Exception as exc:
            registry.set_machine_sync_flags(machine.name, packages_synced=False)
            failed_machines.append(machine.name)
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="package_failed",
                    message=render_package_failed_alert(
                        machine.name,
                        "(sync)",
                        str(exc),
                        env_tag=cfg.env_tag,
                    ),
                )
            )
            alerts_sent += 1

    return PackageSyncResult(
        machines_synced=machines_synced,
        failed_machines=tuple(failed_machines),
        alerts_sent=alerts_sent,
    )


async def _apply_package_change(
    pkg: PackageRecord,
    target_machines: Sequence[Machine],
    base_packages: BasePackages,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig,
) -> tuple[tuple[str, bool, str | None], ...]:
    all_machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    approved = registry.list_packages(states=frozenset({"approved"}))
    now = clock.now()
    outcomes: list[tuple[str, bool, str | None]] = []

    for machine in target_machines:
        base_list = compute_base_packages_for_machine(machine, base_packages)
        extra_records = compute_extra_packages_for_machine(
            machine, approved, all_machines
        )
        extra_names = [p.name for p in extra_records]
        extra_by_name = {p.name: p for p in extra_records}

        try:
            res = await machine_agent.pkg_apply(machine, base_list, extra_names)
            registry.set_machine_sync_flags(machine.name, packages_synced=True)
            pkg_failed_msg: str | None = None
            for item in res.results:
                rec = extra_by_name.get(item.name) or (
                    pkg if item.name == pkg.name else None
                )
                if rec is not None:
                    registry.upsert_package_status(
                        package_id=rec.id,
                        machine=machine.name,
                        state=item.state,
                        version=item.version,
                        message=item.message,
                        updated_at=now,
                    )
                if item.state == "failed":
                    await notifier.send(
                        Notification(
                            destination="channel:alerts",
                            kind="package_failed",
                            message=render_package_failed_alert(
                                machine.name,
                                item.name,
                                item.message,
                                env_tag=config.env_tag,
                            ),
                        )
                    )
                    if item.name == pkg.name:
                        pkg_failed_msg = item.message or "failed"
            if pkg_failed_msg is not None:
                outcomes.append((machine.name, False, pkg_failed_msg))
            else:
                outcomes.append((machine.name, True, None))
        except Exception as exc:
            registry.set_machine_sync_flags(machine.name, packages_synced=False)
            registry.upsert_package_status(
                package_id=pkg.id,
                machine=machine.name,
                state="failed",
                version=None,
                message=str(exc),
                updated_at=now,
            )
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="package_failed",
                    message=render_package_failed_alert(
                        machine.name, pkg.name, str(exc), env_tag=config.env_tag
                    ),
                )
            )
            outcomes.append((machine.name, False, str(exc)))

    return tuple(outcomes)


async def request_package(
    actor: Actor,
    name: str,
    target: str = "all",
    reason: str | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageRequestResult:
    """Submit or merge a user package installation request."""
    cfg = effective_config(config)
    user = await require_actor_user(actor, registry, machine_agent)
    pkg_name = validate_package_name(name)
    cleaned_target = target.strip() or "all"

    all_machines = registry.list_machines()
    target_machines = expand_target_selector(
        cleaned_target,
        all_machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active"}),
    )
    target_names = tuple(m.name for m in target_machines)

    chk = await _check_package_on_targets(pkg_name, target_machines, machine_agent)
    if not chk.found:
        raise ValidationError(
            f"パッケージ '{pkg_name}' は apt リポジトリに見つかりません"
        )
    if chk.is_base:
        raise ConflictError(
            f"パッケージ '{pkg_name}' はすでに基本パッケージに含まれています"
        )

    existing = registry.get_live_package_by_name(pkg_name)
    if existing is not None:
        if existing.state == "approved":
            existing_targets = set(_target_machine_names(existing.target, all_machines))
            if set(target_names).issubset(existing_targets):
                raise ConflictError(
                    f"パッケージ '{pkg_name}' はすでに対象マシンへ承認済みです"
                )
            raise ConflictError(
                f"パッケージ '{pkg_name}' は別対象（{existing.target}）で承認済みです。対象変更は管理者へ依頼してください"
            )
        if existing.state == "pending":
            registry.add_package_requester(existing.id, user.id)
            return PackageRequestResult(
                package=existing,
                merged_with_existing=True,
                candidate_version=chk.version,
                description=chk.description,
                target_machines=target_names,
            )

    now = clock.now()
    pkg = registry.create_package(
        name=pkg_name,
        target=cleaned_target,
        state="pending",
        reason=reason,
        requested_by=user.id,
        requested_at=now,
    )
    registry.add_package_requester(pkg.id, user.id)
    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="package_requested",
        user_id=user.id,
        payload={"name": pkg.name, "target": pkg.target, "reason": reason},
        notified=True,
    )

    admin_msg_id = await notifier.send(
        Notification(
            destination="channel:admin",
            kind="package_approval",
            message=render_package_approval_request(
                pkg,
                user.username,
                chk.version,
                chk.description,
                target_names,
                admin_role_id=cfg.admin_role_id,
                env_tag=cfg.env_tag,
            ),
        )
    )
    if admin_msg_id is not None:
        pkg = registry.update_package(pkg.id, admin_message_id=admin_msg_id)

    return PackageRequestResult(
        package=pkg,
        merged_with_existing=False,
        candidate_version=chk.version,
        description=chk.description,
        target_machines=target_names,
    )


async def approve_package(
    actor: Actor,
    package_id: int,
    *,
    base_packages: BasePackages,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageDecisionResult:
    """Approve a pending package request and apply it immediately."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)

    pkg = registry.get_package_by_id(package_id)
    if pkg is None:
        raise NotFoundError(f"パッケージ申請 ID {package_id} が見つかりません")
    if pkg.state != "pending":
        raise StateError(
            f"パッケージ '{pkg.name}' はすでに決定済みです（state={pkg.state}）"
        )

    now = clock.now()
    updated = registry.update_package(
        pkg.id,
        state="approved",
        decided_by=admin_user.id if admin_user else None,
        decided_at=now,
    )

    all_machines = registry.list_machines()
    targets = expand_target_selector(
        updated.target,
        all_machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active"}),
    )
    apply_results = await _apply_package_change(
        updated,
        targets,
        base_packages,
        registry=registry,
        machine_agent=machine_agent,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="package_approved",
        user_id=admin_user.id if admin_user else None,
        payload={"name": updated.name, "target": updated.target},
        notified=True,
    )

    if updated.admin_message_id:
        await notifier.edit(
            "channel:admin",
            updated.admin_message_id,
            render_package_approval_resolved(
                updated,
                approved=True,
                decided_by=admin_name,
                decided_at=now,
                env_tag=cfg.env_tag,
            ),
        )

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="package_added",
            message=render_activity_package_changed(
                "追加", updated.name, updated.target, env_tag=cfg.env_tag
            ),
        )
    )

    result = PackageDecisionResult(
        package=updated,
        approved=True,
        decided_by=admin_name,
        apply_results=apply_results,
    )
    dm_msg = render_package_decision_dm(result, env_tag=cfg.env_tag)
    for req_uid in registry.list_package_requesters(updated.id):
        req_user = registry.get_user_by_id(req_uid)
        if req_user is not None and not req_user.deleted:
            await notifier.send(
                Notification(
                    destination=f"dm:{req_user.discord_id}",
                    kind="package_decision",
                    message=dm_msg,
                    target_user_discord_id=req_user.discord_id,
                )
            )
    return result


async def reject_package(
    actor: Actor,
    package_id: int,
    reason: str,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageDecisionResult:
    """Reject a pending package request with a reason and notify requesters."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)

    pkg = registry.get_package_by_id(package_id)
    if pkg is None:
        raise NotFoundError(f"パッケージ申請 ID {package_id} が見つかりません")
    if pkg.state != "pending":
        raise StateError(
            f"パッケージ '{pkg.name}' はすでに決定済みです（state={pkg.state}）"
        )

    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValidationError("却下理由を入力してください")

    now = clock.now()
    updated = registry.update_package(
        pkg.id,
        state="rejected",
        decided_by=admin_user.id if admin_user else None,
        decided_at=now,
        reject_reason=cleaned_reason,
    )

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="package_rejected",
        user_id=admin_user.id if admin_user else None,
        payload={"name": updated.name, "reason": cleaned_reason},
        notified=True,
    )

    if updated.admin_message_id:
        await notifier.edit(
            "channel:admin",
            updated.admin_message_id,
            render_package_approval_resolved(
                updated,
                approved=False,
                decided_by=admin_name,
                decided_at=now,
                env_tag=cfg.env_tag,
            ),
        )

    result = PackageDecisionResult(
        package=updated,
        approved=False,
        decided_by=admin_name,
        apply_results=(),
    )
    dm_msg = render_package_decision_dm(result, env_tag=cfg.env_tag)
    for req_uid in registry.list_package_requesters(updated.id):
        req_user = registry.get_user_by_id(req_uid)
        if req_user is not None and not req_user.deleted:
            await notifier.send(
                Notification(
                    destination=f"dm:{req_user.discord_id}",
                    kind="package_decision",
                    message=dm_msg,
                    target_user_discord_id=req_user.discord_id,
                )
            )
    return result


async def add_package(
    actor: Actor,
    name: str,
    target: str = "all",
    *,
    base_packages: BasePackages,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageAddResult:
    """Directly add (or retarget) an approved extra package as admin."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)
    pkg_name = validate_package_name(name)
    cleaned_target = target.strip() or "all"

    all_machines = registry.list_machines()
    new_targets = expand_target_selector(
        cleaned_target,
        all_machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active"}),
    )

    chk = await _check_package_on_targets(pkg_name, new_targets, machine_agent)
    if not chk.found:
        raise ValidationError(
            f"パッケージ '{pkg_name}' は apt リポジトリに見つかりません"
        )
    if chk.is_base:
        raise ConflictError(
            f"パッケージ '{pkg_name}' はすでに基本パッケージに含まれています"
        )

    now = clock.now()
    existing = registry.get_live_package_by_name(pkg_name)
    affected_map: dict[str, Machine] = {m.name: m for m in new_targets}
    updated_existing = False

    if existing is not None:
        updated_existing = existing.state == "approved"
        for old_m_name in _target_machine_names(existing.target, all_machines):
            old_m = registry.get_machine(old_m_name)
            if old_m is not None and old_m.state == "active":
                affected_map[old_m.name] = old_m
        pkg = registry.update_package(
            existing.id,
            target=cleaned_target,
            state="approved",
            decided_by=admin_user.id if admin_user else None,
            decided_at=now,
        )
    else:
        pkg = registry.create_package(
            name=pkg_name,
            target=cleaned_target,
            state="approved",
            reason=None,
            requested_by=admin_user.id if admin_user else None,
            requested_at=now,
            decided_by=admin_user.id if admin_user else None,
            decided_at=now,
        )

    affected_machines = sorted(
        affected_map.values(), key=lambda m: (m.sort_order, m.name)
    )
    apply_results = await _apply_package_change(
        pkg,
        affected_machines,
        base_packages,
        registry=registry,
        machine_agent=machine_agent,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="package_added",
        user_id=admin_user.id if admin_user else None,
        payload={"name": pkg.name, "target": pkg.target},
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="package_added",
            message=render_activity_package_changed(
                "追加", pkg.name, pkg.target, env_tag=cfg.env_tag
            ),
        )
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="package_admin_audit",
            message=DiscordMessage(
                content=(
                    f"📦 管理者 `{admin_name}` がパッケージ `{pkg.name}` "
                    f"(対象: `{pkg.target}`) を追加/更新しました"
                    + (f" {cfg.env_tag}" if cfg.env_tag else "")
                ),
                ephemeral=False,
            ),
        )
    )

    return PackageAddResult(
        package=pkg,
        updated_existing=updated_existing,
        apply_results=apply_results,
    )


async def remove_package(
    actor: Actor,
    name: str,
    target: str | None = None,
    *,
    base_packages: BasePackages,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PackageRemoveResult:
    """Safely remove an extra package (after ``pkg_check_remove`` base-package check)."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)
    pkg_name = validate_package_name(name)

    existing = registry.get_live_package_by_name(pkg_name)
    if existing is None or existing.state != "approved":
        raise NotFoundError(
            f"パッケージ '{pkg_name}' は承認済み追加パッケージとして登録されていません"
            "（基本パッケージは git から削除してください）"
        )

    all_machines = registry.list_machines()
    current_targets = expand_target_selector(
        existing.target,
        all_machines,
        require_shared=False,
        shared_only_for_all=True,
        allowed_states=frozenset({"active", "retiring"}),
    )

    if target is None or not target.strip():
        remove_targets = current_targets
        remaining_names: list[str] = []
    else:
        remove_targets = expand_target_selector(
            target,
            all_machines,
            require_shared=False,
            shared_only_for_all=True,
            allowed_states=frozenset({"active", "retiring"}),
        )
        remove_set = {m.name for m in remove_targets}
        remaining_names = [m.name for m in current_targets if m.name not in remove_set]

    # Safety check via pkg-check-remove before mutating DB or removing packages
    active_check_machines = [m for m in remove_targets if m.state == "active"]
    if active_check_machines:
        chk_remove = None
        last_exc: Exception | None = None
        for m in active_check_machines:
            try:
                chk_remove = await machine_agent.pkg_check_remove(m, pkg_name)
                break
            except Exception as exc:
                last_exc = exc
        if chk_remove is None:
            raise StateError(
                f"削除影響チェックを実行できるマシンがありません: {last_exc}"
            )
        if not chk_remove.safe:
            blocked = ", ".join(chk_remove.blocked_by_base)
            raise ConflictError(
                f"パッケージ '{pkg_name}' を削除すると基本パッケージ（{blocked}）まで"
                "削除されてしまうため中止しました"
            )

    now = clock.now()
    full_removal = len(remaining_names) == 0
    if full_removal:
        updated = registry.update_package(
            existing.id,
            state="removed",
            decided_by=admin_user.id if admin_user else None,
            decided_at=now,
        )
    else:
        updated = registry.update_package(
            existing.id,
            target=",".join(remaining_names),
            decided_by=admin_user.id if admin_user else None,
            decided_at=now,
        )

    apply_results = await _apply_package_change(
        updated,
        active_check_machines,
        base_packages,
        registry=registry,
        machine_agent=machine_agent,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )
    for m in active_check_machines:
        if any(name_r == m.name and ok for name_r, ok, _ in apply_results):
            registry.upsert_package_status(
                package_id=updated.id,
                machine=m.name,
                state="removed",
                version=None,
                message=None,
                updated_at=now,
            )

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="package_removed",
        user_id=admin_user.id if admin_user else None,
        payload={
            "name": updated.name,
            "target": target or existing.target,
            "full_removal": full_removal,
        },
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="package_removed",
            message=render_activity_package_changed(
                "削除",
                updated.name,
                target or existing.target,
                env_tag=cfg.env_tag,
            ),
        )
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="package_admin_audit",
            message=DiscordMessage(
                content=(
                    f"🗑️ 管理者 `{admin_name}` がパッケージ `{updated.name}` を"
                    f"{'全対象から削除' if full_removal else f'対象({target})から除外'}しました"
                    + (f" {cfg.env_tag}" if cfg.env_tag else "")
                ),
                ephemeral=False,
            ),
        )
    )

    return PackageRemoveResult(
        package=updated,
        full_removal=full_removal,
        apply_results=apply_results,
    )


async def list_packages(
    actor: Actor,
    target: str | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
) -> PackageListResult:
    """List pending and approved extra packages with per-machine status."""
    if actor.has_admin_role:
        await require_admin_actor(actor, registry, machine_agent)
    else:
        await require_actor_user(actor, registry, machine_agent)

    all_machines = registry.list_machines()
    filter_names: set[str] | None = None
    if target is not None and target.strip():
        filter_names = {
            m.name
            for m in expand_target_selector(
                target,
                all_machines,
                require_shared=False,
                shared_only_for_all=True,
                allowed_states=frozenset({"active", "retiring"}),
            )
        }

    live_pkgs = registry.list_packages(states=frozenset({"pending", "approved"}))
    items: list[PackageListItem] = []

    for pkg in live_pkgs:
        if filter_names is not None:
            pkg_targets = set(_target_machine_names(pkg.target, all_machines))
            if not (pkg_targets & filter_names):
                continue

        req_names: list[str] = []
        for req_uid in registry.list_package_requesters(pkg.id):
            req_user = registry.get_user_by_id(req_uid)
            if req_user is not None:
                req_names.append(req_user.username)
        decider_name: str | None = None
        if pkg.decided_by is not None:
            dec_user = registry.get_user_by_id(pkg.decided_by)
            decider_name = dec_user.username if dec_user else None
        statuses = tuple(registry.list_package_statuses(package_id=pkg.id))
        items.append(
            PackageListItem(
                package=pkg,
                requester_usernames=tuple(req_names),
                decider_username=decider_name,
                statuses=statuses,
            )
        )

    return PackageListResult(items=tuple(items), target=target)
