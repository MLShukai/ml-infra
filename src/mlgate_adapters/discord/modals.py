"""Discord Modals for interactive user registration."""

import logging
from typing import Self, override

import discord

from mlgate_adapters.discord.error_alert import notify_user_command_error
from mlgate_adapters.discord.translator import (
    actor_from_interaction,
    send_interaction_message,
)
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.errors import MlgateError
from mlgate_core.render import render_error, render_register_reply
from mlgate_core.usecases.users import register

__all__ = ["RegisterModal"]

_LOGGER = logging.getLogger(__name__)


class RegisterModal(discord.ui.Modal, title="利用者登録 (/register)"):
    """Modal collecting username, SSH public keys, and Tailscale email."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        default_username: str | None = None,
        default_ts_email: str | None = None,
    ) -> None:
        super().__init__()
        self._runtime = runtime
        self.username: discord.ui.TextInput[Self] = discord.ui.TextInput(
            label="ユーザー名（英小文字・数字・_-）",
            placeholder="例: alice",
            default=default_username,
            min_length=1,
            max_length=32,
            required=True,
        )
        self.ssh_keys: discord.ui.TextInput[Self] = discord.ui.TextInput(
            label="SSH 公開鍵（1行に1本、複数行可）",
            style=discord.TextStyle.paragraph,
            placeholder="ssh-ed25519 AAAA... alice@laptop",
            required=default_username is None,
        )
        self.ts_email: discord.ui.TextInput[Self] = discord.ui.TextInput(
            label="Tailscale アカウント（メール / @github 等）",
            placeholder="alice@example.com / username@github",
            default=default_ts_email,
            required=True,
        )
        self.add_item(self.username)
        self.add_item(self.ssh_keys)
        self.add_item(self.ts_email)

    @override
    async def on_submit(self, interaction: discord.Interaction) -> None:
        """Validate inputs and execute ``register`` under ``mutation_lock``."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        actor = actor_from_interaction(interaction, self._runtime.settings)
        caught: Exception | None = None
        try:
            async with self._runtime.mutation_lock:
                result = await register(
                    actor,
                    self.username.value,
                    self.ssh_keys.value,
                    self.ts_email.value,
                    registry=self._runtime.registry,
                    key_inspector=self._runtime.key_inspector,
                    smb=self._runtime.smb,
                    tailscale=self._runtime.tailscale,
                    notifier=self._runtime.notifier,
                    clock=self._runtime.clock,
                    config=self._runtime.core_config,
                )
            reply = render_register_reply(
                result, env_tag=self._runtime.settings.env_tag
            )
        except MlgateError as exc:
            caught = exc
            reply = render_error(str(exc), env_tag=self._runtime.settings.env_tag)
        except Exception as exc:
            caught = exc
            _LOGGER.exception("RegisterModal submission failed")
            reply = render_error(
                f"利用者登録中にエラーが発生しました: {exc}",
                env_tag=self._runtime.settings.env_tag,
            )
        try:
            await send_interaction_message(interaction, reply)
        finally:
            if caught is not None:
                await notify_user_command_error(
                    self._runtime,
                    interaction,
                    caught,
                    command="/register",
                    arguments={
                        "username": self.username.value,
                        "ts_email": self.ts_email.value,
                        "ssh_keys": self.ssh_keys.value,
                    },
                )
