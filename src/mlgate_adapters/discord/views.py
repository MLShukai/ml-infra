"""Discord UI Views for confirmations, ``/status``, and the ``#status`` board."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Self, cast, override

import discord

from mlgate_adapters.discord.error_alert import notify_user_command_error
from mlgate_adapters.discord.translator import (
    actor_from_interaction,
    edit_interaction_message,
    send_interaction_message,
)
from mlgate_adapters.notify.discord_notifier import ViewFactory, build_discord_view
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.errors import MlgateError
from mlgate_core.render import (
    render_error,
    render_status_detail,
    render_status_list,
)
from mlgate_core.types import (
    ButtonSpec,
    ButtonStyle,
    DiscordMessage,
)
from mlgate_core.usecases.status import get_status_detail, get_status_list

__all__ = [
    "ConfirmView",
    "StatusBoardDetailSelect",
    "StatusBoardView",
    "StatusRefreshButton",
    "StatusRefreshSelect",
    "StatusRefreshView",
    "build_discord_notifier_callbacks",
]

_LOGGER = logging.getLogger(__name__)

_BUTTON_STYLE_MAP: dict[ButtonStyle, discord.ButtonStyle] = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


class _CallbackButton(discord.ui.Button[discord.ui.View]):
    def __init__(
        self,
        *,
        label: str,
        custom_id: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
        row: int | None = None,
        handler: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__(
            label=label,
            custom_id=custom_id,
            style=style,
            disabled=disabled,
            row=row,
        )
        self._handler = handler

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction)


def _apply_env_tag_text(text: str, env_tag: str) -> str:
    tag = env_tag.strip()
    if not tag or text.endswith(tag):
        return text
    return f"{text} {tag}"


def _selected_values(
    select: discord.ui.Select[discord.ui.View],
    interaction: discord.Interaction,
) -> list[str]:
    if select.values:
        return list(select.values)
    data = getattr(interaction, "data", None)
    if isinstance(data, Mapping):
        raw_vals = cast(Mapping[str, object], data).get("values")
        if isinstance(raw_vals, list):
            return [str(v) for v in cast(list[object], raw_vals)]
    return []


def _runtime_from_interaction(
    interaction: discord.Interaction, owner_name: str
) -> RuntimeContainer:
    runtime_obj = cast(object, getattr(interaction.client, "runtime", None))
    if not isinstance(runtime_obj, RuntimeContainer):
        raise RuntimeError(f"{owner_name} requires interaction.client.runtime")
    return runtime_obj


async def _handle_view_error(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    error: Exception,
) -> None:
    _LOGGER.exception("Discord view interaction failed", exc_info=error)
    msg = render_error(
        f"操作の処理中にエラーが発生しました: {error}",
        env_tag=runtime.settings.env_tag,
    )
    try:
        await send_interaction_message(interaction, msg)
    except (discord.HTTPException, discord.NotFound):
        pass
    await notify_user_command_error(
        runtime, interaction, error, command="Discord UI 操作"
    )


class ConfirmView(discord.ui.View):
    """60-second ephemeral confirmation view for ``/destroy`` and ``/delete``."""

    def __init__(
        self,
        *,
        author_id: int | str,
        on_confirm: Callable[[], Awaitable[DiscordMessage]],
        mutation_lock: asyncio.Lock | None = None,
        env_tag: str = "",
        timeout: float = 60.0,
        confirm_custom_id: str = "confirm:execute",
        cancel_custom_id: str = "confirm:cancel",
        runtime: RuntimeContainer | None = None,
        command: str | None = None,
        arguments: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self._author_id = str(author_id)
        self._on_confirm = on_confirm
        self._mutation_lock = mutation_lock
        self._env_tag = env_tag
        self._runtime = runtime
        self._command = command
        self._arguments = arguments
        self._message: discord.InteractionMessage | None = None

        self._confirm_button: discord.ui.Button[Self] = discord.ui.Button(
            label="実行する",
            custom_id=confirm_custom_id,
            style=discord.ButtonStyle.danger,
        )
        self._confirm_button.callback = self._handle_confirm

        self._cancel_button: discord.ui.Button[Self] = discord.ui.Button(
            label="キャンセル",
            custom_id=cancel_custom_id,
            style=discord.ButtonStyle.secondary,
        )
        self._cancel_button.callback = self._handle_cancel

        self.add_item(self._confirm_button)
        self.add_item(self._cancel_button)

    def bind_message(self, message: discord.InteractionMessage) -> None:
        """Bind the ephemeral prompt message so ``on_timeout`` can disable buttons."""
        self._message = message

    def _is_author(self, interaction: discord.Interaction) -> bool:
        return str(interaction.user.id) == self._author_id

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def _reject_non_author(self, interaction: discord.Interaction) -> None:
        msg = render_error(
            "この操作を実行する権限がありません（コマンド実行者本人のみ操作できます）。",
            env_tag=self._env_tag,
        )
        await send_interaction_message(interaction, msg)

    @override
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._is_author(interaction):
            return True
        await self._reject_non_author(interaction)
        return False

    async def _handle_confirm(self, interaction: discord.Interaction) -> None:
        if not self._is_author(interaction):
            await self._reject_non_author(interaction)
            return
        if not interaction.response.is_done():
            await interaction.response.defer()
        self._disable_all()
        self.stop()
        caught: Exception | None = None
        try:
            if self._mutation_lock is not None:
                async with self._mutation_lock:
                    reply = await self._on_confirm()
            else:
                reply = await self._on_confirm()
        except MlgateError as exc:
            caught = exc
            reply = render_error(str(exc), env_tag=self._env_tag)
        except Exception as exc:
            caught = exc
            _LOGGER.exception("ConfirmView execution failed")
            reply = render_error(
                f"処理中にエラーが発生しました: {exc}", env_tag=self._env_tag
            )
        try:
            await edit_interaction_message(interaction, reply, clear_view=True)
        finally:
            if caught is not None and self._runtime is not None:
                await notify_user_command_error(
                    self._runtime,
                    interaction,
                    caught,
                    command=self._command,
                    arguments=self._arguments,
                )

    async def _handle_cancel(self, interaction: discord.Interaction) -> None:
        if not self._is_author(interaction):
            await self._reject_non_author(interaction)
            return
        self._disable_all()
        self.stop()
        cancel_msg = DiscordMessage(
            content=_apply_env_tag_text("キャンセルしました。", self._env_tag),
            ephemeral=True,
        )
        await edit_interaction_message(interaction, cancel_msg, clear_view=True)

    @override
    async def on_timeout(self) -> None:
        self._disable_all()
        if self._message is not None:
            try:
                await self._message.edit(view=self)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass


async def _handle_status_button(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    custom_id: str,
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer()
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        if custom_id.startswith("status:detail:"):
            node_name = custom_id.removeprefix("status:detail:")
            detail = await get_status_detail(
                actor,
                node_name,
                registry=runtime.registry,
                metrics=runtime.metrics,
                clock=runtime.clock,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            reply = render_status_detail(detail, env_tag=runtime.settings.env_tag)
        else:
            parts = custom_id.split(":")
            selector = parts[2] if len(parts) >= 3 else "all"
            page_idx = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
            status_res = await get_status_list(
                actor,
                selector,
                page=page_idx,
                registry=runtime.registry,
                metrics=runtime.metrics,
                clock=runtime.clock,
                hypervisor=runtime.hypervisor,
                tailscale=runtime.tailscale,
                notifier=runtime.notifier,
                config=runtime.core_config,
            )
            reply = render_status_list(status_res, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        try:
            await edit_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
                clear_view=True,
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/status",
                arguments={"custom_id": custom_id},
            )
        return
    except Exception as exc:
        _LOGGER.exception("Status refresh failed")
        try:
            await edit_interaction_message(
                interaction,
                render_error(
                    f"ステータス更新に失敗しました: {exc}",
                    env_tag=runtime.settings.env_tag,
                ),
                clear_view=True,
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/status",
                arguments={"custom_id": custom_id},
            )
        return

    new_view = StatusRefreshView(runtime, reply)
    await edit_interaction_message(interaction, reply, view=new_view)


async def _handle_status_select(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    values: list[str],
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer()
    if not values:
        return
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        detail = await get_status_detail(
            actor,
            values[0],
            registry=runtime.registry,
            metrics=runtime.metrics,
            clock=runtime.clock,
            tailscale=runtime.tailscale,
            notifier=runtime.notifier,
            config=runtime.core_config,
        )
        reply = render_status_detail(detail, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        try:
            await edit_interaction_message(
                interaction,
                render_error(str(exc), env_tag=runtime.settings.env_tag),
                clear_view=True,
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/status",
                arguments={"node": values[0]},
            )
        return
    except Exception as exc:
        _LOGGER.exception("Status detail select failed")
        try:
            await edit_interaction_message(
                interaction,
                render_error(
                    f"ノード詳細の取得に失敗しました: {exc}",
                    env_tag=runtime.settings.env_tag,
                ),
                clear_view=True,
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="/status",
                arguments={"node": values[0]},
            )
        return

    new_view = StatusRefreshView(runtime, reply)
    await edit_interaction_message(interaction, reply, view=new_view)


class StatusRefreshButton(
    discord.ui.DynamicItem[discord.ui.Button[discord.ui.View]],
    template=r"^status:(?:(?:refresh|page):(?:all|mine|users|config):\d+|detail:.+)$",
):
    """Dynamic button for ephemeral ``/status`` refresh, pagination, and node detail."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        label: str,
        custom_id: str,
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
        disabled: bool = False,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                custom_id=custom_id,
                style=style,
                disabled=disabled,
            ),
            row=row,
        )
        self._runtime = runtime

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
    ) -> Self:
        runtime = _runtime_from_interaction(interaction, "StatusRefreshButton")
        custom_id = match.group(0)
        if isinstance(item, discord.ui.Button):
            return cls(
                runtime,
                label=item.label or "更新",
                custom_id=custom_id,
                style=item.style,
                disabled=item.disabled,
            )
        return cls(runtime, label="更新", custom_id=custom_id)

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        await _handle_status_button(self._runtime, interaction, self.custom_id)


class StatusRefreshSelect(
    discord.ui.DynamicItem[discord.ui.Select[discord.ui.View]],
    template=r"^status:select$",
):
    """Dynamic node-detail select menu for ephemeral ``/status`` responses."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        placeholder: str = "詳細を見るノードを選択",
        options: list[discord.SelectOption] | None = None,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id="status:select",
                placeholder=placeholder,
                options=options or [],
            ),
            row=row,
        )
        self._runtime = runtime

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
    ) -> Self:
        _ = match
        runtime = _runtime_from_interaction(interaction, "StatusRefreshSelect")
        if isinstance(item, discord.ui.Select):
            return cls(
                runtime,
                placeholder=item.placeholder or "詳細を見るノードを選択",
                options=list(item.options),
            )
        return cls(runtime)

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        values = _selected_values(self.item, interaction)
        await _handle_status_select(self._runtime, interaction, values)


class StatusRefreshView(discord.ui.View):
    """Ephemeral ``/status`` view supporting ``[更新]``, pagination, and node detail."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        message: DiscordMessage | None = None,
        *,
        mode: str = "all",
        target: str | None = None,
        page: int = 0,
        timeout: float | None = 900.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self._runtime = runtime
        if message is None:
            custom_id = (
                f"status:detail:{target}"
                if target is not None
                else f"status:refresh:{mode}:{page}"
            )
            self.add_item(
                StatusRefreshButton(
                    runtime,
                    label="更新",
                    custom_id=custom_id,
                    style=discord.ButtonStyle.primary,
                )
            )
            return

        current_row = 0
        for row_spec in message.components:
            row_used = 0
            for comp in row_spec.components:
                if isinstance(comp, ButtonSpec):
                    if row_used >= 5:
                        current_row += 1
                        row_used = 0
                    if StatusRefreshButton.__discord_ui_compiled_template__.fullmatch(
                        comp.custom_id
                    ):
                        self.add_item(
                            StatusRefreshButton(
                                runtime,
                                label=comp.label,
                                custom_id=comp.custom_id,
                                style=_BUTTON_STYLE_MAP[comp.style],
                                disabled=comp.disabled,
                                row=current_row,
                            )
                        )
                    else:
                        self.add_item(
                            _CallbackButton(
                                label=comp.label,
                                custom_id=comp.custom_id,
                                style=_BUTTON_STYLE_MAP[comp.style],
                                disabled=comp.disabled,
                                row=current_row,
                                handler=self._make_fallback_button_handler(
                                    comp.custom_id
                                ),
                            )
                        )
                    row_used += 1
                else:
                    if row_used > 0:
                        current_row += 1
                        row_used = 0
                    options = [
                        discord.SelectOption(
                            label=opt.label,
                            value=opt.value,
                            description=opt.description,
                            default=opt.default,
                        )
                        for opt in comp.options
                    ]
                    if comp.custom_id == "status:select":
                        self.add_item(
                            StatusRefreshSelect(
                                runtime,
                                placeholder=comp.placeholder,
                                options=options,
                                row=current_row,
                            )
                        )
                    else:
                        self.add_item(
                            discord.ui.Select(
                                custom_id=comp.custom_id,
                                placeholder=comp.placeholder,
                                options=options,
                                row=current_row,
                            )
                        )
                    current_row += 1
            if row_used > 0:
                current_row += 1

    def _make_fallback_button_handler(
        self, custom_id: str
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def _callback(interaction: discord.Interaction) -> None:
            await _handle_status_button(self._runtime, interaction, custom_id)

        return _callback

    @override
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
        /,
    ) -> None:
        _ = item
        await _handle_view_error(self._runtime, interaction, error)


async def _reply_board_status_list(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    *,
    selector: str,
    command_label: str,
    error_prefix: str,
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        result = await get_status_list(
            actor,
            selector,
            registry=runtime.registry,
            metrics=runtime.metrics,
            clock=runtime.clock,
            hypervisor=runtime.hypervisor if selector == "mine" else None,
            tailscale=runtime.tailscale,
            notifier=runtime.notifier,
            config=runtime.core_config,
        )
        reply = render_status_list(result, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        try:
            await send_interaction_message(
                interaction, render_error(str(exc), env_tag=runtime.settings.env_tag)
            )
        finally:
            await notify_user_command_error(
                runtime, interaction, exc, command=command_label
            )
        return
    except Exception as exc:
        _LOGGER.exception("Board %s query failed", selector)
        try:
            await send_interaction_message(
                interaction,
                render_error(
                    f"{error_prefix}: {exc}",
                    env_tag=runtime.settings.env_tag,
                ),
            )
        finally:
            await notify_user_command_error(
                runtime, interaction, exc, command=command_label
            )
        return

    await send_interaction_message(
        interaction, reply, view=StatusRefreshView(runtime, reply)
    )


async def _reply_board_detail(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    node_name: str,
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        detail = await get_status_detail(
            actor,
            node_name,
            registry=runtime.registry,
            metrics=runtime.metrics,
            clock=runtime.clock,
            tailscale=runtime.tailscale,
            notifier=runtime.notifier,
            config=runtime.core_config,
        )
        reply = render_status_detail(detail, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        try:
            await send_interaction_message(
                interaction, render_error(str(exc), env_tag=runtime.settings.env_tag)
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="#status (ノード詳細)",
                arguments={"node": node_name},
            )
        return
    except Exception as exc:
        _LOGGER.exception("Board node detail query failed")
        try:
            await send_interaction_message(
                interaction,
                render_error(
                    f"ノード詳細の取得に失敗しました: {exc}",
                    env_tag=runtime.settings.env_tag,
                ),
            )
        finally:
            await notify_user_command_error(
                runtime,
                interaction,
                exc,
                command="#status (ノード詳細)",
                arguments={"node": node_name},
            )
        return

    await send_interaction_message(
        interaction, reply, view=StatusRefreshView(runtime, reply)
    )


class StatusBoardDetailSelect(
    discord.ui.DynamicItem[discord.ui.Select[discord.ui.View]],
    template=r"^board:detail:(?P<page>\d+)$",
):
    """Persistent dynamic node-detail select menu for ``#status`` board pages."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        page: int = 0,
        placeholder: str = "詳細を見るノードを選択",
        options: list[discord.SelectOption] | None = None,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Select(
                custom_id=f"board:detail:{page}",
                placeholder=placeholder,
                options=options or [],
            ),
            row=row,
        )
        self._runtime = runtime

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[discord.ui.View],
        match: re.Match[str],
    ) -> Self:
        runtime_obj = _runtime_from_interaction(interaction, "StatusBoardDetailSelect")
        page = int(match.group("page"))
        if isinstance(item, discord.ui.Select):
            return cls(
                runtime_obj,
                page=page,
                placeholder=item.placeholder or "詳細を見るノードを選択",
                options=list(item.options),
            )
        return cls(runtime_obj, page=page)

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        values = _selected_values(self.item, interaction)
        if not values:
            if not interaction.response.is_done():
                await interaction.response.defer()
            return
        await _reply_board_detail(self._runtime, interaction, values[0])


class StatusBoardView(discord.ui.View):
    """Persistent view (``timeout=None``) attached to ``#status`` board messages."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        message: DiscordMessage | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self._runtime = runtime

        if message is None:
            mine_btn: discord.ui.Button[discord.ui.View] = _CallbackButton(
                label="自分の VM",
                custom_id="board:mine",
                style=discord.ButtonStyle.secondary,
                row=0,
                handler=self._handle_mine,
            )
            config_btn: discord.ui.Button[discord.ui.View] = _CallbackButton(
                label="現在の設定",
                custom_id="board:config",
                style=discord.ButtonStyle.secondary,
                row=0,
                handler=self._handle_config,
            )
            self.add_item(mine_btn)
            self.add_item(config_btn)
            self.add_item(StatusBoardDetailSelect(runtime, page=0, row=1))
            return

        current_row = 0
        for row_spec in message.components:
            row_used = 0
            for comp in row_spec.components:
                if isinstance(comp, ButtonSpec):
                    if row_used >= 5:
                        current_row += 1
                        row_used = 0
                    btn_cb = self._button_callback_for(comp)
                    btn: discord.ui.Button[discord.ui.View] = (
                        _CallbackButton(
                            label=comp.label,
                            custom_id=comp.custom_id,
                            style=_BUTTON_STYLE_MAP[comp.style],
                            disabled=comp.disabled,
                            row=current_row,
                            handler=btn_cb,
                        )
                        if btn_cb is not None
                        else discord.ui.Button(
                            label=comp.label,
                            custom_id=comp.custom_id,
                            style=_BUTTON_STYLE_MAP[comp.style],
                            disabled=comp.disabled,
                            row=current_row,
                        )
                    )
                    self.add_item(btn)
                    row_used += 1
                else:
                    if row_used > 0:
                        current_row += 1
                        row_used = 0
                    options = [
                        discord.SelectOption(
                            label=opt.label,
                            value=opt.value,
                            description=opt.description,
                            default=opt.default,
                        )
                        for opt in comp.options
                    ]
                    if comp.custom_id.startswith("board:detail:"):
                        raw_page = comp.custom_id.removeprefix("board:detail:")
                        page = int(raw_page) if raw_page.isdigit() else 0
                        self.add_item(
                            StatusBoardDetailSelect(
                                runtime,
                                page=page,
                                placeholder=comp.placeholder,
                                options=options,
                                row=current_row,
                            )
                        )
                    else:
                        self.add_item(
                            discord.ui.Select(
                                custom_id=comp.custom_id,
                                placeholder=comp.placeholder,
                                options=options,
                                row=current_row,
                            )
                        )
                    current_row += 1
            if row_used > 0:
                current_row += 1

    @classmethod
    def from_discord_message(
        cls, runtime: RuntimeContainer, message: DiscordMessage
    ) -> Self:
        """Build a ``StatusBoardView`` populated with options from ``message``."""
        return cls(runtime, message=message)

    def _button_callback_for(
        self, spec: ButtonSpec
    ) -> Callable[[discord.Interaction], Awaitable[None]] | None:
        if spec.custom_id == "board:mine":
            return self._handle_mine
        if spec.custom_id == "board:config":
            return self._handle_config
        return None

    async def _handle_mine(self, interaction: discord.Interaction) -> None:
        await _reply_board_status_list(
            self._runtime,
            interaction,
            selector="mine",
            command_label="#status (自分の VM)",
            error_prefix="VM 一覧の取得に失敗しました",
        )

    async def _handle_config(self, interaction: discord.Interaction) -> None:
        await _reply_board_status_list(
            self._runtime,
            interaction,
            selector="config",
            command_label="#status (現在の設定)",
            error_prefix="設定の取得に失敗しました",
        )

    @override
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
        /,
    ) -> None:
        _ = item
        await _handle_view_error(self._runtime, interaction, error)


def _has_custom_id_prefix(message: DiscordMessage, prefix: str) -> bool:
    for row in message.components:
        for comp in row.components:
            if comp.custom_id.startswith(prefix):
                return True
    return False


def build_discord_notifier_callbacks(runtime: RuntimeContainer) -> ViewFactory:
    """Create a ``DiscordNotifier`` ``view_factory`` binding interactive views."""

    def _view_factory(message: DiscordMessage) -> discord.ui.View | None:
        if not message.components:
            return None
        if _has_custom_id_prefix(message, "board:"):
            return StatusBoardView.from_discord_message(runtime, message)
        if _has_custom_id_prefix(message, "status:"):
            return StatusRefreshView(runtime, message)
        return build_discord_view(message)

    return _view_factory
