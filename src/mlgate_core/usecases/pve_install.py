"""Unattended Proxmox VE HTTP installer (``/pve-install`` & ``/pve-firstboot``)."""

import ipaddress
from collections.abc import Sequence
from urllib.parse import quote

from mlgate_core.errors import NotFoundError, ValidationError
from mlgate_core.machines import normalize_mac
from mlgate_core.ports import (
    Clock,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
)
from mlgate_core.render import (
    render_admin_pve_install_locked,
    render_admin_pve_install_served,
    render_admin_pve_rescue_report,
    render_admin_unknown_pve_install,
)
from mlgate_core.types import (
    Actor,
    CoreConfig,
    Node,
    Notification,
    PveFirstbootResult,
    PveInstallProbe,
    PveInstallResponse,
    PveRescueReport,
)
from mlgate_core.usecases._common import effective_config, require_admin_actor
from mlgate_core.usecases.nodes import onboard_node


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _disk_setup_selector_line(install_disk: str) -> str:
    by_id_prefix = "/dev/disk/by-id/"
    if install_disk.startswith(by_id_prefix):
        by_id_name = install_disk[len(by_id_prefix) :]
        if by_id_name.startswith(("nvme-eui.", "nvme-naa.", "nvme-uuid.")):
            wwn = by_id_name[len("nvme-") :]
            return f"filter.ID_WWN = {_toml_str(wwn)}"
        if by_id_name.startswith("wwn-"):
            wwn = by_id_name[len("wwn-") :]
            if wwn:
                return f"filter.ID_WWN_WITH_EXTENSION = {_toml_str(wwn)}"
        if by_id_name.startswith("nvme-"):
            serial = by_id_name[len("nvme-") :]
            if serial:
                # udev 60-persistent-storage.rules creates nvme-<MODEL>_<SERIAL>
                # while setting final ID_SERIAL to <MODEL>_<SERIAL>_<NSID>.
                return f"filter.ID_SERIAL = {_toml_str(f'{serial}*')}"
        for bus in ("ata-", "scsi-", "virtio-", "usb-"):
            if by_id_name.startswith(bus):
                serial = by_id_name[len(bus) :]
                if serial:
                    return f"filter.ID_SERIAL = {_toml_str(serial)}"
    by_path_prefix = "/dev/disk/by-path/"
    if install_disk.startswith(by_path_prefix):
        path_id = install_disk[len(by_path_prefix) :]
        if path_id:
            return f"filter.ID_PATH = {_toml_str(path_id)}"
    return f"disk-list = [{_toml_str(install_disk)}]"


def _root_password_line(
    *,
    root_password_hash: str = "!",
    root_password: str | None = None,
) -> str:
    if root_password is not None and root_password.strip():
        value = root_password.strip()
        if value.startswith("$"):
            return f"root-password-hashed = {_toml_str(value)}"
        return f"root-password = {_toml_str(value)}"
    return f"root-password-hashed = {_toml_str(root_password_hash)}"


def _dedupe_ssh_public_keys(raw_keys: Sequence[str]) -> tuple[str, ...]:
    unique: list[str] = []
    seen: set[str] = set()
    for raw in raw_keys:
        cleaned = raw.strip()
        if not cleaned or "\n" in cleaned or "\r" in cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            unique.append(cleaned)
    return tuple(unique)


def collect_admin_ssh_public_keys(
    registry: Registry,
    config: CoreConfig | None = None,
) -> tuple[str, ...]:
    """Collect deduplicated admin SSH public keys from config and active ``ml-admin`` users."""
    cfg = effective_config(config)
    raw_keys: list[str] = []
    if cfg.onboard_ssh_public_key.strip():
        raw_keys.append(cfg.onboard_ssh_public_key)
    raw_keys.extend(cfg.extra_admin_ssh_public_keys)
    for user in registry.list_users(include_deleted=False):
        if not user.is_admin or user.status != "active":
            continue
        for key in registry.list_ssh_keys(user.id):
            raw_keys.append(key.key)
    return _dedupe_ssh_public_keys(raw_keys)


def render_pve_answer_toml(
    node: Node,
    *,
    config: CoreConfig,
    root_password_hash: str = "!",
    root_password: str | None = None,
    extra_ssh_public_keys: Sequence[str] = (),
) -> str:
    """Render Proxmox ``answer.toml`` targeting only ``node.install_disk``."""
    prefix_len = ipaddress.IPv4Network(config.vm_subnet_cidr, strict=False).prefixlen
    all_keys = _dedupe_ssh_public_keys(
        [
            config.onboard_ssh_public_key,
            *config.extra_admin_ssh_public_keys,
            *extra_ssh_public_keys,
        ]
    )
    ssh_keys = (
        "[" + ", ".join(_toml_str(k) for k in all_keys) + "]" if all_keys else "[]"
    )
    firstboot_url = (
        f"http://{config.ml_gate_ip}:{config.http_install_port}"
        f"/pve-firstboot?node={quote(node.name, safe='')}"
    )
    net_lines = [
        "[network]",
        'source = "from-answer"',
        f"cidr = {_toml_str(f'{node.ip}/{prefix_len}')}",
        f"gateway = {_toml_str(config.gateway_ip)}",
        f"dns = {_toml_str(config.gateway_ip)}",
    ]
    if node.mac:
        net_mac_filter = f"enx{node.mac.replace(':', '').lower()}"
        net_lines.append(f"filter.ID_NET_NAME_MAC = {_toml_str(net_mac_filter)}")
    lines = [
        "[global]",
        'keyboard = "en-us"',
        'country = "jp"',
        f"fqdn = {_toml_str(f'{node.name}.ml.local')}",
        'mailto = "admin@ml.local"',
        'timezone = "Asia/Tokyo"',
        _root_password_line(
            root_password_hash=root_password_hash,
            root_password=root_password,
        ),
        f"root-ssh-keys = {ssh_keys}",
        "",
        *net_lines,
        "",
        "[disk-setup]",
        'filesystem = "zfs"',
        'zfs.raid = "raid0"',
        _disk_setup_selector_line(node.install_disk),
        "",
        "[first-boot]",
        'source = "from-url"',
        'ordering = "fully-up"',
        f"url = {_toml_str(firstboot_url)}",
        "",
    ]
    return "\n".join(lines)


async def handle_pve_install(
    payload: PveInstallProbe,
    *,
    registry: Registry,
    notifier: Notifier,
    config: CoreConfig | None = None,
    root_password_hash: str = "!",
    root_password: str | None = None,
) -> PveInstallResponse:
    """Handle ``POST /pve-install`` with atomic install-lock check-and-set."""
    cfg = effective_config(config)

    normalized_macs: list[str] = []
    for raw_mac in payload.macs:
        try:
            normalized_macs.append(normalize_mac(raw_mac))
        except ValidationError:
            continue

    for mac in normalized_macs:
        status, node = registry.atomic_lock_node_for_install(mac)
        if status == "ok" and node is not None:
            admin_keys = collect_admin_ssh_public_keys(registry, cfg)
            answer = render_pve_answer_toml(
                node,
                config=cfg,
                root_password_hash=root_password_hash,
                root_password=root_password,
                extra_ssh_public_keys=admin_keys,
            )
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="pve_install_served",
                    message=render_admin_pve_install_served(
                        node, mac, env_tag=cfg.env_tag
                    ),
                )
            )
            return PveInstallResponse(status_code=200, answer_toml=answer)
        if status == "locked" and node is not None:
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="pve_install_locked",
                    message=render_admin_pve_install_locked(
                        node, mac, env_tag=cfg.env_tag
                    ),
                )
            )
            return PveInstallResponse(
                status_code=403,
                locked_node=node.name,
                reason="install_locked",
            )

    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="pve_install_unknown",
            message=render_admin_unknown_pve_install(payload, env_tag=cfg.env_tag),
        )
    )
    return PveInstallResponse(status_code=404, reason="unknown_mac")


async def handle_pve_rescue_report(
    report: PveRescueReport,
    *,
    notifier: Notifier,
    config: CoreConfig | None = None,
) -> None:
    """Handle ``POST /pve-rescue-report`` by posting SSH & hardware details to ``#ml-admin``."""
    cfg = effective_config(config)
    await notifier.send(
        Notification(
            destination="channel:admin",
            kind="pve_rescue_ready",
            message=render_admin_pve_rescue_report(report, env_tag=cfg.env_tag),
        )
    )


async def handle_pve_firstboot(
    node_name_or_mac: str,
    *,
    registry: Registry,
    provisioner: NodeProvisioner,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> PveFirstbootResult:
    """Handle ``POST /pve-firstboot`` idempotently (only when ``state == 'installing'``)."""
    cfg = effective_config(config)
    cleaned = node_name_or_mac.strip()
    node = registry.get_node(cleaned)
    if node is None:
        try:
            mac = normalize_mac(cleaned)
        except ValidationError:
            mac = None
        if mac is not None:
            node = registry.get_node_by_mac(mac)

    if node is None:
        raise NotFoundError(f"ノード '{node_name_or_mac}' が見つかりません")

    if node.state != "installing":
        return PveFirstbootResult(node=node, triggered=False, onboard_result=None)

    onboard_res = await onboard_node(
        node.name,
        registry=registry,
        provisioner=provisioner,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )
    return PveFirstbootResult(
        node=onboard_res.node,
        triggered=True,
        onboard_result=onboard_res,
    )


async def unlock_node_install(
    actor: Actor,
    node_name: str,
    *,
    registry: Registry,
    clock: Clock,
) -> Node:
    """Clear ``install_locked`` and return node to ``pending_install`` for re-install."""
    admin_user = require_admin_actor(actor, registry)
    node = registry.get_node(node_name.strip())
    if node is None:
        raise NotFoundError(f"ノード '{node_name}' が見つかりません")

    registry.set_node_install_locked(node.name, False)
    updated = registry.update_node_state(
        node.name, "pending_install", onboard_step=None
    )
    registry.record_event(
        at=clock.now(),
        kind="node_install_unlocked",
        user_id=admin_user.id if admin_user else None,
        node=updated.name,
    )
    return updated
