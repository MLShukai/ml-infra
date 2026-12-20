"""Discord UI Views for confirmations, ``/status``, and the ``#ml-status`` board."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Self, cast, override

import discord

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
    SelectMenuSpec,
)
from mlgate_core.usecases.status import get_status_detail, get_status_list

__all__ = [
    "ConfirmView",
    "StatusBoardDetailSelect",
    "StatusBoardView",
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


class _CallbackSelect(discord.ui.Select[discord.ui.View]):
    def __init__(
        self,
        *,
        custom_id: str,
        placeholder: str | None,
        options: list[discord.SelectOption],
        row: int | None = None,
        handler: Callable[
            [discord.Interaction, discord.ui.Select[discord.ui.View]], Awaitable[None]
        ],
    ) -> None:
        super().__init__(
            custom_id=custom_id,
            placeholder=placeholder,
            options=options,
            row=row,
        )
        self._handler = handler

    @override
    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, self)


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


def _add_specs_to_view(
    view: discord.ui.View,
    message: DiscordMessage,
    *,
    button_callback_factory: Callable[
        [ButtonSpec], Callable[[discord.Interaction], Awaitable[None]] | None
    ],
    select_callback_factory: Callable[
        [SelectMenuSpec],
        Callable[
            [discord.Interaction, discord.ui.Select[discord.ui.View]], Awaitable[None]
        ]
        | None,
    ],
) -> None:
    current_row = 0
    for row_spec in message.components:
        row_used = 0
        for comp in row_spec.components:
            if isinstance(comp, ButtonSpec):
                if row_used >= 5:
                    current_row += 1
                    row_used = 0
                btn_cb = button_callback_factory(comp)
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
                view.add_item(btn)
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
                sel_cb = select_callback_factory(comp)
                sel: discord.ui.Select[discord.ui.View] = (
                    _CallbackSelect(
                        custom_id=comp.custom_id,
                        placeholder=comp.placeholder,
                        options=options,
                        row=current_row,
                        handler=sel_cb,
                    )
                    if sel_cb is not None
                    else discord.ui.Select(
                        custom_id=comp.custom_id,
                        placeholder=comp.placeholder,
                        options=options,
                        row=current_row,
                    )
                )
                view.add_item(sel)
                current_row += 1
        if row_used > 0:
            current_row += 1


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
    ) -> None:
        super().__init__(timeout=timeout)
        self._author_id = str(author_id)
        self._on_confirm = on_confirm
        self._mutation_lock = mutation_lock
        self._env_tag = env_tag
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
        try:
            if self._mutation_lock is not None:
                async with self._mutation_lock:
                    reply = await self._on_confirm()
            else:
                reply = await self._on_confirm()
        except MlgateError as exc:
            reply = render_error(str(exc), env_tag=self._env_tag)
        except Exception as exc:
            _LOGGER.exception("ConfirmView execution failed")
            reply = render_error(
                f"処理中にエラーが発生しました: {exc}", env_tag=self._env_tag
            )
        await edit_interaction_message(interaction, reply, clear_view=True)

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
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self._runtime = runtime
        if message is None:
            custom_id = (
                f"status:detail:{target}"
                if target is not None
                else f"status:refresh:{mode}:{page}"
            )
            btn: discord.ui.Button[discord.ui.View] = _CallbackButton(
                label="更新",
                custom_id=custom_id,
                style=discord.ButtonStyle.primary,
                handler=self._make_button_callback(custom_id),
            )
            self.add_item(btn)
            return

        _add_specs_to_view(
            self,
            message,
            button_callback_factory=lambda spec: self._make_button_callback(
                spec.custom_id
            ),
            select_callback_factory=lambda spec: self._make_select_callback(
                spec.custom_id
            ),
        )

    def _make_button_callback(
        self, custom_id: str
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def _callback(interaction: discord.Interaction) -> None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            actor = actor_from_interaction(interaction, self._runtime.settings)
            try:
                if custom_id.startswith("status:detail:"):
                    node_name = custom_id.removeprefix("status:detail:")
                    detail = await get_status_detail(
                        actor,
                        node_name,
                        registry=self._runtime.registry,
                        metrics=self._runtime.metrics,
                        clock=self._runtime.clock,
                        config=self._runtime.core_config,
                    )
                    reply = render_status_detail(
                        detail, env_tag=self._runtime.settings.env_tag
                    )
                else:
                    parts = custom_id.split(":")
                    selector = parts[2] if len(parts) >= 3 else "all"
                    page_idx = (
                        int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
                    )
                    status_res = await get_status_list(
                        actor,
                        selector,
                        page=page_idx,
                        registry=self._runtime.registry,
                        metrics=self._runtime.metrics,
                        clock=self._runtime.clock,
                        hypervisor=self._runtime.hypervisor,
                        config=self._runtime.core_config,
                    )
                    reply = render_status_list(
                        status_res, env_tag=self._runtime.settings.env_tag
                    )
            except MlgateError as exc:
                await edit_interaction_message(
                    interaction,
                    render_error(str(exc), env_tag=self._runtime.settings.env_tag),
                    clear_view=True,
                )
                return
            except Exception as exc:
                _LOGGER.exception("Status refresh failed")
                await edit_interaction_message(
                    interaction,
                    render_error(
                        f"ステータス更新に失敗しました: {exc}",
                        env_tag=self._runtime.settings.env_tag,
                    ),
                    clear_view=True,
                )
                return

            new_view = StatusRefreshView(self._runtime, reply)
            await edit_interaction_message(interaction, reply, view=new_view)

        return _callback

    def _make_select_callback(
        self, custom_id: str
    ) -> Callable[
        [discord.Interaction, discord.ui.Select[discord.ui.View]], Awaitable[None]
    ]:
        _ = custom_id

        async def _callback(
            interaction: discord.Interaction,
            select: discord.ui.Select[discord.ui.View],
        ) -> None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            values = _selected_values(select, interaction)
            if not values:
                return
            actor = actor_from_interaction(interaction, self._runtime.settings)
            try:
                detail = await get_status_detail(
                    actor,
                    values[0],
                    registry=self._runtime.registry,
                    metrics=self._runtime.metrics,
                    clock=self._runtime.clock,
                    config=self._runtime.core_config,
                )
                reply = render_status_detail(
                    detail, env_tag=self._runtime.settings.env_tag
                )
            except MlgateError as exc:
                await edit_interaction_message(
                    interaction,
                    render_error(str(exc), env_tag=self._runtime.settings.env_tag),
                    clear_view=True,
                )
                return
            except Exception as exc:
                _LOGGER.exception("Status detail select failed")
                await edit_interaction_message(
                    interaction,
                    render_error(
                        f"ノード詳細の取得に失敗しました: {exc}",
                        env_tag=self._runtime.settings.env_tag,
                    ),
                    clear_view=True,
                )
                return

            new_view = StatusRefreshView(self._runtime, reply)
            await edit_interaction_message(interaction, reply, view=new_view)

        return _callback


async def _reply_board_mine(
    runtime: RuntimeContainer, interaction: discord.Interaction
) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        result = await get_status_list(
            actor,
            "mine",
            registry=runtime.registry,
            metrics=runtime.metrics,
            clock=runtime.clock,
            hypervisor=runtime.hypervisor,
            config=runtime.core_config,
        )
        reply = render_status_list(result, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        await send_interaction_message(
            interaction, render_error(str(exc), env_tag=runtime.settings.env_tag)
        )
        return
    except Exception as exc:
        _LOGGER.exception("Board mine query failed")
        await send_interaction_message(
            interaction,
            render_error(
                f"VM 一覧の取得に失敗しました: {exc}", env_tag=runtime.settings.env_tag
            ),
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
        await interaction.response.defer(ephemeral=True)
    actor = actor_from_interaction(interaction, runtime.settings)
    try:
        detail = await get_status_detail(
            actor,
            node_name,
            registry=runtime.registry,
            metrics=runtime.metrics,
            clock=runtime.clock,
            config=runtime.core_config,
        )
        reply = render_status_detail(detail, env_tag=runtime.settings.env_tag)
    except MlgateError as exc:
        await send_interaction_message(
            interaction, render_error(str(exc), env_tag=runtime.settings.env_tag)
        )
        return
    except Exception as exc:
        _LOGGER.exception("Board node detail query failed")
        await send_interaction_message(
            interaction,
            render_error(
                f"ノード詳細の取得に失敗しました: {exc}",
                env_tag=runtime.settings.env_tag,
            ),
        )
        return

    await send_interaction_message(
        interaction, reply, view=StatusRefreshView(runtime, reply)
    )


class StatusBoardDetailSelect(
    discord.ui.DynamicItem[discord.ui.Select[discord.ui.View]],
    template=r"^board:detail:(?P<page>\d+)$",
):
    """Persistent dynamic node-detail select menu for ``#ml-status`` board pages."""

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
        runtime_obj = cast(object, getattr(interaction.client, "runtime", None))
        if not isinstance(runtime_obj, RuntimeContainer):
            raise RuntimeError(
                "StatusBoardDetailSelect requires interaction.client.runtime"
            )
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
            return
        await _reply_board_detail(self._runtime, interaction, values[0])


class StatusBoardView(discord.ui.View):
    """Persistent view (``timeout=None``) attached to ``#ml-status`` board messages."""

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
            self.add_item(mine_btn)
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
        return None

    async def _handle_mine(self, interaction: discord.Interaction) -> None:
        await _reply_board_mine(self._runtime, interaction)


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
