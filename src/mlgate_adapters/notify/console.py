"""Console ``Notifier`` implementation for local ``dev`` and headless ``test`` runs."""

import sys
from typing import TextIO

from mlgate_core.types import ButtonSpec, ChannelMessage, DiscordMessage, Notification


def _format_discord_message(message: DiscordMessage) -> list[str]:
    lines: list[str] = []
    if message.content:
        lines.append(message.content)
    for embed in message.embeds:
        if embed.title:
            lines.append(f"[{embed.title}]")
        if embed.description:
            lines.append(embed.description)
        for field in embed.fields:
            lines.append(f"  {field.name}: {field.value}")
        if embed.footer:
            lines.append(f"  -- {embed.footer}")
    for row in message.components:
        labels: list[str] = []
        for comp in row.components:
            if isinstance(comp, ButtonSpec):
                labels.append(f"[{comp.label}]")
            else:
                labels.append(f"<select:{comp.placeholder}>")
        if labels:
            lines.append("  Components: " + " ".join(labels))
    return lines


class ConsoleNotifier:
    """Human-readable stdout/stream ``Notifier`` for non-Discord environments."""

    def __init__(self, *, stream: TextIO | None = None) -> None:
        self._stream: TextIO = sys.stdout if stream is None else stream
        self._next_msg_id = 1

    async def send(self, notification: Notification) -> str | None:
        """Write a formatted notification to the configured output stream."""
        msg_id = f"console-{self._next_msg_id}"
        self._next_msg_id += 1
        header = f"[NOTIFY {msg_id}] dest={notification.destination} kind={notification.kind}"
        body_lines = _format_discord_message(notification.message)
        output = "\n".join([header, *body_lines]) + "\n"
        self._stream.write(output)
        self._stream.flush()
        return msg_id

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        """Write a formatted message edit notice to the configured output stream."""
        header = f"[EDIT {message_id}] dest={channel}"
        body_lines = _format_discord_message(message)
        output = "\n".join([header, *body_lines]) + "\n"
        self._stream.write(output)
        self._stream.flush()
        return True

    async def delete_message(self, channel: str, message_id: str) -> bool:
        """Write a message deletion notice to the configured output stream."""
        self._stream.write(f"[DELETE {message_id}] dest={channel}\n")
        self._stream.flush()
        return True

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        """Return ``None`` because ``ConsoleNotifier`` has no live Discord channel."""
        _ = (channel, limit)
        return None

    async def test_dm(self, discord_id: str) -> bool:
        """Log a simulated DM connectivity probe and return ``True``."""
        self._stream.write(f"[TEST_DM] target=dm:{discord_id} ok=true\n")
        self._stream.flush()
        return True
