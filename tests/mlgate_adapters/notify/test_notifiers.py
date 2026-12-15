"""Tests for ``mlgate_adapters.notify`` (Memory, Console, and Discord notifiers)."""

from io import StringIO
from unittest.mock import Mock

import discord

from mlgate_adapters.config import DiscordConfig
from mlgate_adapters.notify import ConsoleNotifier, DiscordNotifier, MemoryNotifier
from mlgate_core.ports import Notifier
from mlgate_core.types import (
    ActionRowSpec,
    ButtonSpec,
    DiscordMessage,
    EmbedFieldSpec,
    EmbedSpec,
    Notification,
    SelectMenuSpec,
    SelectOptionSpec,
)


class _FakeSentMessage:
    def __init__(self, message_id: int) -> None:
        self.id = message_id
        self.edits: list[dict[str, object]] = []

    async def edit(
        self,
        *,
        content: str | None = None,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> object:
        self.edits.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return self


class _FakeUser:
    def __init__(self, user_id: int, *, block_dm: bool = False) -> None:
        self.id = user_id
        self.block_dm = block_dm
        self.sent: list[dict[str, object]] = []
        self._next_id = 5000

    async def send(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> _FakeSentMessage:
        if self.block_dm:
            raise discord.Forbidden(
                Mock(status=403, reason="Forbidden"),
                "Cannot send messages to this user",
            )
        self._next_id += 1
        self.sent.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return _FakeSentMessage(self._next_id)


class _FakeChannel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent: list[dict[str, object]] = []
        self.messages: dict[int, _FakeSentMessage] = {}
        self._next_id = 1000

    async def send(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> _FakeSentMessage:
        self._next_id += 1
        msg = _FakeSentMessage(self._next_id)
        self.messages[msg.id] = msg
        self.sent.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return msg

    async def fetch_message(self, message_id: int) -> _FakeSentMessage:
        msg = self.messages.get(message_id)
        if msg is None:
            raise discord.NotFound(
                Mock(status=404, reason="Not Found"), "Unknown Message"
            )
        return msg


class _FakeDiscordClient:
    def __init__(self) -> None:
        self.users: dict[int, _FakeUser] = {}
        self.fetched_users: dict[int, _FakeUser] = {}
        self.channels: dict[int, _FakeChannel] = {}
        self.fetched_channels: dict[int, _FakeChannel] = {}

    def get_user(self, user_id: int, /) -> object | None:
        return self.users.get(user_id)

    async def fetch_user(self, user_id: int, /) -> object:
        if user_id in self.fetched_users:
            return self.fetched_users[user_id]
        raise discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown User")

    def get_channel(self, channel_id: int, /) -> object | None:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int, /) -> object:
        if channel_id in self.fetched_channels:
            return self.fetched_channels[channel_id]
        raise discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown Channel")


class TestMemoryAndConsoleNotifiers:
    async def test_memory_notifier_records_sent_edited_and_dm_block(self):
        notifier = MemoryNotifier(dm_blocked_users={"222"})
        proto: Notifier = notifier

        assert await proto.test_dm("111") is True
        assert await proto.test_dm("222") is False

        dm_ok_id = await proto.send(
            Notification(
                destination="dm:111",
                kind="desktop",
                message=DiscordMessage(content="pw-secret"),
                target_user_discord_id="111",
            )
        )
        assert dm_ok_id is not None

        dm_blocked_id = await proto.send(
            Notification(
                destination="dm:222",
                kind="desktop",
                message=DiscordMessage(content="SUPER_SECRET_PASSWORD"),
                target_user_discord_id="222",
            )
        )
        assert dm_blocked_id is None
        fallback = notifier.sent[-1]
        assert fallback.destination == "channel:general"
        assert "<@222>" in fallback.message.content
        assert "SUPER_SECRET_PASSWORD" not in fallback.message.content

        # Synchronous command DM with fallback_on_dm_block=False does not post publicly
        prev_count = len(notifier.sent)
        suppressed_id = await proto.send(
            Notification(
                destination="dm:222",
                kind="desktop_credentials",
                message=DiscordMessage(content="SECRET_NO_FALLBACK"),
                target_user_discord_id="222",
                fallback_on_dm_block=False,
            )
        )
        assert suppressed_id is None
        assert len(notifier.sent) == prev_count

        assert (
            await proto.edit("channel:status", dm_ok_id, DiscordMessage(content="new"))
            is True
        )
        notifier.mark_message_deleted("gone-1")
        assert (
            await proto.edit("channel:status", "gone-1", DiscordMessage(content="x"))
            is False
        )
        assert len(notifier.edited) == 1

    async def test_console_notifier_formats_embeds_and_components(self):
        buf = StringIO()
        notifier = ConsoleNotifier(stream=buf)
        proto: Notifier = notifier

        msg = DiscordMessage(
            content="Status update",
            embeds=(
                EmbedSpec(
                    title="Machines",
                    description="Body",
                    fields=(EmbedFieldSpec(name="gpu-a", value="idle", inline=True),),
                    footer="12:00",
                ),
            ),
            components=(
                ActionRowSpec(
                    components=(
                        ButtonSpec(
                            label="Refresh", custom_id="refresh", style="primary"
                        ),
                        SelectMenuSpec(
                            custom_id="sel",
                            placeholder="Pick",
                            options=(SelectOptionSpec(label="gpu-a", value="gpu-a"),),
                        ),
                    )
                ),
            ),
        )
        msg_id = await proto.send(
            Notification(destination="channel:status", kind="status", message=msg)
        )
        assert msg_id == "console-1"
        assert await proto.edit("channel:status", msg_id, msg) is True
        assert await proto.test_dm("111") is True

        text = buf.getvalue()
        assert "[NOTIFY console-1]" in text
        assert "[Machines]" in text
        assert "gpu-a: idle" in text
        assert "[Refresh]" in text
        assert "<select:Pick>" in text
        assert "[EDIT console-1]" in text


class TestDiscordNotifier:
    async def test_channel_mapping_allowed_mentions_and_translation(self):
        client = _FakeDiscordClient()
        activity_ch = _FakeChannel(101)
        admin_ch = _FakeChannel(102)
        status_ch = _FakeChannel(103)
        client.channels[101] = activity_ch
        client.fetched_channels[102] = admin_ch
        client.channels[103] = status_ch

        cfg = DiscordConfig(
            channel_activity=101,
            channel_admin=102,
            channel_status=103,
        )
        notifier = DiscordNotifier(client, cfg)
        proto: Notifier = notifier

        act_id = await proto.send(
            Notification(
                destination="channel:activity",
                kind="acquired",
                message=DiscordMessage(content="@alice acquired gpu-a"),
            )
        )
        assert act_id == "1001"
        posted_act = activity_ch.sent[0]
        allowed = posted_act["allowed_mentions"]
        assert isinstance(allowed, discord.AllowedMentions)
        assert allowed.users is False
        assert allowed.everyone is False
        assert allowed.roles is False

        # Embed + components on channel:status + edit
        board_msg = DiscordMessage(
            embeds=(
                EmbedSpec(
                    title="Board",
                    description="gpu-a idle",
                    color=0x2ECC71,
                    fields=(EmbedFieldSpec(name="f1", value="v1", inline=False),),
                    footer="12:00",
                ),
            ),
            components=(
                ActionRowSpec(
                    components=(
                        ButtonSpec(
                            label="Refresh", custom_id="st:ref", style="primary"
                        ),
                        SelectMenuSpec(
                            custom_id="st:sel",
                            placeholder="Machine",
                            options=(SelectOptionSpec(label="gpu-a", value="gpu-a"),),
                        ),
                    )
                ),
            ),
            suppress_mentions=True,
        )
        status_id = await proto.send(
            Notification(destination="channel:status", kind="status", message=board_msg)
        )
        assert status_id == "1001"
        sent_status = status_ch.sent[0]
        assert isinstance(sent_status["view"], discord.ui.View)
        embeds = sent_status["embeds"]
        assert isinstance(embeds, list) and len(embeds) == 1
        assert embeds[0].title == "Board"

        assert (
            await proto.edit(
                "channel:status", status_id, DiscordMessage(content="edited")
            )
            is True
        )
        assert status_ch.messages[1001].edits[0]["content"] == "edited"
        assert (
            await proto.edit("channel:status", "999999", DiscordMessage(content="x"))
            is False
        )

        # Fetched channel works too
        adm_id = await proto.send(
            Notification(
                destination="channel:admin",
                kind="audit",
                message=DiscordMessage(content="admin audit"),
            )
        )
        assert adm_id == "1001"
        assert admin_ch.sent[0]["content"] == "admin audit"

    async def test_dm_forbidden_falls_back_to_general_without_secret_leak(self):
        client = _FakeDiscordClient()
        general_ch = _FakeChannel(200)
        client.channels[200] = general_ch

        good_user = _FakeUser(111, block_dm=False)
        blocked_user = _FakeUser(222, block_dm=True)
        client.users[111] = good_user
        client.fetched_users[222] = blocked_user

        cfg = DiscordConfig(channel_general=200)
        notifier = DiscordNotifier(client, cfg)

        assert await notifier.test_dm("111") is True
        assert await notifier.test_dm("222") is False

        secret_payload = "TOP_SECRET_RDP_PASSWORD_98765"
        msg_id = await notifier.send(
            Notification(
                destination="dm:222",
                kind="desktop_credentials",
                message=DiscordMessage(content=f"Password: {secret_payload}"),
                target_user_discord_id="222",
            )
        )
        assert msg_id is None
        assert len(general_ch.sent) == 1
        fallback_text = str(general_ch.sent[0]["content"])
        assert "<@222>" in fallback_text
        assert "DM を受け取れる設定にしてください" in fallback_text
        assert secret_payload not in fallback_text

        # When fallback_on_dm_block=False, no public fallback is posted to #ml-general
        msg_id_suppressed = await notifier.send(
            Notification(
                destination="dm:222",
                kind="desktop_credentials",
                message=DiscordMessage(content=f"Password: {secret_payload}"),
                target_user_discord_id="222",
                fallback_on_dm_block=False,
            )
        )
        assert msg_id_suppressed is None
        assert len(general_ch.sent) == 1
