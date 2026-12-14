"""Configuration listing, setting, resetting, and machine payload resolution."""

from mlgate_core.errors import ValidationError
from mlgate_core.ports import Clock, MachineAgent, Notifier, Registry
from mlgate_core.render import render_admin_config_changed
from mlgate_core.types import (
    Actor,
    ConfigListResult,
    ConfigResetResult,
    ConfigSetResult,
    CoreConfig,
    Machine,
    Notification,
    ResolvedSetting,
    SettingRecord,
)
from mlgate_core.usecases._common import (
    actor_display_name,
    effective_config,
    require_admin_actor,
    schedule_debounced_backup,
)
from mlgate_core.validation import (
    CONFIG_SPECS,
    find_config_tag_conflicts,
    normalize_config_scope,
    resolve_machine_config,
    resolve_setting_for_machine,
    validate_config_value,
    validate_machine_duration_ranges,
)


def _affected_machines_for_scope(scope: str, machines: list[Machine]) -> list[Machine]:
    if scope == "*":
        return machines
    if scope.startswith("tag:"):
        tag_name = scope.removeprefix("tag:")
        return [m for m in machines if tag_name in m.tags]
    return [m for m in machines if m.name == scope]


async def _push_config_to_machines(
    targets: list[Machine],
    registry: Registry,
    machine_agent: MachineAgent,
) -> list[tuple[str, bool, str | None]]:
    settings = registry.list_settings()
    results: list[tuple[str, bool, str | None]] = []
    for machine in targets:
        payload = resolve_machine_config(machine, settings)
        try:
            await machine_agent.config_set(machine, payload)
            registry.set_machine_sync_flags(machine.name, config_synced=True)
            results.append((machine.name, True, None))
        except Exception as exc:
            registry.set_machine_sync_flags(machine.name, config_synced=False)
            results.append((machine.name, False, str(exc)))
    return results


async def list_config(
    actor: Actor,
    scope: str | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
) -> ConfigListResult:
    """List current settings, defaults, and provenance for a scope or machine."""
    await require_admin_actor(actor, registry, machine_agent)
    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    normalized_scope = normalize_config_scope(scope, machines)
    settings = registry.list_settings()
    machine_by_name = {m.name: m for m in machines}
    target_machine = machine_by_name.get(normalized_scope)

    items: list[ResolvedSetting] = []
    for key, spec in CONFIG_SPECS.items():
        if target_machine is not None:
            val, src_scope = resolve_setting_for_machine(
                target_machine, key, settings, strict_tag_conflict=False
            )
            matching_rec = next(
                (r for r in settings if r.key == key and r.scope == src_scope),
                None,
            )
        else:
            matching_rec = next(
                (r for r in settings if r.key == key and r.scope == normalized_scope),
                None,
            )
            if matching_rec is not None:
                val = matching_rec.value
                src_scope = normalized_scope
            else:
                global_rec = next(
                    (r for r in settings if r.key == key and r.scope == "*"),
                    None,
                )
                if normalized_scope != "*" and global_rec is not None:
                    val = global_rec.value
                    src_scope = "*"
                    matching_rec = global_rec
                else:
                    val = spec.default_value
                    src_scope = "default"

        updater_name: str | None = None
        if matching_rec is not None and matching_rec.updated_by is not None:
            u = registry.get_user_by_id(matching_rec.updated_by)
            updater_name = u.username if u else None

        items.append(
            ResolvedSetting(
                key=key,
                value=val,
                default_value=spec.default_value,
                source_scope=src_scope,
                updated_by_username=updater_name,
                updated_at=matching_rec.updated_at if matching_rec else None,
            )
        )

    return ConfigListResult(scope=normalized_scope, items=tuple(items))


async def set_config(
    actor: Actor,
    key: str,
    value: str,
    scope: str | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ConfigSetResult:
    """Validate and set a configuration value, enforcing tag/range consistency."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)

    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    normalized_scope = normalize_config_scope(scope, machines, key=key)
    normalized_value = validate_config_value(key, value)
    now = clock.now()

    existing_settings = registry.list_settings()
    old_rec = next(
        (r for r in existing_settings if r.key == key and r.scope == normalized_scope),
        None,
    )
    old_value = old_rec.value if old_rec is not None else spec.default_value

    simulated: list[SettingRecord] = [
        r
        for r in existing_settings
        if not (r.key == key and r.scope == normalized_scope)
    ]
    simulated.append(
        SettingRecord(
            key=key,
            scope=normalized_scope,
            value=normalized_value,
            updated_by=admin_user.id if admin_user else None,
            updated_at=now,
        )
    )

    conflicts = find_config_tag_conflicts(machines, simulated, keys=frozenset({key}))
    if conflicts:
        c = conflicts[0]
        raise ValidationError(
            f"マシン '{c.machine}' で設定 '{c.key}' のタグ上書きが競合するため設定できません: "
            f"{', '.join(c.conflicting_tags)}"
        )
    if key in {
        "request.min_duration",
        "request.default_duration",
        "request.max_duration",
    }:
        validate_machine_duration_ranges(machines, simulated, strict_tag_conflict=False)

    registry.set_setting(
        key=key,
        scope=normalized_scope,
        value=normalized_value,
        updated_by=admin_user.id if admin_user else None,
        updated_at=now,
    )

    pushed: list[tuple[str, bool, str | None]] = []
    if spec.machine_pushed:
        affected = _affected_machines_for_scope(normalized_scope, machines)
        pushed = await _push_config_to_machines(affected, registry, machine_agent)

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="config_changed",
        user_id=admin_user.id if admin_user else None,
        payload={
            "key": key,
            "scope": normalized_scope,
            "old_value": old_value,
            "new_value": normalized_value,
        },
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="config_changed",
            message=render_admin_config_changed(
                key,
                normalized_scope,
                old_value,
                normalized_value,
                admin_name,
                env_tag=cfg.env_tag,
            ),
        )
    )
    schedule_debounced_backup(registry, clock)

    return ConfigSetResult(
        key=key,
        scope=normalized_scope,
        old_value=old_value,
        new_value=normalized_value,
        machines_pushed=tuple(pushed),
    )


async def reset_config(
    actor: Actor,
    key: str,
    scope: str | None = None,
    *,
    registry: Registry,
    machine_agent: MachineAgent,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ConfigResetResult:
    """Delete a configuration override and push updated effective values."""
    cfg = effective_config(config)
    admin_user = await require_admin_actor(actor, registry, machine_agent)
    admin_name = actor_display_name(actor, admin_user)

    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    machines = registry.list_machines(states=frozenset({"active", "retiring"}))
    normalized_scope = normalize_config_scope(scope, machines, key=key)
    now = clock.now()

    existing_settings = registry.list_settings()
    old_rec = next(
        (r for r in existing_settings if r.key == key and r.scope == normalized_scope),
        None,
    )
    previous_value = old_rec.value if old_rec is not None else None

    simulated = [
        r
        for r in existing_settings
        if not (r.key == key and r.scope == normalized_scope)
    ]
    if key in {
        "request.min_duration",
        "request.default_duration",
        "request.max_duration",
    }:
        validate_machine_duration_ranges(machines, simulated, strict_tag_conflict=False)

    registry.delete_setting(key, normalized_scope)
    updated_settings = registry.list_settings()

    parent_global = next(
        (r.value for r in updated_settings if r.key == key and r.scope == "*"),
        spec.default_value,
    )
    effective_value = spec.default_value if normalized_scope == "*" else parent_global

    pushed: list[tuple[str, bool, str | None]] = []
    if spec.machine_pushed:
        affected = _affected_machines_for_scope(normalized_scope, machines)
        pushed = await _push_config_to_machines(affected, registry, machine_agent)

    registry.record_event(
        at=now,
        machine=None,
        seq=None,
        kind="config_reset",
        user_id=admin_user.id if admin_user else None,
        payload={
            "key": key,
            "scope": normalized_scope,
            "previous_value": previous_value,
            "effective_value": effective_value,
        },
        notified=True,
    )
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="config_changed",
            message=render_admin_config_changed(
                key,
                normalized_scope,
                previous_value or spec.default_value,
                effective_value,
                admin_name,
                env_tag=cfg.env_tag,
            ),
        )
    )
    schedule_debounced_backup(registry, clock)

    return ConfigResetResult(
        key=key,
        scope=normalized_scope,
        previous_value=previous_value,
        effective_value=effective_value,
        machines_pushed=tuple(pushed),
    )
