"""Contract tests for ``mlgate_adapters.discord`` without live Discord gateway."""

import re
from dataclasses import dataclass, field
from typing import cast
from unittest.mock import Mock

import discord

from mlgate_adapters.config import DiscordConfig, load_settings
from mlgate_adapters.discord import (
    ConfirmView,
    InteractiveViewFactory,
    KeyAddModal,
    MlgateDiscordBot,
    PackageApprovalView,
    PackageApproveButton,
    PackageRejectButton,
    PackageRejectModal,
    RegisterModal,
    StatusBoardDetailSelect,
    StatusBoardMineButton,
    StatusBoardView,
    StatusView,
    TailscaleRevokeButton,
    TailscaleRevokeView,
    build_actor_from_interaction,
)
from mlgate_adapters.notify import DiscordNotifier, MemoryNotifier
from mlgate_core.ports import Notifier
from mlgate_core.render import render_status_board_page, render_tailscale_revoke_notice
from mlgate_core.types import (
    BasePackages,
    CoreConfig,
    MachineMetrics,
    MachineStatusEntry,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeTailscaleClient,
    InMemoryRegistry,
    make_machine,
)


@dataclass(frozen=True)
class _FakeRole:
    id: int


@dataclass
class _FakeMember:
    id: int
    name: str
    roles: list[_FakeRole] = field(default_factory=list)


@dataclass
class _FakeGuild:
    id: int
    members: list[_FakeMember] = field(default_factory=list)

    def get_member(self, user_id: int, /) -> _FakeMember | None:
        return next((m for m in self.members if m.id == user_id), None)


class _FakeInteractionMessage:
    def __init__(self) -> None:
        self.edits: list[dict[str, object]] = []

    async def edit(
        self,
        *,
        content: str | None = None,
        embeds: object = None,
        view: object = None,
        allowed_mentions: object = None,
    ) -> object:
        self.edits.append(
            {
                "content": content,
                "embeds": embeds,
                "view": view,
                "allowed_mentions": allowed_mentions,
            }
        )
        return self


class _FakeInteractionResponse:
    def __init__(self, parent: "_FakeInteraction") -> None:
        self._parent = parent
        self._done = False
        self.sent_messages: list[dict[str, object]] = []
        self.edited_messages: list[dict[str, object]] = []
        self.modals: list[discord.ui.Modal] = []
        self.deferred = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False) -> None:
        self._done = True
        self.deferred = True
        self._parent.deferred_ephemeral = ephemeral

    async def send_message(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        ephemeral: bool = False,
        allowed_mentions: object = None,
        view: object = None,
    ) -> None:
        self._done = True
        self.sent_messages.append(
            {
                "content": content,
                "embeds": embeds,
                "ephemeral": ephemeral,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )

    async def edit_message(
        self,
        *,
        content: str | None = None,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> None:
        self._done = True
        self.edited_messages.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self._done = True
        self.modals.append(modal)


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send(
        self,
        content: object = None,
        *,
        embeds: object = None,
        ephemeral: bool = False,
        allowed_mentions: object = None,
        view: object = None,
    ) -> None:
        self.sent.append(
            {
                "content": None if content is discord.utils.MISSING else content,
                "embeds": embeds,
                "ephemeral": ephemeral,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )


class _FakeInteraction:
    def __init__(
        self,
        user: object,
        *,
        guild: _FakeGuild | None = None,
        client: object | None = None,
        message: _FakeInteractionMessage | None = None,
    ) -> None:
        self.user = user
        self.guild = guild
        self.client = client
        self.message = message or _FakeInteractionMessage()
        self.response = _FakeInteractionResponse(self)
        self.followup = _FakeFollowup()
        self.deferred_ephemeral: bool | None = None
        self.original_edits: list[dict[str, object]] = []
        self._orig_msg = _FakeInteractionMessage()

    async def original_response(self) -> _FakeInteractionMessage:
        return self._orig_msg

    async def edit_original_response(
        self,
        *,
        content: str | None = None,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> _FakeInteractionMessage:
        self.original_edits.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return self._orig_msg

    def last_reply_text(self) -> str:
        if self.response.sent_messages:
            return str(self.response.sent_messages[-1]["content"] or "")
        if self.followup.sent:
            return str(self.followup.sent[-1]["content"] or "")
        if self.original_edits:
            return str(self.original_edits[-1]["content"] or "")
        if self.response.edited_messages:
            return str(self.response.edited_messages[-1]["content"] or "")
        return ""


class _FakeChannel:
    def __init__(self, channel_id: int) -> None:
        self.id = channel_id
        self.sent: list[dict[str, object]] = []
        self.messages: dict[int, _FakeInteractionMessage] = {}
        self._next_id = 8000

    async def send(
        self,
        content: str | None = None,
        *,
        embeds: object = None,
        allowed_mentions: object = None,
        view: object = None,
    ) -> object:
        self._next_id += 1
        msg = _FakeInteractionMessage()
        setattr(msg, "id", self._next_id)
        self.messages[self._next_id] = msg
        self.sent.append(
            {
                "content": content,
                "embeds": embeds,
                "allowed_mentions": allowed_mentions,
                "view": view,
            }
        )
        return msg

    async def fetch_message(self, message_id: int) -> object:
        return self.messages[message_id]


class _FakeBotClient:
    def __init__(self, context: "_FakeDiscordContext") -> None:
        self._context = context
        self.channels: dict[int, _FakeChannel] = {}

    def get_context(self) -> "_FakeDiscordContext":
        return self._context

    def get_user(self, user_id: int, /) -> object | None:
        return None

    async def fetch_user(self, user_id: int, /) -> object:
        raise discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown")

    def get_channel(self, channel_id: int, /) -> object | None:
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int, /) -> object:
        raise discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown")


class _FakeDiscordContext:
    def __init__(self, discord_config: DiscordConfig | None = None) -> None:
        self.discord_config = discord_config or DiscordConfig(
            guild_id=10,
            role_user=100,
            role_admin=200,
            channel_activity=301,
            channel_admin=302,
            channel_alerts=303,
            channel_general=304,
            channel_status=305,
        )
        self.core_config = CoreConfig(
            admin_user="gop",
            tailnet="test.ts.net",
            env_tag="[test]",
            admin_role_id="200",
        )
        self.clock = FakeClock()
        self.registry = InMemoryRegistry()
        self.machine_agent = FakeMachineAgent(self.clock)
        self.key_inspector = FakeKeyInspector()
        self.tailscale = FakeTailscaleClient()
        self.metrics = FakeMetricsClient(self.clock)
        self.nas = FakeNasManager()
        self.notifier: Notifier = MemoryNotifier()
        self.base_packages = BasePackages(all=("git", "tmux"), tags={})

    def load_base_packages(self) -> BasePackages:
        return self.base_packages


def _set_modal_input(
    field_obj: discord.ui.TextInput[RegisterModal]
    | discord.ui.TextInput[KeyAddModal]
    | discord.ui.TextInput[PackageRejectModal],
    value: str,
) -> None:
    field_obj._value = value  # type: ignore[reportPrivateUsage]


async def _invoke(cmd: object, interaction: _FakeInteraction, *args: object) -> None:
    cb = getattr(cmd, "callback")
    await cb(interaction, *args)


class TestDiscordActorAndRoleSync:
    async def test_actor_role_extraction_and_stripped_user_role_denial(self):
        ctx = _FakeDiscordContext()
        ctx.registry.upsert_machine(make_machine("gpu-a"))
        guild = _FakeGuild(
            id=10,
            members=[
                _FakeMember(111, "alice", roles=[_FakeRole(100)]),
                _FakeMember(222, "bob", roles=[_FakeRole(100), _FakeRole(200)]),
                _FakeMember(333, "norole", roles=[]),
            ],
        )

        # User with no .roles on interaction.user falls back to guild.get_member
        user_no_roles_attr = type("PlainUser", (), {"id": 111, "name": "alice"})()
        actor = build_actor_from_interaction(
            cast(
                discord.Interaction, _FakeInteraction(user_no_roles_attr, guild=guild)
            ),
            ctx.discord_config,
        )
        assert actor.discord_id == "111"
        assert actor.has_user_role is True
        assert actor.has_admin_role is False

        # Register alice and occupy gpu-a
        settings = load_settings(env="dev", environ={})
        bot = MlgateDiscordBot(settings)
        suite = bot.bind_context(ctx)

        alice = _FakeMember(111, "alice", roles=[_FakeRole(100)])
        inter_reg = _FakeInteraction(alice, guild=guild, client=bot)
        await _invoke(suite.register, inter_reg)
        assert len(inter_reg.response.modals) == 1
        reg_modal = inter_reg.response.modals[0]
        assert isinstance(reg_modal, RegisterModal)
        _set_modal_input(reg_modal.username, "alice")
        _set_modal_input(reg_modal.ts_email, "alice@example.com")
        _set_modal_input(
            reg_modal.ssh_keys,
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAliceDiscordKey1 alice@pc",
        )
        submit_inter = _FakeInteraction(alice, guild=guild, client=bot)
        await reg_modal.on_submit(cast(discord.Interaction, submit_inter))
        assert "利用者登録が完了しました" in submit_inter.last_reply_text()

        # Acquire gpu-a as alice
        req_inter = _FakeInteraction(alice, guild=guild, client=bot)
        await _invoke(suite.request, req_inter, "gpu-a", "1d", False)
        assert "占有を開始しました" in req_inter.last_reply_text()
        assert ctx.machine_agent.holders["gpu-a"][0] == "alice"

        # Strip ml-user role from alice -> new Discord commands denied, occupancy stays intact!
        alice_stripped = _FakeMember(111, "alice", roles=[])
        denied_inter = _FakeInteraction(alice_stripped, guild=guild, client=bot)
        await _invoke(suite.status, denied_inter, "all")
        assert "権限がありません" in denied_inter.last_reply_text()
        assert ctx.machine_agent.holders["gpu-a"][0] == "alice"

        # Role sync via on_member_update promotes bob to admin and pushes admins_set
        ctx.registry.create_user(
            discord_id="222",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=ctx.clock.now(),
        )
        bot_settings = load_settings(
            env="dev",
            environ={
                "MLGATES_DISCORD__GUILD_ID": "10",
                "MLGATES_DISCORD__ROLE_USER": "100",
                "MLGATES_DISCORD__ROLE_ADMIN": "200",
            },
        )
        admin_bot = MlgateDiscordBot(bot_settings)
        admin_bot.bind_context(ctx)
        before_bob = _FakeMember(222, "bob", roles=[_FakeRole(100)])
        after_bob = _FakeMember(222, "bob", roles=[_FakeRole(100), _FakeRole(200)])
        setattr(before_bob, "guild", guild)
        setattr(after_bob, "guild", guild)
        await admin_bot.on_member_update(
            cast(discord.Member, before_bob),
            cast(discord.Member, after_bob),
        )
        bob_db = ctx.registry.get_user_by_username("bob")
        assert bob_db is not None and bob_db.is_admin is True
        assert ctx.machine_agent.machine_admins["gpu-a"] == ["bob"]


class TestDiscordModalsAndViews:
    async def test_key_add_modal_and_confirm_view_execution_cancel_timeout(self):
        ctx = _FakeDiscordContext()
        ctx.registry.upsert_machine(make_machine("gpu-a"))
        alice_user = ctx.registry.create_user(
            discord_id="111",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=ctx.clock.now(),
        )
        ctx.registry.add_ssh_key(
            user_id=alice_user.id,
            key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIInitKey1",
            comment="init",
            fingerprint="SHA256:AAAAC3NzaC1lZDI1",
            added_at=ctx.clock.now(),
        )

        settings = load_settings(env="dev", environ={})
        bot = MlgateDiscordBot(settings)
        suite = bot.bind_context(ctx)

        alice = _FakeMember(111, "alice", roles=[_FakeRole(100)])
        bob = _FakeMember(222, "bob", roles=[_FakeRole(100), _FakeRole(200)])

        # /key add modal
        key_add_cmd = suite.key_group.get_command("add")
        assert key_add_cmd is not None
        inter_k = _FakeInteraction(alice, client=bot)
        await _invoke(key_add_cmd, inter_k)
        key_modal = inter_k.response.modals[0]
        assert isinstance(key_modal, KeyAddModal)
        _set_modal_input(
            key_modal.ssh_keys,
            "ssh-ed25519 BBBBB3NzaC1lZDI1NTE5AAAAISecondKey2 alice-second",
        )
        inter_k_sub = _FakeInteraction(alice, client=bot)
        await key_modal.on_submit(cast(discord.Interaction, inter_k_sub))
        assert "追加: 1 件" in inter_k_sub.last_reply_text()

        # /wipe shows ConfirmView -> non-owner rejected -> owner confirms -> executes & clears view
        wipe_inter = _FakeInteraction(alice, client=bot)
        await _invoke(suite.wipe, wipe_inter, "gpu-a")
        confirm_view = wipe_inter.response.sent_messages[0]["view"]
        assert isinstance(confirm_view, ConfirmView)

        other_click = _FakeInteraction(bob, client=bot)
        await confirm_view.handle_confirm(cast(discord.Interaction, other_click))
        assert "コマンド実行者本人のみ" in other_click.last_reply_text()
        assert confirm_view.resolved is False

        owner_click = _FakeInteraction(alice, client=bot)
        await confirm_view.handle_confirm(cast(discord.Interaction, owner_click))
        assert confirm_view.resolved is True
        assert owner_click.response.edited_messages[0]["view"] is None
        assert owner_click.original_edits[-1]["view"] is None
        assert "アカウント・ホームを削除しました" in owner_click.last_reply_text()

        # Cancel flow on /delete
        del_inter = _FakeInteraction(bob, client=bot)
        await _invoke(suite.delete, del_inter, "alice", 30)
        del_view = del_inter.response.sent_messages[0]["view"]
        assert isinstance(del_view, ConfirmView)
        cancel_click = _FakeInteraction(bob, client=bot)
        await del_view.handle_cancel(cast(discord.Interaction, cancel_click))
        assert del_view.resolved is True
        assert "キャンセルしました" in cancel_click.last_reply_text()
        assert ctx.registry.get_user_by_username("alice") is not None
        assert ctx.registry.get_user_by_username("alice").delete_at is None  # type: ignore[union-attr]

        # Timeout flow strips buttons without executing
        del_inter2 = _FakeInteraction(bob, client=bot)
        await _invoke(suite.delete, del_inter2, "alice", 30)
        timeout_view = del_inter2.response.sent_messages[0]["view"]
        assert isinstance(timeout_view, ConfirmView)
        await timeout_view.on_timeout()
        assert timeout_view.resolved is True
        assert del_inter2._orig_msg.edits[-1]["view"] is None  # type: ignore[reportPrivateUsage]
        assert "タイムアウト" in str(del_inter2._orig_msg.edits[-1]["content"])  # type: ignore[reportPrivateUsage]

    async def test_package_approval_and_reject_modal_and_tailscale_revoke_and_status_view(
        self,
    ):
        ctx = _FakeDiscordContext()
        ctx.registry.upsert_machine(make_machine("gpu-a", sort_order=0))
        ctx.registry.upsert_machine(make_machine("gpu-b", sort_order=1))
        ctx.metrics.metrics_by_machine["gpu-a"] = MachineMetrics(
            machine="gpu-a",
            up=True,
            tick_timestamp=ctx.clock.now(),
            down_since_seconds=None,
            cpu_cores=8,
            load1=0.5,
            mem_used_bytes=1024**3,
            mem_total_bytes=8 * 1024**3,
            disk_root_ratio=0.2,
            disk_home_ratio=0.3,
            nas_mounted=True,
            maintenance=False,
            holder=None,
            holder_expires=None,
            queue=(),
            last_holder=None,
            leftovers=(),
            logged_in_users=(),
            gpus=(),
        )
        alice_user = ctx.registry.create_user(
            discord_id="111",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=ctx.clock.now(),
        )
        ctx.registry.create_user(
            discord_id="222",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=True,
            created_at=ctx.clock.now(),
        )

        alice = _FakeMember(111, "alice", roles=[_FakeRole(100)])
        bob = _FakeMember(222, "bob", roles=[_FakeRole(100), _FakeRole(200)])

        bot_client = _FakeBotClient(ctx)
        admin_ch = _FakeChannel(302)
        activity_ch = _FakeChannel(301)
        bot_client.channels[302] = admin_ch
        bot_client.channels[301] = activity_ch
        ctx.notifier = DiscordNotifier(
            bot_client,
            ctx.discord_config,
            view_factory=InteractiveViewFactory(ctx),
        )

        settings = load_settings(env="dev", environ={})
        bot = MlgateDiscordBot(settings)
        suite = bot.bind_context(ctx)

        # /package request -> posts PackageApprovalView to #ml-admin
        pkg_req_cmd = suite.package_group.get_command("request")
        assert pkg_req_cmd is not None
        req_inter = _FakeInteraction(alice, client=bot)
        await _invoke(pkg_req_cmd, req_inter, "ripgrep", "gpu-a", "fast grep")
        assert len(admin_ch.sent) == 1
        assert isinstance(admin_ch.sent[0]["view"], PackageApprovalView)
        pkg_rec = ctx.registry.get_live_package_by_name("ripgrep")
        assert pkg_rec is not None

        # Non-admin cannot approve
        approve_btn = await PackageApproveButton.from_custom_id(
            cast(discord.Interaction, _FakeInteraction(alice, client=bot_client)),
            discord.ui.Button(label="承認"),
            re_match(
                rf"^pkg_approve:(?P<pkg_id>{pkg_rec.id})$", f"pkg_approve:{pkg_rec.id}"
            ),
        )
        non_admin_click = _FakeInteraction(alice, client=bot_client)
        await approve_btn.callback(cast(discord.Interaction, non_admin_click))
        assert "管理者" in non_admin_click.last_reply_text()

        # Admin approves -> edits #ml-admin message removing buttons, posts #ml-activity with AllowedMentions.none()
        admin_click = _FakeInteraction(bob, client=bot_client)
        await approve_btn.callback(cast(discord.Interaction, admin_click))
        assert "承認" in admin_click.last_reply_text()
        assert len(activity_ch.sent) == 1
        allowed = activity_ch.sent[0]["allowed_mentions"]
        assert isinstance(allowed, discord.AllowedMentions)
        assert (
            allowed.users is False
            and allowed.everyone is False
            and allowed.roles is False
        )
        admin_msg_id = int(pkg_rec.admin_message_id or "0")
        assert admin_ch.messages[admin_msg_id].edits[-1]["view"] is None

        # Second package request -> Reject button opens PackageRejectModal -> submits rejection
        req_inter2 = _FakeInteraction(alice, client=bot)
        await _invoke(pkg_req_cmd, req_inter2, "htop-extra", "gpu-a", None)
        pkg_rec2 = ctx.registry.get_live_package_by_name("htop-extra")
        assert pkg_rec2 is not None
        reject_btn = await PackageRejectButton.from_custom_id(
            cast(discord.Interaction, _FakeInteraction(bob, client=bot_client)),
            discord.ui.Button(label="却下"),
            re_match(
                rf"^pkg_reject:(?P<pkg_id>{pkg_rec2.id})$", f"pkg_reject:{pkg_rec2.id}"
            ),
        )
        rej_click = _FakeInteraction(bob, client=bot_client)
        await reject_btn.callback(cast(discord.Interaction, rej_click))
        rej_modal = rej_click.response.modals[0]
        assert isinstance(rej_modal, PackageRejectModal)
        _set_modal_input(rej_modal.reason, "policy")
        rej_submit = _FakeInteraction(bob, client=bot_client)
        await rej_modal.on_submit(cast(discord.Interaction, rej_submit))
        assert "却下しました" in rej_submit.last_reply_text()

        # TailscaleRevokeView [済み] button via InteractiveViewFactory
        revoke_msg = render_tailscale_revoke_notice(
            "alice", "alice@example.com", "gpu-a", alice_user.id
        )
        ts_built = InteractiveViewFactory(ctx)(revoke_msg)
        assert isinstance(ts_built, TailscaleRevokeView)
        ts_btn = await TailscaleRevokeButton.from_custom_id(
            cast(discord.Interaction, _FakeInteraction(bob, client=bot_client)),
            discord.ui.Button(label="済み"),
            re_match(
                rf"^ts_revoke:(?P<user_id>{alice_user.id}):(?P<machine>gpu-a)$",
                f"ts_revoke:{alice_user.id}:gpu-a",
            ),
        )
        ts_click = _FakeInteraction(bob, client=bot_client)
        await ts_btn.callback(cast(discord.Interaction, ts_click))
        assert ts_click.response.edited_messages[-1]["view"] is None
        assert "Tailscale 共有取消済み" in str(
            ts_click.response.edited_messages[-1]["content"]
        )

        # StatusView refresh/select

        status_inter = _FakeInteraction(alice, client=bot)
        await _invoke(suite.status, status_inter, "all")
        status_view = status_inter.followup.sent[0]["view"]
        assert isinstance(status_view, StatusView)

        ref_inter = _FakeInteraction(alice, client=bot)
        await status_view.handle_button(
            cast(discord.Interaction, ref_inter), "status:refresh:all:0"
        )
        assert isinstance(ref_inter.response.edited_messages[-1]["view"], StatusView)

        sel_inter = _FakeInteraction(alice, client=bot)
        await status_view.handle_select(cast(discord.Interaction, sel_inter), "gpu-a")
        det_embeds = sel_inter.response.edited_messages[-1]["embeds"]
        assert isinstance(det_embeds, list) and "gpu-a" in (det_embeds[0].title or "")

        det_ref_inter = _FakeInteraction(alice, client=bot)
        await status_view.handle_button(
            cast(discord.Interaction, det_ref_inter), "status:detail:gpu-a"
        )
        assert isinstance(
            det_ref_inter.response.edited_messages[-1]["view"], StatusView
        )


class _FakeGatewayMessage:
    def __init__(
        self,
        *,
        channel_id: int,
        author_bot: bool,
        delete_error: Exception | None = None,
    ) -> None:
        self.channel = type("Channel", (), {"id": channel_id})()
        self.author = type("Author", (), {"bot": author_bot, "id": 999})()
        self.deleted = False
        self._delete_error = delete_error

    async def delete(self) -> None:
        if self._delete_error is not None:
            raise self._delete_error
        self.deleted = True


class TestDiscordStatusBoardAndModeration:
    async def test_persistent_status_board_view_mine_and_detail_ephemeral_replies(self):
        ctx = _FakeDiscordContext()
        machine_a = make_machine("gpu-a")
        machine_b = make_machine("gpu-b", sort_order=2)
        ctx.registry.upsert_machine(machine_a)
        ctx.registry.upsert_machine(machine_b)
        ctx.registry.create_user(
            discord_id="111",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=ctx.clock.now(),
        )
        ctx.metrics.metrics_by_machine["gpu-a"] = MachineMetrics(
            machine="gpu-a",
            up=True,
            tick_timestamp=ctx.clock.now(),
            down_since_seconds=None,
            cpu_cores=8,
            load1=0.5,
            mem_used_bytes=1024**3,
            mem_total_bytes=8 * 1024**3,
            disk_root_ratio=0.2,
            disk_home_ratio=0.1,
            nas_mounted=True,
            maintenance=False,
            holder="alice",
            holder_expires=None,
            queue=(),
            last_holder=None,
            leftovers=(),
            logged_in_users=(),
            gpus=(),
        )
        bot_client = _FakeBotClient(ctx)

        board_msg = render_status_board_page(
            [
                MachineStatusEntry(
                    machine=machine_a,
                    metrics=ctx.metrics.metrics_by_machine["gpu-a"],
                    visual_status="occupied",
                ),
                MachineStatusEntry(
                    machine=machine_b,
                    metrics=None,
                    visual_status="down",
                ),
            ],
            ctx.clock.now(),
            page=0,
            total_pages=1,
            env_tag="[test]",
        )
        view = InteractiveViewFactory(ctx)(board_msg)
        assert isinstance(view, StatusBoardView)
        assert view.timeout is None

        alice = _FakeMember(111, "alice", roles=[_FakeRole(100)])
        norole = _FakeMember(333, "norole", roles=[])

        # Clicking "自分のマシン" replies ephemerally without editing the board
        mine_btn = await StatusBoardMineButton.from_custom_id(
            cast(discord.Interaction, _FakeInteraction(alice, client=bot_client)),
            discord.ui.Button(label="自分のマシン"),
            re_match(r"^board:mine$", "board:mine"),
        )
        mine_inter = _FakeInteraction(alice, client=bot_client)
        await mine_btn.callback(cast(discord.Interaction, mine_inter))
        assert mine_inter.response.deferred is True
        assert mine_inter.response.edited_messages == []
        assert len(mine_inter.followup.sent) == 1
        sent_mine = mine_inter.followup.sent[0]
        assert sent_mine["ephemeral"] is True
        assert isinstance(sent_mine["view"], StatusView)
        mine_embeds = sent_mine["embeds"]
        assert isinstance(mine_embeds, list) and "gpu-a" in (
            mine_embeds[0].description or ""
        )
        assert "gpu-b" not in (mine_embeds[0].description or "")

        # Selecting a machine opens ephemeral detail without editing the board
        raw_select: discord.ui.Select[discord.ui.View] = discord.ui.Select(
            custom_id="board:detail:0",
            options=[discord.SelectOption(label="gpu-a", value="gpu-a")],
        )
        detail_sel = await StatusBoardDetailSelect.from_custom_id(
            cast(discord.Interaction, _FakeInteraction(alice, client=bot_client)),
            raw_select,
            re_match(r"^board:detail:(?P<page>\d+)$", "board:detail:0"),
        )
        sel_inter = _FakeInteraction(alice, client=bot_client)
        detail_sel._refresh_state(  # type: ignore[reportPrivateUsage]  # simulate discord.py Select dispatch
            cast(discord.Interaction, sel_inter),
            {"values": ["gpu-a"]},
        )
        await detail_sel.callback(cast(discord.Interaction, sel_inter))
        assert sel_inter.response.deferred is True
        assert sel_inter.response.edited_messages == []
        assert len(sel_inter.followup.sent) == 1
        sent_detail = sel_inter.followup.sent[0]
        assert sent_detail["ephemeral"] is True
        assert isinstance(sent_detail["view"], StatusView)
        det_embeds = sent_detail["embeds"]
        assert isinstance(det_embeds, list) and "gpu-a" in (det_embeds[0].title or "")

        # User without role receives ephemeral error on both button and select
        denied_inter = _FakeInteraction(norole, client=bot_client)
        await mine_btn.callback(cast(discord.Interaction, denied_inter))
        assert "権限がありません" in denied_inter.last_reply_text()
        assert denied_inter.followup.sent[0]["ephemeral"] is True

        denied_sel_inter = _FakeInteraction(norole, client=bot_client)
        detail_sel._refresh_state(  # type: ignore[reportPrivateUsage]  # simulate discord.py Select dispatch
            cast(discord.Interaction, denied_sel_inter),
            {"values": ["gpu-a"]},
        )
        await detail_sel.callback(cast(discord.Interaction, denied_sel_inter))
        assert "権限がありません" in denied_sel_inter.last_reply_text()
        assert denied_sel_inter.followup.sent[0]["ephemeral"] is True

    async def test_on_message_deletes_non_bot_messages_in_status_channel_only(self):
        settings = load_settings(
            env="dev",
            environ={
                "MLGATES_DISCORD__CHANNEL_STATUS": "305",
                "MLGATES_DISCORD__CHANNEL_GENERAL": "304",
            },
        )
        bot = MlgateDiscordBot(settings)

        # Human message in #ml-status -> deleted
        human_in_status = _FakeGatewayMessage(channel_id=305, author_bot=False)
        await bot.on_message(cast(discord.Message, human_in_status))
        assert human_in_status.deleted is True

        # Bot's own persistent board post in #ml-status -> preserved
        bot_in_status = _FakeGatewayMessage(channel_id=305, author_bot=True)
        await bot.on_message(cast(discord.Message, bot_in_status))
        assert bot_in_status.deleted is False

        # Human message in #ml-general -> preserved
        human_in_general = _FakeGatewayMessage(channel_id=304, author_bot=False)
        await bot.on_message(cast(discord.Message, human_in_general))
        assert human_in_general.deleted is False

        # Missing Manage Messages permission or already deleted -> swallowed gracefully
        forbidden_msg = _FakeGatewayMessage(
            channel_id=305,
            author_bot=False,
            delete_error=discord.Forbidden(
                Mock(status=403, reason="Forbidden"), "Missing Permissions"
            ),
        )
        await bot.on_message(cast(discord.Message, forbidden_msg))
        assert forbidden_msg.deleted is False

        not_found_msg = _FakeGatewayMessage(
            channel_id=305,
            author_bot=False,
            delete_error=discord.NotFound(
                Mock(status=404, reason="Not Found"), "Unknown Message"
            ),
        )
        await bot.on_message(cast(discord.Message, not_found_msg))
        assert not_found_msg.deleted is False

        # When channel_status is unset (None), on_message does nothing
        unset_bot = MlgateDiscordBot(load_settings(env="dev", environ={}))
        msg_when_unset = _FakeGatewayMessage(channel_id=305, author_bot=False)
        await unset_bot.on_message(cast(discord.Message, msg_when_unset))
        assert msg_when_unset.deleted is False


def re_match(pattern: str, text: str) -> re.Match[str]:
    m = re.match(pattern, text)
    assert m is not None
    return m
