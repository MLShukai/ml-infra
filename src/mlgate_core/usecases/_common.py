"""Shared internal helpers for ``mlgate_core.usecases``."""

import asyncio
import json
import logging
from collections.abc import Iterable, Mapping, Set as AbstractSet
from datetime import datetime
from typing import cast

from mlgate_core.errors import PermissionDeniedError, TailscaleInvitePendingError
from mlgate_core.machines import FlavorDef, MachinesConfig
from mlgate_core.ports import (
    Hypervisor,
    MetricsClient,
    Notifier,
    Registry,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.render import render_tailscale_invite_pending_alert
from mlgate_core.scheduler import (
    build_vm_firewall_rules,
    normalize_peer_ips,
    select_gpu_slice,
)
from mlgate_core.types import (
    Actor,
    CoreConfig,
    DiscordMessage,
    Node,
    NodeGpuInfo,
    Notification,
    User,
    Vm,
)
from mlgate_core.validation import parse_setting_seconds, resolve_setting

_LOGGER = logging.getLogger(__name__)

MACHINES_CONFIG_STATE_KEY = "machines_config_json"
LAST_GIT_SHA_KEY = "last_git_sha"
LAST_UPDATED_COMMIT_KEY = "last_updated_commit"
LAST_ALERTS_HASH_KEY = "last_alerts_hash"
LAST_GIT_SYNC_FAILED_COMMIT_KEY = "last_git_sync_failed_commit"


def sync_actor_admin_flag(
    actor: Actor,
    user: User | None,
    registry: Registry,
) -> tuple[User | None, bool]:
    """Sync ``users.is_admin`` with ``actor.has_admin_role``; return ``(user, changed)``."""
    if user is None or user.deleted:
        return user, False
    if user.is_admin == actor.has_admin_role:
        return user, False
    updated = registry.update_user_admin(user.id, actor.has_admin_role)
    return updated, True


def ts_member_confirmed_state_key(user_id: int) -> str:
    """Return ``bot_state`` key caching confirmed Tailscale membership email."""
    return f"ts_member_confirmed:{user_id}"


def record_ts_member_confirmed(registry: Registry, user_id: int, ts_email: str) -> None:
    """Persist that ``user_id`` has completed Tailscale invite for ``ts_email``."""
    registry.set_bot_state(ts_member_confirmed_state_key(user_id), ts_email)


def clear_ts_member_confirmed(registry: Registry, user_id: int) -> None:
    """Clear cached Tailscale membership confirmation for ``user_id``."""
    registry.set_bot_state(ts_member_confirmed_state_key(user_id), None)


async def _ensure_tailscale_member_confirmed(
    user: User,
    registry: Registry,
    *,
    tailscale: TailscaleClient,
    notifier: Notifier | None,
    command: str | None,
    config: CoreConfig | None,
) -> None:
    """Ensure ``user`` has completed Tailscale Tailnet invite; alert and raise if not."""
    confirmed = registry.get_bot_state(ts_member_confirmed_state_key(user.id))
    if confirmed == user.ts_email:
        return
    if await tailscale.is_member(user.ts_email):
        record_ts_member_confirmed(registry, user.id, user.ts_email)
        return

    cfg = effective_config(config)
    cmd_label = command or "(不明なコマンド)"
    alert_notified = False
    if notifier is not None:
        try:
            await notifier.send(
                Notification(
                    destination="channel:alerts",
                    kind="tailscale_invite_pending",
                    message=render_tailscale_invite_pending_alert(
                        command=cmd_label,
                        username=user.username,
                        discord_id=user.discord_id,
                        ts_email=user.ts_email,
                        env_tag=cfg.env_tag,
                    ),
                    target_user_discord_id=user.discord_id,
                )
            )
            alert_notified = True
        except Exception as exc:
            _LOGGER.warning(
                "Failed to send Tailscale invite pending alert to #alerts: %s",
                exc,
            )

    raise TailscaleInvitePendingError(
        "Tailscale（ML 専用 Tailnet）への参加（招待の承諾）が完了していないため、このコマンドは実行できません。\n"
        f"先に登録アカウント（`{user.ts_email}`）で招待から Tailnet への参加を完了してください"
        "（招待メールや招待リンクが届いていない場合は管理者へご連絡ください）。\n"
        "Tailscale アカウントを修正する場合は `/register` を実行してください。",
        username=user.username,
        discord_id=user.discord_id,
        ts_email=user.ts_email,
        alert_notified=alert_notified,
    )


async def require_actor_user(
    actor: Actor,
    registry: Registry,
    *,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    command: str | None = None,
    config: CoreConfig | None = None,
) -> User:
    """Validate role, registration, deletion state, and completed Tailscale invite."""
    if not actor.has_user_role and not actor.has_admin_role:
        raise PermissionDeniedError("権限がありません（ml-user ロールが必要です）")
    user = registry.get_user_by_discord_id(actor.discord_id)
    if user is None or user.deleted:
        raise PermissionDeniedError("先に /register で利用者登録を行ってください")
    if user.delete_at is not None:
        raise PermissionDeniedError("現在アカウント削除予定のため操作できません")
    synced, _ = sync_actor_admin_flag(actor, user, registry)
    assert synced is not None

    if tailscale is not None:
        await _ensure_tailscale_member_confirmed(
            synced,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command=command,
            config=config,
        )

    return synced


def require_admin_actor(
    actor: Actor,
    registry: Registry,
) -> User | None:
    """Validate ``ml-admin`` role and block pending-deletion admins."""
    if not actor.has_admin_role:
        raise PermissionDeniedError("このコマンドは管理者（ml-admin）のみ実行できます")
    user = registry.get_user_by_discord_id(actor.discord_id)
    if user is not None and not user.deleted:
        if user.delete_at is not None:
            raise PermissionDeniedError("現在アカウント削除予定のため操作できません")
        user, _ = sync_actor_admin_flag(actor, user, registry)
    return user


def actor_display_name(actor: Actor, user: User | None) -> str:
    """Resolve readable display name for audit logs and notifications."""
    if user is not None:
        return user.username
    if actor.username:
        return actor.username
    return actor.discord_id


def effective_config(config: CoreConfig | None) -> CoreConfig:
    """Return provided ``CoreConfig`` or sensible defaults."""
    return config if config is not None else CoreConfig()


def get_machines_config(registry: Registry) -> MachinesConfig:
    """Load persisted ``MachinesConfig`` from ``bot_state`` (empty if unset)."""
    raw = registry.get_bot_state(MACHINES_CONFIG_STATE_KEY)
    if not raw:
        return MachinesConfig(gpu_types={}, nodes={}, flavors={})
    return MachinesConfig.from_json(raw)


async def rebuild_tailscale_acl(
    registry: Registry,
    tailscale: TailscaleClient,
    config: CoreConfig,
    *,
    exclude_vm_ids: AbstractSet[int] = frozenset(),
) -> None:
    """Rebuild Tailscale ACLs excluding deleted and pending-deletion users/admins."""
    users = registry.list_users(include_deleted=False)
    active_users = [u for u in users if not u.deleted and u.delete_at is None]
    admin_emails = sorted({u.ts_email for u in active_users if u.is_admin})
    email_by_uid = {u.id: u.ts_email for u in active_users}

    user_vm_ips: dict[str, list[str]] = {}
    for vm in registry.list_vms(states=frozenset({"running"})):
        if vm.id in exclude_vm_ids:
            continue
        email = email_by_uid.get(vm.user_id)
        if email is None:
            continue
        ips = user_vm_ips.setdefault(email, [])
        if vm.ip not in ips:
            ips.append(vm.ip)

    await tailscale.sync_acl(
        admin_emails,
        user_vm_ips,
        vm_subnet_cidr=config.vm_subnet_cidr,
        infra_cidr=config.vm_subnet_cidr,
    )


async def sync_prometheus_targets(
    registry: Registry,
    metrics: MetricsClient,
    *,
    exclude_vm_ids: AbstractSet[int] = frozenset(),
) -> None:
    """Sync Prometheus ``pve_node`` and ``ml_vm`` ``file_sd_configs`` targets."""
    nodes = registry.list_nodes(states=frozenset({"active", "retiring"}))
    running_vms = [
        vm
        for vm in registry.list_vms(states=frozenset({"running"}))
        if vm.id not in exclude_vm_ids
    ]
    await metrics.sync_targets(nodes, running_vms)


async def send_background_dm(
    notifier: Notifier,
    user: User,
    kind: str,
    message: DiscordMessage,
) -> bool:
    """Deliver a background DM enabling ``#general`` fallback on DM block."""
    if user.deleted:
        return False
    msg_id = await notifier.send(
        Notification(
            destination=f"dm:{user.discord_id}",
            kind=kind,
            message=message,
            target_user_discord_id=user.discord_id,
            fallback_on_dm_block=True,
            fallback_discord_id=user.discord_id,
        )
    )
    return msg_id is not None


async def send_interactive_dm(
    notifier: Notifier,
    user: User,
    kind: str,
    message: DiscordMessage,
) -> bool:
    """Deliver an interactive-command DM without public ``#general`` fallback."""
    if user.deleted:
        return False
    msg_id = await notifier.send(
        Notification(
            destination=f"dm:{user.discord_id}",
            kind=kind,
            message=message,
            target_user_discord_id=user.discord_id,
            fallback_on_dm_block=False,
        )
    )
    return msg_id is not None


def max_vms_per_user(registry: Registry) -> int:
    """Resolve global ``vm.max_per_user`` limit."""
    val, _ = resolve_setting(
        "vm.max_per_user", registry.list_settings(key="vm.max_per_user")
    )
    return int(val)


def power_limit_fail_state_key(vm_id: int) -> str:
    """Return ``bot_state`` key tracking alert dedup for GPU power-limit failures."""
    return f"power_limit_fail_alerted:{vm_id}"


def power_limit_target_state_key(vm_id: int) -> str:
    """Return ``bot_state`` key tracking the last applied GPU power-limit target."""
    return f"power_limit_target:{vm_id}"


def encode_power_limits(limits: Mapping[str, int]) -> str:
    """Canonical JSON representation of a ``{gpu_type: watts}`` map."""
    return json.dumps(dict(limits), sort_keys=True)


def record_vm_power_limit_target(
    registry: Registry, vm_id: int, limits: Mapping[str, int]
) -> None:
    """Persist the latest host-trusted GPU power-limit target for ``vm_id``."""
    registry.set_bot_state(
        power_limit_target_state_key(vm_id),
        encode_power_limits(limits) if limits else None,
    )
    registry.set_bot_state(power_limit_fail_state_key(vm_id), None)


def clear_vm_power_limit_state(registry: Registry, vm_id: int) -> None:
    """Clear per-VM GPU power-limit tracking keys when a VM stops or is destroyed."""
    registry.set_bot_state(power_limit_fail_state_key(vm_id), None)
    registry.set_bot_state(power_limit_target_state_key(vm_id), None)


def vm_auto_restart_at_state_key(vm_id: int) -> str:
    """Return ``bot_state`` key tracking the last restart/auto-restart timestamp."""
    return f"vm_auto_restart_at:{vm_id}"


def vm_auto_restart_fail_state_key(vm_id: int) -> str:
    """Return ``bot_state`` key tracking alert dedup for post-reboot auto-restart failures."""
    return f"vm_auto_restart_fail_alerted:{vm_id}"


def record_vm_auto_restart_at(registry: Registry, vm_id: int, at: datetime) -> None:
    """Record the latest restart timestamp for ``vm_id`` and clear failure dedup state."""
    registry.set_bot_state(vm_auto_restart_at_state_key(vm_id), at.isoformat())
    registry.set_bot_state(vm_auto_restart_fail_state_key(vm_id), None)


def clear_vm_auto_restart_state(registry: Registry, vm_id: int) -> None:
    """Clear per-VM auto-restart tracking keys when a VM stops, restarts fresh, or is destroyed."""
    registry.set_bot_state(vm_auto_restart_at_state_key(vm_id), None)
    registry.set_bot_state(vm_auto_restart_fail_state_key(vm_id), None)


def vm_firewall_peers_state_key(vm_id: int) -> str:
    """Return ``bot_state`` key tracking applied same-user peer IPs for ``vm_id``."""
    return f"vm_fw_peers:{vm_id}"


def encode_firewall_peers(peer_ips: Iterable[str]) -> str:
    """Canonical JSON array of normalized, sorted same-user peer IPs."""
    return json.dumps(list(normalize_peer_ips(peer_ips)))


def record_vm_firewall_peers(
    registry: Registry, vm_id: int, peer_ips: Iterable[str]
) -> None:
    """Persist the latest applied same-user firewall peer list for ``vm_id``."""
    registry.set_bot_state(
        vm_firewall_peers_state_key(vm_id),
        encode_firewall_peers(peer_ips),
    )


def clear_vm_firewall_state(registry: Registry, vm_id: int) -> None:
    """Clear per-VM firewall peer tracking key when a VM stops or is destroyed."""
    registry.set_bot_state(vm_firewall_peers_state_key(vm_id), None)


def resolve_same_user_peer_ips(
    registry: Registry,
    user_id: int,
    *,
    exclude_vm_ids: AbstractSet[int] = frozenset(),
    self_ip: str | None = None,
) -> tuple[str, ...]:
    """Return sorted IPs of other active ``running`` VMs owned by ``user_id``."""
    user = registry.get_user_by_id(user_id)
    if user is None or user.deleted or user.delete_at is not None:
        return ()
    peer_ips = [
        vm.ip
        for vm in registry.list_vms(user_id=user_id, states=frozenset({"running"}))
        if vm.id not in exclude_vm_ids
    ]
    return normalize_peer_ips(peer_ips, self_ip=self_ip)


async def sync_user_vm_firewalls(
    registry: Registry,
    hypervisor: Hypervisor,
    config: CoreConfig,
    *,
    user_ids: AbstractSet[int] | None = None,
    exclude_vm_ids: AbstractSet[int] = frozenset(),
    skip_vm_ids: AbstractSet[int] = frozenset(),
    only_if_drifted: bool = False,
) -> list[tuple[str, str]]:
    """Sync Proxmox VM firewalls for same-user ``running`` VMs, isolating node errors.

    Returns a list of ``(node_name, error_message)`` for any VMs whose firewall
    update failed so callers (such as periodic 1m reconciliation) can surface them
    and retry automatically on the next cycle.
    """
    active_user_ids = {
        u.id
        for u in registry.list_users(include_deleted=False)
        if not u.deleted and u.delete_at is None
    }
    target_user_ids = (
        active_user_ids if user_ids is None else (active_user_ids & set(user_ids))
    )
    if not target_user_ids:
        return []

    running_by_user: dict[int, list[Vm]] = {}
    for vm in registry.list_vms(states=frozenset({"running"})):
        if vm.id in exclude_vm_ids or vm.user_id not in target_user_ids:
            continue
        running_by_user.setdefault(vm.user_id, []).append(vm)

    if not running_by_user:
        return []

    nodes_by_name = {n.name: n for n in registry.list_nodes()}
    pending: list[tuple[Node, Vm, tuple[str, ...]]] = []

    for user_vms in running_by_user.values():
        for vm in user_vms:
            if vm.id in skip_vm_ids or vm.node is None or vm.vmid is None:
                continue
            node = nodes_by_name.get(vm.node)
            if node is None:
                continue
            peers = normalize_peer_ips(
                (other.ip for other in user_vms if other.id != vm.id),
                self_ip=vm.ip,
            )
            if only_if_drifted:
                saved = registry.get_bot_state(vm_firewall_peers_state_key(vm.id))
                expected = encode_firewall_peers(peers)
                if saved == expected or (saved is None and not peers):
                    continue
            pending.append((node, vm, peers))

    if not pending:
        return []

    async def _sync_one(
        node: Node, vm: Vm, peers: tuple[str, ...]
    ) -> tuple[str, str] | None:
        assert vm.vmid is not None
        rules = build_vm_firewall_rules(config, peer_ips=peers, self_ip=vm.ip)
        try:
            await hypervisor.sync_firewall_rules(
                node,
                vmid=vm.vmid,
                firewall_rules=rules,
            )
        except Exception as exc:
            _LOGGER.warning(
                "Failed to sync VM firewall for %s (vmid=%s) on %s: %s",
                vm.name,
                vm.vmid,
                node.name,
                exc,
            )
            return (node.name, f"firewall_sync:{vm.name}: {exc}")
        record_vm_firewall_peers(registry, vm.id, peers)
        return None

    results = await asyncio.gather(
        *(_sync_one(node, vm, peers) for node, vm, peers in pending)
    )
    return [err for err in results if err is not None]


def resolve_shutdown_timeout_s(registry: Registry, node_name: str) -> int:
    """Resolve effective ``shutdown.timeout`` in seconds for ``node_name``."""
    timeout_raw, _ = resolve_setting(
        "shutdown.timeout", registry.list_settings(), node=node_name
    )
    return parse_setting_seconds("shutdown.timeout", timeout_raw)


async def ensure_smb_secret(smb: SmbGateway, user: User) -> str:
    """Return existing SMB secret for ``user``, provisioning credentials if missing."""
    secret = await smb.get_user_secret(user.username)
    if secret is None:
        creds = await smb.ensure_user(user.username, user.uid)
        return creds.secret
    return secret


def resolve_vm_gpu_slice(
    node: Node,
    vm: Vm,
    flavor: FlavorDef,
    *,
    registry: Registry,
    flavors: Mapping[str, FlavorDef],
    host_reserved_ram_gb: int,
) -> tuple[NodeGpuInfo, ...] | None:
    """Resolve the GPU slice to attach for an in-place restart or post-reboot recovery."""
    required_count = sum(flavor.gpus.values())
    if node.inventory is not None and vm.assigned_gpus:
        gpu_by_id = {g.gpu_id: g for g in node.inventory.gpus}
        assigned = tuple(gpu_by_id[gid] for gid in vm.assigned_gpus if gid in gpu_by_id)
        if len(assigned) == len(vm.assigned_gpus) and len(assigned) == required_count:
            return assigned

    other_running = [
        v for v in registry.list_vms(states=frozenset({"running"})) if v.id != vm.id
    ]
    selected = select_gpu_slice(
        node,
        flavor,
        other_running,
        flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
        image=vm.image,
    )
    return tuple(selected) if selected is not None else None


def node_template_vmids_state_key(node_name: str) -> str:
    """Return ``bot_state`` key storing active rotated template VMIDs for ``node_name``."""
    return f"node_template_vmids:{node_name}"


def node_template_rebuild_failed_at_key(node_name: str) -> str:
    """Return ``bot_state`` key storing last failed template rebuild UTC timestamp."""
    return f"node_template_rebuild_failed_at:{node_name}"


def load_node_template_vmids(registry: Registry, node_name: str) -> dict[str, int]:
    """Load persisted active ``{'<image>:<vendor>': vmid}`` overrides for ``node_name``."""
    raw = registry.get_bot_state(node_template_vmids_state_key(node_name))
    if not raw:
        return {}
    try:
        loaded = cast(object, json.loads(raw))
    except ValueError:
        return {}
    if not isinstance(loaded, Mapping):
        return {}
    result: dict[str, int] = {}
    for key, val in cast(Mapping[object, object], loaded).items():
        if isinstance(key, str) and isinstance(val, int) and not isinstance(val, bool):
            result[key] = val
    return result


def save_node_template_vmids(
    registry: Registry, node_name: str, vmids: Mapping[str, int]
) -> None:
    """Persist active template VMID overrides for ``node_name``."""
    payload = json.dumps(dict(vmids), sort_keys=True) if vmids else None
    registry.set_bot_state(node_template_vmids_state_key(node_name), payload)
