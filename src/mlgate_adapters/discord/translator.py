"""Translators between ``mlgate_core`` pure UI/actor models and ``discord.py``."""

from collections.abc import Iterable
from typing import TypedDict, cast

import discord

from mlgate_adapters.config import AppSettings, DiscordConfig
from mlgate_adapters.notify.discord_notifier import (
    build_discord_embeds,
    build_discord_view,
)
from mlgate_core.types import Actor, DiscordMessage

__all__ = [
    "DiscordEditKwargs",
    "DiscordSendKwargs",
    "actor_from_interaction",
    "build_discord_embeds",
    "build_discord_view",
    "edit_interaction_message",
    "send_interaction_message",
    "to_discord_edit_kwargs",
    "to_discord_kwargs",
]


class DiscordSendKwargs(TypedDict, total=False):
    """Keyword arguments compatible with ``InteractionResponse.send_message`` / ``Webhook.send``."""

    content: str
    embeds: list[discord.Embed]
    view: discord.ui.View
    ephemeral: bool
    allowed_mentions: discord.AllowedMentions


class DiscordEditKwargs(TypedDict, total=False):
    """Keyword arguments compatible with ``edit_message`` / ``edit_original_response``."""

    content: str | None
    embeds: list[discord.Embed]
    view: discord.ui.View | None
    allowed_mentions: discord.AllowedMentions


def _extract_role_ids(user: object) -> set[int]:
    raw_roles = getattr(user, "roles", None)
    if not isinstance(raw_roles, Iterable):
        return set()
    role_ids: set[int] = set()
    for role in cast(Iterable[object], raw_roles):
        if isinstance(role, int) and not isinstance(role, bool):
            role_ids.add(role)
            continue
        rid = cast(object, getattr(role, "id", None))
        if isinstance(rid, int) and not isinstance(rid, bool):
            role_ids.add(rid)
    return role_ids


def actor_from_interaction(
    interaction: discord.Interaction,
    settings: AppSettings | DiscordConfig,
) -> Actor:
    """Translate a Discord ``Interaction`` member and ``DiscordConfig`` into an ``Actor``."""
    discord_cfg = settings.discord if isinstance(settings, AppSettings) else settings
    user = interaction.user
    role_ids = _extract_role_ids(user)
    has_user = discord_cfg.role_user is not None and discord_cfg.role_user in role_ids
    has_admin = (
        discord_cfg.role_admin is not None and discord_cfg.role_admin in role_ids
    )
    raw_name = getattr(user, "name", None)
    username = raw_name if isinstance(raw_name, str) and raw_name else None
    return Actor(
        discord_id=str(user.id),
        has_user_role=has_user,
        has_admin_role=has_admin,
        username=username,
    )


def to_discord_kwargs(
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
    include_ephemeral: bool = True,
) -> DiscordSendKwargs:
    """Convert a pure ``DiscordMessage`` into ``discord.py`` send keyword arguments."""
    kwargs: DiscordSendKwargs = {}
    if message.content:
        kwargs["content"] = message.content
    embeds = build_discord_embeds(message)
    if embeds:
        kwargs["embeds"] = embeds
    resolved_view = view if view is not None else build_discord_view(message)
    if resolved_view is not None:
        kwargs["view"] = resolved_view
    kwargs["allowed_mentions"] = (
        discord.AllowedMentions.none()
        if message.suppress_mentions
        else discord.AllowedMentions.all()
    )
    if include_ephemeral:
        kwargs["ephemeral"] = message.ephemeral
    return kwargs


def to_discord_edit_kwargs(
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
    clear_view: bool = False,
) -> DiscordEditKwargs:
    """Convert a pure ``DiscordMessage`` into ``discord.py`` edit keyword arguments."""
    kwargs: DiscordEditKwargs = {
        "content": message.content if message.content else None,
        "embeds": build_discord_embeds(message),
        "allowed_mentions": (
            discord.AllowedMentions.none()
            if message.suppress_mentions
            else discord.AllowedMentions.all()
        ),
    }
    if clear_view:
        kwargs["view"] = None
    else:
        resolved_view = view if view is not None else build_discord_view(message)
        if resolved_view is not None:
            kwargs["view"] = resolved_view
    return kwargs


async def send_interaction_message(
    interaction: discord.Interaction,
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """Send a ``DiscordMessage`` via ``response.send_message`` or ``followup.send``."""
    kwargs = to_discord_kwargs(message, view=view, include_ephemeral=True)
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def edit_interaction_message(
    interaction: discord.Interaction,
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
    clear_view: bool = False,
) -> None:
    """Update an existing interaction message via ``edit_original_response`` or ``edit_message``."""
    kwargs = to_discord_edit_kwargs(message, view=view, clear_view=clear_view)
    if interaction.response.is_done():
        await interaction.edit_original_response(**kwargs)
    else:
        await interaction.response.edit_message(**kwargs)
