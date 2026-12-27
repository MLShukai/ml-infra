"""Discord ``Notifier`` implementation translating ``DiscordMessage`` to ``discord.py``."""

import logging
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Protocol, cast

import discord

from mlgate_adapters.config import DiscordConfig
from mlgate_core.render import render_dm_blocked_fallback
from mlgate_core.types import (
    ButtonSpec,
    ButtonStyle,
    ChannelMessage,
    DiscordMessage,
    Notification,
)

type ViewFactory = Callable[[DiscordMessage], discord.ui.View | None]

_LOGGER = logging.getLogger(__name__)

_BUTTON_STYLE_MAP: dict[ButtonStyle, discord.ButtonStyle] = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


class _SentMessage(Protocol):
    @property
    def id(self) -> int: ...

    async def edit(
        self,
        *,
        content: str | None = ...,
        embeds: Sequence[discord.Embed] = ...,
        allowed_mentions: discord.AllowedMentions | None = ...,
        view: discord.ui.View | None = ...,
    ) -> object: ...

    async def delete(self) -> None: ...


class _MessageTarget(Protocol):
    async def send(
        self,
        content: str | None = None,
        *,
        embeds: Sequence[discord.Embed] | None = None,
        allowed_mentions: discord.AllowedMentions | None = None,
        view: discord.ui.View | None = None,
    ) -> _SentMessage: ...


class _FetchableChannel(_MessageTarget, Protocol):
    async def fetch_message(self, id: int, /) -> _SentMessage: ...


class _HistoryMessage(Protocol):
    @property
    def id(self) -> int: ...

    @property
    def content(self) -> str: ...

    @property
    def author(self) -> object: ...


class _HistoryChannel(_MessageTarget, Protocol):
    def history(
        self,
        *,
        limit: int | None = ...,
        oldest_first: bool | None = ...,
    ) -> AsyncIterator[_HistoryMessage]: ...


class _DiscordClientLike(Protocol):
    def get_user(self, id: int, /) -> object | None: ...

    async def fetch_user(self, user_id: int, /) -> object: ...

    def get_channel(self, id: int, /) -> object | None: ...

    async def fetch_channel(self, channel_id: int, /) -> object: ...


def _as_message_target(obj: object) -> _MessageTarget | None:
    if obj is not None and callable(getattr(obj, "send", None)):
        return cast(_MessageTarget, obj)
    return None


def _as_fetchable_channel(obj: object) -> _FetchableChannel | None:
    if (
        obj is not None
        and callable(getattr(obj, "send", None))
        and callable(getattr(obj, "fetch_message", None))
    ):
        return cast(_FetchableChannel, obj)
    return None


def _as_history_channel(obj: object) -> _HistoryChannel | None:
    if (
        obj is not None
        and callable(getattr(obj, "send", None))
        and callable(getattr(obj, "history", None))
    ):
        return cast(_HistoryChannel, obj)
    return None


def build_discord_embeds(message: DiscordMessage) -> list[discord.Embed]:
    """Translate pure ``EmbedSpec`` tuples into ``discord.Embed`` instances."""
    embeds: list[discord.Embed] = []
    for spec in message.embeds:
        embed = discord.Embed(
            title=spec.title,
            description=spec.description,
            color=discord.Color(spec.color) if spec.color is not None else None,
        )
        for field in spec.fields:
            embed.add_field(name=field.name, value=field.value, inline=field.inline)
        if spec.footer is not None:
            embed.set_footer(text=spec.footer)
        embeds.append(embed)
    return embeds


def build_discord_view(message: DiscordMessage) -> discord.ui.View | None:
    """Translate pure ``ActionRowSpec`` tuples into a non-persistent ``discord.ui.View``."""
    if not message.components:
        return None
    view = discord.ui.View(timeout=None)
    current_row = 0
    for row in message.components:
        row_used = 0
        for comp in row.components:
            if isinstance(comp, ButtonSpec):
                if row_used >= 5:
                    current_row += 1
                    row_used = 0
                button: discord.ui.Button[discord.ui.View] = discord.ui.Button(
                    label=comp.label,
                    custom_id=comp.custom_id,
                    style=_BUTTON_STYLE_MAP[comp.style],
                    disabled=comp.disabled,
                    row=current_row,
                )
                view.add_item(button)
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
                select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
                    custom_id=comp.custom_id,
                    placeholder=comp.placeholder,
                    options=options,
                    row=current_row,
                )
                view.add_item(select)
                current_row += 1
        if row_used > 0:
            current_row += 1
    return view


class DiscordNotifier:
    """``Notifier`` backed by a ``discord.Client`` and ``DiscordConfig``."""

    def __init__(
        self,
        client: _DiscordClientLike,
        config: DiscordConfig,
        *,
        view_factory: ViewFactory | None = None,
        env_tag: str = "",
    ) -> None:
        self._client = client
        self._config = config
        self._view_factory = view_factory
        self._env_tag = env_tag
        self._channel_map: dict[str, int | None] = {
            "channel:status": config.channel_status,
            "channel:activity": config.channel_activity,
            "channel:general": config.channel_general,
            "channel:readme": config.channel_readme,
            "channel:admin": config.channel_admin,
            "channel:alerts": config.channel_alerts,
        }

    def _resolve_channel_id(self, destination: str) -> int | None:
        if destination in self._channel_map:
            return self._channel_map[destination]
        if destination.isdigit():
            return int(destination)
        return None

    async def _resolve_channel(self, destination: str) -> _MessageTarget | None:
        channel_id = self._resolve_channel_id(destination)
        if channel_id is None:
            return None
        cached = _as_message_target(self._client.get_channel(channel_id))
        if cached is not None:
            return cached
        try:
            fetched = await self._client.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to fetch Discord channel %s (id=%s): %s",
                destination,
                channel_id,
                exc,
            )
            return None
        return _as_message_target(fetched)

    async def _resolve_user(self, raw_id: str) -> _MessageTarget | None:
        if not raw_id.isdigit():
            return None
        uid = int(raw_id)
        cached = _as_message_target(self._client.get_user(uid))
        if cached is not None:
            return cached
        try:
            fetched = await self._client.fetch_user(uid)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
        return _as_message_target(fetched)

    def _make_view(self, message: DiscordMessage) -> discord.ui.View | None:
        if self._view_factory is not None:
            return self._view_factory(message)
        return build_discord_view(message)

    def _allowed_mentions(
        self, destination: str, message: DiscordMessage
    ) -> discord.AllowedMentions:
        if destination == "channel:activity" or message.suppress_mentions:
            return discord.AllowedMentions.none()
        return discord.AllowedMentions.all()

    async def _send_dm_blocked_fallback(self, discord_id: str) -> None:
        general_channel = await self._resolve_channel("channel:general")
        if general_channel is None:
            return
        fallback_msg = render_dm_blocked_fallback(discord_id, env_tag=self._env_tag)
        try:
            await general_channel.send(
                content=fallback_msg.content,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except (discord.Forbidden, discord.HTTPException):
            return

    async def send(self, notification: Notification) -> str | None:
        """Deliver a ``Notification`` to a Discord DM or logical channel."""
        msg = notification.message
        embeds = build_discord_embeds(msg)
        view = self._make_view(msg)
        content: str | None = msg.content if msg.content else None

        if notification.destination.startswith("dm:"):
            raw_id = notification.destination.removeprefix("dm:")
            user = await self._resolve_user(raw_id)
            if user is None:
                return None
            dm_mentions = (
                discord.AllowedMentions.none() if msg.suppress_mentions else None
            )
            try:
                posted = await user.send(
                    content=content,
                    embeds=embeds if embeds else None,
                    allowed_mentions=dm_mentions,
                    view=view,
                )
            except discord.Forbidden:
                if notification.fallback_on_dm_block:
                    fallback_id = notification.fallback_discord_id or raw_id
                    await self._send_dm_blocked_fallback(fallback_id)
                return None
            except discord.HTTPException:
                return None
            return str(posted.id)

        channel = await self._resolve_channel(notification.destination)
        if channel is None:
            return None
        allowed_mentions = self._allowed_mentions(notification.destination, msg)
        try:
            posted = await channel.send(
                content=content,
                embeds=embeds if embeds else None,
                allowed_mentions=allowed_mentions,
                view=view,
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to send Discord notification (kind=%s) to %s: %s",
                notification.kind,
                notification.destination,
                exc,
            )
            return None
        return str(posted.id)

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        """Edit an existing Discord message on ``channel``."""
        if not message_id.isdigit():
            return False
        resolved = await self._resolve_channel(channel)
        target = _as_fetchable_channel(resolved)
        if target is None:
            return False
        try:
            existing = await target.fetch_message(int(message_id))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to fetch Discord message %s on %s for edit: %s",
                message_id,
                channel,
                exc,
            )
            return False

        embeds = build_discord_embeds(message)
        view = self._make_view(message)
        allowed_mentions = self._allowed_mentions(channel, message)
        try:
            await existing.edit(
                content=message.content if message.content else None,
                embeds=embeds,
                allowed_mentions=allowed_mentions,
                view=view,
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to edit Discord message %s on %s: %s",
                message_id,
                channel,
                exc,
            )
            return False
        return True

    async def edit_message(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        """Alias for ``edit`` matching message-management terminology."""
        return await self.edit(channel, message_id, message)

    async def delete_message(self, channel: str, message_id: str) -> bool:
        """Delete an existing Discord message on ``channel``."""
        if not message_id.isdigit():
            return False
        resolved = await self._resolve_channel(channel)
        target = _as_fetchable_channel(resolved)
        if target is None:
            return False
        try:
            existing = await target.fetch_message(int(message_id))
            await existing.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to delete Discord message %s on %s: %s",
                message_id,
                channel,
                exc,
            )
            return False
        return True

    def _is_own_message(self, message: _HistoryMessage) -> bool:
        bot_user = getattr(self._client, "user", None)
        bot_id = getattr(bot_user, "id", None)
        if isinstance(bot_id, int):
            return getattr(message.author, "id", None) == bot_id
        return bool(getattr(message.author, "bot", False))

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        """Return existing messages posted by this bot on ``channel`` (oldest first)."""
        resolved = await self._resolve_channel(channel)
        target = _as_history_channel(resolved)
        if target is None:
            return None
        try:
            items: list[ChannelMessage] = []
            async for msg in target.history(limit=limit, oldest_first=True):
                if self._is_own_message(msg):
                    items.append(
                        ChannelMessage(message_id=str(msg.id), content=msg.content)
                    )
            return tuple(items)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to read Discord channel history for %s: %s",
                channel,
                exc,
            )
            return None

    async def test_dm(self, discord_id: str) -> bool:
        """Send a DM connectivity check message to ``discord_id``."""
        user = await self._resolve_user(discord_id)
        if user is None:
            return False
        try:
            await user.send(
                content="✅ ML クラスタ Bot からの DM 受信テストに成功しました。"
            )
        except (discord.Forbidden, discord.HTTPException):
            return False
        return True
