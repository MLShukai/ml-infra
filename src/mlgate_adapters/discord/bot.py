"""Discord bot client wiring slash commands, persistent views, and ``DiscordNotifier``."""

import asyncio
import logging
from typing import override

import discord
from discord import app_commands

from mlgate_adapters.discord.commands import register_commands
from mlgate_adapters.discord.error_alert import notify_user_command_error
from mlgate_adapters.discord.translator import send_interaction_message
from mlgate_adapters.discord.views import (
    StatusBoardDetailSelect,
    StatusBoardView,
    StatusRefreshButton,
    StatusRefreshSelect,
    build_discord_notifier_callbacks,
)
from mlgate_adapters.git.source import read_local_readme, read_repo_head_info
from mlgate_adapters.notify.discord_notifier import DiscordNotifier
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.render import render_admin_startup, render_error
from mlgate_core.types import Notification
from mlgate_core.usecases.status import sync_readme_channel

__all__ = ["MlgateDiscordBot"]

_LOGGER = logging.getLogger(__name__)


class MlgateDiscordBot(discord.Client):
    """``discord.Client`` hosting ``ml-gate`` slash commands and ``#ml-status`` board."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        intents: discord.Intents | None = None,
    ) -> None:
        resolved_intents = intents if intents is not None else discord.Intents.default()
        super().__init__(intents=resolved_intents)
        self._runtime = runtime
        self._tree = app_commands.CommandTree(self)
        self._tree.on_error = self._on_app_command_error
        register_commands(self._tree, runtime)
        self._notifier_bound = False
        self._persistent_views_added = False
        self._commands_synced = False
        self._startup_notified = False

    @property
    def tree(self) -> app_commands.CommandTree:
        """Return the ``app_commands.CommandTree`` bound to this bot."""
        return self._tree

    @property
    def runtime(self) -> RuntimeContainer:
        """Return the ``RuntimeContainer`` bound to this bot."""
        return self._runtime

    def _bind_notifier(self) -> None:
        if self._notifier_bound:
            return
        notifier = DiscordNotifier(
            self,
            self._runtime.settings.discord,
            view_factory=build_discord_notifier_callbacks(self._runtime),
            env_tag=self._runtime.settings.env_tag,
        )
        self._runtime.set_notifier(notifier)
        self._notifier_bound = True

    def _register_persistent_views(self) -> None:
        if self._persistent_views_added:
            return
        self.add_view(StatusBoardView(self._runtime))
        self.add_dynamic_items(
            StatusBoardDetailSelect,
            StatusRefreshButton,
            StatusRefreshSelect,
        )
        self._persistent_views_added = True

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        _LOGGER.exception("Slash command invocation failed", exc_info=error)
        msg = render_error(
            f"コマンド処理中にエラーが発生しました: {error}",
            env_tag=self._runtime.settings.env_tag,
        )
        try:
            await send_interaction_message(interaction, msg)
        except (discord.HTTPException, discord.NotFound):
            pass
        await notify_user_command_error(self._runtime, interaction, error)

    @override
    async def setup_hook(self) -> None:
        """Register persistent views and bind ``DiscordNotifier`` before gateway login."""
        self._register_persistent_views()
        self._bind_notifier()

    async def _notify_startup(self) -> None:
        settings = self._runtime.settings
        commit_sha, commit_subject = await asyncio.to_thread(
            read_repo_head_info, settings.paths.git_repo_dir
        )
        msg = render_admin_startup(
            commit_sha=commit_sha,
            branch=settings.git.branch,
            commit_subject=commit_subject,
            env_name=settings.env,
            env_tag=settings.env_tag,
        )
        try:
            await self._runtime.notifier.send(
                Notification(
                    destination="channel:admin",
                    kind="bot_started",
                    message=msg,
                )
            )
        except Exception as exc:
            _LOGGER.warning("Failed to send startup notification to #ml-admin: %s", exc)

    async def _sync_readme_on_startup(self) -> None:
        settings = self._runtime.settings
        if settings.discord.channel_readme is None:
            return
        try:
            markdown_text = await asyncio.to_thread(
                read_local_readme,
                settings.paths.git_repo_dir,
                settings.paths.user_guide_path,
            )
            if markdown_text is None:
                _LOGGER.warning(
                    "Local #ml-readme file not found (repo=%s, path=%s); skipping startup sync",
                    settings.paths.git_repo_dir,
                    settings.paths.user_guide_path,
                )
                return
            async with self._runtime.mutation_lock:
                await sync_readme_channel(
                    markdown_text,
                    registry=self._runtime.registry,
                    notifier=self._runtime.notifier,
                    clock=self._runtime.clock,
                    config=self._runtime.core_config,
                )
        except Exception as exc:
            _LOGGER.warning("Failed to sync #ml-readme on startup: %s", exc)

    async def on_ready(self) -> None:
        """Ensure notifier & persistent views are bound and sync slash commands once."""
        self._register_persistent_views()
        self._bind_notifier()
        if not self._commands_synced:
            guild_id = self._runtime.settings.discord.guild_id
            if guild_id is not None:
                guild = discord.Object(id=guild_id)
                self._tree.copy_global_to(guild=guild)
                await self._tree.sync(guild=guild)
            else:
                await self._tree.sync()
            self._commands_synced = True
        if not self._startup_notified:
            self._startup_notified = True
            await self._notify_startup()
            await self._sync_readme_on_startup()
        _LOGGER.info("MlgateDiscordBot ready (user=%s)", self.user)

    async def on_message(self, message: discord.Message) -> None:
        """Delete stray non-bot human text messages posted in ``#ml-status``."""
        status_channel_id = self._runtime.settings.discord.channel_status
        if status_channel_id is None:
            return
        if message.channel.id != status_channel_id:
            return
        if getattr(message.author, "bot", False):
            return
        try:
            await message.delete()
        except discord.NotFound:
            return
        except (discord.Forbidden, discord.HTTPException) as exc:
            _LOGGER.warning(
                "Failed to delete stray message in #ml-status (id=%s): %s",
                getattr(message, "id", "?"),
                exc,
            )

    @override
    async def close(self) -> None:
        """Close the Discord client cleanly on shutdown."""
        await super().close()
