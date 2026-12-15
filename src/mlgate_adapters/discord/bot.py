"""Discord Bot client wiring ``CommandTree``, persistent views, and admin role sync."""

import logging
from typing import override

import discord
from discord import app_commands

from mlgate_adapters.config import AppSettings, DiscordConfig
from mlgate_adapters.discord.commands import DiscordCommandSuite, register_commands
from mlgate_adapters.discord.translator import (
    DiscordAppContext,
    extract_admin_discord_ids,
)
from mlgate_adapters.discord.views import (
    InteractiveViewFactory,
    PackageApproveButton,
    PackageRejectButton,
    StatusBoardDetailSelect,
    StatusBoardMineButton,
    TailscaleRevokeButton,
)
from mlgate_adapters.runtime import RuntimeContainer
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
from mlgate_core.types import (
    AdminRoleSyncResult,
    BasePackages,
    CoreConfig,
    DiscordMessage,
)
from mlgate_core.usecases import sync_admin_roles

_LOGGER = logging.getLogger(__name__)


class _ContainerDiscordContext:
    """Adapter exposing ``RuntimeContainer`` ports as a ``DiscordAppContext``."""

    def __init__(self, container: RuntimeContainer) -> None:
        self._container = container

    @property
    def core_config(self) -> CoreConfig:
        return self._container.core_config

    @property
    def discord_config(self) -> DiscordConfig:
        return self._container.settings.discord

    @property
    def clock(self) -> Clock:
        return self._container.clock

    @property
    def registry(self) -> Registry:
        return self._container.registry

    @property
    def machine_agent(self) -> MachineAgent:
        return self._container.machine_agent

    @property
    def key_inspector(self) -> KeyInspector:
        return self._container.key_inspector

    @property
    def tailscale(self) -> TailscaleClient:
        return self._container.tailscale

    @property
    def metrics(self) -> MetricsClient:
        return self._container.metrics

    @property
    def nas(self) -> NasManager:
        return self._container.nas

    @property
    def notifier(self) -> Notifier:
        return self._container.notifier

    def load_base_packages(self) -> BasePackages:
        return self._container.load_base_packages()


class MlgateDiscordBot(discord.Client):
    """``discord.Client`` hosting ``ml-gates`` slash commands and persistent UI views."""

    def __init__(self, settings: AppSettings) -> None:
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents)
        self._settings = settings
        self._tree = app_commands.CommandTree(self)
        self._context: DiscordAppContext | None = None
        self._command_suite: DiscordCommandSuite | None = None
        self._commands_registered = False

    @property
    def tree(self) -> app_commands.CommandTree:
        """Return the ``app_commands.CommandTree`` attached to this bot."""
        return self._tree

    @property
    def command_suite(self) -> DiscordCommandSuite | None:
        """Return registered slash command handles once bound."""
        return self._command_suite

    def get_context(self) -> DiscordAppContext | None:
        """Return the bound ``DiscordAppContext`` if initialized."""
        return self._context

    def bind_context(self, context: DiscordAppContext) -> DiscordCommandSuite:
        """Bind ``context`` and register slash commands once."""
        self._context = context
        if not self._commands_registered:
            self._command_suite = register_commands(self._tree, context)
            self._commands_registered = True
        assert self._command_suite is not None
        return self._command_suite

    def bind_container(self, container: RuntimeContainer) -> DiscordCommandSuite:
        """Bind a ``RuntimeContainer`` to this bot."""
        return self.bind_context(_ContainerDiscordContext(container))

    def build_view(self, message: DiscordMessage) -> discord.ui.View | None:
        """Translate ``DiscordMessage.components`` into interactive Discord views."""
        return InteractiveViewFactory(self._context)(message)

    def _sync_guild(self) -> discord.Guild | None:
        guild_id = self._settings.discord.guild_id
        if guild_id is None:
            return None
        return self.get_guild(guild_id)

    @override
    async def setup_hook(self) -> None:
        self.add_dynamic_items(
            PackageApproveButton,
            PackageRejectButton,
            StatusBoardMineButton,
            StatusBoardDetailSelect,
            TailscaleRevokeButton,
        )
        guild_id = self._settings.discord.guild_id
        if guild_id is not None:
            guild_obj = discord.Object(id=guild_id)
            self._tree.copy_global_to(guild=guild_obj)
            await self._tree.sync(guild=guild_obj)
        else:
            await self._tree.sync()

    async def sync_guild_admins(
        self, *, guild: discord.Guild | None = None
    ) -> AdminRoleSyncResult | None:
        """Synchronize ``users.is_admin`` from Discord guild ``ml-admin`` role members."""
        if self._context is None:
            return None
        target_guild = guild if guild is not None else self._sync_guild()
        if target_guild is None:
            return None
        admin_ids = extract_admin_discord_ids(
            target_guild, self._settings.discord.role_admin
        )
        return await sync_admin_roles(
            admin_ids,
            registry=self._context.registry,
            machine_agent=self._context.machine_agent,
        )

    async def on_ready(self) -> None:
        """Sync admin roles once the Discord gateway cache is ready."""
        try:
            await self.sync_guild_admins()
        except Exception:
            _LOGGER.exception("Failed to sync guild admin roles in on_ready")

    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        """Sync ``admins_set`` immediately when ``ml-admin`` role changes on a member."""
        role_admin = self._settings.discord.role_admin
        if role_admin is None:
            return
        guild_id = self._settings.discord.guild_id
        if guild_id is not None and after.guild.id != guild_id:
            return
        before_has = any(r.id == role_admin for r in before.roles)
        after_has = any(r.id == role_admin for r in after.roles)
        if before_has != after_has:
            try:
                await self.sync_guild_admins(guild=after.guild)
            except Exception:
                _LOGGER.exception("Failed to sync guild admin roles on member update")

    async def on_message(self, message: discord.Message) -> None:
        """Delete non-bot messages in ``#ml-status`` to keep the status board clean."""
        status_channel_id = self._settings.discord.channel_status
        if status_channel_id is None:
            return
        if message.channel.id != status_channel_id or message.author.bot:
            return
        try:
            await message.delete()
        except discord.NotFound:
            return
        except (discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to delete stray message in #ml-status (channel=%s, author=%s): %s",
                status_channel_id,
                message.author.id,
                exc,
            )

    async def health_check(self) -> bool:
        """Return whether the Discord gateway connection is healthy."""
        return self.is_ready() and not self.is_closed()
