"""Tests for ``ConsoleNotifier``, ``MemoryNotifier``, and ``DiscordNotifier``."""

import io
from dataclasses import dataclass, field

import discord

from mlgate_adapters.config import DiscordConfig
from mlgate_adapters.notify import (
    ConsoleNotifier,
    DiscordNotifier,
    MemoryNotifier,
)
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


class _DummyResponse:
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.reason = message
        self.text = message


@dataclass
class _FakeSentMsg:
    id: int
    edits: list[dict[str, object]] = field(default_factory=list)
    deleted: bool = False

    async def edit(
        self,
        *,
        content: str | None = None,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> None:
        self.edits.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )

    async def delete(self) -> None:
        self.deleted = True


class _FakeChannel:
    def __init__(self) -> None:
        self.sent_calls: list[dict[str, object]] = []
        self.messages: dict[int, _FakeSentMsg] = {}
        self._next_id = 100

    async def send(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> _FakeSentMsg:
        msg = _FakeSentMsg(id=self._next_id)
        self._next_id += 1
        self.messages[msg.id] = msg
        self.sent_calls.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return msg

    async def fetch_message(self, message_id: int) -> _FakeSentMsg:
        if message_id not in self.messages:
            raise discord.NotFound(_DummyResponse(404, "Not Found"), "missing")  # type: ignore[arg-type]
        return self.messages[message_id]


class _FakeDmUser:
    def __init__(self, *, forbid_dm: bool = False) -> None:
        self.forbid_dm = forbid_dm
        self.sent_calls: list[dict[str, object]] = []
        self._next_id = 500

    async def send(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> _FakeSentMsg:
        if self.forbid_dm:
            raise discord.Forbidden(_DummyResponse(403, "Cannot send DM"), "blocked")  # type: ignore[arg-type]
        msg = _FakeSentMsg(id=self._next_id)
        self._next_id += 1
        self.sent_calls.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return msg


class _FakeDiscordClient:
    def __init__(self) -> None:
        self.channels: dict[int, _FakeChannel] = {}
        self.users: dict[int, _FakeDmUser] = {}

    def get_channel(self, channel_id: int) -> object | None:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int) -> object:
        if channel_id not in self.channels:
            raise discord.NotFound(_DummyResponse(404, "Not Found"), "missing")  # type: ignore[arg-type]
        return self.channels[channel_id]

    def get_user(self, user_id: int) -> object | None:
        return self.users.get(user_id)

    async def fetch_user(self, user_id: int) -> object:
        if user_id not in self.users:
            raise discord.NotFound(_DummyResponse(404, "Not Found"), "missing")  # type: ignore[arg-type]
        return self.users[user_id]


class TestConsoleAndMemoryNotifiers:
    async def test_console_notifier_writes_send_edit_delete_and_test_dm(self):
        buf = io.StringIO()
        notifier = ConsoleNotifier(stream=buf)

        msg = DiscordMessage(
            content="hello",
            embeds=(
                EmbedSpec(
                    title="Title",
                    description="Body",
                    fields=(EmbedFieldSpec("Field", "Value"),),
                    footer="Footer",
                ),
            ),
            components=(
                ActionRowSpec((ButtonSpec("OK", "btn:ok"),)),
                ActionRowSpec(
                    (
                        SelectMenuSpec(
                            "sel:node",
                            "Select",
                            (SelectOptionSpec("n1", "n1"),),
                        ),
                    )
                ),
            ),
        )
        msg_id = await notifier.send(
            Notification(destination="channel:admin", kind="info", message=msg)
        )
        assert msg_id == "console-1"
        assert (
            await notifier.edit(
                "channel:admin", msg_id, DiscordMessage(content="edited")
            )
            is True
        )
        assert await notifier.delete_message("channel:admin", msg_id) is True
        assert await notifier.test_dm("12345") is True

        output = buf.getvalue()
        assert "[NOTIFY console-1]" in output
        assert "[EDIT console-1]" in output
        assert "[DELETE console-1]" in output
        assert "[TEST_DM] target=dm:12345 ok=true" in output

    async def test_memory_notifier_handles_dm_block_and_fallback(self):
        notifier = MemoryNotifier(blocked_dm_targets={"200"}, env_tag="[test]")

        assert await notifier.test_dm("100") is True
        assert await notifier.test_dm("200") is False

        # Interactive DM (fallback_on_dm_block=False) returns None without public fallback
        res_interactive = await notifier.send(
            Notification(
                destination="dm:200",
                kind="desktop_creds",
                message=DiscordMessage(content="secret-pass"),
                fallback_on_dm_block=False,
            )
        )
        assert res_interactive is None
        assert notifier.sent == ()

        # Background DM (fallback_on_dm_block=True) returns None and posts #ml-general fallback
        res_bg = await notifier.send(
            Notification(
                destination="dm:200",
                kind="expiring",
                message=DiscordMessage(content="192.168.249.10 expiring"),
                fallback_on_dm_block=True,
                fallback_discord_id="200",
            )
        )
        assert res_bg is None
        assert len(notifier.sent) == 1
        fb = notifier.sent[0]
        assert fb.destination == "channel:general"
        assert fb.kind == "dm_blocked_fallback"
        assert "<@200>" in fb.message.content
        assert "192.168.249.10" not in fb.message.content

        ok_id = await notifier.send(
            Notification(
                destination="dm:100",
                kind="ok",
                message=DiscordMessage(content="hi"),
            )
        )
        assert ok_id is not None
        assert (
            await notifier.edit("dm:100", ok_id, DiscordMessage(content="upd")) is True
        )
        assert await notifier.delete_message("dm:100", ok_id) is True
        assert (
            await notifier.edit("dm:100", ok_id, DiscordMessage(content="gone"))
            is False
        )


class TestDiscordNotifier:
    async def test_discord_notifier_forbidden_dm_returns_none_and_fallbacks(self):
        client = _FakeDiscordClient()
        general_ch = _FakeChannel()
        client.channels[222] = general_ch
        client.users[999] = _FakeDmUser(forbid_dm=True)

        cfg = DiscordConfig(channel_general=222)
        notifier = DiscordNotifier(client, cfg, env_tag="[test]")

        # Interactive DM block -> None, nothing sent to #ml-general
        res_interactive = await notifier.send(
            Notification(
                destination="dm:999",
                kind="desktop_creds",
                message=DiscordMessage(content="pw-secret"),
                fallback_on_dm_block=False,
            )
        )
        assert res_interactive is None
        assert general_ch.sent_calls == []

        # Background DM block -> None, fallback posted to #ml-general with no secret
        res_bg = await notifier.send(
            Notification(
                destination="dm:999",
                kind="queued_started",
                message=DiscordMessage(content="192.168.249.55"),
                fallback_on_dm_block=True,
            )
        )
        assert res_bg is None
        assert len(general_ch.sent_calls) == 1
        assert "<@999>" in str(general_ch.sent_calls[0]["content"])
        assert "192.168.249.55" not in str(general_ch.sent_calls[0]["content"])
        assert await notifier.test_dm("999") is False

    async def test_discord_notifier_honors_suppress_mentions_edit_and_delete(self):
        client = _FakeDiscordClient()
        activity_ch = _FakeChannel()
        admin_ch = _FakeChannel()
        client.channels[10] = activity_ch
        client.channels[20] = admin_ch

        cfg = DiscordConfig(channel_activity=10, channel_admin=20)
        notifier = DiscordNotifier(client, cfg)

        # suppress_mentions=True on admin channel -> AllowedMentions.none()
        msg_id = await notifier.send(
            Notification(
                destination="channel:admin",
                kind="audit",
                message=DiscordMessage(
                    content="@alice started vm",
                    embeds=(EmbedSpec(title="Info", description="ok"),),
                    components=(
                        ActionRowSpec((ButtonSpec("Refresh", "status:refresh"),)),
                    ),
                    suppress_mentions=True,
                ),
            )
        )
        assert msg_id == "100"
        sent_am = admin_ch.sent_calls[0]["allowed_mentions"]
        assert isinstance(sent_am, discord.AllowedMentions)
        assert (
            sent_am.users is False
            and sent_am.roles is False
            and sent_am.everyone is False
        )

        # edit_message honors suppress_mentions
        assert (
            await notifier.edit_message(
                "channel:admin",
                "100",
                DiscordMessage(content="updated", suppress_mentions=True),
            )
            is True
        )
        edit_am = admin_ch.messages[100].edits[0]["allowed_mentions"]
        assert isinstance(edit_am, discord.AllowedMentions)
        assert edit_am.users is False

        # delete_message deletes the fetched message
        assert await notifier.delete_message("channel:admin", "100") is True
        assert admin_ch.messages[100].deleted is True

        # channel:activity always suppresses mentions even if flag is False
        act_id = await notifier.send(
            Notification(
                destination="channel:activity",
                kind="vm_started",
                message=DiscordMessage(content="activity", suppress_mentions=False),
            )
        )
        assert act_id == "100"
        act_am = activity_ch.sent_calls[0]["allowed_mentions"]
        assert isinstance(act_am, discord.AllowedMentions)
        assert act_am.users is False

    async def test_discord_notifier_routes_channel_readme(self):
        client = _FakeDiscordClient()
        readme_ch = _FakeChannel()
        client.channels[555] = readme_ch

        notifier = DiscordNotifier(client, DiscordConfig(channel_readme=555))
        msg_id = await notifier.send(
            Notification(
                destination="channel:readme",
                kind="readme",
                message=DiscordMessage(content="# Guide", suppress_mentions=True),
            )
        )
        assert msg_id == "100"
        assert (
            await notifier.edit(
                "channel:readme",
                "100",
                DiscordMessage(content="# Guide v2", suppress_mentions=True),
            )
            is True
        )
        assert await notifier.delete_message("channel:readme", "100") is True
        assert readme_ch.messages[100].deleted is True
