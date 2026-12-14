"""Discord UI translation, actor extraction, and interaction response helpers."""

from collections.abc import Iterable
from typing import Protocol, cast

import discord

from mlgate_adapters.config import DiscordConfig
from mlgate_adapters.notify import build_discord_embeds
from mlgate_core.ports import (
    Clock,
    KeyInspector,
    MachineAgent,
    MetricsClient,
    NasManager,
    Notifier,
    Registry,
    TailscaleClient,
)
from mlgate_core.types import Actor, BasePackages, CoreConfig, DiscordMessage


class DiscordAppContext(Protocol):
    """Runtime dependencies exposed to Discord commands, modals, and views."""

    @property
    def core_config(self) -> CoreConfig: ...

    @property
    def discord_config(self) -> DiscordConfig: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def registry(self) -> Registry: ...

    @property
    def machine_agent(self) -> MachineAgent: ...

    @property
    def key_inspector(self) -> KeyInspector: ...

    @property
    def tailscale(self) -> TailscaleClient: ...

    @property
    def metrics(self) -> MetricsClient: ...

    @property
    def nas(self) -> NasManager: ...

    @property
    def notifier(self) -> Notifier: ...

    def load_base_packages(self) -> BasePackages: ...


class ContextProvider(Protocol):
    """Protocol implemented by ``MlgateDiscordBot`` to resolve context on restarts."""

    def get_context(self) -> DiscordAppContext | None: ...


class _GuildLike(Protocol):
    def get_member(self, user_id: int, /) -> object | None: ...


class _InteractionLike(Protocol):
    @property
    def user(self) -> object: ...

    @property
    def guild(self) -> object | None: ...

    @property
    def client(self) -> object: ...


def resolve_context_from_interaction(
    interaction: discord.Interaction,
) -> DiscordAppContext | None:
    """Resolve ``DiscordAppContext`` from ``interaction.client`` if available."""
    client = cast(object, interaction.client)
    getter = getattr(client, "get_context", None)
    if callable(getter):
        ctx = getter()
        if ctx is not None:
            return cast(DiscordAppContext, ctx)
    return None


def _extract_role_ids(member_obj: object) -> set[int]:
    roles_obj = getattr(member_obj, "roles", None)
    if roles_obj is None:
        return set()
    role_ids: set[int] = set()
    for role in cast(Iterable[object], roles_obj):
        role_id = getattr(role, "id", None)
        if isinstance(role_id, int) and not isinstance(role_id, bool):
            role_ids.add(role_id)
    return role_ids


def build_actor_from_interaction(
    interaction: discord.Interaction | _InteractionLike,
    discord_config: DiscordConfig,
    *,
    guild: discord.Guild | _GuildLike | None = None,
) -> Actor:
    """Construct ``Actor`` from Discord user & guild roles, never Discord perms."""
    user_obj = interaction.user
    raw_id = getattr(user_obj, "id", 0)
    discord_id = str(raw_id)
    username_raw = getattr(user_obj, "name", None)
    username = username_raw if isinstance(username_raw, str) else None

    has_roles_attr = getattr(user_obj, "roles", None) is not None
    role_ids: set[int] = _extract_role_ids(user_obj) if has_roles_attr else set()
    if not has_roles_attr:
        target_guild = guild if guild is not None else interaction.guild
        if target_guild is None:
            client = getattr(interaction, "client", None)
            if client is not None and discord_config.guild_id is not None:
                get_guild = getattr(client, "get_guild", None)
                if callable(get_guild):
                    target_guild = get_guild(discord_config.guild_id)
        if target_guild is not None and isinstance(raw_id, int):
            get_member = getattr(target_guild, "get_member", None)
            if callable(get_member):
                member = get_member(raw_id)
                if member is not None:
                    role_ids = _extract_role_ids(member)

    has_user_role = (
        discord_config.role_user is not None and discord_config.role_user in role_ids
    )
    has_admin_role = (
        discord_config.role_admin is not None and discord_config.role_admin in role_ids
    )
    return Actor(
        discord_id=discord_id,
        has_user_role=has_user_role,
        has_admin_role=has_admin_role,
        username=username,
    )


def extract_admin_discord_ids(
    guild: discord.Guild | object, role_admin_id: int | None
) -> set[str]:
    """Collect Discord user IDs of guild members holding ``ml-admin``."""
    if role_admin_id is None:
        return set()
    members = getattr(guild, "members", None)
    if members is None:
        return set()
    admin_ids: set[str] = set()
    for member in cast(Iterable[object], members):
        role_ids = _extract_role_ids(member)
        if role_admin_id in role_ids:
            mid = getattr(member, "id", None)
            if isinstance(mid, int) and not isinstance(mid, bool):
                admin_ids.add(str(mid))
    return admin_ids


def to_discord_embeds(message: DiscordMessage) -> list[discord.Embed]:
    """Translate ``DiscordMessage.embeds`` into ``discord.Embed`` instances."""
    return build_discord_embeds(message)


def allowed_mentions_for(
    message: DiscordMessage, *, destination: str = ""
) -> discord.AllowedMentions:
    """Resolve ``discord.AllowedMentions`` honoring ``suppress_mentions`` and channel."""
    if destination == "channel:activity" or message.suppress_mentions:
        return discord.AllowedMentions.none()
    return discord.AllowedMentions.all()


async def respond_with_message(
    interaction: discord.Interaction,
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """Send an interaction reply or followup using ``DiscordMessage`` fields."""
    embeds = to_discord_embeds(message)
    allowed = allowed_mentions_for(message)
    view_arg = view if view is not None else discord.utils.MISSING

    if interaction.response.is_done():
        content_arg = message.content if message.content else discord.utils.MISSING
        await interaction.followup.send(
            content=content_arg,
            embeds=embeds,
            ephemeral=message.ephemeral,
            allowed_mentions=allowed,
            view=view_arg,
        )
        return

    await interaction.response.send_message(
        content=message.content if message.content else None,
        embeds=embeds,
        ephemeral=message.ephemeral,
        allowed_mentions=allowed,
        view=view_arg,
    )


async def edit_with_message(
    interaction: discord.Interaction,
    message: DiscordMessage,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """Edit the interaction's message (or original deferred response)."""
    embeds = to_discord_embeds(message)
    allowed = allowed_mentions_for(message)
    content: str | None = message.content if message.content else None

    if interaction.response.is_done():
        await interaction.edit_original_response(
            content=content,
            embeds=embeds,
            allowed_mentions=allowed,
            view=view,
        )
        return

    await interaction.response.edit_message(
        content=content,
        embeds=embeds,
        allowed_mentions=allowed,
        view=view,
    )
