"""Configuration listing, setting, and resetting across global/flavor/node scopes."""

from mlgate_core.errors import ValidationError
from mlgate_core.ports import Clock, Notifier, Registry
from mlgate_core.render import render_admin_config_changed
from mlgate_core.types import (
    Actor,
    ConfigListResult,
    ConfigResetResult,
    ConfigSetResult,
    CoreConfig,
    Notification,
    ResolvedSetting,
    SettingRecord,
)
from mlgate_core.usecases._common import (
    actor_display_name,
    effective_config,
    get_machines_config,
    require_admin_actor,
)
from mlgate_core.validation import (
    CONFIG_SPECS,
    normalize_config_scope,
    resolve_setting,
    validate_config_value,
    validate_duration_ranges,
)


def _scope_names(registry: Registry) -> tuple[frozenset[str], frozenset[str]]:
    machines_cfg = get_machines_config(registry)
    flavor_names = frozenset(machines_cfg.flavors.keys())
    node_names = frozenset(
        set(machines_cfg.nodes.keys()) | {n.name for n in registry.list_nodes()}
    )
    return flavor_names, node_names


async def list_config(
    actor: Actor,
    scope: str | None = None,
    *,
    registry: Registry,
) -> ConfigListResult:
    """List current settings, defaults, and provenance for a scope."""
    require_admin_actor(actor, registry)
    flavor_names, node_names = _scope_names(registry)
    normalized_scope = normalize_config_scope(
        scope, flavor_names=flavor_names, node_names=node_names
    )
    settings = registry.list_settings()

    target_node = (
        normalized_scope.removeprefix("node:")
        if normalized_scope.startswith("node:")
        else None
    )
    target_flavor = (
        normalized_scope.removeprefix("flavor:")
        if normalized_scope.startswith("flavor:")
        else None
    )

    items: list[ResolvedSetting] = []
    for key, spec in CONFIG_SPECS.items():
        val, src_scope = resolve_setting(
            key, settings, node=target_node, flavor=target_flavor
        )
        matching_rec = next(
            (r for r in settings if r.key == key and r.scope == src_scope),
            None,
        )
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
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ConfigSetResult:
    """Validate and set a configuration value, enforcing duration range consistency."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    admin_name = actor_display_name(actor, admin_user)

    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    flavor_names, node_names = _scope_names(registry)
    normalized_scope = normalize_config_scope(
        scope, flavor_names=flavor_names, node_names=node_names, key=key
    )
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

    if key in {
        "request.min_duration",
        "request.default_duration",
        "request.max_duration",
    }:
        validate_duration_ranges(
            simulated, flavor_names=flavor_names, node_names=node_names
        )

    registry.set_setting(
        key=key,
        scope=normalized_scope,
        value=normalized_value,
        updated_by=admin_user.id if admin_user else None,
        updated_at=now,
    )

    registry.record_event(
        at=now,
        kind="config_changed",
        user_id=admin_user.id if admin_user else None,
        payload={
            "key": key,
            "scope": normalized_scope,
            "old_value": old_value,
            "new_value": normalized_value,
        },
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

    return ConfigSetResult(
        key=key,
        scope=normalized_scope,
        old_value=old_value,
        new_value=normalized_value,
    )


async def reset_config(
    actor: Actor,
    key: str,
    scope: str | None = None,
    *,
    registry: Registry,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ConfigResetResult:
    """Delete a configuration override and validate resulting duration ranges."""
    cfg = effective_config(config)
    admin_user = require_admin_actor(actor, registry)
    admin_name = actor_display_name(actor, admin_user)

    spec = CONFIG_SPECS.get(key)
    if spec is None:
        raise ValidationError(f"不明な設定キーです: '{key}'")

    flavor_names, node_names = _scope_names(registry)
    normalized_scope = normalize_config_scope(
        scope, flavor_names=flavor_names, node_names=node_names, key=key
    )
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
        validate_duration_ranges(
            simulated, flavor_names=flavor_names, node_names=node_names
        )

    registry.delete_setting(key, normalized_scope)
    updated_settings = registry.list_settings()

    parent_global = next(
        (r.value for r in updated_settings if r.key == key and r.scope == "*"),
        spec.default_value,
    )
    effective_value = spec.default_value if normalized_scope == "*" else parent_global

    registry.record_event(
        at=now,
        kind="config_reset",
        user_id=admin_user.id if admin_user else None,
        payload={
            "key": key,
            "scope": normalized_scope,
            "previous_value": previous_value,
            "effective_value": effective_value,
        },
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

    return ConfigResetResult(
        key=key,
        scope=normalized_scope,
        previous_value=previous_value,
        effective_value=effective_value,
    )
