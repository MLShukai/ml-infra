"""Discord UI Modals for ``/register``, ``/key add``, and package rejection."""

from typing import Self, override

import discord

from mlgate_adapters.discord.translator import (
    DiscordAppContext,
    build_actor_from_interaction,
    respond_with_message,
)
from mlgate_core.errors import MlgateError
from mlgate_core.render import (
    render_add_keys_reply,
    render_error,
    render_register_reply,
)
from mlgate_core.types import DiscordMessage
from mlgate_core.usecases import add_keys, register, reject_package


class RegisterModal(discord.ui.Modal, title="利用者登録"):
    """Modal collecting username, Tailscale email, and SSH public keys."""

    username: discord.ui.TextInput[Self]
    ts_email: discord.ui.TextInput[Self]
    ssh_keys: discord.ui.TextInput[Self]

    def __init__(
        self,
        context: DiscordAppContext,
        *,
        default_username: str | None = None,
        default_ts_email: str | None = None,
    ) -> None:
        super().__init__(timeout=300.0)
        self._context = context
        self.username = discord.ui.TextInput(
            label="ユーザー名（初回登録後は変更不可）",
            placeholder="例: alice (英小文字・数字・_・-)",
            default=default_username,
            min_length=2,
            max_length=32,
            required=True,
        )
        self.ts_email = discord.ui.TextInput(
            label="Tailscale メールアドレス",
            placeholder="alice@example.com",
            default=default_ts_email,
            required=True,
        )
        self.ssh_keys = discord.ui.TextInput(
            label="SSH 公開鍵（1行に1本、2回目以降は省略可）",
            style=discord.TextStyle.paragraph,
            placeholder="ssh-ed25519 AAAA... comment",
            required=False,
        )
        self.add_item(self.username)
        self.add_item(self.ts_email)
        self.add_item(self.ssh_keys)

    @override
    async def on_submit(self, interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, self._context.discord_config)
        env_tag = self._context.core_config.env_tag
        await interaction.response.defer(ephemeral=True)
        try:
            res = await register(
                actor,
                self.username.value,
                self.ssh_keys.value,
                self.ts_email.value,
                registry=self._context.registry,
                key_inspector=self._context.key_inspector,
                nas=self._context.nas,
                tailscale=self._context.tailscale,
                machine_agent=self._context.machine_agent,
                notifier=self._context.notifier,
                clock=self._context.clock,
                config=self._context.core_config,
            )
            msg = render_register_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)


class KeyAddModal(discord.ui.Modal, title="SSH 公開鍵の追加"):
    """Modal collecting one or more SSH public keys (one per line)."""

    ssh_keys: discord.ui.TextInput[Self]

    def __init__(self, context: DiscordAppContext) -> None:
        super().__init__(timeout=300.0)
        self._context = context
        self.ssh_keys = discord.ui.TextInput(
            label="SSH 公開鍵（1行に1本、複数可）",
            style=discord.TextStyle.paragraph,
            placeholder="ssh-ed25519 AAAA... comment",
            required=True,
        )
        self.add_item(self.ssh_keys)

    @override
    async def on_submit(self, interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, self._context.discord_config)
        env_tag = self._context.core_config.env_tag
        await interaction.response.defer(ephemeral=True)
        try:
            res = await add_keys(
                actor,
                self.ssh_keys.value,
                registry=self._context.registry,
                key_inspector=self._context.key_inspector,
                machine_agent=self._context.machine_agent,
                clock=self._context.clock,
            )
            msg = render_add_keys_reply(res, env_tag=env_tag)
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)


class PackageRejectModal(discord.ui.Modal, title="パッケージ申請の却下"):
    """Modal collecting rejection reason for a pending package request."""

    reason: discord.ui.TextInput[Self]

    def __init__(self, context: DiscordAppContext, package_id: int) -> None:
        super().__init__(timeout=300.0)
        self._context = context
        self._package_id = package_id
        self.reason = discord.ui.TextInput(
            label="却下理由",
            style=discord.TextStyle.paragraph,
            placeholder="例: セキュリティポリシーにより不可 / 代替ツールを利用してください",
            required=True,
        )
        self.add_item(self.reason)

    @override
    async def on_submit(self, interaction: discord.Interaction) -> None:
        actor = build_actor_from_interaction(interaction, self._context.discord_config)
        env_tag = self._context.core_config.env_tag
        await interaction.response.defer(ephemeral=True)
        try:
            res = await reject_package(
                actor,
                self._package_id,
                self.reason.value,
                registry=self._context.registry,
                machine_agent=self._context.machine_agent,
                notifier=self._context.notifier,
                clock=self._context.clock,
                config=self._context.core_config,
            )
            suffix = f" {env_tag}" if env_tag else ""
            msg = DiscordMessage(
                content=f"❌ パッケージ `{res.package.name}` の申請を却下しました。{suffix}",
                ephemeral=True,
            )
        except MlgateError as exc:
            msg = render_error(str(exc), env_tag=env_tag)
        await respond_with_message(interaction, msg)
