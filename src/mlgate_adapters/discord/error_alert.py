"""Alert notifications to ``#ml-alerts`` when non-admin Discord commands fail."""

import logging
from collections.abc import Mapping
from typing import cast

import discord
from discord import app_commands

from mlgate_adapters.discord.translator import actor_from_interaction
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.errors import (
    ExternalServiceError,
    MlgateError,
    TailscaleInvitePendingError,
)
from mlgate_core.render import render_user_command_error_alert
from mlgate_core.types import Notification
from mlgate_core.usecases._common import actor_display_name

__all__ = ["notify_user_command_error"]

_LOGGER = logging.getLogger(__name__)
_REDACTED_ARG_KEYS: frozenset[str] = frozenset(
    {"key", "ssh_keys", "password", "secret", "token"}
)


def _unwrap_error(error: BaseException) -> BaseException:
    if isinstance(error, app_commands.CommandInvokeError):
        return error.original
    return error


def _resolve_command_name(
    interaction: discord.Interaction,
    explicit_command: str | None,
) -> str:
    if explicit_command:
        return explicit_command
    cmd = getattr(interaction, "command", None)
    qualified = getattr(cmd, "qualified_name", None)
    if isinstance(qualified, str) and qualified.strip():
        return f"/{qualified.strip()}"
    return "(不明なコマンド)"


def _extract_safe_arguments(
    interaction: discord.Interaction,
    explicit_arguments: Mapping[str, object] | None,
) -> dict[str, str]:
    raw_items: list[tuple[str, object]] = []
    if explicit_arguments is not None:
        raw_items = list(explicit_arguments.items())
    else:
        namespace = getattr(interaction, "namespace", None)
        ns_dict = getattr(namespace, "__dict__", None)
        if isinstance(ns_dict, Mapping):
            raw_items = [
                (str(k), v)
                for k, v in cast(Mapping[object, object], ns_dict).items()
                if isinstance(k, str) and not k.startswith("_")
            ]

    safe: dict[str, str] = {}
    for key, value in raw_items:
        if value is None:
            continue
        if key.lower() in _REDACTED_ARG_KEYS:
            safe[key] = "<redacted>"
        else:
            safe[key] = str(value)
    return safe


async def notify_user_command_error(
    runtime: RuntimeContainer,
    interaction: discord.Interaction,
    error: BaseException,
    *,
    command: str | None = None,
    arguments: Mapping[str, object] | None = None,
) -> None:
    """Notify ``#ml-alerts`` when a non-admin user's command or UI action fails."""
    actor = actor_from_interaction(interaction, runtime.settings)
    if actor.has_admin_role:
        return

    cause = _unwrap_error(error)
    if isinstance(cause, TailscaleInvitePendingError) and cause.alert_notified:
        return
    is_system_error = isinstance(cause, ExternalServiceError) or not isinstance(
        cause, MlgateError
    )
    resolved_command = _resolve_command_name(interaction, command)
    safe_args = _extract_safe_arguments(interaction, arguments)

    try:
        user = runtime.registry.get_user_by_discord_id(actor.discord_id)
    except Exception:
        user = None
    actor_name = actor_display_name(actor, user)

    error_message = str(cause).strip() or repr(cause)
    msg = render_user_command_error_alert(
        command=resolved_command,
        actor_name=actor_name,
        actor_discord_id=actor.discord_id,
        error_type=type(cause).__name__,
        error_message=error_message,
        is_system_error=is_system_error,
        arguments=safe_args or None,
        env_tag=runtime.settings.env_tag,
    )
    try:
        await runtime.notifier.send(
            Notification(
                destination="channel:alerts",
                kind="user_command_error",
                message=msg,
                target_user_discord_id=actor.discord_id,
            )
        )
    except Exception as exc:
        _LOGGER.warning(
            "Failed to send user command error alert to #ml-alerts: %s", exc
        )
