"""Discord adapter package (Bot, slash commands, views, modals, translator)."""

from mlgate_adapters.discord.bot import MlgateDiscordBot
from mlgate_adapters.discord.commands import DiscordCommandSuite, register_commands
from mlgate_adapters.discord.modals import (
    KeyAddModal,
    PackageRejectModal,
    RegisterModal,
)
from mlgate_adapters.discord.translator import (
    DiscordAppContext,
    allowed_mentions_for,
    build_actor_from_interaction,
    edit_with_message,
    extract_admin_discord_ids,
    respond_with_message,
    to_discord_embeds,
)
from mlgate_adapters.discord.views import (
    ConfirmView,
    InteractiveViewFactory,
    PackageApprovalView,
    PackageApproveButton,
    PackageRejectButton,
    StatusBoardDetailSelect,
    StatusBoardMineButton,
    StatusBoardView,
    StatusView,
    TailscaleRevokeButton,
    TailscaleRevokeView,
)

__all__ = [
    "ConfirmView",
    "DiscordAppContext",
    "DiscordCommandSuite",
    "InteractiveViewFactory",
    "KeyAddModal",
    "MlgateDiscordBot",
    "PackageApprovalView",
    "PackageApproveButton",
    "PackageRejectButton",
    "PackageRejectModal",
    "RegisterModal",
    "StatusBoardDetailSelect",
    "StatusBoardMineButton",
    "StatusBoardView",
    "StatusView",
    "TailscaleRevokeButton",
    "TailscaleRevokeView",
    "allowed_mentions_for",
    "build_actor_from_interaction",
    "edit_with_message",
    "extract_admin_discord_ids",
    "register_commands",
    "respond_with_message",
    "to_discord_embeds",
]
