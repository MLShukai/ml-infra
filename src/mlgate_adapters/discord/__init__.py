"""Discord adapter package for ``ml-gate``."""

from mlgate_adapters.discord.bot import MlgateDiscordBot
from mlgate_adapters.discord.commands import register_commands
from mlgate_adapters.discord.modals import RegisterModal
from mlgate_adapters.discord.translator import actor_from_interaction, to_discord_kwargs
from mlgate_adapters.discord.views import (
    ConfirmView,
    StatusBoardDetailSelect,
    StatusBoardView,
    StatusRefreshButton,
    StatusRefreshSelect,
    StatusRefreshView,
    build_discord_notifier_callbacks,
)

__all__ = [
    "ConfirmView",
    "MlgateDiscordBot",
    "RegisterModal",
    "StatusBoardDetailSelect",
    "StatusBoardView",
    "StatusRefreshButton",
    "StatusRefreshSelect",
    "StatusRefreshView",
    "actor_from_interaction",
    "build_discord_notifier_callbacks",
    "register_commands",
    "to_discord_kwargs",
]
