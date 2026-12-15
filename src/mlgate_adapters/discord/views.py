"""Interactive Discord UI Views and persistent ``DynamicItem`` components."""

import re
from collections.abc import Awaitable, Callable
from typing import override

import discord

from mlgate_adapters.discord.modals import PackageRejectModal
from mlgate_adapters.discord.translator import (
    DiscordAppContext,
    build_actor_from_interaction,
    edit_with_message,
    resolve_context_from_interaction,
    respond_with_message,
    to_discord_embeds,
)
from mlgate_adapters.notify import build_discord_view
from mlgate_core.errors import MlgateError
from mlgate_core.render import (
    render_error,
    render_package_approval_resolved,
    render_package_decision_dm,
    render_status_detail,
    render_status_list,
)
from mlgate_core.types import ButtonSpec, ButtonStyle, DiscordMessage, SelectMenuSpec
from mlgate_core.usecases import approve_package, get_status_detail, get_status_list

type ConfirmAction = Callable[[discord.Interaction], Awaitable[DiscordMessage]]

_BUTTON_STYLE_MAP: dict[ButtonStyle, discord.ButtonStyle] = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


class _ConfirmButton(discord.ui.Button["ConfirmView"]):
    def __init__(self, *, label: str, custom_id: str) -> None:
        super().__init__(
            label=label,
            style=discord.ButtonStyle.danger,
            custom_id=custom_id,
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is not None:
            await view.handle_confirm(interaction)


class _CancelButton(discord.ui.Button["ConfirmView"]):
    def __init__(self, *, label: str, custom_id: str) -> None:
        super().__init__(
            label=label,
            style=discord.ButtonStyle.secondary,
            custom_id=custom_id,
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is not None:
            await view.handle_cancel(interaction)


class ConfirmView(discord.ui.View):
    """60-second ephemeral confirmation view removing buttons on action or timeout."""

    def __init__(
        self,
        *,
        actor_discord_id: str,
        on_confirm: ConfirmAction,
        confirm_custom_id: str = "confirm:yes",
        cancel_custom_id: str = "confirm:no",
        env_tag: str = "",
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self._actor_discord_id = actor_discord_id
        self._on_confirm = on_confirm
        self._env_tag = env_tag
        self._message: discord.InteractionMessage | discord.Message | None = None
        self._resolved = False
        self.add_item(_ConfirmButton(label="実行する", custom_id=confirm_custom_id))
        self.add_item(_CancelButton(label="キャンセル", custom_id=cancel_custom_id))

    @property
    def resolved(self) -> bool:
        """Return whether confirm or cancel has already been handled."""
        return self._resolved

    def bind_message(
        self, message: discord.InteractionMessage | discord.Message
    ) -> None:
        """Attach the sent Discord message so ``on_timeout`` can strip buttons."""
        self._message = message

    async def handle_confirm(self, interaction: discord.Interaction) -> None:
        """Execute ``on_confirm`` after verifying the original caller clicked."""
        if str(interaction.user.id) != self._actor_discord_id:
            await respond_with_message(
                interaction,
                render_error(
                    "この確認操作はコマンド実行者本人のみ行えます。",
                    env_tag=self._env_tag,
                ),
            )
            return
        if self._resolved:
            return
        self._resolved = True
        self.stop()

        suffix = f" {self._env_tag}" if self._env_tag else ""
        await edit_with_message(
            interaction,
            DiscordMessage(
                content=f"⏳ 処理を実行しています...{suffix}", ephemeral=True
            ),
            view=None,
        )
        try:
            result_msg = await self._on_confirm(interaction)
        except MlgateError as exc:
            result_msg = render_error(str(exc), env_tag=self._env_tag)
        await edit_with_message(interaction, result_msg, view=None)

    async def handle_cancel(self, interaction: discord.Interaction) -> None:
        """Cancel the pending action and remove buttons."""
        if str(interaction.user.id) != self._actor_discord_id:
            await respond_with_message(
                interaction,
                render_error(
                    "この確認操作はコマンド実行者本人のみ行えます。",
                    env_tag=self._env_tag,
                ),
            )
            return
        if self._resolved:
            return
        self._resolved = True
        self.stop()
        suffix = f" {self._env_tag}" if self._env_tag else ""
        await edit_with_message(
            interaction,
            DiscordMessage(content=f"キャンセルしました。{suffix}", ephemeral=True),
            view=None,
        )

    @override
    async def on_timeout(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        if self._message is None:
            return
        suffix = f" {self._env_tag}" if self._env_tag else ""
        try:
            await self._message.edit(
                content=f"⏱️ 確認がタイムアウトしました（60秒経過）。{suffix}",
                embeds=[],
                view=None,
            )
        except discord.HTTPException:
            return


class PackageApproveButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"^pkg_approve:(?P<pkg_id>\d+)$",
):
    """Persistent ``[承認]`` button for ``#ml-admin`` package approval notices."""

    def __init__(
        self, pkg_id: int, *, context: DiscordAppContext | None = None
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label="承認",
                style=discord.ButtonStyle.success,
                custom_id=f"pkg_approve:{pkg_id}",
            )
        )
        self._pkg_id = pkg_id
        self._context = context

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "PackageApproveButton":
        return cls(
            int(match.group("pkg_id")),
            context=resolve_context_from_interaction(interaction),
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        await interaction.response.defer(ephemeral=True)
        try:
            res = await approve_package(
                actor,
                self._pkg_id,
                base_packages=ctx.load_base_packages(),
                registry=ctx.registry,
                machine_agent=ctx.machine_agent,
                notifier=ctx.notifier,
                clock=ctx.clock,
                config=ctx.core_config,
            )
            if res.package.admin_message_id is None and interaction.message is not None:
                resolved_msg = render_package_approval_resolved(
                    res.package,
                    approved=True,
                    decided_by=res.decided_by,
                    decided_at=ctx.clock.now(),
                    env_tag=env_tag,
                )
                await interaction.message.edit(
                    content=resolved_msg.content if resolved_msg.content else None,
                    embeds=to_discord_embeds(resolved_msg),
                    view=None,
                )
            dm_summary = render_package_decision_dm(res, env_tag=env_tag)
            reply = DiscordMessage(content=dm_summary.content, ephemeral=True)
        except MlgateError as exc:
            reply = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, reply)


class PackageRejectButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"^pkg_reject:(?P<pkg_id>\d+)$",
):
    """Persistent ``[却下]`` button opening ``PackageRejectModal``."""

    def __init__(
        self, pkg_id: int, *, context: DiscordAppContext | None = None
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label="却下",
                style=discord.ButtonStyle.danger,
                custom_id=f"pkg_reject:{pkg_id}",
            )
        )
        self._pkg_id = pkg_id
        self._context = context

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "PackageRejectButton":
        return cls(
            int(match.group("pkg_id")),
            context=resolve_context_from_interaction(interaction),
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        if not actor.has_admin_role:
            await respond_with_message(
                interaction,
                render_error(
                    "このコマンドは管理者（ml-admin）のみ実行できます",
                    env_tag=env_tag,
                ),
            )
            return
        await interaction.response.send_modal(PackageRejectModal(ctx, self._pkg_id))


class PackageApprovalView(discord.ui.View):
    """Persistent ``timeout=None`` view attached to package approval requests."""

    def __init__(
        self, pkg_id: int, *, context: DiscordAppContext | None = None
    ) -> None:
        super().__init__(timeout=None)
        self.add_item(PackageApproveButton(pkg_id, context=context))
        self.add_item(PackageRejectButton(pkg_id, context=context))


class TailscaleRevokeButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"^ts_revoke:(?P<user_id>\d+):(?P<machine>.+)$",
):
    """Persistent ``[済み]`` button marking a Tailscale share manually revoked."""

    def __init__(
        self,
        user_id: int,
        machine: str,
        *,
        context: DiscordAppContext | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label="済み",
                style=discord.ButtonStyle.success,
                custom_id=f"ts_revoke:{user_id}:{machine}",
            )
        )
        self._user_id = user_id
        self._machine = machine
        self._context = context

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "TailscaleRevokeButton":
        return cls(
            int(match.group("user_id")),
            match.group("machine"),
            context=resolve_context_from_interaction(interaction),
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        if not actor.has_admin_role:
            await respond_with_message(
                interaction,
                render_error(
                    "この操作は管理者（ml-admin）のみ実行できます",
                    env_tag=env_tag,
                ),
            )
            return

        admin_user = ctx.registry.get_user_by_discord_id(actor.discord_id)
        actor_name = (
            admin_user.username
            if admin_user is not None
            else (actor.username or actor.discord_id)
        )
        target_user = ctx.registry.get_user_by_id(self._user_id)
        target_label = (
            f"`{target_user.username}` (`{target_user.ts_email}`)"
            if target_user is not None
            else f"ID `{self._user_id}`"
        )
        now = ctx.clock.now()
        ctx.registry.record_event(
            at=now,
            machine=self._machine,
            seq=None,
            kind="tailscale_revoked",
            user_id=admin_user.id if admin_user is not None else None,
            payload={
                "target_user_id": self._user_id,
                "actor": actor_name,
            },
            notified=True,
        )
        suffix = f" {env_tag}" if env_tag else ""
        resolved = DiscordMessage(
            content=(
                f"✅ Tailscale 共有取消済み: 利用者 {target_label} / "
                f"マシン `{self._machine}`（確認: @{actor_name}）{suffix}"
            ),
            ephemeral=False,
        )
        await edit_with_message(interaction, resolved, view=None)


class TailscaleRevokeView(discord.ui.View):
    """Persistent ``timeout=None`` view for ``#ml-admin`` Tailscale revoke notices."""

    def __init__(
        self,
        user_id: int,
        machine: str,
        *,
        context: DiscordAppContext | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.add_item(TailscaleRevokeButton(user_id, machine, context=context))


class _StatusButton(discord.ui.Button["StatusView"]):
    def __init__(self, spec: ButtonSpec) -> None:
        super().__init__(
            label=spec.label,
            custom_id=spec.custom_id,
            style=_BUTTON_STYLE_MAP[spec.style],
            disabled=spec.disabled,
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is not None and self.custom_id is not None:
            await view.handle_button(interaction, self.custom_id)


class _StatusSelect(discord.ui.Select["StatusView"]):
    def __init__(self, spec: SelectMenuSpec) -> None:
        options = [
            discord.SelectOption(
                label=opt.label,
                value=opt.value,
                description=opt.description,
                default=opt.default,
            )
            for opt in spec.options
        ]
        super().__init__(
            custom_id=spec.custom_id,
            placeholder=spec.placeholder,
            options=options,
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is not None and self.values:
            await view.handle_select(interaction, self.values[0])


class StatusView(discord.ui.View):
    """Interactive ``/status`` view supporting refresh, paging, and detail selection."""

    def __init__(
        self,
        message: DiscordMessage,
        *,
        context: DiscordAppContext | None,
        timeout: float | None = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self._context = context
        for row in message.components:
            for comp in row.components:
                if isinstance(comp, ButtonSpec):
                    self.add_item(_StatusButton(comp))
                else:
                    self.add_item(_StatusSelect(comp))

    async def handle_button(
        self, interaction: discord.Interaction, custom_id: str
    ) -> None:
        """Handle ``status:refresh:...``, ``status:page:...``, or ``status:detail:...``."""
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)

        try:
            if custom_id.startswith("status:detail:"):
                machine_name = custom_id.removeprefix("status:detail:")
                detail = await get_status_detail(
                    actor,
                    machine_name,
                    registry=ctx.registry,
                    machine_agent=ctx.machine_agent,
                    metrics=ctx.metrics,
                    clock=ctx.clock,
                    config=ctx.core_config,
                )
                rendered = render_status_detail(detail, env_tag=env_tag)
            elif custom_id.startswith(("status:refresh:", "status:page:")):
                prefix = (
                    "status:refresh:"
                    if custom_id.startswith("status:refresh:")
                    else "status:page:"
                )
                rest = custom_id.removeprefix(prefix)
                selector, raw_page = rest.rsplit(":", 1)
                page = int(raw_page)
                listing = await get_status_list(
                    actor,
                    selector,
                    page=page,
                    registry=ctx.registry,
                    machine_agent=ctx.machine_agent,
                    metrics=ctx.metrics,
                    clock=ctx.clock,
                    config=ctx.core_config,
                )
                rendered = render_status_list(listing, env_tag=env_tag)
            else:
                return
        except MlgateError as exc:
            await respond_with_message(
                interaction, render_error(str(exc), env_tag=env_tag)
            )
            return

        next_view = StatusView(rendered, context=ctx)
        await edit_with_message(interaction, rendered, view=next_view)

    async def handle_select(
        self, interaction: discord.Interaction, machine_name: str
    ) -> None:
        """Open detailed view for the machine selected from the dropdown."""
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        try:
            detail = await get_status_detail(
                actor,
                machine_name,
                registry=ctx.registry,
                machine_agent=ctx.machine_agent,
                metrics=ctx.metrics,
                clock=ctx.clock,
                config=ctx.core_config,
            )
        except MlgateError as exc:
            await respond_with_message(
                interaction, render_error(str(exc), env_tag=env_tag)
            )
            return

        rendered = render_status_detail(detail, env_tag=env_tag)
        next_view = StatusView(rendered, context=ctx)
        await edit_with_message(interaction, rendered, view=next_view)


class StatusBoardMineButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"^board:mine$",
):
    """Persistent ``[自分のマシン]`` button on the ``#ml-status`` board."""

    def __init__(self, *, context: DiscordAppContext | None = None) -> None:
        super().__init__(
            discord.ui.Button(
                label="自分のマシン",
                style=discord.ButtonStyle.secondary,
                custom_id="board:mine",
            )
        )
        self._context = context

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "StatusBoardMineButton":
        return cls(context=resolve_context_from_interaction(interaction))

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        try:
            listing = await get_status_list(
                actor,
                "mine",
                registry=ctx.registry,
                machine_agent=ctx.machine_agent,
                metrics=ctx.metrics,
                clock=ctx.clock,
                config=ctx.core_config,
            )
        except MlgateError as exc:
            await respond_with_message(
                interaction, render_error(str(exc), env_tag=env_tag)
            )
            return

        rendered = render_status_list(listing, env_tag=env_tag)
        await respond_with_message(
            interaction, rendered, view=StatusView(rendered, context=ctx)
        )


class StatusBoardDetailSelect(
    discord.ui.DynamicItem[discord.ui.Select[discord.ui.View]],
    template=r"^board:detail:(?P<page>\d+)$",
):
    """Persistent machine-detail select menu on the ``#ml-status`` board."""

    def __init__(
        self,
        page: int,
        *,
        placeholder: str = "詳細を見るマシンを選択",
        options: list[discord.SelectOption] | None = None,
        context: DiscordAppContext | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"board:detail:{page}",
                placeholder=placeholder,
                options=options or [],
            )
        )
        self._context = context

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
        /,
    ) -> "StatusBoardDetailSelect":
        options: list[discord.SelectOption] = []
        placeholder = "詳細を見るマシンを選択"
        if isinstance(item, discord.ui.Select):
            options = list(item.options)
            if item.placeholder:
                placeholder = item.placeholder
        return cls(
            int(match.group("page")),
            placeholder=placeholder,
            options=options,
            context=resolve_context_from_interaction(interaction),
        )

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        if not self.item.values:
            return
        await interaction.response.defer(ephemeral=True)
        ctx = self._context or resolve_context_from_interaction(interaction)
        if ctx is None:
            await respond_with_message(
                interaction,
                render_error("Bot コンテキストが初期化されていません。"),
            )
            return

        env_tag = ctx.core_config.env_tag
        actor = build_actor_from_interaction(interaction, ctx.discord_config)
        machine_name = self.item.values[0]
        try:
            detail = await get_status_detail(
                actor,
                machine_name,
                registry=ctx.registry,
                machine_agent=ctx.machine_agent,
                metrics=ctx.metrics,
                clock=ctx.clock,
                config=ctx.core_config,
            )
        except MlgateError as exc:
            await respond_with_message(
                interaction, render_error(str(exc), env_tag=env_tag)
            )
            return

        rendered = render_status_detail(detail, env_tag=env_tag)
        await respond_with_message(
            interaction, rendered, view=StatusView(rendered, context=ctx)
        )


class StatusBoardView(discord.ui.View):
    """Persistent ``timeout=None`` view attached to ``#ml-status`` board messages."""

    def __init__(
        self,
        message: DiscordMessage,
        *,
        context: DiscordAppContext | None = None,
    ) -> None:
        super().__init__(timeout=None)
        for row in message.components:
            for comp in row.components:
                if isinstance(comp, ButtonSpec) and comp.custom_id == "board:mine":
                    self.add_item(StatusBoardMineButton(context=context))
                elif isinstance(comp, SelectMenuSpec) and comp.custom_id.startswith(
                    "board:detail:"
                ):
                    raw_page = comp.custom_id.removeprefix("board:detail:")
                    page = int(raw_page) if raw_page.isdigit() else 0
                    options = [
                        discord.SelectOption(
                            label=opt.label,
                            value=opt.value,
                            description=opt.description,
                            default=opt.default,
                        )
                        for opt in comp.options
                    ]
                    self.add_item(
                        StatusBoardDetailSelect(
                            page,
                            placeholder=comp.placeholder,
                            options=options,
                            context=context,
                        )
                    )


class InteractiveViewFactory:
    """``ViewFactory`` wiring ``DiscordMessage`` specs to interactive Discord views."""

    def __init__(self, context: DiscordAppContext | None = None) -> None:
        self._context = context

    def __call__(self, message: DiscordMessage) -> discord.ui.View | None:
        """Return an interactive view matching ``message.components``, if any."""
        if not message.components:
            return None

        custom_ids: list[str] = []
        for row in message.components:
            for comp in row.components:
                custom_ids.append(comp.custom_id)

        for cid in custom_ids:
            if cid.startswith("pkg_approve:") or cid.startswith("pkg_reject:"):
                raw_id = cid.split(":", 1)[1]
                if raw_id.isdigit():
                    return PackageApprovalView(int(raw_id), context=self._context)
            if cid.startswith("ts_revoke:"):
                parts = cid.split(":", 2)
                if len(parts) == 3 and parts[1].isdigit():
                    return TailscaleRevokeView(
                        int(parts[1]), parts[2], context=self._context
                    )
            if cid.startswith("board:"):
                return StatusBoardView(message, context=self._context)
            if cid.startswith("status:"):
                return StatusView(message, context=self._context)

        return build_discord_view(message)
