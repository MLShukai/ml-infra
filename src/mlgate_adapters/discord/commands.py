"""Discord slash commands (``app_commands.CommandTree``) delegating to core use cases."""

from dataclasses import dataclass
from typing import Literal

import discord
from discord import app_commands

from mlgate_adapters.discord.modals import KeyAddModal, RegisterModal
from mlgate_adapters.discord.translator import (
    DiscordAppContext,
    build_actor_from_interaction,
    respond_with_message,
    to_discord_embeds,
)
from mlgate_adapters.discord.views import ConfirmView, StatusView
from mlgate_core.errors import MlgateError
from mlgate_core.render import (
    render_config_list_reply,
    render_config_reset_reply,
    render_config_set_reply,
    render_confirm_prompt,
    render_delete_user_reply,
    render_desktop_reply,
    render_error,
    render_list_keys_reply,
    render_maintenance_reply,
    render_package_add_reply,
    render_package_list_reply,
    render_package_remove_reply,
    render_package_request_reply,
    render_release_reply,
    render_remove_key_reply,
    render_request_reply,
    render_restore_user_reply,
    render_status_detail,
    render_status_list,
    render_wipe_reply,
)
from mlgate_core.types import Actor, DiscordMessage
from mlgate_core.usecases import (
    add_package,
    delete_user,
    desktop_control,
    get_status_detail,
    get_status_list,
    list_config,
    list_keys,
    list_packages,
    maintenance_control,
    release_machines,
    remove_key,
    remove_package,
    request_machines,
    request_package,
    reset_config,
    restore_user,
    set_config,
    wipe_machines,
)
from mlgate_core.validation import CONFIG_SPECS


def _require_any_role(actor: Actor, env_tag: str) -> DiscordMessage | None:
    if not actor.has_user_role and not actor.has_admin_role:
        return render_error(
            "権限がありません（ml-user ロールが必要です）",
            env_tag=env_tag,
        )
    return None


def _require_admin(actor: Actor, env_tag: str) -> DiscordMessage | None:
    if not actor.has_admin_role:
        return render_error(
            "このコマンドは管理者（ml-admin）のみ実行できます",
            env_tag=env_tag,
        )
    return None


async def _send_confirm_prompt(
    interaction: discord.Interaction,
    *,
    title: str,
    description: str,
    confirm_custom_id: str,
    cancel_custom_id: str,
    view: ConfirmView,
    env_tag: str,
) -> None:
    prompt_msg = render_confirm_prompt(
        title,
        description,
        confirm_custom_id,
        cancel_custom_id,
        env_tag=env_tag,
    )
    await interaction.response.send_message(
        content=prompt_msg.content if prompt_msg.content else None,
        embeds=to_discord_embeds(prompt_msg),
        ephemeral=True,
        view=view,
    )
    try:
        orig = await interaction.original_response()
        view.bind_message(orig)
    except (discord.HTTPException, AttributeError, NotImplementedError):
        return


def _machine_target_choices(
    context: DiscordAppContext, current: str, *, include_mine: bool = False
) -> list[app_commands.Choice[str]]:
    machines = context.registry.list_machines(states=frozenset({"active", "retiring"}))
    candidates: list[str] = ["all"]
    if include_mine:
        candidates.append("mine")
    candidates.extend(m.name for m in machines)
    seen_tags: set[str] = set()
    for m in machines:
        for tag in m.tags:
            if tag not in seen_tags:
                seen_tags.add(tag)
                candidates.append(f"tag:{tag}")
    lowered = current.strip().lower()
    matched = [c for c in candidates if lowered in c.lower()]
    return [app_commands.Choice(name=c, value=c) for c in matched[:25]]


def _config_key_choices(current: str) -> list[app_commands.Choice[str]]:
    lowered = current.strip().lower()
    matched = [k for k in CONFIG_SPECS if lowered in k.lower()]
    return [app_commands.Choice(name=k, value=k) for k in matched[:25]]


@dataclass(frozen=True, slots=True)
class DiscordCommandSuite:
    """Registered Discord application command references for testing and inspection."""

    register: app_commands.Command[app_commands.Group, ..., None]
    key_group: app_commands.Group
    request: app_commands.Command[app_commands.Group, ..., None]
    desktop: app_commands.Command[app_commands.Group, ..., None]
    release: app_commands.Command[app_commands.Group, ..., None]
    wipe: app_commands.Command[app_commands.Group, ..., None]
    status: app_commands.Command[app_commands.Group, ..., None]
    package_group: app_commands.Group
    config_group: app_commands.Group
    delete: app_commands.Command[app_commands.Group, ..., None]
    restore: app_commands.Command[app_commands.Group, ..., None]
    maintenance: app_commands.Command[app_commands.Group, ..., None]


def register_commands(
    tree: app_commands.CommandTree,
    context: DiscordAppContext,
) -> DiscordCommandSuite:
    """Register all ``ml-gates`` slash commands onto ``tree``."""
    env_tag = context.core_config.env_tag

    async def _ac_machines(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _machine_target_choices(context, current, include_mine=False)

    async def _ac_status_target(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _machine_target_choices(context, current, include_mine=True)

    async def _ac_config_key(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        return _config_key_choices(current)

    async def _ac_user_keys(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        user = context.registry.get_user_by_discord_id(actor.discord_id)
        if user is None or user.deleted:
            return []
        lowered = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for k in context.registry.list_ssh_keys(user.id):
            label = f"{k.comment or '(no comment)'} ({k.fingerprint[-12:]})"
            val = k.fingerprint
            if lowered in label.lower() or lowered in val.lower():
                choices.append(app_commands.Choice(name=label[:100], value=val[:100]))
        return choices[:25]

    async def _ac_users(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        lowered = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for u in context.registry.list_users():
            if lowered in u.username.lower():
                choices.append(app_commands.Choice(name=u.username, value=u.username))
        return choices[:25]

    @tree.command(
        name="register", description="ML クラスタの利用者登録・Tailscale メール更新"
    )
    async def cmd_register(interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_any_role(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return
        existing = context.registry.get_user_by_discord_id(actor.discord_id)
        if existing is not None and existing.delete_at is not None:
            await respond_with_message(
                interaction,
                render_error(
                    "現在アカウント削除予定のため操作できません", env_tag=env_tag
                ),
            )
            return
        modal = RegisterModal(
            context,
            default_username=existing.username if existing else None,
            default_ts_email=existing.ts_email if existing else None,
        )
        await interaction.response.send_modal(modal)

    # /key group
    key_group = app_commands.Group(name="key", description="SSH 公開鍵の管理")

    @key_group.command(name="add", description="SSH 公開鍵を追加する")
    async def cmd_key_add(interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_any_role(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return
        await interaction.response.send_modal(KeyAddModal(context))

    @key_group.command(name="remove", description="登録済みの SSH 公開鍵を削除する")
    @app_commands.describe(key="削除する鍵（コメント・指紋・ID）")
    @app_commands.autocomplete(key=_ac_user_keys)
    async def cmd_key_remove(interaction: discord.Interaction, key: str) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await remove_key(
                actor,
                key,
                registry=context.registry,
                machine_agent=context.machine_agent,
                clock=context.clock,
            )
            msg = render_remove_key_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @key_group.command(name="list", description="登録済みの SSH 公開鍵を一覧表示する")
    async def cmd_key_list(interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await list_keys(
                actor,
                registry=context.registry,
                machine_agent=context.machine_agent,
            )
            msg = render_list_keys_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @tree.command(name="request", description="ML マシンを占有または予約する")
    @app_commands.describe(
        machines="対象マシン（マシン名 / tag:<タグ> / all / カンマ区切り）",
        duration="占有期間（例: 12h, 2d, 1w）",
        desktop="リモートデスクトップを用意する",
    )
    @app_commands.autocomplete(machines=_ac_machines)
    async def cmd_request(
        interaction: discord.Interaction,
        machines: str,
        duration: str | None = None,
        desktop: bool = False,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await request_machines(
                actor,
                machines,
                duration,
                desktop=desktop,
                registry=context.registry,
                machine_agent=context.machine_agent,
                tailscale=context.tailscale,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_request_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @tree.command(
        name="desktop", description="占有中マシンのリモートデスクトップを切り替える"
    )
    @app_commands.describe(
        machines="対象マシン",
        action="on または off",
        admin="管理者権限で操作する（ml-admin のみ）",
    )
    @app_commands.autocomplete(machines=_ac_machines)
    async def cmd_desktop(
        interaction: discord.Interaction,
        machines: str,
        action: Literal["on", "off"],
        admin: bool = False,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = (
            _require_admin(actor, env_tag)
            if admin
            else _require_any_role(actor, env_tag)
        )
        if denied is not None:
            await respond_with_message(interaction, denied)
            return

        if action == "off":

            async def _on_confirm_desktop_off(
                confirm_interaction: discord.Interaction,
            ) -> DiscordMessage:
                confirm_actor = build_actor_from_interaction(
                    confirm_interaction, context.discord_config
                )
                res = await desktop_control(
                    confirm_actor,
                    machines,
                    "off",
                    admin=admin,
                    registry=context.registry,
                    machine_agent=context.machine_agent,
                    notifier=context.notifier,
                    config=context.core_config,
                )
                return render_desktop_reply(res, env_tag=env_tag)

            view = ConfirmView(
                actor_discord_id=actor.discord_id,
                on_confirm=_on_confirm_desktop_off,
                confirm_custom_id="confirm:desktop_off:yes",
                cancel_custom_id="confirm:desktop_off:no",
                env_tag=env_tag,
            )
            await _send_confirm_prompt(
                interaction,
                title="リモートデスクトップ停止の確認",
                description=(
                    f"対象 `{machines}` のリモートデスクトップセッションを停止します。"
                    "（SSH ジョブとコンテナは維持されます）"
                ),
                confirm_custom_id="confirm:desktop_off:yes",
                cancel_custom_id="confirm:desktop_off:no",
                view=view,
                env_tag=env_tag,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            res = await desktop_control(
                actor,
                machines,
                "on",
                admin=admin,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                config=context.core_config,
            )
            msg = render_desktop_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @tree.command(name="release", description="マシンの占有を終了または予約を取り消す")
    @app_commands.describe(
        machines="対象マシン",
        admin="他人の占有を管理者として解放する（ml-admin のみ）",
    )
    @app_commands.autocomplete(machines=_ac_machines)
    async def cmd_release(
        interaction: discord.Interaction,
        machines: str,
        admin: bool = False,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await release_machines(
                actor,
                machines,
                admin=admin,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_release_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @tree.command(
        name="wipe", description="指定マシン上の自分のアカウントとホームを削除する"
    )
    @app_commands.describe(machines="対象マシン")
    @app_commands.autocomplete(machines=_ac_machines)
    async def cmd_wipe(interaction: discord.Interaction, machines: str) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_any_role(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return

        async def _on_confirm_wipe(
            confirm_interaction: discord.Interaction,
        ) -> DiscordMessage:
            confirm_actor = build_actor_from_interaction(
                confirm_interaction, context.discord_config
            )
            res = await wipe_machines(
                confirm_actor,
                machines,
                registry=context.registry,
                machine_agent=context.machine_agent,
                tailscale=context.tailscale,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            return render_wipe_reply(res, env_tag=env_tag)

        view = ConfirmView(
            actor_discord_id=actor.discord_id,
            on_confirm=_on_confirm_wipe,
            confirm_custom_id="confirm:wipe:yes",
            cancel_custom_id="confirm:wipe:no",
            env_tag=env_tag,
        )
        await _send_confirm_prompt(
            interaction,
            title="マシンデータ削除（wipe）の確認",
            description=(
                f"対象 `{machines}` 上のアカウント・ホームディレクトリを削除し、"
                "Tailscale 共有を取り消します。この操作は元に戻せません。"
            ),
            confirm_custom_id="confirm:wipe:yes",
            cancel_custom_id="confirm:wipe:no",
            view=view,
            env_tag=env_tag,
        )

    @tree.command(name="status", description="ML マシンの状態を表示する")
    @app_commands.describe(target="マシン名 / tag:<タグ> / mine / all（省略時は all）")
    @app_commands.autocomplete(target=_ac_status_target)
    async def cmd_status(interaction: discord.Interaction, target: str = "all") -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        cleaned = target.strip() or "all"
        is_list = (
            cleaned in {"all", "mine"}
            or cleaned.startswith("tag:")
            or "," in cleaned
            or context.registry.get_machine(cleaned) is None
        )
        try:
            if not is_list:
                detail = await get_status_detail(
                    actor,
                    cleaned,
                    registry=context.registry,
                    machine_agent=context.machine_agent,
                    metrics=context.metrics,
                    clock=context.clock,
                    config=context.core_config,
                )
                msg = render_status_detail(detail, env_tag=env_tag)
            else:
                listing = await get_status_list(
                    actor,
                    cleaned,
                    page=0,
                    registry=context.registry,
                    machine_agent=context.machine_agent,
                    metrics=context.metrics,
                    clock=context.clock,
                    config=context.core_config,
                )
                msg = render_status_list(listing, env_tag=env_tag)
            view = StatusView(msg, context=context) if msg.components else None
            await respond_with_message(interaction, msg, view=view)
        except MlgateError as exc:
            await respond_with_message(
                interaction, render_error(str(exc), env_tag=env_tag)
            )

    # /package group
    package_group = app_commands.Group(
        name="package", description="OS パッケージの申請・管理"
    )

    @package_group.command(name="request", description="OS パッケージ追加を申請する")
    @app_commands.describe(
        name="apt パッケージ名",
        target="対象マシン（省略時は all）",
        reason="申請理由",
    )
    @app_commands.autocomplete(target=_ac_machines)
    async def cmd_pkg_request(
        interaction: discord.Interaction,
        name: str,
        target: str = "all",
        reason: str | None = None,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await request_package(
                actor,
                name,
                target,
                reason,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_package_request_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @package_group.command(name="list", description="追加・審査待ちパッケージ一覧")
    @app_commands.describe(target="対象マシンで絞り込み")
    @app_commands.autocomplete(target=_ac_machines)
    async def cmd_pkg_list(
        interaction: discord.Interaction, target: str | None = None
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await list_packages(
                actor,
                target,
                registry=context.registry,
                machine_agent=context.machine_agent,
            )
            msg = render_package_list_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @package_group.command(
        name="add", description="OS パッケージを即時承認・導入する（ml-admin）"
    )
    @app_commands.describe(name="apt パッケージ名", target="対象マシン（省略時は all）")
    @app_commands.autocomplete(target=_ac_machines)
    async def cmd_pkg_add(
        interaction: discord.Interaction, name: str, target: str = "all"
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await add_package(
                actor,
                name,
                target,
                base_packages=context.load_base_packages(),
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_package_add_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @package_group.command(
        name="remove", description="追加 OS パッケージを削除する（ml-admin）"
    )
    @app_commands.describe(
        name="apt パッケージ名",
        target="対象から除外するマシン（省略時は全マシンから削除）",
    )
    @app_commands.autocomplete(target=_ac_machines)
    async def cmd_pkg_remove(
        interaction: discord.Interaction, name: str, target: str | None = None
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_admin(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return

        async def _on_confirm_pkg_remove(
            confirm_interaction: discord.Interaction,
        ) -> DiscordMessage:
            confirm_actor = build_actor_from_interaction(
                confirm_interaction, context.discord_config
            )
            res = await remove_package(
                confirm_actor,
                name,
                target,
                base_packages=context.load_base_packages(),
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            return render_package_remove_reply(res, env_tag=env_tag)

        scope_desc = f"対象 `{target}`" if target else "全対象マシン"
        view = ConfirmView(
            actor_discord_id=actor.discord_id,
            on_confirm=_on_confirm_pkg_remove,
            confirm_custom_id=f"confirm:pkg_rm:{name}:yes",
            cancel_custom_id=f"confirm:pkg_rm:{name}:no",
            env_tag=env_tag,
        )
        await _send_confirm_prompt(
            interaction,
            title="パッケージ削除の確認",
            description=f"追加パッケージ `{name}` を {scope_desc} から削除します。",
            confirm_custom_id=f"confirm:pkg_rm:{name}:yes",
            cancel_custom_id=f"confirm:pkg_rm:{name}:no",
            view=view,
            env_tag=env_tag,
        )

    # /config group
    config_group = app_commands.Group(
        name="config", description="クラスタ設定値の参照・変更（ml-admin）"
    )

    @config_group.command(name="list", description="設定一覧を表示する")
    @app_commands.describe(scope="全体 / tag:<タグ> / マシン名")
    @app_commands.autocomplete(scope=_ac_machines)
    async def cmd_cfg_list(
        interaction: discord.Interaction, scope: str | None = None
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await list_config(
                actor,
                scope,
                registry=context.registry,
                machine_agent=context.machine_agent,
            )
            msg = render_config_list_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @config_group.command(name="set", description="設定値を変更する")
    @app_commands.describe(
        key="設定キー",
        value="設定値",
        scope="全体 / tag:<タグ> / マシン名（省略時は全体）",
    )
    @app_commands.autocomplete(key=_ac_config_key, scope=_ac_machines)
    async def cmd_cfg_set(
        interaction: discord.Interaction,
        key: str,
        value: str,
        scope: str | None = None,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await set_config(
                actor,
                key,
                value,
                scope,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_config_set_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @config_group.command(name="reset", description="設定の上書きを解除する")
    @app_commands.describe(
        key="設定キー",
        scope="全体 / tag:<タグ> / マシン名（省略時は全体）",
    )
    @app_commands.autocomplete(key=_ac_config_key, scope=_ac_machines)
    async def cmd_cfg_reset(
        interaction: discord.Interaction,
        key: str,
        scope: str | None = None,
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await reset_config(
                actor,
                key,
                scope,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_config_reset_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    @tree.command(
        name="delete",
        description="利用者の削除予定を登録しアカウントを無効化する（ml-admin）",
    )
    @app_commands.describe(username="対象ユーザー名", days="削除実行までの猶予日数")
    @app_commands.autocomplete(username=_ac_users)
    async def cmd_delete(
        interaction: discord.Interaction, username: str, days: int | None = None
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_admin(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return

        async def _on_confirm_delete(
            confirm_interaction: discord.Interaction,
        ) -> DiscordMessage:
            confirm_actor = build_actor_from_interaction(
                confirm_interaction, context.discord_config
            )
            res = await delete_user(
                confirm_actor,
                username,
                days,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            return render_delete_user_reply(res, env_tag=env_tag)

        days_text = f"{days}日後" if days is not None else "規定の猶予日数後"
        view = ConfirmView(
            actor_discord_id=actor.discord_id,
            on_confirm=_on_confirm_delete,
            confirm_custom_id=f"confirm:delete:{username}:yes",
            cancel_custom_id=f"confirm:delete:{username}:no",
            env_tag=env_tag,
        )
        await _send_confirm_prompt(
            interaction,
            title="利用者削除予定の登録確認",
            description=(
                f"利用者 `{username}` の削除予定を登録し（{days_text}に本削除）、"
                "全マシンでアカウントを直ちに無効化・プロセス停止します。"
            ),
            confirm_custom_id=f"confirm:delete:{username}:yes",
            cancel_custom_id=f"confirm:delete:{username}:no",
            view=view,
            env_tag=env_tag,
        )

    @tree.command(name="restore", description="削除予定の利用者を復元する（ml-admin）")
    @app_commands.describe(username="対象ユーザー名")
    @app_commands.autocomplete(username=_ac_users)
    async def cmd_restore(interaction: discord.Interaction, username: str) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        denied = _require_admin(actor, env_tag)
        if denied is not None:
            await respond_with_message(interaction, denied)
            return

        async def _on_confirm_restore(
            confirm_interaction: discord.Interaction,
        ) -> DiscordMessage:
            confirm_actor = build_actor_from_interaction(
                confirm_interaction, context.discord_config
            )
            res = await restore_user(
                confirm_actor,
                username,
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            return render_restore_user_reply(res, env_tag=env_tag)

        view = ConfirmView(
            actor_discord_id=actor.discord_id,
            on_confirm=_on_confirm_restore,
            confirm_custom_id=f"confirm:restore:{username}:yes",
            cancel_custom_id=f"confirm:restore:{username}:no",
            env_tag=env_tag,
        )
        await _send_confirm_prompt(
            interaction,
            title="利用者復元の確認",
            description=f"削除予定の利用者 `{username}` を復元し、各マシンの鍵を再有効化します。",
            confirm_custom_id=f"confirm:restore:{username}:yes",
            cancel_custom_id=f"confirm:restore:{username}:no",
            view=view,
            env_tag=env_tag,
        )

    @tree.command(
        name="maintenance",
        description="マシンのメンテナンスモードを切り替える（ml-admin）",
    )
    @app_commands.describe(machines="対象マシン", mode="on または off")
    @app_commands.autocomplete(machines=_ac_machines)
    async def cmd_maintenance(
        interaction: discord.Interaction,
        machines: str,
        mode: Literal["on", "off"],
    ) -> None:
        actor = build_actor_from_interaction(interaction, context.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await maintenance_control(
                actor,
                machines,
                mode == "on",
                registry=context.registry,
                machine_agent=context.machine_agent,
                notifier=context.notifier,
                clock=context.clock,
                config=context.core_config,
            )
            msg = render_maintenance_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)

    tree.add_command(key_group)
    tree.add_command(package_group)
    tree.add_command(config_group)

    return DiscordCommandSuite(
        register=cmd_register,
        key_group=key_group,
        request=cmd_request,
        desktop=cmd_desktop,
        release=cmd_release,
        wipe=cmd_wipe,
        status=cmd_status,
        package_group=package_group,
        config_group=config_group,
        delete=cmd_delete,
        restore=cmd_restore,
        maintenance=cmd_maintenance,
    )
