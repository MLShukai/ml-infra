"""Slash command definitions and autocomplete handlers for ``ml-gate``."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

import discord
from discord import app_commands

from mlgate_adapters.discord.error_alert import notify_user_command_error
from mlgate_adapters.discord.modals import RegisterModal
from mlgate_adapters.discord.translator import (
    actor_from_interaction,
    send_interaction_message,
)
from mlgate_adapters.discord.views import ConfirmView, StatusRefreshView
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.errors import (
    ConflictError,
    ExternalServiceError,
    MlgateError,
    NotFoundError,
    PermissionDeniedError,
    StateError,
    ValidationError,
)
from mlgate_core.machines import resolve_effective_flavor
from mlgate_core.render import (
    format_node_display_label,
    render_add_keys_reply,
    render_change_vm_reply,
    render_clone_vm_reply,
    render_config_list_reply,
    render_config_reset_reply,
    render_config_set_reply,
    render_confirm_prompt,
    render_delete_user_reply,
    render_desktop_reply,
    render_destroy_vm_reply,
    render_error,
    render_extend_vm_reply,
    render_list_keys_reply,
    render_maintenance_reply,
    render_reboot_node_reply,
    render_remove_key_reply,
    render_rename_vm_reply,
    render_request_vm_reply,
    render_restart_vm_reply,
    render_restore_user_reply,
    render_shutdown_vm_reply,
    render_start_vm_reply,
    render_status_detail,
    render_status_list,
)
from mlgate_core.scheduler import (
    node_can_ever_host_flavor,
    node_within_resource_limits,
)
from mlgate_core.types import DiscordMessage, Node, VmState
from mlgate_core.usecases._common import (
    get_machines_config,
    require_actor_user,
    require_admin_actor,
)
from mlgate_core.usecases.config_ops import list_config, reset_config, set_config
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.nodes import (
    REBOOTABLE_NODE_STATES,
    maintenance_control,
    reboot_node,
)
from mlgate_core.usecases.status import get_status_detail, get_status_list
from mlgate_core.usecases.users import delete_user, restore_user
from mlgate_core.usecases.vms import (
    change_vm,
    clone_vm,
    desktop_control,
    destroy_vm,
    extend_vm,
    rename_vm,
    request_vm,
    restart_vm,
    shutdown_vm,
    start_vm,
)
from mlgate_core.validation import CONFIG_SPECS

__all__ = ["register_commands"]

_LOGGER = logging.getLogger(__name__)
_MAX_AUTOCOMPLETE = 25


async def _run_ephemeral(
    interaction: discord.Interaction,
    runtime: RuntimeContainer,
    action: Callable[[], Awaitable[DiscordMessage]],
    *,
    command: str | None = None,
    locked: bool = False,
    view_for_message: Callable[[DiscordMessage], discord.ui.View] | None = None,
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    try:
        if locked:
            async with runtime.mutation_lock:
                msg = await action()
        else:
            msg = await action()
    except MlgateError as exc:
        if isinstance(exc, ExternalServiceError):
            _LOGGER.warning(
                "External service error in %s: %s", command or "command", exc
            )
        try:
            await send_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
            )
        finally:
            await notify_user_command_error(runtime, interaction, exc, command=command)
        return
    except Exception as exc:
        _LOGGER.exception("Discord command handler failed")
        try:
            await send_interaction_message(
                interaction,
                render_error(
                    f"コマンド処理中にエラーが発生しました: {exc}",
                    env_tag=runtime.settings.env_tag,
                ),
            )
        finally:
            await notify_user_command_error(runtime, interaction, exc, command=command)
        return

    view = view_for_message(msg) if view_for_message is not None else None
    await send_interaction_message(interaction, msg, view=view)


def _match_choices(
    values: Sequence[str], current: str
) -> list[app_commands.Choice[str]]:
    needle = current.strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for value in values:
        if needle and needle not in value.lower():
            continue
        truncated = value[:100]
        choices.append(app_commands.Choice(name=truncated, value=truncated))
        if len(choices) >= _MAX_AUTOCOMPLETE:
            break
    return choices


def _match_labeled_choices(
    items: Sequence[tuple[str, str, str]], current: str
) -> list[app_commands.Choice[str]]:
    needle = current.strip().lower()
    choices: list[app_commands.Choice[str]] = []
    for label, value, search_text in items:
        if needle and needle not in search_text.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=value[:100]))
        if len(choices) >= _MAX_AUTOCOMPLETE:
            break
    return choices


def _node_search_item(node: Node) -> tuple[str, str, str]:
    label = format_node_display_label(node)
    raw_cpu = node.inventory.cpu_model if node.inventory is not None else None
    search_parts = [node.name, label]
    if raw_cpu:
        search_parts.append(raw_cpu)
    return (label, node.name, " ".join(search_parts))


def _node_choices(
    nodes: Sequence[Node], current: str
) -> list[app_commands.Choice[str]]:
    ordered = sorted(nodes, key=lambda n: n.name)
    items = [_node_search_item(n) for n in ordered]
    return _match_labeled_choices(items, current)


def _flavor_choices(
    runtime: RuntimeContainer,
    current: str,
    *,
    node_name: str | None = None,
    require_gpu: bool = False,
) -> list[app_commands.Choice[str]]:
    machines_cfg = get_machines_config(runtime.registry)
    node = runtime.registry.get_node(node_name) if node_name else None
    values: list[str] = []
    for fname in sorted(machines_cfg.flavors):
        fdef = machines_cfg.flavors[fname]
        if require_gpu and not fdef.gpus:
            continue
        if node is not None:
            if node.allow_flavors and fname not in node.allow_flavors:
                continue
            if not node_can_ever_host_flavor(
                node,
                fdef,
                host_reserved_ram_gb=runtime.core_config.host_reserved_ram_gb,
            ):
                continue
        values.append(fname)
    return _match_choices(values, current)


def _flavor_choices_for_vm_namespace(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    raw_vm = getattr(interaction.namespace, "vm", None)
    node_name: str | None = None
    require_gpu = False
    if isinstance(raw_vm, str) and raw_vm.strip():
        vm_rec = runtime.registry.get_vm_by_name(raw_vm.strip())
        if vm_rec is not None:
            node_name = vm_rec.node or vm_rec.requested_node
            require_gpu = vm_rec.image == "desktop"
    return _flavor_choices(
        runtime, current, node_name=node_name, require_gpu=require_gpu
    )


def _vm_choices(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    current: str,
    *,
    states: frozenset[VmState],
    allow_admin_all: bool = False,
    desktop_only: bool = False,
) -> list[app_commands.Choice[str]]:
    actor = actor_from_interaction(interaction, runtime.settings)
    if not actor.has_user_role and not actor.has_admin_role:
        return []
    if allow_admin_all and actor.has_admin_role:
        vms = runtime.registry.list_vms(states=states)
    else:
        user = runtime.registry.get_user_by_discord_id(actor.discord_id)
        if user is None or user.deleted or user.delete_at is not None:
            return []
        vms = runtime.registry.list_vms(user_id=user.id, states=states)

    values = [vm.name for vm in vms if not (desktop_only and vm.image != "desktop")]
    return _match_choices(values, current)


def _scope_choices(
    runtime: RuntimeContainer, current: str, *, key_name: str | None = None
) -> list[app_commands.Choice[str]]:
    spec = CONFIG_SPECS.get(key_name) if key_name else None
    allowed = (
        spec.allowed_scopes
        if spec is not None
        else frozenset({"global", "flavor", "node"})
    )
    values: list[str] = []
    if "global" in allowed:
        values.append("*")
    machines_cfg = get_machines_config(runtime.registry)
    if "flavor" in allowed:
        values.extend(f"flavor:{fname}" for fname in sorted(machines_cfg.flavors))
    if "node" in allowed:
        node_names = sorted(
            set(machines_cfg.nodes) | {n.name for n in runtime.registry.list_nodes()}
        )
        values.extend(f"node:{nname}" for nname in node_names)
    return _match_choices(values, current)


def register_commands(
    tree: app_commands.CommandTree,
    runtime: RuntimeContainer,
) -> None:
    """Register all v2 slash commands and autocomplete handlers on ``tree``."""

    # ------------------------------------------------------------------
    # /register
    # ------------------------------------------------------------------

    @tree.command(
        name="register",
        description="ML クラスタの利用者登録・Tailscale アカウント更新を行います",
    )
    async def cmd_register(interaction: discord.Interaction) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_user_role and not actor.has_admin_role:
            exc = PermissionDeniedError("権限がありません（ml-user ロールが必要です）")
            await send_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
            )
            await notify_user_command_error(
                runtime, interaction, exc, command="/register"
            )
            return
        existing = runtime.registry.get_user_by_discord_id(actor.discord_id)
        if (
            existing is not None
            and not existing.deleted
            and existing.delete_at is not None
        ):
            exc = PermissionDeniedError("現在アカウント削除予定のため操作できません")
            await send_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
            )
            await notify_user_command_error(
                runtime, interaction, exc, command="/register"
            )
            return
        default_username = (
            existing.username if existing is not None and not existing.deleted else None
        )
        default_email = (
            existing.ts_email if existing is not None and not existing.deleted else None
        )
        modal = RegisterModal(
            runtime,
            default_username=default_username,
            default_ts_email=default_email,
        )
        await interaction.response.send_modal(modal)

    # ------------------------------------------------------------------
    # /key add | remove | list
    # ------------------------------------------------------------------

    key_group = app_commands.Group(name="key", description="SSH 公開鍵の管理を行います")

    @key_group.command(
        name="add", description="SSH 公開鍵を追加し、保有中の全 VM に反映します"
    )
    @app_commands.describe(key="SSH 公開鍵（1行または改行区切り）")
    async def cmd_key_add(interaction: discord.Interaction, key: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await add_keys(
                actor,
                key,
                registry=runtime.registry,
                key_inspector=runtime.key_inspector,
                hypervisor=runtime.hypervisor,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_add_keys_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/key add", locked=True
        )

    @key_group.command(
        name="remove", description="SSH 公開鍵を削除します（最後の1本は削除不可）"
    )
    @app_commands.describe(fingerprint_or_id="削除する鍵の指紋（SHA256:...）または ID")
    async def cmd_key_remove(
        interaction: discord.Interaction, fingerprint_or_id: str
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await remove_key(
                actor,
                fingerprint_or_id,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_remove_key_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/key remove", locked=True
        )

    @cmd_key_remove.autocomplete("fingerprint_or_id")
    async def ac_key_remove(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        user = runtime.registry.get_user_by_discord_id(actor.discord_id)
        if user is None or user.deleted:
            return []
        keys = runtime.registry.list_ssh_keys(user.id)
        return _match_choices([k.fingerprint for k in keys], current)

    @key_group.command(name="list", description="登録済みの SSH 公開鍵を一覧表示します")
    async def cmd_key_list(interaction: discord.Interaction) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await list_keys(
                actor,
                registry=runtime.registry,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_list_keys_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/key list", locked=False
        )

    tree.add_command(key_group)

    # ------------------------------------------------------------------
    # /request
    # ------------------------------------------------------------------

    @tree.command(
        name="request",
        description="新しい GPU / CPU-only VM を作成・起動（または予約）します",
    )
    @app_commands.describe(
        flavor="使用する Flavor 名（CPU のみの場合は cpu-4 / cpu-8 等）",
        duration="利用期限（例: 12h, 2d, 1w。省略時は既定値）",
        image="VM イメージ種別（default / desktop。GPU なしは default のみ）",
        name="任意の VM 識別名（省略時は連番）",
        vcpus="カスタム vCPU 数（省略時は既定値。上限は /status・/status config で確認）",
        ram_gb="カスタムメモリ容量 GB（省略時は既定値。上限は /status・/status config で確認）",
        node="配置先ノードを指定（省略時は空きノードを自動選択）",
    )
    async def cmd_request(
        interaction: discord.Interaction,
        flavor: str,
        duration: str | None = None,
        image: Literal["default", "desktop"] = "default",
        name: str | None = None,
        vcpus: app_commands.Range[int, 1, 512] | None = None,
        ram_gb: app_commands.Range[int, 1, 4096] | None = None,
        node: str | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await request_vm(
                actor,
                flavor,
                duration,
                image,
                name,
                vcpus=vcpus,
                ram_gb=ram_gb,
                node_name=node,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_request_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/request", locked=True
        )

    @cmd_request.autocomplete("flavor")
    async def ac_request_flavor(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        _ = interaction
        return _flavor_choices(runtime, current)

    @cmd_request.autocomplete("node")
    async def ac_request_node(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        candidates = [
            n
            for n in runtime.registry.list_nodes(states=frozenset({"active"}))
            if not n.maintenance
        ]
        raw_flavor = getattr(interaction.namespace, "flavor", None)
        if isinstance(raw_flavor, str) and raw_flavor.strip():
            machines_cfg = get_machines_config(runtime.registry)
            base_flavor = machines_cfg.flavors.get(raw_flavor.strip())
            if base_flavor is not None:
                raw_vcpus = getattr(interaction.namespace, "vcpus", None)
                raw_ram_gb = getattr(interaction.namespace, "ram_gb", None)
                eff_vcpus = (
                    raw_vcpus
                    if isinstance(raw_vcpus, int)
                    and not isinstance(raw_vcpus, bool)
                    and raw_vcpus >= 1
                    else None
                )
                eff_ram_gb = (
                    raw_ram_gb
                    if isinstance(raw_ram_gb, int)
                    and not isinstance(raw_ram_gb, bool)
                    and raw_ram_gb >= 1
                    else None
                )
                eff_flavor = resolve_effective_flavor(
                    base_flavor, vcpus=eff_vcpus, ram_gb=eff_ram_gb
                )
                settings = runtime.registry.list_settings()
                candidates = [
                    n
                    for n in candidates
                    if node_can_ever_host_flavor(
                        n,
                        eff_flavor,
                        host_reserved_ram_gb=runtime.core_config.host_reserved_ram_gb,
                    )
                    and node_within_resource_limits(
                        settings, node=n.name, flavor=eff_flavor
                    )
                ]
        return _node_choices(candidates, current)

    # ------------------------------------------------------------------
    # /shutdown
    # ------------------------------------------------------------------

    @tree.command(
        name="shutdown",
        description="稼働中 VM を停止して GPU を解放（または起動予約を取消）します",
    )
    @app_commands.describe(vm="停止する VM 名")
    async def cmd_shutdown(interaction: discord.Interaction, vm: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await shutdown_vm(
                actor,
                vm,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_shutdown_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/shutdown", locked=True
        )

    @cmd_shutdown.autocomplete("vm")
    async def ac_shutdown_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"running", "start_queued"}),
            allow_admin_all=True,
        )

    # ------------------------------------------------------------------
    # /start
    # ------------------------------------------------------------------

    @tree.command(
        name="start",
        description="停止中（stopped）の VM を再起動（または起動予約）します",
    )
    @app_commands.describe(
        vm="起動する VM 名",
        duration="利用期限（例: 12h, 2d。省略時は前回値）",
        flavor="変更する Flavor（同一ノードで許可・収容可能な場合のみ）",
        vcpus="カスタム vCPU 数（省略時は前回値。上限は /status <node>・/status config で確認）",
        ram_gb="カスタムメモリ容量 GB（省略時は前回値。上限は /status <node>・/status config で確認）",
    )
    async def cmd_start(
        interaction: discord.Interaction,
        vm: str,
        duration: str | None = None,
        flavor: str | None = None,
        vcpus: app_commands.Range[int, 1, 512] | None = None,
        ram_gb: app_commands.Range[int, 1, 4096] | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await start_vm(
                actor,
                vm,
                duration,
                flavor,
                vcpus=vcpus,
                ram_gb=ram_gb,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_start_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/start", locked=True
        )

    @cmd_start.autocomplete("vm")
    async def ac_start_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(runtime, interaction, current, states=frozenset({"stopped"}))

    @cmd_start.autocomplete("flavor")
    async def ac_start_flavor(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _flavor_choices_for_vm_namespace(runtime, interaction, current)

    # ------------------------------------------------------------------
    # /change
    # ------------------------------------------------------------------

    @tree.command(
        name="change",
        description="VM の Flavor や vCPU / メモリ割り当てを変更します（稼働中は再起動して反映）",
    )
    @app_commands.describe(
        vm="割り当てを変更する VM 名",
        flavor="新しい Flavor 名（省略時は現在の Flavor を維持）",
        vcpus="カスタム vCPU 数（flavor 指定で省略時は既定へ。上限は /status・/status config で確認）",
        ram_gb="カスタムメモリ容量 GB（flavor 指定で省略時は既定へ。上限は /status・/status config で確認）",
    )
    async def cmd_change(
        interaction: discord.Interaction,
        vm: str,
        flavor: str | None = None,
        vcpus: app_commands.Range[int, 1, 512] | None = None,
        ram_gb: app_commands.Range[int, 1, 4096] | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await change_vm(
                actor,
                vm,
                flavor_name=flavor,
                vcpus=vcpus,
                ram_gb=ram_gb,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_change_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/change", locked=True
        )

    @cmd_change.autocomplete("vm")
    async def ac_change_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"create_queued", "running", "stopped", "start_queued"}),
        )

    @cmd_change.autocomplete("flavor")
    async def ac_change_flavor(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _flavor_choices_for_vm_namespace(runtime, interaction, current)

    # ------------------------------------------------------------------
    # /restart
    # ------------------------------------------------------------------

    @tree.command(
        name="restart",
        description="稼働中 VM を GPU・期限を保持したまま Proxmox 側から再起動します",
    )
    @app_commands.describe(vm="再起動する VM 名")
    async def cmd_restart(interaction: discord.Interaction, vm: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await restart_vm(
                actor,
                vm,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_restart_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/restart", locked=True
        )

    @cmd_restart.autocomplete("vm")
    async def ac_restart_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"running"}),
            allow_admin_all=True,
        )

    # ------------------------------------------------------------------
    # /extend
    # ------------------------------------------------------------------

    @tree.command(name="extend", description="稼働中 VM の利用期限を延長します")
    @app_commands.describe(
        vm="延長する VM 名",
        duration="延長する期間（例: 6h, 1d）",
    )
    async def cmd_extend(
        interaction: discord.Interaction, vm: str, duration: str
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await extend_vm(
                actor,
                vm,
                duration,
                registry=runtime.registry,
                notifier=runtime.notifier,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                config=runtime.core_config,
            )
            return render_extend_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/extend", locked=True
        )

    @cmd_extend.autocomplete("vm")
    async def ac_extend_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(runtime, interaction, current, states=frozenset({"running"}))

    # ------------------------------------------------------------------
    # /clone
    # ------------------------------------------------------------------

    @tree.command(
        name="clone", description="停止中（stopped）の VM を同一ノード上で複製します"
    )
    @app_commands.describe(
        source_vm="複製元の VM 名（stopped 状態のみ）",
        new_name="新しい VM 識別名（省略時は連番）",
    )
    async def cmd_clone(
        interaction: discord.Interaction,
        source_vm: str,
        new_name: str | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await clone_vm(
                actor,
                source_vm,
                new_name,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_clone_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/clone", locked=True
        )

    @cmd_clone.autocomplete("source_vm")
    async def ac_clone_source(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(runtime, interaction, current, states=frozenset({"stopped"}))

    # ------------------------------------------------------------------
    # /rename
    # ------------------------------------------------------------------

    @tree.command(name="rename", description="自分の VM の名称を変更します")
    @app_commands.describe(
        vm="名称を変更する VM 名",
        new_name="新しい VM 識別名（<ユーザー名>- が自動付与されます）",
    )
    async def cmd_rename(
        interaction: discord.Interaction, vm: str, new_name: str
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await rename_vm(
                actor,
                vm,
                new_name,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                metrics=runtime.metrics,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_rename_vm_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/rename", locked=True
        )

    @cmd_rename.autocomplete("vm")
    async def ac_rename_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"create_queued", "running", "stopped", "start_queued"}),
        )

    # ------------------------------------------------------------------
    # /destroy (60s ConfirmView)
    # ------------------------------------------------------------------

    @tree.command(
        name="destroy",
        description="VM と全ローカルディスクを完全に破棄します（確認あり）",
    )
    @app_commands.describe(vm="破棄する VM 名")
    async def cmd_destroy(interaction: discord.Interaction, vm: str) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        actor = actor_from_interaction(interaction, runtime.settings)
        try:
            actor_user = (
                require_admin_actor(actor, runtime.registry)
                if actor.has_admin_role
                else await require_actor_user(
                    actor,
                    runtime.registry,
                    tailscale=runtime.tailscale,
                    notifier=runtime.notifier,
                    command="/destroy",
                    config=runtime.core_config,
                )
            )
            target_vm = runtime.registry.get_vm_by_name(vm.strip())
            if target_vm is None or target_vm.state == "destroyed":
                raise NotFoundError(f"VM '{vm}' が見つかりません")
            if not actor.has_admin_role and (
                actor_user is None or actor_user.id != target_vm.user_id
            ):
                raise PermissionDeniedError("他の利用者の VM は破棄できません")
        except MlgateError as exc:
            try:
                await send_interaction_message(
                    interaction,
                    render_error(str(exc), env_tag=runtime.settings.env_tag),
                )
            finally:
                await notify_user_command_error(
                    runtime,
                    interaction,
                    exc,
                    command="/destroy",
                    arguments={"vm": vm},
                )
            return

        async def _confirm_destroy() -> DiscordMessage:
            res = await destroy_vm(
                actor,
                target_vm.name,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_destroy_vm_reply(res, env_tag=runtime.settings.env_tag)

        confirm_id = f"confirm:destroy:{target_vm.name}"
        cancel_id = f"cancel:destroy:{target_vm.name}"
        if target_vm.node:
            node_text = target_vm.node
        elif target_vm.requested_node:
            node_text = f"{target_vm.requested_node} 指定（未配置）"
        else:
            node_text = "未配置"
        prompt_msg = render_confirm_prompt(
            title=f"VM `{target_vm.name}` を破棄しますか？",
            description=(
                f"ノード: `{node_text}` / IP: `{target_vm.ip}` / 状態: `{target_vm.state}`\n"
                "ローカルディスク（`/`・`~/fast`・`~/hdd`）はすべて完全に消去されます"
                "（`~/nas` と `~/datasets` は残ります）。\n"
                "60 秒以内に選択してください。"
            ),
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            env_tag=runtime.settings.env_tag,
        )
        view = ConfirmView(
            author_id=interaction.user.id,
            on_confirm=_confirm_destroy,
            mutation_lock=runtime.mutation_lock,
            env_tag=runtime.settings.env_tag,
            timeout=60.0,
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            runtime=runtime,
            command="/destroy",
            arguments={"vm": target_vm.name},
        )
        await send_interaction_message(interaction, prompt_msg, view=view)
        try:
            orig = await interaction.original_response()
            view.bind_message(orig)
        except (discord.HTTPException, AttributeError, NotImplementedError):
            pass

    @cmd_destroy.autocomplete("vm")
    async def ac_destroy_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"create_queued", "running", "stopped", "start_queued"}),
            allow_admin_all=True,
        )

    # ------------------------------------------------------------------
    # /desktop
    # ------------------------------------------------------------------

    @tree.command(
        name="desktop",
        description="desktop VM の RDP/Sunshine パスワードを再発行します",
    )
    @app_commands.describe(vm="対象の稼働中 desktop VM 名")
    async def cmd_desktop(interaction: discord.Interaction, vm: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await desktop_control(
                actor,
                vm,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                notifier=runtime.notifier,
                tailscale=runtime.tailscale,
                config=runtime.core_config,
            )
            return render_desktop_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/desktop", locked=True
        )

    @cmd_desktop.autocomplete("vm")
    async def ac_desktop_vm(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _vm_choices(
            runtime,
            interaction,
            current,
            states=frozenset({"running"}),
            desktop_only=True,
        )

    # ------------------------------------------------------------------
    # /status
    # ------------------------------------------------------------------

    @tree.command(
        name="status",
        description="クラスタ稼働状況・自分の VM/容量・現在設定・ノード詳細を表示します",
    )
    @app_commands.describe(
        target="省略で全体一覧、'mine' で自分の VM/容量、'config' で現在設定、'users' で全ユーザー一覧(管理者)、またはノード名"
    )
    async def cmd_status(
        interaction: discord.Interaction, target: str | None = None
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)
        cleaned = target.strip() if target else ""

        async def _action() -> DiscordMessage:
            lowered = cleaned.lower()
            if not cleaned or lowered in {"all", "mine", "users", "config"}:
                selector = lowered if lowered in {"mine", "users", "config"} else "all"
                res = await get_status_list(
                    actor,
                    selector,
                    registry=runtime.registry,
                    metrics=runtime.metrics,
                    clock=runtime.clock,
                    hypervisor=runtime.hypervisor,
                    tailscale=runtime.tailscale,
                    notifier=runtime.notifier,
                    config=runtime.core_config,
                )
                return render_status_list(res, env_tag=runtime.settings.env_tag)
            detail = await get_status_detail(
                actor,
                cleaned,
                registry=runtime.registry,
                metrics=runtime.metrics,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            return render_status_detail(detail, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction,
            runtime,
            _action,
            command="/status",
            locked=False,
            view_for_message=lambda msg: StatusRefreshView(runtime, msg),
        )

    @cmd_status.autocomplete("target")
    async def ac_status_target(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        items: list[tuple[str, str, str]] = [
            ("mine", "mine", "mine"),
            ("config", "config", "config"),
        ]
        if actor.has_admin_role:
            items.append(("users", "users", "users"))
        nodes = sorted(
            runtime.registry.list_nodes(states=frozenset({"active", "retiring"})),
            key=lambda n: n.name,
        )
        items.extend(_node_search_item(n) for n in nodes)
        return _match_labeled_choices(items, current)

    # ------------------------------------------------------------------
    # /delete (Admin, 60s ConfirmView)
    # ------------------------------------------------------------------

    @tree.command(
        name="delete",
        description="利用者の削除予定を登録します（管理者のみ・確認あり）",
    )
    @app_commands.describe(
        user="削除対象の利用者名",
        days="削除までの猶予日数（省略時は設定値・既定 30 日）",
    )
    async def cmd_delete(
        interaction: discord.Interaction,
        user: str,
        days: int | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)
        try:
            require_admin_actor(actor, runtime.registry)
            target = runtime.registry.get_user_by_username(user.strip())
            if target is None or target.deleted:
                raise NotFoundError(f"利用者 '{user}' が見つかりません")
            if target.delete_at is not None:
                raise ConflictError(f"利用者 '{target.username}' はすでに削除予定です")
            if days is not None and days < 1:
                raise ValidationError("猶予日数は 1 以上を指定してください")
        except MlgateError as exc:
            await send_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
            )
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/delete",
                arguments={"user": user, "days": days},
            )
            return

        async def _confirm_delete() -> DiscordMessage:
            res = await delete_user(
                actor,
                target.username,
                days,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_delete_user_reply(res, env_tag=runtime.settings.env_tag)

        confirm_id = f"confirm:delete:{target.username}"
        cancel_id = f"cancel:delete:{target.username}"
        days_note = f"{days} 日後" if days is not None else "設定猶予日数後"
        prompt_msg = render_confirm_prompt(
            title=f"利用者 `{target.username}` を削除予定にしますか？",
            description=(
                f"実行すると稼働中 VM を即時停止し、予約を取り消し、SMB・Tailscale ACL を無効化します。\n"
                f"{days_note}に全 VM・SMB 個人領域・SSH 鍵が完全削除されます。\n"
                "60 秒以内に選択してください。"
            ),
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            env_tag=runtime.settings.env_tag,
        )
        view = ConfirmView(
            author_id=interaction.user.id,
            on_confirm=_confirm_delete,
            mutation_lock=runtime.mutation_lock,
            env_tag=runtime.settings.env_tag,
            timeout=60.0,
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            runtime=runtime,
            command="/delete",
            arguments={"user": target.username, "days": days},
        )
        await send_interaction_message(interaction, prompt_msg, view=view)
        try:
            orig = await interaction.original_response()
            view.bind_message(orig)
        except (discord.HTTPException, AttributeError, NotImplementedError):
            pass

    @cmd_delete.autocomplete("user")
    async def ac_delete_user(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        values = [
            u.username
            for u in runtime.registry.list_users(include_deleted=False)
            if u.delete_at is None
        ]
        return _match_choices(values, current)

    # ------------------------------------------------------------------
    # /restore (Admin)
    # ------------------------------------------------------------------

    @tree.command(
        name="restore", description="削除予定の利用者を復元します（管理者のみ）"
    )
    @app_commands.describe(user="復元対象の利用者名")
    async def cmd_restore(interaction: discord.Interaction, user: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await restore_user(
                actor,
                user,
                registry=runtime.registry,
                smb=runtime.smb,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_restore_user_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/restore", locked=True
        )

    @cmd_restore.autocomplete("user")
    async def ac_restore_user(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        values = [
            u.username
            for u in runtime.registry.list_users(include_deleted=False)
            if u.delete_at is not None
        ]
        return _match_choices(values, current)

    # ------------------------------------------------------------------
    # /maintenance (Admin)
    # ------------------------------------------------------------------

    @tree.command(
        name="maintenance",
        description="ノードのメンテナンスモードを切り替えます（管理者のみ）",
    )
    @app_commands.describe(node="対象ノード名", state="on または off")
    async def cmd_maintenance(
        interaction: discord.Interaction,
        node: str,
        state: Literal["on", "off"],
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)
        enabled = state == "on"

        async def _action() -> DiscordMessage:
            res = await maintenance_control(
                actor,
                node,
                enabled,
                registry=runtime.registry,
                metrics=runtime.metrics,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_maintenance_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/maintenance", locked=True
        )

    @cmd_maintenance.autocomplete("node")
    async def ac_maintenance_node(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        nodes = [n for n in runtime.registry.list_nodes() if n.state != "retired"]
        return _node_choices(nodes, current)

    # ------------------------------------------------------------------
    # /reboot (Admin, 60s ConfirmView)
    # ------------------------------------------------------------------

    @tree.command(
        name="reboot",
        description="物理 Proxmox VE ノードを再起動します（管理者のみ・確認あり）",
    )
    @app_commands.describe(node="再起動する対象ノード名")
    async def cmd_reboot(interaction: discord.Interaction, node: str) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)
        try:
            require_admin_actor(actor, runtime.registry)
            target_node = runtime.registry.get_node(node.strip())
            if target_node is None:
                raise NotFoundError(f"ノード '{node}' が見つかりません")
            if target_node.state not in REBOOTABLE_NODE_STATES:
                raise StateError(
                    f"ノード '{target_node.name}' は現在 '{target_node.state}' のため再起動できません"
                    "（active / retiring のみ実行可能）"
                )
        except MlgateError as exc:
            await send_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
            )
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/reboot",
                arguments={"node": node},
            )
            return

        running_vms = runtime.registry.list_vms(
            node=target_node.name, states=frozenset({"running"})
        )

        async def _confirm_reboot() -> DiscordMessage:
            res = await reboot_node(
                actor,
                target_node.name,
                registry=runtime.registry,
                hypervisor=runtime.hypervisor,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_reboot_node_reply(res, env_tag=runtime.settings.env_tag)

        confirm_id = f"confirm:reboot:{target_node.name}"
        cancel_id = f"cancel:reboot:{target_node.name}"
        mnt_label = "メンテナンス中" if target_node.maintenance else "通常稼働"
        if running_vms:
            vm_list = ", ".join(f"`{vm.name}`" for vm in running_vms)
            vm_note = (
                f"稼働中 VM ({len(running_vms)} 台): {vm_list}\n"
                "実行中プロセスは終了し、ノード復旧後に 1 分周期の定期処理で自動再起動されます"
                "（メンテナンス中は解除後）。"
            )
        else:
            vm_note = "稼働中 VM はありません。"
        prompt_msg = render_confirm_prompt(
            title=f"物理ノード `{target_node.name}` を再起動しますか？",
            description=(
                f"IP: `{target_node.ip}` / 状態: `{target_node.state}` ({mnt_label})\n"
                f"{vm_note}\n"
                "60 秒以内に選択してください。"
            ),
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            env_tag=runtime.settings.env_tag,
        )
        view = ConfirmView(
            author_id=interaction.user.id,
            on_confirm=_confirm_reboot,
            mutation_lock=runtime.mutation_lock,
            env_tag=runtime.settings.env_tag,
            timeout=60.0,
            confirm_custom_id=confirm_id,
            cancel_custom_id=cancel_id,
            runtime=runtime,
            command="/reboot",
            arguments={"node": target_node.name},
        )
        await send_interaction_message(interaction, prompt_msg, view=view)
        try:
            orig = await interaction.original_response()
            view.bind_message(orig)
        except (discord.HTTPException, AttributeError, NotImplementedError):
            pass

    @cmd_reboot.autocomplete("node")
    async def ac_reboot_node(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        nodes = runtime.registry.list_nodes(states=REBOOTABLE_NODE_STATES)
        return _node_choices(nodes, current)

    # ------------------------------------------------------------------
    # /config list | set | reset (Admin)
    # ------------------------------------------------------------------

    config_group = app_commands.Group(
        name="config", description="クラスタ設定値を管理します（管理者のみ）"
    )

    @config_group.command(name="list", description="現在の設定値一覧を表示します")
    @app_commands.describe(scope="対象スコープ（*, flavor:<name>, node:<name>）")
    async def cmd_config_list(
        interaction: discord.Interaction, scope: str | None = None
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await list_config(actor, scope, registry=runtime.registry)
            return render_config_list_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/config list", locked=False
        )

    @cmd_config_list.autocomplete("scope")
    async def ac_config_list_scope(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        return _scope_choices(runtime, current)

    @config_group.command(name="set", description="設定値を変更します")
    @app_commands.describe(
        key="設定キー",
        value="新しい値",
        scope="対象スコープ（省略時は '*'）",
    )
    async def cmd_config_set(
        interaction: discord.Interaction,
        key: str,
        value: str,
        scope: str | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await set_config(
                actor,
                key,
                value,
                scope,
                registry=runtime.registry,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_config_set_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/config set", locked=True
        )

    @cmd_config_set.autocomplete("key")
    async def ac_config_set_key(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        return _match_choices(list(CONFIG_SPECS), current)

    @cmd_config_set.autocomplete("scope")
    async def ac_config_set_scope(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        raw_key = getattr(interaction.namespace, "key", None)
        key_name = raw_key if isinstance(raw_key, str) else None
        return _scope_choices(runtime, current, key_name=key_name)

    @config_group.command(
        name="reset", description="設定値の上書きを解除して既定値に戻します"
    )
    @app_commands.describe(
        key="設定キー",
        scope="対象スコープ（省略時は '*'）",
    )
    async def cmd_config_reset(
        interaction: discord.Interaction,
        key: str,
        scope: str | None = None,
    ) -> None:
        actor = actor_from_interaction(interaction, runtime.settings)

        async def _action() -> DiscordMessage:
            res = await reset_config(
                actor,
                key,
                scope,
                registry=runtime.registry,
                notifier=runtime.notifier,
                clock=runtime.clock,
                config=runtime.core_config,
            )
            return render_config_reset_reply(res, env_tag=runtime.settings.env_tag)

        await _run_ephemeral(
            interaction, runtime, _action, command="/config reset", locked=True
        )

    @cmd_config_reset.autocomplete("key")
    async def ac_config_reset_key(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        return _match_choices(list(CONFIG_SPECS), current)

    @cmd_config_reset.autocomplete("scope")
    async def ac_config_reset_scope(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = actor_from_interaction(interaction, runtime.settings)
        if not actor.has_admin_role:
            return []
        raw_key = getattr(interaction.namespace, "key", None)
        key_name = raw_key if isinstance(raw_key, str) else None
        return _scope_choices(runtime, current, key_name=key_name)

    tree.add_command(config_group)
