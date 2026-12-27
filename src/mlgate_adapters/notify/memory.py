"""In-memory ``Notifier`` implementation for deterministic unit tests."""

from mlgate_core.render import render_dm_blocked_fallback
from mlgate_core.types import ChannelMessage, DiscordMessage, Notification


class MemoryNotifier:
    """In-memory ``Notifier`` recording sent, edited, and deleted notifications."""

    def __init__(
        self,
        *,
        blocked_dm_targets: set[str] | None = None,
        env_tag: str = "",
    ) -> None:
        self._sent: list[Notification] = []
        self._edited: list[tuple[str, str, DiscordMessage]] = []
        self._deleted: list[tuple[str, str]] = []
        self._blocked_dm_targets: set[str] = (
            set(blocked_dm_targets) if blocked_dm_targets is not None else set()
        )
        self._deleted_message_ids: set[str] = set()
        self._channel_messages: dict[str, list[ChannelMessage]] = {}
        self._env_tag = env_tag
        self._next_msg_id = 1

    @property
    def sent(self) -> tuple[Notification, ...]:
        """Return all recorded notifications in chronological order."""
        return tuple(self._sent)

    @property
    def edited(self) -> tuple[tuple[str, str, DiscordMessage], ...]:
        """Return all recorded message edits as ``(channel, message_id, message)``."""
        return tuple(self._edited)

    @property
    def deleted(self) -> tuple[tuple[str, str], ...]:
        """Return all recorded deletions as ``(channel, message_id)``."""
        return tuple(self._deleted)

    @property
    def blocked_dm_targets(self) -> frozenset[str]:
        """Return Discord user IDs currently configured to reject DMs."""
        return frozenset(self._blocked_dm_targets)

    def block_dm(self, discord_id: str) -> None:
        """Simulate a user disabling server-member DMs."""
        self._blocked_dm_targets.add(discord_id)

    def unblock_dm(self, discord_id: str) -> None:
        """Simulate a user allowing server-member DMs."""
        self._blocked_dm_targets.discard(discord_id)

    def mark_message_deleted(self, message_id: str) -> None:
        """Mark a previously posted message ID as deleted so ``edit`` returns False."""
        self._deleted_message_ids.add(message_id)

    def clear(self) -> None:
        """Clear recorded sent, edited, and deleted histories."""
        self._sent.clear()
        self._edited.clear()
        self._deleted.clear()

    async def send(self, notification: Notification) -> str | None:
        """Record a notification, simulating DM blocks and background fallback."""
        if notification.destination.startswith("dm:"):
            target_id = notification.destination.removeprefix("dm:")
            if target_id in self._blocked_dm_targets:
                if notification.fallback_on_dm_block:
                    fallback_id = notification.fallback_discord_id or target_id
                    self._sent.append(
                        Notification(
                            destination="channel:general",
                            kind="dm_blocked_fallback",
                            message=render_dm_blocked_fallback(
                                fallback_id, env_tag=self._env_tag
                            ),
                            target_user_discord_id=fallback_id,
                        )
                    )
                    self._next_msg_id += 1
                return None

        self._sent.append(notification)
        msg_id = f"mem-{self._next_msg_id}"
        self._next_msg_id += 1
        if not notification.destination.startswith("dm:"):
            self._channel_messages.setdefault(notification.destination, []).append(
                ChannelMessage(message_id=msg_id, content=notification.message.content)
            )
        return msg_id

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        """Record a message edit unless the target message was marked deleted."""
        if message_id in self._deleted_message_ids:
            return False
        self._edited.append((channel, message_id, message))
        msgs = self._channel_messages.get(channel)
        if msgs is not None:
            for idx, existing in enumerate(msgs):
                if existing.message_id == message_id:
                    msgs[idx] = ChannelMessage(
                        message_id=message_id, content=message.content
                    )
                    break
        return True

    async def delete_message(self, channel: str, message_id: str) -> bool:
        """Record a message deletion unless the message was already deleted."""
        if message_id in self._deleted_message_ids:
            return False
        self._deleted_message_ids.add(message_id)
        self._deleted.append((channel, message_id))
        msgs = self._channel_messages.get(channel)
        if msgs is not None:
            self._channel_messages[channel] = [
                m for m in msgs if m.message_id != message_id
            ]
        return True

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        """Return live in-memory messages posted to ``channel`` (oldest first)."""
        msgs = [
            m
            for m in self._channel_messages.get(channel, [])
            if m.message_id not in self._deleted_message_ids
        ]
        return tuple(msgs[:limit])

    async def test_dm(self, discord_id: str) -> bool:
        """Return whether DMs to ``discord_id`` are currently allowed."""
        return discord_id not in self._blocked_dm_targets
