"""Tenant GPU VM lifecycle, scheduling, and FIFO queue dispatch use cases."""

import asyncio
import ipaddress
from collections import Counter
from collections.abc import Awaitable
from datetime import timedelta
from typing import TypeVar

from mlgate_core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    ValidationError,
)
from mlgate_core.machines import (
    FlavorDef,
    resolve_effective_flavor,
    resolve_gpu_power_limits,
)
from mlgate_core.ports import (
    Clock,
    Hypervisor,
    MetricsClient,
    Notifier,
    Registry,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.render import (
    format_vm_flavor_spec,
    render_activity_vm_changed,
    render_activity_vm_destroyed,
    render_activity_vm_extended,
    render_activity_vm_queued,
    render_activity_vm_restarted,
    render_activity_vm_started,
    render_activity_vm_stopped,
    render_admin_queue_dispatch_failed,
    render_admin_vm_destroyed_by_admin,
    render_admin_vm_restarted_by_admin,
    render_admin_vm_stopped_by_admin,
    render_desktop_credentials_dm,
    render_queued_started_dm,
    render_user_guide_dm,
)
from mlgate_core.scheduler import (
    COMPUTE_RESOURCE_BLOCK_KEY,
    allocate_vm_ip,
    allocate_vmid,
    build_vm_firewall_rules,
    compute_blocked_gpu_pairs,
    flavor_max_allocatable_resources,
    is_node_blocked_for_flavor,
    node_allocatable_limits,
    node_can_ever_host_flavor,
    node_free_allocatable_resources,
    node_within_resource_limits,
    plan_queue_dispatch,
    plan_vm_passthrough_gpus,
    resolve_template_vmid,
    select_best_fit_node,
    select_gpu_slice,
    vm_effective_flavor,
)
from mlgate_core.types import (
    Actor,
    ChangeVmResult,
    CloneVmResult,
    CoreConfig,
    DesktopCredentials,
    DesktopInfoResult,
    DestroyVmResult,
    ExtendVmResult,
    Node,
    NodeGpuInfo,
    Notification,
    RenameVmResult,
    RequestVmResult,
    RestartVmResult,
    SettingRecord,
    ShutdownVmResult,
    StartVmResult,
    Vm,
    VmImage,
)
from mlgate_core.usecases._common import (
    actor_display_name,
    clear_vm_auto_restart_state,
    clear_vm_firewall_state,
    clear_vm_power_limit_state,
    effective_config,
    ensure_smb_secret,
    get_machines_config,
    load_node_template_vmids,
    max_vms_per_user,
    rebuild_tailscale_acl,
    record_vm_auto_restart_at,
    record_vm_firewall_peers,
    record_vm_power_limit_target,
    require_actor_user,
    require_admin_actor,
    resolve_same_user_peer_ips,
    resolve_shutdown_timeout_s,
    resolve_vm_gpu_slice,
    send_background_dm,
    send_interactive_dm,
    sync_prometheus_targets,
    sync_user_vm_firewalls,
)
from mlgate_core.validation import (
    format_duration,
    normalize_vm_name,
    parse_duration,
    parse_setting_seconds,
    resolve_setting,
)

_A = TypeVar("_A")
_B = TypeVar("_B")


async def _gather_pair(first: Awaitable[_A], second: Awaitable[_B]) -> tuple[_A, _B]:
    """Run two coroutines concurrently, waiting for both to settle before raising."""
    res_a, res_b = await asyncio.gather(first, second, return_exceptions=True)
    if isinstance(res_a, BaseException):
        raise res_a
    if isinstance(res_b, BaseException):
        raise res_b
    return res_a, res_b


def _ip_prefix_len(vm_subnet_cidr: str) -> int:
    return ipaddress.IPv4Network(vm_subnet_cidr, strict=False).prefixlen


def _resolve_duration_bounds(
    registry: Registry,
    *,
    node: str | None = None,
    flavor: str | None = None,
) -> tuple[int, int, int]:
    settings = registry.list_settings()
    default_raw, _ = resolve_setting(
        "request.default_duration", settings, node=node, flavor=flavor
    )
    min_raw, _ = resolve_setting(
        "request.min_duration", settings, node=node, flavor=flavor
    )
    max_raw, _ = resolve_setting(
        "request.max_duration", settings, node=node, flavor=flavor
    )
    return (
        parse_setting_seconds("request.default_duration", default_raw),
        parse_setting_seconds("request.min_duration", min_raw),
        parse_setting_seconds("request.max_duration", max_raw),
    )


def _validate_custom_resources(vcpus: int | None, ram_gb: int | None) -> None:
    if vcpus is not None and (isinstance(vcpus, bool) or vcpus < 1):
        raise ValidationError("vCPU 数は 1 以上の整数で指定してください")
    if ram_gb is not None and (isinstance(ram_gb, bool) or ram_gb < 1):
        raise ValidationError("メモリ容量（ram_gb）は 1 以上の整数で指定してください")


def _validate_image_for_flavor(image: VmImage, flavor: FlavorDef) -> None:
    if image == "desktop" and not flavor.gpus:
        raise ValidationError(
            "GPU を割り当てない VM では image='desktop' は利用できません（default を指定してください）"
        )


def _validate_resource_limits(
    settings: list[SettingRecord],
    *,
    node: str | None,
    flavor: FlavorDef,
) -> None:
    max_vcpus_raw, _ = resolve_setting(
        "vm.max_vcpus", settings, node=node, flavor=flavor.name
    )
    max_ram_raw, _ = resolve_setting(
        "vm.max_ram_gb", settings, node=node, flavor=flavor.name
    )
    max_vcpus, max_ram_gb = int(max_vcpus_raw), int(max_ram_raw)
    if max_vcpus > 0 and flavor.vcpus > max_vcpus:
        raise ValidationError(
            f"vCPU 数（{flavor.vcpus}）が上限（{max_vcpus}）を超えています"
        )
    if max_ram_gb > 0 and flavor.ram_gb > max_ram_gb:
        raise ValidationError(
            f"メモリ容量（{flavor.ram_gb} GB）が上限（{max_ram_gb} GB）を超えています"
        )


def _format_allocatable_limit_hint(
    max_vcpus: int | None,
    max_ram_gb: int | None,
    *,
    label: str,
) -> str:
    if (
        max_vcpus is not None
        and max_ram_gb is not None
        and max_vcpus > 0
        and max_ram_gb > 0
    ):
        return f"（{label}: 最大 {max_vcpus} vCPU / {max_ram_gb} GB RAM）"
    return ""


def _resolve_target_allocation(
    vm: Vm,
    *,
    flavor_name: str | None,
    vcpus: int | None,
    ram_gb: int | None,
    flavors: dict[str, FlavorDef],
) -> tuple[FlavorDef, int | None, int | None]:
    """Resolve target ``(effective_flavor, stored_vcpus, stored_ram_gb)`` for ``/start`` & ``/change``."""
    _validate_custom_resources(vcpus, ram_gb)
    cleaned_flavor = flavor_name.strip() if flavor_name is not None else None
    if cleaned_flavor is not None:
        if not cleaned_flavor:
            raise ValidationError("Flavor 名が空です")
        target_name = cleaned_flavor
        new_vcpus = vcpus
        new_ram_gb = ram_gb
    else:
        target_name = vm.flavor
        new_vcpus = vcpus if vcpus is not None else vm.vcpus
        new_ram_gb = ram_gb if ram_gb is not None else vm.ram_gb

    base_flavor = flavors.get(target_name)
    if base_flavor is None:
        raise ValidationError(f"不明な Flavor です: '{target_name}'")
    eff_flavor = resolve_effective_flavor(
        base_flavor, vcpus=new_vcpus, ram_gb=new_ram_gb
    )
    return eff_flavor, new_vcpus, new_ram_gb


def _select_gpu_slice_preserving_existing(
    node: Node,
    vm: Vm,
    target_flavor: FlavorDef,
    other_running: list[Vm],
    flavors: dict[str, FlavorDef],
    *,
    host_reserved_ram_gb: int,
) -> tuple[NodeGpuInfo, ...] | None:
    """Select GPU slice for an in-place change, keeping ``vm``'s current GPUs where possible."""
    candidate = select_gpu_slice(
        node,
        target_flavor,
        other_running,
        flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
        image=vm.image,
    )
    if candidate is None:
        return None
    if not target_flavor.gpus or not vm.assigned_gpus or node.inventory is None:
        return candidate

    used_by_others: set[str] = set()
    for other in other_running:
        if other.state == "running" and other.node == node.name and other.assigned_gpus:
            used_by_others.update(other.assigned_gpus)

    existing_order = {gid: idx for idx, gid in enumerate(vm.assigned_gpus)}
    selected: list[NodeGpuInfo] = []
    chosen_ids: set[str] = set()
    for gpu_type in sorted(target_flavor.gpus):
        needed = target_flavor.gpus[gpu_type]
        pool = [
            g
            for g in node.inventory.gpus
            if g.gpu_type == gpu_type
            and g.gpu_id not in used_by_others
            and g.gpu_id not in chosen_ids
        ]
        pool.sort(
            key=lambda g: (
                0 if g.gpu_id in existing_order else 1,
                existing_order.get(g.gpu_id, 0),
                g.gpu_id,
            )
        )
        if len(pool) < needed:
            return None
        chosen = pool[:needed]
        selected.extend(chosen)
        chosen_ids.update(g.gpu_id for g in chosen)
    return tuple(selected)


def _validate_pinned_node_supports_flavor(
    node: Node,
    flavor: FlavorDef,
    fl_label: str,
    settings: list[SettingRecord],
    *,
    host_reserved_ram_gb: int,
) -> None:
    if node.allow_flavors and flavor.name not in node.allow_flavors:
        raise StateError(
            f"ノード '{node.name}' では Flavor '{flavor.name}' は許可されていません"
        )
    if not _node_supports_flavor_in_principle(
        node, flavor, host_reserved_ram_gb=host_reserved_ram_gb
    ):
        mv, mr = node_allocatable_limits(
            node,
            settings,
            flavor=flavor.name,
            host_reserved_ram_gb=host_reserved_ram_gb,
        )
        hint = _format_allocatable_limit_hint(mv, mr, label=f"{node.name} 上限")
        raise StateError(
            f"ノード '{node.name}' は Flavor '{fl_label}' を収容できません{hint}"
        )


def _node_supports_flavor_in_principle(
    node: Node, flavor: FlavorDef, *, host_reserved_ram_gb: int
) -> bool:
    if node.state == "retired" or node.state == "retiring":
        return False
    if node.allow_flavors and flavor.name not in node.allow_flavors:
        return False
    if node.inventory is not None:
        if not node.inventory.iommu_isolated:
            return False
        if node.inventory.cpu_cores < flavor.vcpus:
            return False
        if (node.inventory.ram_gb - host_reserved_ram_gb) < flavor.ram_gb:
            return False
        counts = Counter(g.gpu_type for g in node.inventory.gpus)
        return all(counts.get(gt, 0) >= cnt for gt, cnt in flavor.gpus.items())
    return all(node.gpus.get(gt, 0) >= cnt for gt, cnt in flavor.gpus.items())


def _queue_position(registry: Registry, vm_id: int) -> int:
    queued = sorted(
        registry.list_vms(states=frozenset({"create_queued", "start_queued"})),
        key=lambda v: (v.queued_at or v.created_at, v.id),
    )
    for idx, qvm in enumerate(queued, start=1):
        if qvm.id == vm_id:
            return idx
    return len(queued)


async def dispatch_queue(
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> list[Vm]:
    """Dispatch queued VMs in strict FIFO order with rollback on per-item failure."""
    cfg = effective_config(config)
    machines_cfg = get_machines_config(registry)
    nodes = registry.list_nodes(states=frozenset({"active"}))
    all_vms = registry.list_vms()
    running_vms = [v for v in all_vms if v.state == "running"]
    queued_vms = [v for v in all_vms if v.state in {"create_queued", "start_queued"}]

    settings = registry.list_settings()
    actions = plan_queue_dispatch(
        queued_vms,
        nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        settings=settings,
    )
    if not actions:
        return []

    prefix_len = _ip_prefix_len(cfg.vm_subnet_cidr)
    dispatched: list[Vm] = []
    failed_nodes: set[str] = set()
    now = clock.now()

    for action in actions:
        if action.node.name in failed_nodes:
            continue
        vm = action.vm
        flavor = vm_effective_flavor(vm, machines_cfg.flavors)
        owner = registry.get_user_by_id(vm.user_id)
        if (
            flavor is None
            or owner is None
            or owner.deleted
            or owner.delete_at is not None
        ):
            continue

        gpu_ids = tuple(g.gpu_id for g in action.assigned_gpus)
        pci_plan = plan_vm_passthrough_gpus(action.node, action.assigned_gpus, vm.image)
        desktop_creds: DesktopCredentials | None = None
        peer_ips = resolve_same_user_peer_ips(
            registry,
            owner.id,
            exclude_vm_ids=frozenset({vm.id}),
            self_ip=vm.ip,
        )
        firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm.ip)

        if action.kind == "create":
            vmid = allocate_vmid(registry.list_live_vmids(action.node.name))
            template_vmid = resolve_template_vmid(
                vm.image,
                flavor,
                machines_cfg.gpu_types,
                active_vmids=load_node_template_vmids(registry, action.node.name),
                node_gpus=action.node.gpus,
            )
            ssh_keys = [k.key for k in registry.list_ssh_keys(owner.id)]
            ip_cidr = f"{vm.ip}/{prefix_len}"
            try:
                gpu_power_limits = resolve_gpu_power_limits(
                    action.node, machines_cfg.gpu_types, flavor
                )
                smb_secret, _ = await _gather_pair(
                    ensure_smb_secret(smb, owner),
                    hypervisor.create_vm(
                        action.node,
                        vmid=vmid,
                        name=vm.name,
                        template_vmid=template_vmid,
                        flavor=flavor,
                        image=vm.image,
                        ip_cidr=ip_cidr,
                        gateway=cfg.gateway_ip,
                        username=owner.username,
                        ssh_keys=ssh_keys,
                        assigned_gpus=pci_plan.gpus,
                        extra_pools=action.node.extra_pools,
                        firewall_rules=firewall_rules,
                    ),
                )
                await hypervisor.configure_guest(
                    action.node,
                    vmid=vmid,
                    username=owner.username,
                    uid=owner.uid,
                    image=vm.image,
                    smb_ip=cfg.smb_ip,
                    smb_secret=smb_secret,
                    regenerate_identity=False,
                    gpu_power_limits=gpu_power_limits or None,
                )
                if vm.image == "desktop":
                    desktop_creds = await hypervisor.setup_desktop(
                        action.node,
                        vmid=vmid,
                        username=owner.username,
                        display_gpu_index=pci_plan.display_gpu_index,
                        reset_password=True,
                    )
            except Exception as exc:
                try:
                    await hypervisor.destroy_vm(action.node, vmid=vmid)
                except Exception:
                    pass
                registry.update_vm(
                    vm.id,
                    node=None,
                    vmid=None,
                    state="create_queued",
                    assigned_gpus=None,
                )
                failed_nodes.add(action.node.name)
                await notifier.send(
                    Notification(
                        destination="channel:admin",
                        kind="queue_dispatch_failed",
                        message=render_admin_queue_dispatch_failed(
                            vm, str(exc), env_tag=cfg.env_tag
                        ),
                    )
                )
                continue

            expires_at = now + timedelta(seconds=vm.requested_duration_s)
            updated_vm = registry.update_vm(
                vm.id,
                node=action.node.name,
                vmid=vmid,
                state="running",
                assigned_gpus=gpu_ids,
                queued_at=None,
                started_at=now,
                expires_at=expires_at,
                expiring_notified=False,
                needs_identity_regen=False,
            )
            record_vm_power_limit_target(registry, updated_vm.id, gpu_power_limits)
            record_vm_firewall_peers(registry, updated_vm.id, peer_ips)
        else:
            assert vm.vmid is not None
            start_attempted = False
            try:
                gpu_power_limits = resolve_gpu_power_limits(
                    action.node, machines_cfg.gpu_types, flavor
                )
                start_attempted = True
                smb_secret, _ = await _gather_pair(
                    ensure_smb_secret(smb, owner),
                    hypervisor.start_vm(
                        action.node,
                        vmid=vm.vmid,
                        flavor=flavor,
                        assigned_gpus=pci_plan.gpus,
                        firewall_rules=firewall_rules,
                    ),
                )
                await hypervisor.configure_guest(
                    action.node,
                    vmid=vm.vmid,
                    username=owner.username,
                    uid=owner.uid,
                    image=vm.image,
                    smb_ip=cfg.smb_ip,
                    smb_secret=smb_secret,
                    regenerate_identity=vm.needs_identity_regen,
                    gpu_power_limits=gpu_power_limits or None,
                )
                if vm.image == "desktop":
                    desktop_creds = await hypervisor.setup_desktop(
                        action.node,
                        vmid=vm.vmid,
                        username=owner.username,
                        display_gpu_index=pci_plan.display_gpu_index,
                        reset_password=False,
                    )
            except Exception as exc:
                if start_attempted:
                    try:
                        timeout_s = resolve_shutdown_timeout_s(
                            registry, action.node.name
                        )
                        await hypervisor.shutdown_vm(
                            action.node, vmid=vm.vmid, timeout_s=timeout_s
                        )
                    except Exception:
                        pass
                registry.update_vm(
                    vm.id,
                    state="stopped",
                    assigned_gpus=None,
                    queued_at=None,
                )
                clear_vm_auto_restart_state(registry, vm.id)
                clear_vm_firewall_state(registry, vm.id)
                failed_nodes.add(action.node.name)
                await notifier.send(
                    Notification(
                        destination="channel:admin",
                        kind="queue_dispatch_failed",
                        message=render_admin_queue_dispatch_failed(
                            vm, str(exc), env_tag=cfg.env_tag
                        ),
                    )
                )
                continue

            expires_at = now + timedelta(seconds=vm.requested_duration_s)
            updated_vm = registry.update_vm(
                vm.id,
                state="running",
                assigned_gpus=gpu_ids,
                queued_at=None,
                started_at=now,
                expires_at=expires_at,
                expiring_notified=False,
                needs_identity_regen=False,
            )
            record_vm_power_limit_target(registry, updated_vm.id, gpu_power_limits)
            record_vm_firewall_peers(registry, updated_vm.id, peer_ips)
            clear_vm_auto_restart_state(registry, updated_vm.id)

        dispatched.append(updated_vm)
        registry.record_event(
            at=now,
            kind="vm_queued_started",
            user_id=owner.id,
            vm_id=updated_vm.id,
            node=action.node.name,
            payload={"flavor": updated_vm.flavor, "ip": updated_vm.ip},
        )
        await send_background_dm(
            notifier,
            owner,
            "queued_started",
            render_queued_started_dm(
                updated_vm,
                owner.username,
                desktop_creds=desktop_creds,
                env_tag=cfg.env_tag,
            ),
        )
        fl_label = format_vm_flavor_spec(
            updated_vm.flavor, updated_vm.vcpus, updated_vm.ram_gb
        )
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_started",
                message=render_activity_vm_started(
                    updated_vm, owner.username, fl_label, env_tag=cfg.env_tag
                ),
            )
        )

    if dispatched:
        dispatched_user_ids = frozenset(v.user_id for v in dispatched)
        await _gather_pair(
            rebuild_tailscale_acl(registry, tailscale, cfg),
            sync_prometheus_targets(registry, metrics),
        )
        await sync_user_vm_firewalls(
            registry,
            hypervisor,
            cfg,
            user_ids=dispatched_user_ids,
            only_if_drifted=True,
        )

    return dispatched


async def request_vm(
    actor: Actor,
    flavor_name: str,
    duration: str | None = None,
    image: VmImage = "default",
    name: str | None = None,
    *,
    vcpus: int | None = None,
    ram_gb: int | None = None,
    node_name: str | None = None,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RequestVmResult:
    """Provision an on-demand GPU or CPU-only VM or enqueue ``create_queued``."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/request",
        config=cfg,
    )

    if image not in {"default", "desktop"}:
        raise ValidationError(f"イメージ '{image}' は無効です（default / desktop）")

    _validate_custom_resources(vcpus, ram_gb)

    machines_cfg = get_machines_config(registry)
    base_flavor = machines_cfg.flavors.get(flavor_name.strip())
    if base_flavor is None:
        raise ValidationError(f"不明な Flavor です: '{flavor_name}'")
    flavor = resolve_effective_flavor(base_flavor, vcpus=vcpus, ram_gb=ram_gb)
    _validate_image_for_flavor(image, flavor)
    fl_label = format_vm_flavor_spec(flavor.name, vcpus, ram_gb)

    cleaned_node = node_name.strip() if node_name is not None else ""
    target_node: Node | None = None
    if cleaned_node:
        target_node = registry.get_node(cleaned_node)
        if target_node is None:
            raise NotFoundError(f"ノード '{cleaned_node}' が見つかりません")
        if target_node.state != "active":
            raise StateError(
                f"ノード '{target_node.name}' は現在利用できません（状態: {target_node.state}）"
            )
        if target_node.maintenance:
            raise StateError(
                f"ノード '{target_node.name}' はメンテナンス中のため指定できません"
            )

    settings = registry.list_settings()
    _validate_resource_limits(
        settings,
        node=target_node.name if target_node is not None else None,
        flavor=flavor,
    )

    if target_node is not None:
        _validate_pinned_node_supports_flavor(
            target_node,
            flavor,
            fl_label,
            settings,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )

    default_s, min_s, max_s = _resolve_duration_bounds(
        registry,
        node=target_node.name if target_node is not None else None,
        flavor=flavor.name,
    )
    if duration is None or not duration.strip():
        duration_s = default_s
    else:
        duration_s = parse_duration(duration)
        if duration_s < min_s or duration_s > max_s:
            raise ValidationError(
                f"利用期間は {format_duration(min_s)} 〜 {format_duration(max_s)} の範囲で指定してください"
            )

    live_user_vms = registry.list_vms(user_id=user.id)
    max_vms = max_vms_per_user(registry)
    if len(live_user_vms) >= max_vms:
        raise ValidationError(f"保有可能な VM の上限（{max_vms} 台）に達しています")

    all_user_vms = registry.list_vms(user_id=user.id, include_destroyed=True)
    is_first_request = len(all_user_vms) == 0

    all_live_vms = registry.list_vms()
    existing_names = {v.name for v in all_live_vms}
    vm_name = normalize_vm_name(user.username, name, existing_names)
    if vm_name in existing_names:
        raise ConflictError(f"VM 名 '{vm_name}' はすでに使用されています")

    vm_ip = allocate_vm_ip(
        registry.list_live_vm_ips(),
        range_start=cfg.vm_ip_range_start,
        range_end=cfg.vm_ip_range_end,
    )

    active_nodes = registry.list_nodes(states=frozenset({"active"}))
    if target_node is not None:
        eligible_active_nodes = [target_node]
    else:
        eligible_active_nodes = [
            n
            for n in active_nodes
            if node_within_resource_limits(settings, node=n.name, flavor=flavor)
        ]
    running_vms = [v for v in all_live_vms if v.state == "running"]
    queued_vms = [
        v for v in all_live_vms if v.state in {"create_queued", "start_queued"}
    ]
    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        active_nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        settings=settings,
    )
    best = select_best_fit_node(
        eligible_active_nodes,
        flavor,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        blocked_pairs=blocked,
        image=image,
    )
    now = clock.now()
    requested_node_name = target_node.name if target_node is not None else None

    if best is not None:
        node, assigned_gpus = best
        pci_plan = plan_vm_passthrough_gpus(node, assigned_gpus, image)
        vmid = allocate_vmid(registry.list_live_vmids(node.name))
        template_vmid = resolve_template_vmid(
            image,
            flavor,
            machines_cfg.gpu_types,
            active_vmids=load_node_template_vmids(registry, node.name),
            node_gpus=node.gpus,
        )
        ssh_keys = [k.key for k in registry.list_ssh_keys(user.id)]
        peer_ips = resolve_same_user_peer_ips(registry, user.id, self_ip=vm_ip)
        firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm_ip)
        ip_cidr = f"{vm_ip}/{_ip_prefix_len(cfg.vm_subnet_cidr)}"
        expires_at = now + timedelta(seconds=duration_s)

        vm = registry.create_vm(
            name=vm_name,
            user_id=user.id,
            node=node.name,
            vmid=vmid,
            ip=vm_ip,
            flavor=flavor.name,
            image=image,
            state="running",
            assigned_gpus=tuple(g.gpu_id for g in assigned_gpus),
            requested_duration_s=duration_s,
            queued_at=None,
            started_at=now,
            expires_at=expires_at,
            created_at=now,
            needs_identity_regen=False,
            vcpus=vcpus,
            ram_gb=ram_gb,
            requested_node=requested_node_name,
        )

        desktop_creds: DesktopCredentials | None = None
        try:
            gpu_power_limits = resolve_gpu_power_limits(
                node, machines_cfg.gpu_types, flavor
            )
            smb_secret, _ = await _gather_pair(
                ensure_smb_secret(smb, user),
                hypervisor.create_vm(
                    node,
                    vmid=vmid,
                    name=vm.name,
                    template_vmid=template_vmid,
                    flavor=flavor,
                    image=image,
                    ip_cidr=ip_cidr,
                    gateway=cfg.gateway_ip,
                    username=user.username,
                    ssh_keys=ssh_keys,
                    assigned_gpus=pci_plan.gpus,
                    extra_pools=node.extra_pools,
                    firewall_rules=firewall_rules,
                ),
            )
            await hypervisor.configure_guest(
                node,
                vmid=vmid,
                username=user.username,
                uid=user.uid,
                image=image,
                smb_ip=cfg.smb_ip,
                smb_secret=smb_secret,
                regenerate_identity=False,
                gpu_power_limits=gpu_power_limits or None,
            )
            if image == "desktop":
                desktop_creds = await hypervisor.setup_desktop(
                    node,
                    vmid=vmid,
                    username=user.username,
                    display_gpu_index=pci_plan.display_gpu_index,
                    reset_password=True,
                )
        except Exception:
            try:
                await hypervisor.destroy_vm(node, vmid=vmid)
            except Exception:
                pass
            registry.delete_vm_record(vm.id)
            raise

        record_vm_firewall_peers(registry, vm.id, peer_ips)
        await _gather_pair(
            rebuild_tailscale_acl(registry, tailscale, cfg),
            sync_prometheus_targets(registry, metrics),
        )
        await sync_user_vm_firewalls(
            registry,
            hypervisor,
            cfg,
            user_ids=frozenset({user.id}),
            skip_vm_ids=frozenset({vm.id}),
        )
        record_vm_power_limit_target(registry, vm.id, gpu_power_limits)

        dm_blocked = False
        if is_first_request:
            guide_ok = await send_interactive_dm(
                notifier,
                user,
                "user_guide",
                render_user_guide_dm(cfg.user_guide_url, env_tag=cfg.env_tag),
            )
            if not guide_ok:
                dm_blocked = True

        if desktop_creds is not None:
            desk_ok = await send_interactive_dm(
                notifier,
                user,
                "desktop_credentials",
                render_desktop_credentials_dm(
                    vm.name, desktop_creds, env_tag=cfg.env_tag
                ),
            )
            if not desk_ok:
                dm_blocked = True

        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_started",
                message=render_activity_vm_started(
                    vm, user.username, fl_label, env_tag=cfg.env_tag
                ),
            )
        )
        registry.record_event(
            at=now,
            kind="vm_created",
            user_id=user.id,
            vm_id=vm.id,
            node=node.name,
            payload={
                "flavor": flavor.name,
                "vcpus": flavor.vcpus,
                "ram_gb": flavor.ram_gb,
                "image": image,
                "ip": vm.ip,
            },
        )
        return RequestVmResult(
            vm=vm,
            user=user,
            status="running",
            desktop_credentials=desktop_creds,
            dm_blocked=dm_blocked,
            user_guide_url=cfg.user_guide_url,
            is_first_request=is_first_request,
        )

    if target_node is None:
        all_nodes = registry.list_nodes()
        if not any(
            _node_supports_flavor_in_principle(
                n, flavor, host_reserved_ram_gb=cfg.host_reserved_ram_gb
            )
            and node_within_resource_limits(settings, node=n.name, flavor=flavor)
            for n in all_nodes
        ):
            limits = flavor_max_allocatable_resources(
                flavor,
                all_nodes,
                settings,
                host_reserved_ram_gb=cfg.host_reserved_ram_gb,
            )
            hint = _format_allocatable_limit_hint(
                limits[0] if limits else None,
                limits[1] if limits else None,
                label="割当可能上限",
            )
            raise StateError(
                f"Flavor '{fl_label}' を収容できる利用可能ノードが存在しません{hint}"
            )

    queued_vm = registry.create_vm(
        name=vm_name,
        user_id=user.id,
        node=None,
        vmid=None,
        ip=vm_ip,
        flavor=flavor.name,
        image=image,
        state="create_queued",
        assigned_gpus=None,
        requested_duration_s=duration_s,
        queued_at=now,
        started_at=None,
        expires_at=None,
        created_at=now,
        needs_identity_regen=False,
        vcpus=vcpus,
        ram_gb=ram_gb,
        requested_node=requested_node_name,
    )
    pos = _queue_position(registry, queued_vm.id)

    dm_blocked = False
    if is_first_request:
        guide_ok = await send_interactive_dm(
            notifier,
            user,
            "user_guide",
            render_user_guide_dm(cfg.user_guide_url, env_tag=cfg.env_tag),
        )
        if not guide_ok:
            dm_blocked = True

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_queued",
            message=render_activity_vm_queued(
                queued_vm, user.username, fl_label, pos, env_tag=cfg.env_tag
            ),
        )
    )
    registry.record_event(
        at=now,
        kind="vm_create_queued",
        user_id=user.id,
        vm_id=queued_vm.id,
        node=requested_node_name,
        payload={
            "flavor": flavor.name,
            "vcpus": flavor.vcpus,
            "ram_gb": flavor.ram_gb,
            "ip": queued_vm.ip,
            "position": pos,
            **(
                {"requested_node": requested_node_name}
                if requested_node_name is not None
                else {}
            ),
        },
    )
    return RequestVmResult(
        vm=queued_vm,
        user=user,
        status="create_queued",
        queue_position=pos,
        dm_blocked=dm_blocked,
        user_guide_url=cfg.user_guide_url,
        is_first_request=is_first_request,
    )


async def shutdown_vm(
    actor: Actor,
    vm_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ShutdownVmResult:
    """Stop a running VM (releasing GPUs) or cancel a ``start_queued`` booking."""
    cfg = effective_config(config)
    if actor.has_admin_role:
        actor_user = require_admin_actor(actor, registry)
    else:
        actor_user = await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/shutdown",
            config=cfg,
        )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")

    if not actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
        raise PermissionDeniedError("他の利用者の VM は停止できません")

    owner = registry.get_user_by_id(vm.user_id)
    owner_name = owner.username if owner else str(vm.user_id)
    now = clock.now()

    if vm.state == "start_queued":
        updated = registry.update_vm(vm.id, state="stopped", queued_at=None)
        registry.record_event(
            at=now,
            kind="vm_start_unbooked",
            user_id=actor_user.id if actor_user else None,
            vm_id=updated.id,
            node=updated.node,
        )
        return ShutdownVmResult(vm=updated, previous_state="start_queued")

    if vm.state != "running":
        raise StateError(f"VM '{vm.name}' は稼働中ではありません（state={vm.state}）")

    assert vm.node is not None and vm.vmid is not None
    node = registry.get_node(vm.node)
    if node is None:
        raise StateError(f"ノード '{vm.node}' が見つかりません")

    await _gather_pair(
        rebuild_tailscale_acl(
            registry, tailscale, cfg, exclude_vm_ids=frozenset({vm.id})
        ),
        sync_prometheus_targets(registry, metrics, exclude_vm_ids=frozenset({vm.id})),
    )
    await sync_user_vm_firewalls(
        registry,
        hypervisor,
        cfg,
        user_ids=frozenset({vm.user_id}),
        exclude_vm_ids=frozenset({vm.id}),
    )

    timeout_raw, _ = resolve_setting(
        "shutdown.timeout", registry.list_settings(), node=node.name
    )
    timeout_s = parse_setting_seconds("shutdown.timeout", timeout_raw)
    await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)

    updated = registry.update_vm(
        vm.id,
        state="stopped",
        assigned_gpus=None,
        started_at=None,
        expires_at=None,
        expiring_notified=False,
    )
    clear_vm_power_limit_state(registry, updated.id)
    clear_vm_auto_restart_state(registry, updated.id)
    clear_vm_firewall_state(registry, updated.id)

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_stopped",
            message=render_activity_vm_stopped(
                updated.name, owner_name, env_tag=cfg.env_tag
            ),
        )
    )
    if actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="admin_vm_stopped",
                message=render_admin_vm_stopped_by_admin(
                    updated.name,
                    owner_name,
                    actor_display_name(actor, actor_user),
                    env_tag=cfg.env_tag,
                ),
            )
        )

    registry.record_event(
        at=now,
        kind="vm_stopped",
        user_id=actor_user.id if actor_user else None,
        vm_id=updated.id,
        node=node.name,
    )

    dispatched = await dispatch_queue(
        registry=registry,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )
    return ShutdownVmResult(
        vm=updated,
        previous_state="running",
        dispatched=tuple(dispatched),
    )


def _resolve_restart_gpu_slice(
    node: Node,
    vm: Vm,
    flavor: FlavorDef,
    *,
    registry: Registry,
    flavors: dict[str, FlavorDef],
    host_reserved_ram_gb: int,
) -> tuple[NodeGpuInfo, ...]:
    """Resolve the GPU slice to re-attach during an atomic VM restart."""
    selected = resolve_vm_gpu_slice(
        node,
        vm,
        flavor,
        registry=registry,
        flavors=flavors,
        host_reserved_ram_gb=host_reserved_ram_gb,
    )
    if selected is None:
        raise StateError(
            f"ノード '{node.name}' で VM '{vm.name}' の GPU 割り当てを解決できないため再起動できません"
        )
    return selected


async def restart_vm(
    actor: Actor,
    vm_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> RestartVmResult:
    """Cold-restart a running VM in place while keeping its node, GPUs, IP, and lease."""
    cfg = effective_config(config)
    if actor.has_admin_role:
        actor_user = require_admin_actor(actor, registry)
    else:
        actor_user = await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/restart",
            config=cfg,
        )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")

    if not actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
        raise PermissionDeniedError("他の利用者の VM は再起動できません")

    if vm.state == "stopped":
        raise StateError(
            f"VM '{vm.name}' は停止中（stopped）です。起動するには `/start {vm.name}` を実行してください"
        )
    if vm.state != "running":
        raise StateError(f"VM '{vm.name}' は稼働中ではありません（state={vm.state}）")
    if vm.node is None or vm.vmid is None:
        raise StateError(f"VM '{vm.name}' の配置ノードが未設定です")

    node = registry.get_node(vm.node)
    if node is None:
        raise StateError(f"ノード '{vm.node}' が見つかりません")
    if node.state != "active":
        raise StateError(
            f"ノード '{node.name}' は現在利用できない状態です（state={node.state}）"
        )
    if node.maintenance:
        raise StateError(f"ノード '{node.name}' はメンテナンス中のため再起動できません")

    owner = registry.get_user_by_id(vm.user_id)
    if owner is None:
        raise StateError(f"VM '{vm.name}' の所有者が見つかりません")

    machines_cfg = get_machines_config(registry)
    flavor = vm_effective_flavor(vm, machines_cfg.flavors)
    if flavor is None:
        raise ValidationError(f"不明な Flavor です: '{vm.flavor}'")

    gpu_slice = _resolve_restart_gpu_slice(
        node,
        vm,
        flavor,
        registry=registry,
        flavors=machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )
    pci_plan = plan_vm_passthrough_gpus(node, gpu_slice, vm.image)
    gpu_power_limits = resolve_gpu_power_limits(node, machines_cfg.gpu_types, flavor)
    smb_secret = await ensure_smb_secret(smb, owner)
    timeout_s = resolve_shutdown_timeout_s(registry, node.name)
    now = clock.now()

    await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)

    peer_ips = resolve_same_user_peer_ips(
        registry,
        owner.id,
        exclude_vm_ids=frozenset({vm.id}),
        self_ip=vm.ip,
    )
    firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm.ip)
    desktop_creds: DesktopCredentials | None = None
    try:
        await hypervisor.start_vm(
            node,
            vmid=vm.vmid,
            flavor=flavor,
            assigned_gpus=pci_plan.gpus,
            firewall_rules=firewall_rules,
        )
        await hypervisor.configure_guest(
            node,
            vmid=vm.vmid,
            username=owner.username,
            uid=owner.uid,
            image=vm.image,
            smb_ip=cfg.smb_ip,
            smb_secret=smb_secret,
            regenerate_identity=False,
            gpu_power_limits=gpu_power_limits or None,
        )
        if vm.image == "desktop":
            desktop_creds = await hypervisor.setup_desktop(
                node,
                vmid=vm.vmid,
                username=owner.username,
                display_gpu_index=pci_plan.display_gpu_index,
                reset_password=False,
            )

        resolved_gpu_ids = tuple(g.gpu_id for g in gpu_slice)
        updated = (
            registry.update_vm(vm.id, assigned_gpus=resolved_gpu_ids)
            if vm.assigned_gpus != resolved_gpu_ids
            else vm
        )
    except Exception:
        try:
            await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)
        except Exception:
            pass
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
        try:
            await rebuild_tailscale_acl(registry, tailscale, cfg)
        except Exception:
            pass
        try:
            await sync_prometheus_targets(registry, metrics)
        except Exception:
            pass
        try:
            await sync_user_vm_firewalls(
                registry,
                hypervisor,
                cfg,
                user_ids=frozenset({vm.user_id}),
            )
        except Exception:
            pass
        raise

    record_vm_power_limit_target(registry, updated.id, gpu_power_limits)
    record_vm_auto_restart_at(registry, updated.id, now)
    record_vm_firewall_peers(registry, updated.id, peer_ips)

    is_admin_proxy = actor.has_admin_role and (
        actor_user is None or actor_user.id != owner.id
    )
    dm_blocked = False
    returned_creds: DesktopCredentials | None = None
    if desktop_creds is not None:
        if desktop_creds.password:
            desk_ok = await send_interactive_dm(
                notifier,
                owner,
                "desktop_credentials",
                render_desktop_credentials_dm(
                    updated.name, desktop_creds, env_tag=cfg.env_tag
                ),
            )
            if not desk_ok:
                dm_blocked = True
        if not is_admin_proxy:
            returned_creds = desktop_creds

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_restarted",
            message=render_activity_vm_restarted(
                updated, owner.username, env_tag=cfg.env_tag
            ),
        )
    )
    if is_admin_proxy:
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="admin_vm_restarted",
                message=render_admin_vm_restarted_by_admin(
                    updated.name,
                    owner.username,
                    actor_display_name(actor, actor_user),
                    env_tag=cfg.env_tag,
                ),
            )
        )

    registry.record_event(
        at=now,
        kind="vm_restarted",
        user_id=actor_user.id if actor_user else None,
        vm_id=updated.id,
        node=node.name,
        payload={"flavor": flavor.name},
    )
    return RestartVmResult(
        vm=updated,
        desktop_credentials=returned_creds,
        dm_blocked=dm_blocked,
    )


async def start_vm(
    actor: Actor,
    vm_name: str,
    duration: str | None = None,
    flavor_name: str | None = None,
    *,
    vcpus: int | None = None,
    ram_gb: int | None = None,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> StartVmResult:
    """Start a ``stopped`` VM (with optional in-node flavor/resource change) or enqueue ``start_queued``."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/start",
        config=cfg,
    )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if vm.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM は起動できません")
    if vm.state != "stopped":
        raise StateError(
            f"VM '{vm.name}' は停止中（stopped）ではありません（state={vm.state}）"
        )
    if vm.node is None or vm.vmid is None:
        raise StateError(f"VM '{vm.name}' の配置ノードが未設定です")

    node = registry.get_node(vm.node)
    if node is None:
        raise StateError(f"ノード '{vm.node}' が見つかりません")
    if node.state != "active":
        raise StateError(
            f"ノード '{node.name}' は現在利用できない状態です（state={node.state}）"
        )
    if node.maintenance:
        raise StateError(f"ノード '{node.name}' はメンテナンス中のため起動できません")

    machines_cfg = get_machines_config(registry)
    flavor, new_vcpus, new_ram_gb = _resolve_target_allocation(
        vm,
        flavor_name=flavor_name,
        vcpus=vcpus,
        ram_gb=ram_gb,
        flavors=machines_cfg.flavors,
    )
    _validate_image_for_flavor(vm.image, flavor)
    settings = registry.list_settings()
    _validate_resource_limits(settings, node=node.name, flavor=flavor)

    if node.allow_flavors and flavor.name not in node.allow_flavors:
        raise ValidationError(
            f"ノード '{node.name}' では Flavor '{flavor.name}' は許可されていません"
        )
    if not node_can_ever_host_flavor(
        node, flavor, host_reserved_ram_gb=cfg.host_reserved_ram_gb
    ):
        mv, mr = node_allocatable_limits(
            node,
            settings,
            flavor=flavor.name,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )
        hint = _format_allocatable_limit_hint(mv, mr, label="このノードの上限")
        raise ValidationError(
            f"ノード '{node.name}' のハードウェア構成では Flavor '{flavor.name}' を起動できません{hint}"
        )

    flavor_changed = (
        flavor.name != vm.flavor or new_vcpus != vm.vcpus or new_ram_gb != vm.ram_gb
    )

    _, min_s, max_s = _resolve_duration_bounds(
        registry, node=node.name, flavor=flavor.name
    )
    if duration is None or not duration.strip():
        duration_s = max(min_s, min(vm.requested_duration_s, max_s))
    else:
        duration_s = parse_duration(duration)
        if duration_s < min_s or duration_s > max_s:
            raise ValidationError(
                f"利用期間は {format_duration(min_s)} 〜 {format_duration(max_s)} の範囲で指定してください"
            )

    all_live_vms = registry.list_vms()
    active_nodes = registry.list_nodes(states=frozenset({"active"}))
    running_vms = [v for v in all_live_vms if v.state == "running"]
    queued_vms = [
        v for v in all_live_vms if v.state in {"create_queued", "start_queued"}
    ]
    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        active_nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        settings=settings,
    )
    is_blocked = is_node_blocked_for_flavor(node.name, flavor, blocked)
    gpu_slice = (
        None
        if is_blocked
        else select_gpu_slice(
            node,
            flavor,
            running_vms,
            machines_cfg.flavors,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
            image=vm.image,
        )
    )
    now = clock.now()
    fl_label = format_vm_flavor_spec(flavor.name, new_vcpus, new_ram_gb)

    if gpu_slice is not None:
        pci_plan = plan_vm_passthrough_gpus(node, gpu_slice, vm.image)
        peer_ips = resolve_same_user_peer_ips(
            registry,
            user.id,
            exclude_vm_ids=frozenset({vm.id}),
            self_ip=vm.ip,
        )
        firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm.ip)
        start_attempted = False
        desktop_creds: DesktopCredentials | None = None
        try:
            gpu_power_limits = resolve_gpu_power_limits(
                node, machines_cfg.gpu_types, flavor
            )
            start_attempted = True
            smb_secret, _ = await _gather_pair(
                ensure_smb_secret(smb, user),
                hypervisor.start_vm(
                    node,
                    vmid=vm.vmid,
                    flavor=flavor,
                    assigned_gpus=pci_plan.gpus,
                    firewall_rules=firewall_rules,
                ),
            )
            await hypervisor.configure_guest(
                node,
                vmid=vm.vmid,
                username=user.username,
                uid=user.uid,
                image=vm.image,
                smb_ip=cfg.smb_ip,
                smb_secret=smb_secret,
                regenerate_identity=vm.needs_identity_regen,
                gpu_power_limits=gpu_power_limits or None,
            )
            if vm.image == "desktop":
                desktop_creds = await hypervisor.setup_desktop(
                    node,
                    vmid=vm.vmid,
                    username=user.username,
                    display_gpu_index=pci_plan.display_gpu_index,
                    reset_password=False,
                )

            expires_at = now + timedelta(seconds=duration_s)
            updated = registry.update_vm(
                vm.id,
                flavor=flavor.name,
                state="running",
                assigned_gpus=tuple(g.gpu_id for g in gpu_slice),
                requested_duration_s=duration_s,
                queued_at=None,
                started_at=now,
                expires_at=expires_at,
                expiring_notified=False,
                needs_identity_regen=False,
                vcpus=new_vcpus,
                ram_gb=new_ram_gb,
            )
        except Exception:
            if start_attempted:
                try:
                    timeout_s = resolve_shutdown_timeout_s(registry, node.name)
                    await hypervisor.shutdown_vm(
                        node, vmid=vm.vmid, timeout_s=timeout_s
                    )
                except Exception:
                    pass
            raise
        record_vm_firewall_peers(registry, updated.id, peer_ips)
        await _gather_pair(
            rebuild_tailscale_acl(registry, tailscale, cfg),
            sync_prometheus_targets(registry, metrics),
        )
        await sync_user_vm_firewalls(
            registry,
            hypervisor,
            cfg,
            user_ids=frozenset({user.id}),
            skip_vm_ids=frozenset({updated.id}),
        )
        record_vm_power_limit_target(registry, updated.id, gpu_power_limits)
        clear_vm_auto_restart_state(registry, updated.id)

        dm_blocked = False
        if desktop_creds is not None and desktop_creds.password:
            desk_ok = await send_interactive_dm(
                notifier,
                user,
                "desktop_credentials",
                render_desktop_credentials_dm(
                    updated.name, desktop_creds, env_tag=cfg.env_tag
                ),
            )
            if not desk_ok:
                dm_blocked = True

        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_started",
                message=render_activity_vm_started(
                    updated, user.username, fl_label, env_tag=cfg.env_tag
                ),
            )
        )
        registry.record_event(
            at=now,
            kind="vm_started",
            user_id=user.id,
            vm_id=updated.id,
            node=node.name,
            payload={
                "flavor": flavor.name,
                "vcpus": flavor.vcpus,
                "ram_gb": flavor.ram_gb,
                "flavor_changed": flavor_changed,
            },
        )
        return StartVmResult(
            vm=updated,
            status="running",
            flavor_changed=flavor_changed,
            desktop_credentials=desktop_creds,
            dm_blocked=dm_blocked,
        )

    queued = registry.update_vm(
        vm.id,
        flavor=flavor.name,
        state="start_queued",
        requested_duration_s=duration_s,
        queued_at=now,
        vcpus=new_vcpus,
        ram_gb=new_ram_gb,
    )
    pos = _queue_position(registry, queued.id)
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_queued",
            message=render_activity_vm_queued(
                queued, user.username, fl_label, pos, env_tag=cfg.env_tag
            ),
        )
    )
    registry.record_event(
        at=now,
        kind="vm_start_queued",
        user_id=user.id,
        vm_id=queued.id,
        node=node.name,
        payload={
            "flavor": flavor.name,
            "vcpus": flavor.vcpus,
            "ram_gb": flavor.ram_gb,
            "position": pos,
        },
    )
    return StartVmResult(
        vm=queued,
        status="start_queued",
        queue_position=pos,
        flavor_changed=flavor_changed,
    )


async def change_vm(
    actor: Actor,
    vm_name: str,
    *,
    flavor_name: str | None = None,
    vcpus: int | None = None,
    ram_gb: int | None = None,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> ChangeVmResult:
    """Change a VM's flavor and/or custom ``vcpus`` / ``ram_gb`` allocation."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/change",
        config=cfg,
    )

    if flavor_name is None and vcpus is None and ram_gb is None:
        raise ValidationError(
            "変更する項目（flavor / vcpus / ram_gb）を 1 つ以上指定してください"
        )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if vm.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM の割り当ては変更できません")

    machines_cfg = get_machines_config(registry)
    target_flavor, new_vcpus, new_ram_gb = _resolve_target_allocation(
        vm,
        flavor_name=flavor_name,
        vcpus=vcpus,
        ram_gb=ram_gb,
        flavors=machines_cfg.flavors,
    )
    if (
        target_flavor.name == vm.flavor
        and new_vcpus == vm.vcpus
        and new_ram_gb == vm.ram_gb
    ):
        raise ValidationError("変更内容が現在の割り当てと同じです")

    _validate_image_for_flavor(vm.image, target_flavor)
    settings = registry.list_settings()
    old_flavor_name = vm.flavor
    old_vcpus = vm.vcpus
    old_ram_gb = vm.ram_gb
    old_spec = format_vm_flavor_spec(old_flavor_name, old_vcpus, old_ram_gb)
    new_spec = format_vm_flavor_spec(target_flavor.name, new_vcpus, new_ram_gb)
    now = clock.now()

    if vm.state == "create_queued":
        if vm.requested_node is not None:
            pinned_node = registry.get_node(vm.requested_node)
            if pinned_node is None or pinned_node.state != "active":
                raise StateError(
                    f"指定ノード '{vm.requested_node}' は現在利用できません"
                )
            _validate_resource_limits(
                settings, node=pinned_node.name, flavor=target_flavor
            )
            _validate_pinned_node_supports_flavor(
                pinned_node,
                target_flavor,
                new_spec,
                settings,
                host_reserved_ram_gb=cfg.host_reserved_ram_gb,
            )
        else:
            _validate_resource_limits(settings, node=None, flavor=target_flavor)
            all_nodes = registry.list_nodes()
            if not any(
                _node_supports_flavor_in_principle(
                    n, target_flavor, host_reserved_ram_gb=cfg.host_reserved_ram_gb
                )
                and node_within_resource_limits(
                    settings, node=n.name, flavor=target_flavor
                )
                for n in all_nodes
            ):
                limits = flavor_max_allocatable_resources(
                    target_flavor,
                    all_nodes,
                    settings,
                    host_reserved_ram_gb=cfg.host_reserved_ram_gb,
                )
                hint = _format_allocatable_limit_hint(
                    limits[0] if limits else None,
                    limits[1] if limits else None,
                    label="割当可能上限",
                )
                raise StateError(
                    f"Flavor '{new_spec}' を収容できる利用可能ノードが存在しません{hint}"
                )
        updated = registry.update_vm(
            vm.id,
            flavor=target_flavor.name,
            vcpus=new_vcpus,
            ram_gb=new_ram_gb,
        )
        registry.record_event(
            at=now,
            kind="vm_changed",
            user_id=user.id,
            vm_id=updated.id,
            node=updated.requested_node,
            payload={
                "old_flavor": old_flavor_name,
                "new_flavor": target_flavor.name,
                "vcpus": target_flavor.vcpus,
                "ram_gb": target_flavor.ram_gb,
            },
        )
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_changed",
                message=render_activity_vm_changed(
                    updated,
                    user.username,
                    old_spec,
                    new_spec,
                    restarted=False,
                    env_tag=cfg.env_tag,
                ),
            )
        )
        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )
        latest = registry.get_vm_by_id(updated.id) or updated
        return ChangeVmResult(
            vm=latest,
            old_flavor=old_flavor_name,
            old_vcpus=old_vcpus,
            old_ram_gb=old_ram_gb,
            effective_vcpus=target_flavor.vcpus,
            effective_ram_gb=target_flavor.ram_gb,
            restarted=False,
            dispatched=tuple(dispatched),
        )

    if vm.node is None or vm.vmid is None:
        raise StateError(f"VM '{vm.name}' の配置ノードが未設定です")
    node = registry.get_node(vm.node)
    if node is None:
        raise StateError(f"ノード '{vm.node}' が見つかりません")
    if node.allow_flavors and target_flavor.name not in node.allow_flavors:
        raise ValidationError(
            f"ノード '{node.name}' では Flavor '{target_flavor.name}' は許可されていません"
        )
    _validate_resource_limits(settings, node=node.name, flavor=target_flavor)
    if not _node_supports_flavor_in_principle(
        node, target_flavor, host_reserved_ram_gb=cfg.host_reserved_ram_gb
    ):
        mv, mr = node_allocatable_limits(
            node,
            settings,
            flavor=target_flavor.name,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )
        hint = _format_allocatable_limit_hint(mv, mr, label="このノードの上限")
        raise ValidationError(
            f"ノード '{node.name}' のハードウェア構成では '{new_spec}' を収容できません{hint}"
        )

    if vm.state in {"stopped", "start_queued"}:
        updated = registry.update_vm(
            vm.id,
            flavor=target_flavor.name,
            vcpus=new_vcpus,
            ram_gb=new_ram_gb,
        )
        registry.record_event(
            at=now,
            kind="vm_changed",
            user_id=user.id,
            vm_id=updated.id,
            node=node.name,
            payload={
                "old_flavor": old_flavor_name,
                "new_flavor": target_flavor.name,
                "vcpus": target_flavor.vcpus,
                "ram_gb": target_flavor.ram_gb,
            },
        )
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_changed",
                message=render_activity_vm_changed(
                    updated,
                    user.username,
                    old_spec,
                    new_spec,
                    restarted=False,
                    env_tag=cfg.env_tag,
                ),
            )
        )
        dispatched: list[Vm] = []
        if vm.state == "start_queued":
            dispatched = await dispatch_queue(
                registry=registry,
                hypervisor=hypervisor,
                smb=smb,
                tailscale=tailscale,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
        latest = registry.get_vm_by_id(updated.id) or updated
        return ChangeVmResult(
            vm=latest,
            old_flavor=old_flavor_name,
            old_vcpus=old_vcpus,
            old_ram_gb=old_ram_gb,
            effective_vcpus=target_flavor.vcpus,
            effective_ram_gb=target_flavor.ram_gb,
            restarted=False,
            dispatched=tuple(dispatched),
        )

    # Running VM: validate node readiness, queue fairness, and fit BEFORE stopping
    if node.state != "active":
        raise StateError(
            f"ノード '{node.name}' は現在利用できない状態です（state={node.state}）"
        )
    if node.maintenance:
        raise StateError(
            f"ノード '{node.name}' はメンテナンス中のため稼働中変更できません"
        )

    current_eff = vm_effective_flavor(vm, machines_cfg.flavors)
    all_live_vms = registry.list_vms()
    active_nodes = registry.list_nodes(states=frozenset({"active"}))
    running_vms = [v for v in all_live_vms if v.state == "running"]
    other_running = [v for v in running_vms if v.id != vm.id]
    queued_vms = [
        v for v in all_live_vms if v.state in {"create_queued", "start_queued"}
    ]
    blocked = compute_blocked_gpu_pairs(
        queued_vms,
        active_nodes,
        running_vms,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        settings=settings,
    )

    increases_compute = current_eff is None or (
        target_flavor.vcpus > current_eff.vcpus
        or target_flavor.ram_gb > current_eff.ram_gb
    )
    if increases_compute and (node.name, COMPUTE_RESOURCE_BLOCK_KEY) in blocked:
        raise ConflictError(
            "競合する予約待ちがあるため、稼働中のまま CPU/メモリを増やせません"
        )
    for gt, need in target_flavor.gpus.items():
        cur_need = current_eff.gpus.get(gt, 0) if current_eff is not None else 0
        if need > cur_need and (
            (node.name, gt) in blocked
            or (node.name, COMPUTE_RESOURCE_BLOCK_KEY) in blocked
        ):
            raise ConflictError(
                f"GPU '{gt}' に競合する予約待ちがあるため、稼働中のまま割り当てを増やせません"
            )

    new_gpu_slice = _select_gpu_slice_preserving_existing(
        node,
        vm,
        target_flavor,
        other_running,
        machines_cfg.flavors,
        host_reserved_ram_gb=cfg.host_reserved_ram_gb,
    )
    if new_gpu_slice is None:
        fv, fr = node_free_allocatable_resources(
            node,
            other_running,
            machines_cfg.flavors,
            settings,
            flavor=target_flavor.name,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
        )
        free_hint = (
            f"（現在の割当可能空き: {fv} vCPU / {fr} GB RAM）"
            if node.inventory is not None
            else ""
        )
        raise ConflictError(
            f"ノード '{node.name}' に十分な空きリソースがないため、稼働中のまま変更できません{free_hint}。"
            f"一度 `/shutdown {vm.name}` してから変更してください"
        )

    pci_plan = plan_vm_passthrough_gpus(node, new_gpu_slice, vm.image)
    gpu_power_limits = resolve_gpu_power_limits(
        node, machines_cfg.gpu_types, target_flavor
    )
    smb_secret = await ensure_smb_secret(smb, user)
    timeout_s = resolve_shutdown_timeout_s(registry, node.name)

    await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)

    peer_ips = resolve_same_user_peer_ips(
        registry,
        user.id,
        exclude_vm_ids=frozenset({vm.id}),
        self_ip=vm.ip,
    )
    firewall_rules = build_vm_firewall_rules(cfg, peer_ips=peer_ips, self_ip=vm.ip)
    desktop_creds: DesktopCredentials | None = None
    try:
        await hypervisor.start_vm(
            node,
            vmid=vm.vmid,
            flavor=target_flavor,
            assigned_gpus=pci_plan.gpus,
            firewall_rules=firewall_rules,
        )
        await hypervisor.configure_guest(
            node,
            vmid=vm.vmid,
            username=user.username,
            uid=user.uid,
            image=vm.image,
            smb_ip=cfg.smb_ip,
            smb_secret=smb_secret,
            regenerate_identity=False,
            gpu_power_limits=gpu_power_limits or None,
        )
        if vm.image == "desktop":
            desktop_creds = await hypervisor.setup_desktop(
                node,
                vmid=vm.vmid,
                username=user.username,
                display_gpu_index=pci_plan.display_gpu_index,
                reset_password=False,
            )

        resolved_gpu_ids = tuple(g.gpu_id for g in new_gpu_slice)
        updated = registry.update_vm(
            vm.id,
            flavor=target_flavor.name,
            vcpus=new_vcpus,
            ram_gb=new_ram_gb,
            assigned_gpus=resolved_gpu_ids,
        )
    except Exception:
        try:
            await hypervisor.shutdown_vm(node, vmid=vm.vmid, timeout_s=timeout_s)
        except Exception:
            pass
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
        try:
            await rebuild_tailscale_acl(registry, tailscale, cfg)
        except Exception:
            pass
        try:
            await sync_prometheus_targets(registry, metrics)
        except Exception:
            pass
        try:
            await sync_user_vm_firewalls(
                registry,
                hypervisor,
                cfg,
                user_ids=frozenset({vm.user_id}),
            )
        except Exception:
            pass
        raise

    record_vm_power_limit_target(registry, updated.id, gpu_power_limits)
    record_vm_auto_restart_at(registry, updated.id, now)
    record_vm_firewall_peers(registry, updated.id, peer_ips)
    await sync_prometheus_targets(registry, metrics)

    dm_blocked = False
    if desktop_creds is not None and desktop_creds.password:
        desk_ok = await send_interactive_dm(
            notifier,
            user,
            "desktop_credentials",
            render_desktop_credentials_dm(
                updated.name, desktop_creds, env_tag=cfg.env_tag
            ),
        )
        if not desk_ok:
            dm_blocked = True

    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_changed",
            message=render_activity_vm_changed(
                updated,
                user.username,
                old_spec,
                new_spec,
                restarted=True,
                env_tag=cfg.env_tag,
            ),
        )
    )
    registry.record_event(
        at=now,
        kind="vm_changed",
        user_id=user.id,
        vm_id=updated.id,
        node=node.name,
        payload={
            "old_flavor": old_flavor_name,
            "new_flavor": target_flavor.name,
            "vcpus": target_flavor.vcpus,
            "ram_gb": target_flavor.ram_gb,
            "restarted": True,
        },
    )

    dispatched = await dispatch_queue(
        registry=registry,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        notifier=notifier,
        clock=clock,
        config=cfg,
    )
    return ChangeVmResult(
        vm=updated,
        old_flavor=old_flavor_name,
        old_vcpus=old_vcpus,
        old_ram_gb=old_ram_gb,
        effective_vcpus=target_flavor.vcpus,
        effective_ram_gb=target_flavor.ram_gb,
        restarted=True,
        dispatched=tuple(dispatched),
        desktop_credentials=desktop_creds,
        dm_blocked=dm_blocked,
    )


async def extend_vm(
    actor: Actor,
    vm_name: str,
    duration: str,
    *,
    registry: Registry,
    notifier: Notifier,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    config: CoreConfig | None = None,
) -> ExtendVmResult:
    """Extend a running VM's lease if within ``max_duration`` and no queue conflicts."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/extend",
        config=cfg,
    )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if vm.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM は延長できません")
    if vm.state != "running":
        raise StateError(f"VM '{vm.name}' は稼働中ではありません（state={vm.state}）")

    extend_s = parse_duration(duration)
    machines_cfg = get_machines_config(registry)
    flavor = vm_effective_flavor(vm, machines_cfg.flavors)

    _, _, max_s = _resolve_duration_bounds(registry, node=vm.node, flavor=vm.flavor)
    now = clock.now()
    baseline = vm.expires_at if vm.expires_at is not None else now
    new_expires = baseline + timedelta(seconds=extend_s)
    if (new_expires - now).total_seconds() > max_s:
        raise ValidationError(
            f"延長後の残り時間が最大期限（{format_duration(max_s)}）を超えています"
        )

    if flavor is not None and vm.node is not None:
        all_live_vms = registry.list_vms()
        active_nodes = registry.list_nodes(states=frozenset({"active"}))
        running_vms = [v for v in all_live_vms if v.state == "running"]
        queued_vms = [
            v for v in all_live_vms if v.state in {"create_queued", "start_queued"}
        ]
        blocked = compute_blocked_gpu_pairs(
            queued_vms,
            active_nodes,
            running_vms,
            machines_cfg.flavors,
            host_reserved_ram_gb=cfg.host_reserved_ram_gb,
            settings=registry.list_settings(),
        )
        if is_node_blocked_for_flavor(vm.node, flavor, blocked):
            raise ConflictError("競合する予約待ちがあるため延長できません")

    updated = registry.update_vm(
        vm.id,
        expires_at=new_expires,
        expiring_notified=False,
    )
    await notifier.send(
        Notification(
            destination="channel:activity",
            kind="vm_extended",
            message=render_activity_vm_extended(
                updated.name, user.username, new_expires, env_tag=cfg.env_tag
            ),
        )
    )
    registry.record_event(
        at=now,
        kind="vm_extended",
        user_id=user.id,
        vm_id=updated.id,
        node=updated.node,
        payload={"new_expires_at": new_expires.isoformat()},
    )
    return ExtendVmResult(
        vm=updated,
        old_expires_at=vm.expires_at,
        new_expires_at=new_expires,
    )


async def clone_vm(
    actor: Actor,
    source_vm_name: str,
    new_name: str | None = None,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> CloneVmResult:
    """Clone a ``stopped`` VM's ``scsi0`` root disk on the same node."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/clone",
        config=cfg,
    )

    source = registry.get_vm_by_name(source_vm_name.strip())
    if source is None or source.state == "destroyed":
        raise NotFoundError(f"VM '{source_vm_name}' が見つかりません")
    if source.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM は複製できません")
    if source.state != "stopped":
        raise StateError(
            f"複製（/clone）は停止中（stopped）の VM のみ実行できます（state={source.state}）"
        )
    if source.node is None or source.vmid is None:
        raise StateError(f"VM '{source.name}' の元ノード情報が不正です")

    node = registry.get_node(source.node)
    if node is None or node.state in {"retiring", "retired"}:
        raise StateError(
            f"ノード '{source.node}' は取り外し中または無効のため複製できません"
        )

    live_user_vms = registry.list_vms(user_id=user.id)
    max_vms = max_vms_per_user(registry)
    if len(live_user_vms) >= max_vms:
        raise ValidationError(f"保有可能な VM の上限（{max_vms} 台）に達しています")

    existing_names = {v.name for v in registry.list_vms()}
    cloned_name = normalize_vm_name(user.username, new_name, existing_names)
    if cloned_name in existing_names:
        raise ConflictError(f"VM 名 '{cloned_name}' はすでに使用されています")

    new_ip = allocate_vm_ip(
        registry.list_live_vm_ips(),
        range_start=cfg.vm_ip_range_start,
        range_end=cfg.vm_ip_range_end,
    )
    new_vmid = allocate_vmid(registry.list_live_vmids(node.name))
    ssh_keys = [k.key for k in registry.list_ssh_keys(user.id)]
    firewall_rules = build_vm_firewall_rules(cfg)
    ip_cidr = f"{new_ip}/{_ip_prefix_len(cfg.vm_subnet_cidr)}"

    try:
        await hypervisor.clone_vm(
            node,
            source_vmid=source.vmid,
            new_vmid=new_vmid,
            new_name=cloned_name,
            ip_cidr=ip_cidr,
            gateway=cfg.gateway_ip,
            username=user.username,
            ssh_keys=ssh_keys,
            extra_pools=node.extra_pools,
            firewall_rules=firewall_rules,
        )

        now = clock.now()
        cloned_vm = registry.create_vm(
            name=cloned_name,
            user_id=user.id,
            node=node.name,
            vmid=new_vmid,
            ip=new_ip,
            flavor=source.flavor,
            image=source.image,
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=source.requested_duration_s,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=now,
            needs_identity_regen=True,
            vcpus=source.vcpus,
            ram_gb=source.ram_gb,
        )
    except Exception:
        try:
            await hypervisor.destroy_vm(node, vmid=new_vmid)
        except Exception:
            pass
        raise
    registry.record_event(
        at=now,
        kind="vm_cloned",
        user_id=user.id,
        vm_id=cloned_vm.id,
        node=node.name,
        payload={"source_vm": source.name, "ip": cloned_vm.ip},
    )
    return CloneVmResult(source_vm=source, cloned_vm=cloned_vm)


async def rename_vm(
    actor: Actor,
    vm_name: str,
    new_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    metrics: MetricsClient,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> RenameVmResult:
    """Rename a live VM owned by ``actor`` in Proxmox (if materialized) and registry."""
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/rename",
        config=config,
    )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if vm.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM の名称は変更できません")

    if not new_name.strip():
        raise ValidationError("新しい VM 名を指定してください")

    existing_names = {v.name for v in registry.list_vms()}
    normalized_name = normalize_vm_name(user.username, new_name, existing_names)
    if normalized_name == vm.name:
        raise ValidationError(f"新しい VM 名が現在の名前 '{vm.name}' と同じです")
    if normalized_name in existing_names:
        raise ConflictError(f"VM 名 '{normalized_name}' はすでに使用されています")

    old_name = vm.name
    node: Node | None = None
    if vm.state != "create_queued":
        if vm.node is None or vm.vmid is None:
            raise StateError(f"VM '{vm.name}' の配置ノードが未設定です")
        node = registry.get_node(vm.node)
        if node is None:
            raise StateError(f"ノード '{vm.node}' が見つかりません")
        await hypervisor.rename_vm(node, vmid=vm.vmid, new_name=normalized_name)

    try:
        updated = registry.update_vm(vm.id, name=normalized_name)
    except Exception:
        if node is not None and vm.vmid is not None:
            try:
                await hypervisor.rename_vm(node, vmid=vm.vmid, new_name=old_name)
            except Exception:
                pass
        raise

    registry.record_event(
        at=clock.now(),
        kind="vm_renamed",
        user_id=user.id,
        vm_id=updated.id,
        node=updated.node,
        payload={"old_name": old_name, "new_name": updated.name},
    )

    if updated.state == "running":
        await sync_prometheus_targets(registry, metrics)

    return RenameVmResult(vm=updated, old_name=old_name, new_name=updated.name)


async def destroy_vm(
    actor: Actor,
    vm_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    smb: SmbGateway,
    tailscale: TailscaleClient,
    metrics: MetricsClient,
    notifier: Notifier,
    clock: Clock,
    config: CoreConfig | None = None,
) -> DestroyVmResult:
    """Destroy a VM and all local disks, release IP, and dispatch freed queue."""
    cfg = effective_config(config)
    if actor.has_admin_role:
        actor_user = require_admin_actor(actor, registry)
    else:
        actor_user = await require_actor_user(
            actor,
            registry,
            tailscale=tailscale,
            notifier=notifier,
            command="/destroy",
            config=cfg,
        )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if not actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
        raise PermissionDeniedError("他の利用者の VM は破棄できません")

    owner = registry.get_user_by_id(vm.user_id)
    owner_name = owner.username if owner else str(vm.user_id)
    prev_state = vm.state
    now = clock.now()

    if prev_state == "create_queued":
        updated = registry.update_vm(
            vm.id,
            state="destroyed",
            destroyed_at=now,
            queued_at=None,
        )
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_destroyed",
                message=render_activity_vm_destroyed(
                    updated.name, owner_name, env_tag=cfg.env_tag
                ),
            )
        )
        if actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
            await notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="admin_vm_destroyed",
                    message=render_admin_vm_destroyed_by_admin(
                        updated.name,
                        owner_name,
                        actor_display_name(actor, actor_user),
                        env_tag=cfg.env_tag,
                    ),
                )
            )
        registry.record_event(
            at=now,
            kind="vm_destroyed",
            user_id=actor_user.id if actor_user else None,
            vm_id=updated.id,
            payload={"previous_state": prev_state, "ip": vm.ip},
        )
        return DestroyVmResult(
            vm=updated,
            previous_state=prev_state,
            ip_released=vm.ip,
        )

    if prev_state == "running":
        await rebuild_tailscale_acl(
            registry, tailscale, cfg, exclude_vm_ids=frozenset({vm.id})
        )
        await sync_prometheus_targets(
            registry, metrics, exclude_vm_ids=frozenset({vm.id})
        )
        await sync_user_vm_firewalls(
            registry,
            hypervisor,
            cfg,
            user_ids=frozenset({vm.user_id}),
            exclude_vm_ids=frozenset({vm.id}),
        )

    node = registry.get_node(vm.node) if vm.node else None
    if node is not None and vm.vmid is not None:
        await hypervisor.destroy_vm(node, vmid=vm.vmid)

    updated = registry.update_vm(
        vm.id,
        state="destroyed",
        destroyed_at=now,
        assigned_gpus=None,
        queued_at=None,
        started_at=None,
        expires_at=None,
    )
    clear_vm_power_limit_state(registry, updated.id)
    clear_vm_auto_restart_state(registry, updated.id)
    clear_vm_firewall_state(registry, updated.id)

    dispatched: list[Vm] = []
    if prev_state == "running":
        await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_destroyed",
                message=render_activity_vm_destroyed(
                    updated.name, owner_name, env_tag=cfg.env_tag
                ),
            )
        )
        dispatched = await dispatch_queue(
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg,
        )

    if actor.has_admin_role and (actor_user is None or actor_user.id != vm.user_id):
        await notifier.send(
            Notification(
                destination="channel:admin",
                kind="admin_vm_destroyed",
                message=render_admin_vm_destroyed_by_admin(
                    updated.name,
                    owner_name,
                    actor_display_name(actor, actor_user),
                    env_tag=cfg.env_tag,
                ),
            )
        )

    registry.record_event(
        at=now,
        kind="vm_destroyed",
        user_id=actor_user.id if actor_user else None,
        vm_id=updated.id,
        node=vm.node,
        payload={"previous_state": prev_state, "ip": vm.ip},
    )
    return DestroyVmResult(
        vm=updated,
        previous_state=prev_state,
        ip_released=vm.ip,
        dispatched=tuple(dispatched),
    )


async def desktop_control(
    actor: Actor,
    vm_name: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    notifier: Notifier,
    tailscale: TailscaleClient | None = None,
    config: CoreConfig | None = None,
) -> DesktopInfoResult:
    """Re-issue and DM fresh RDP/Sunshine credentials for a running ``desktop`` VM."""
    cfg = effective_config(config)
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/desktop",
        config=cfg,
    )

    vm = registry.get_vm_by_name(vm_name.strip())
    if vm is None or vm.state == "destroyed":
        raise NotFoundError(f"VM '{vm_name}' が見つかりません")
    if vm.user_id != user.id:
        raise PermissionDeniedError("他の利用者の VM のデスクトップは操作できません")
    if vm.image != "desktop":
        raise ValidationError(
            f"VM '{vm.name}' は `desktop` イメージではありません（image={vm.image}）"
        )
    if vm.state != "running":
        raise StateError(f"VM '{vm.name}' は稼働中ではありません（state={vm.state}）")
    if vm.node is None or vm.vmid is None:
        raise StateError(f"VM '{vm.name}' の配置ノードが未設定です")

    node = registry.get_node(vm.node)
    if node is None:
        raise StateError(f"ノード '{vm.node}' が見つかりません")

    display_gpu_index: int | None = None
    if node.inventory is not None and vm.assigned_gpus:
        gpu_by_id = {g.gpu_id: g for g in node.inventory.gpus}
        assigned_infos = [
            gpu_by_id[gid] for gid in vm.assigned_gpus if gid in gpu_by_id
        ]
        if len(assigned_infos) == len(vm.assigned_gpus):
            display_gpu_index = plan_vm_passthrough_gpus(
                node, assigned_infos, vm.image
            ).display_gpu_index

    creds = await hypervisor.setup_desktop(
        node,
        vmid=vm.vmid,
        username=user.username,
        display_gpu_index=display_gpu_index,
        reset_password=True,
    )
    dm_ok = await send_interactive_dm(
        notifier,
        user,
        "desktop_credentials",
        render_desktop_credentials_dm(vm.name, creds, env_tag=cfg.env_tag),
    )
    return DesktopInfoResult(
        vm=vm,
        credentials=creds,
        dm_blocked=not dm_ok,
    )
