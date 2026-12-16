"""In-memory ``Notifier`` implementation for deterministic unit tests."""

from mlgate_core.types import DiscordMessage, Notification


class MemoryNotifier:
    """In-memory ``Notifier`` recording sent and edited notifications."""

    def __init__(self, *, dm_blocked_users: set[str] | None = None) -> None:
        self._sent: list[Notification] = []
        self._edited: list[tuple[str, str, DiscordMessage]] = []
        self._dm_blocked_users: set[str] = (
            set(dm_blocked_users) if dm_blocked_users is not None else set()
        )
        self._deleted_messages: set[str] = set()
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
    def dm_blocked_users(self) -> frozenset[str]:
        """Return Discord user IDs currently configured to reject DMs."""
        return frozenset(self._dm_blocked_users)

    def block_dm(self, discord_id: str) -> None:
        """Simulate a user disabling server-member DMs."""
        self._dm_blocked_users.add(discord_id)

    def unblock_dm(self, discord_id: str) -> None:
        """Simulate a user allowing server-member DMs."""
        self._dm_blocked_users.discard(discord_id)

    def mark_message_deleted(self, message_id: str) -> None:
        """Mark a previously posted message ID as deleted so ``edit`` returns False."""
        self._deleted_messages.add(message_id)

    def clear(self) -> None:
        """Clear recorded sent and edited histories."""
        self._sent.clear()
        self._edited.clear()

    async def send(self, notification: Notification) -> str | None:
        if notification.destination.startswith("dm:"):
            target_id = notification.destination.removeprefix("dm:")
            if target_id in self._dm_blocked_users:
                if notification.fallback_on_dm_block:
                    fallback = Notification(
                        destination="channel:general",
                        kind="dm_blocked_fallback",
                        message=DiscordMessage(
                            content=f"<@{target_id}> DM を受け取れる設定にしてください",
                            ephemeral=False,
                        ),
                        target_user_discord_id=target_id,
                    )
                    self._sent.append(fallback)
                    self._next_msg_id += 1
                return None

        self._sent.append(notification)
        msg_id = f"mem-{self._next_msg_id}"
        self._next_msg_id += 1
        return msg_id

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        if message_id in self._deleted_messages:
            return False
        self._edited.append((channel, message_id, message))
        return True

    async def test_dm(self, discord_id: str) -> bool:
        return discord_id not in self._dm_blocked_users
