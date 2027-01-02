"""Contract tests for ``mlgate_adapters.discord`` adapter boundaries and views."""

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest

from mlgate_adapters.config import AppSettings, DiscordConfig, load_settings
from mlgate_adapters.discord import (
    ConfirmView,
    MlgateDiscordBot,
    RegisterModal,
    StatusBoardDetailSelect,
    StatusBoardView,
    StatusRefreshButton,
    StatusRefreshSelect,
    StatusRefreshView,
    actor_from_interaction,
    build_discord_notifier_callbacks,
    to_discord_kwargs,
)
from mlgate_adapters.notify import DiscordNotifier
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_core.errors import ExternalServiceError
from mlgate_core.render import render_status_board_page
from mlgate_core.types import (
    ActionRowSpec,
    ButtonSpec,
    CoreConfig,
    DiscordMessage,
    EmbedFieldSpec,
    EmbedSpec,
    SelectMenuSpec,
    SelectOptionSpec,
    StatusMessageRecord,
)
from mlgate_core.usecases.status import get_status_list
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeKeyInspector,
    FakeMetricsClient,
    FakeNotifier,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
    seed_machines_config,
)

_USER_ROLE_ID = 1001
_ADMIN_ROLE_ID = 1002
_GUILD_ID = 7777
_STATUS_CH_ID = 5001
_GENERAL_CH_ID = 5002
_ADMIN_CH_ID = 5003
_README_CH_ID = 5004


@dataclass
class _FakeRole:
    id: int
    name: str = "role"


@dataclass
class _FakeMember:
    id: int
    name: str
    roles: tuple[_FakeRole, ...] = ()
    bot: bool = False


class _FakeHttpResponse:
    def __init__(self, status: int, reason: str) -> None:
        self.status = status
        self.reason = reason
        self.text = reason


class _FakeInteractionResponse:
    def __init__(self) -> None:
        self._done = False
        self.defer_calls: list[tuple[bool, bool]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.modals: list[discord.ui.Modal] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self.defer_calls.append((ephemeral, thinking))
        self._done = True

    async def send_message(self, **kwargs: Any) -> None:
        self._done = True
        self.sent_messages.append(kwargs)

    async def edit_message(self, **kwargs: Any) -> None:
        self._done = True
        self.edited_messages.append(kwargs)

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self._done = True
        self.modals.append(modal)


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []

    async def send(self, **kwargs: Any) -> None:
        self.sent_messages.append(kwargs)


class _FakeInteractionMessage:
    def __init__(self) -> None:
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


class _FakeInteraction:
    def __init__(
        self,
        user: _FakeMember,
        *,
        client: discord.Client | None = None,
        command: Any = None,
        namespace: Any = None,
    ) -> None:
        self.user = user
        self.client = client
        self.command = command
        self.namespace = namespace
        self.response = _FakeInteractionResponse()
        self.followup = _FakeFollowup()
        self.original_edits: list[dict[str, Any]] = []
        self.original_msg = _FakeInteractionMessage()

    async def edit_original_response(self, **kwargs: Any) -> _FakeInteractionMessage:
        self.original_edits.append(kwargs)
        return self.original_msg

    async def original_response(self) -> _FakeInteractionMessage:
        return self.original_msg

    def last_payload(self) -> dict[str, Any]:
        sent = [*self.response.sent_messages, *self.followup.sent_messages]
        if sent:
            return sent[-1]
        if self.original_edits:
            return self.original_edits[-1]
        if self.response.edited_messages:
            return self.response.edited_messages[-1]
        raise AssertionError("No response/followup/edit captured on FakeInteraction")


@dataclass
class _FakeChannel:
    id: int
    sent: list[dict[str, Any]] = field(default_factory=list)
    messages: list["_FakeMessage"] = field(default_factory=list)

    async def send(self, content: str | None = None, **kwargs: Any) -> "_FakeMessage":
        self.sent.append({"content": content, **kwargs})
        msg = _FakeMessage(
            id=len(self.sent),
            channel=self,
            author=_FakeMember(id=0, name="bot", bot=True),
            content=content or "",
        )
        self.messages.append(msg)
        return msg

    async def fetch_message(self, message_id: int) -> "_FakeMessage":
        for msg in self.messages:
            if msg.id == message_id and not msg.deleted:
                return msg
        raise discord.NotFound(
            cast(Any, _FakeHttpResponse(404, "Not Found")), "missing"
        )

    async def history(
        self, *, limit: int | None = 50, oldest_first: bool | None = True
    ) -> AsyncIterator["_FakeMessage"]:
        live = [m for m in self.messages if not m.deleted]
        ordered = (
            sorted(live, key=lambda m: m.id)
            if oldest_first
            else sorted(live, key=lambda m: m.id, reverse=True)
        )
        if limit is not None:
            ordered = ordered[:limit]
        for msg in ordered:
            yield msg


@dataclass
class _FakeMessage:
    id: int
    channel: _FakeChannel
    author: _FakeMember
    content: str = "hello"
    deleted: bool = False
    edits: list[dict[str, Any]] = field(default_factory=list)
    raise_on_delete: Exception | None = None

    async def edit(self, *, content: str | None = None, **kwargs: Any) -> None:
        if content is not None:
            self.content = content
        self.edits.append({"content": content, **kwargs})

    async def delete(self) -> None:
        if self.raise_on_delete is not None:
            raise self.raise_on_delete
        self.deleted = True


def _make_settings(extra_env: dict[str, str] | None = None) -> AppSettings:
    repo_root = Path(__file__).resolve().parents[3]
    env_map = {
        "ML_GATE_ENV": "test",
        "MLGATE_NOTIFIER": "memory",
        "MLGATE_DISCORD__GUILD_ID": str(_GUILD_ID),
        "MLGATE_DISCORD__ROLE_USER": str(_USER_ROLE_ID),
        "MLGATE_DISCORD__ROLE_ADMIN": str(_ADMIN_ROLE_ID),
        "MLGATE_DISCORD__CHANNEL_STATUS": str(_STATUS_CH_ID),
        "MLGATE_DISCORD__CHANNEL_GENERAL": str(_GENERAL_CH_ID),
        "MLGATE_DISCORD__CHANNEL_ADMIN": str(_ADMIN_CH_ID),
    }
    if extra_env:
        env_map.update(extra_env)
    return load_settings(
        "test",
        config_dir=repo_root / "config",
        environ=env_map,
    )


def _make_runtime(
    *, extra_env: dict[str, str] | None = None
) -> tuple[RuntimeContainer, FakeClock, FakeNotifier]:
    settings = _make_settings(extra_env)
    clock = FakeClock()
    registry = SqliteRegistry(":memory:")
    notifier = FakeNotifier()
    core_config = CoreConfig(
        admin_user="gop",
        tailnet="test.example.ts.net",
        user_guide_url="https://example.invalid/guide",
        env_tag="[test]",
        admin_role_id=str(_ADMIN_ROLE_ID),
        ml_gate_ip="192.168.250.2",
        http_install_port=8880,
        smb_ip="192.168.250.3",
        gateway_ip="192.168.250.1",
        vm_subnet_cidr="192.168.248.0/22",
        corp_subnet_cidr="192.168.100.0/23",
        vm_ip_range_start="192.168.249.1",
        vm_ip_range_end="192.168.249.254",
    )
    seed_machines_config(registry)
    registry.upsert_node(make_node("gpu-01", ip="192.168.250.21", gpus={"rtx4090": 2}))
    runtime = build_runtime(
        settings,
        clock=clock,
        registry=registry,
        hypervisor=FakeHypervisor(),
        smb=FakeSmbGateway(),
        tailscale=FakeTailscaleClient(),
        metrics=FakeMetricsClient(clock),
        notifier=notifier,
        key_inspector=FakeKeyInspector(),
        core_config=core_config,
    )
    return runtime, clock, notifier


def _member(
    discord_id: int,
    name: str,
    *,
    user_role: bool = True,
    admin_role: bool = False,
) -> _FakeMember:
    roles: list[_FakeRole] = []
    if user_role:
        roles.append(_FakeRole(_USER_ROLE_ID, "ml-user"))
    if admin_role:
        roles.append(_FakeRole(_ADMIN_ROLE_ID, "ml-admin"))
    return _FakeMember(id=discord_id, name=name, roles=tuple(roles))


def _as_interaction(fake: _FakeInteraction) -> discord.Interaction:
    return cast(discord.Interaction, fake)


def _payload_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    if payload.get("content"):
        parts.append(str(payload["content"]))
    for emb in payload.get("embeds") or ():
        if getattr(emb, "title", None):
            parts.append(str(emb.title))
        if getattr(emb, "description", None):
            parts.append(str(emb.description))
    return "\n".join(parts)


class TestActorFromInteraction:
    @pytest.mark.parametrize(
        ("roles", "exp_user", "exp_admin"),
        [
            ((_FakeRole(_USER_ROLE_ID, "ml-user"),), True, False),
            ((_FakeRole(_ADMIN_ROLE_ID, "ml-admin"),), False, True),
            (
                (
                    _FakeRole(_USER_ROLE_ID, "ml-user"),
                    _FakeRole(_ADMIN_ROLE_ID, "ml-admin"),
                ),
                True,
                True,
            ),
            ((_FakeRole(9999, "other"),), False, False),
            ((), False, False),
        ],
    )
    def test_role_mapping(
        self, roles: tuple[_FakeRole, ...], exp_user: bool, exp_admin: bool
    ):
        cfg = DiscordConfig(role_user=_USER_ROLE_ID, role_admin=_ADMIN_ROLE_ID)
        ix = _FakeInteraction(_FakeMember(id=42, name="alice", roles=roles))

        actor = actor_from_interaction(_as_interaction(ix), cfg)

        assert actor.discord_id == "42"
        assert actor.username == "alice"
        assert actor.has_user_role is exp_user
        assert actor.has_admin_role is exp_admin


class TestTranslator:
    def test_converts_embeds_view_ephemeral_and_allowed_mentions(self):
        msg = DiscordMessage(
            content="hello",
            embeds=(
                EmbedSpec(
                    title="Status",
                    description="Body",
                    color=0x3498DB,
                    fields=(EmbedFieldSpec("GPU", "free 1/2", inline=True),),
                    footer="footer-text",
                ),
            ),
            components=(
                ActionRowSpec(
                    (
                        ButtonSpec("OK", "btn:ok", style="primary"),
                        SelectMenuSpec(
                            "sel:node",
                            "Pick",
                            (SelectOptionSpec("gpu-01", "gpu-01", description="free"),),
                        ),
                    )
                ),
            ),
            ephemeral=True,
            suppress_mentions=True,
        )

        kwargs = to_discord_kwargs(msg)
        assert kwargs.get("content") == "hello"
        assert kwargs.get("ephemeral") is True
        embeds = kwargs.get("embeds")
        assert embeds is not None and len(embeds) == 1
        assert embeds[0].title == "Status" and embeds[0].footer.text == "footer-text"
        am = kwargs.get("allowed_mentions")
        assert isinstance(am, discord.AllowedMentions)
        assert am.users is False and am.roles is False and am.everyone is False
        view = kwargs.get("view")
        assert isinstance(view, discord.ui.View) and len(view.children) == 2

        no_eph = to_discord_kwargs(
            DiscordMessage(content="hi", ephemeral=True, suppress_mentions=False),
            include_ephemeral=False,
        )
        assert "ephemeral" not in no_eph
        am_allowed = no_eph.get("allowed_mentions")
        assert isinstance(am_allowed, discord.AllowedMentions)
        assert am_allowed.users is True and am_allowed.roles is True


class TestDiscordUiGuardsAndPersistence:
    async def test_confirm_view_blocks_other_users_supports_cancel_and_disables_on_timeout(
        self,
    ):
        executed = 0

        async def _confirm_action() -> DiscordMessage:
            nonlocal executed
            executed += 1
            return DiscordMessage(content="done")

        alice = _member(11, "alice")
        bob = _member(12, "bob")

        view = ConfirmView(author_id=11, on_confirm=_confirm_action)
        assert view.timeout == 60.0
        buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
        confirm_btn = next(b for b in buttons if b.style == discord.ButtonStyle.danger)
        cancel_btn = next(
            b for b in buttons if b.style == discord.ButtonStyle.secondary
        )

        # Intruder blocked by both interaction_check and direct callback invocation
        ix_intruder = _FakeInteraction(bob)
        assert await view.interaction_check(_as_interaction(ix_intruder)) is False
        assert ix_intruder.last_payload()["ephemeral"] is True
        await confirm_btn.callback(_as_interaction(_FakeInteraction(bob)))
        assert executed == 0

        # Cancel leaves action unexecuted
        ix_cancel = _FakeInteraction(alice)
        await cancel_btn.callback(_as_interaction(ix_cancel))
        assert executed == 0
        assert "キャンセル" in _payload_text(ix_cancel.last_payload())

        # Author confirm executes action once
        view2 = ConfirmView(author_id=11, on_confirm=_confirm_action)
        confirm_btn2 = next(
            b
            for b in view2.children
            if isinstance(b, discord.ui.Button)
            and b.style == discord.ButtonStyle.danger
        )
        await confirm_btn2.callback(_as_interaction(_FakeInteraction(alice)))
        assert executed == 1

        # Timeout disables buttons without executing
        timeout_view = ConfirmView(author_id=11, on_confirm=_confirm_action)
        msg_stub = _FakeInteractionMessage()
        timeout_view.bind_message(cast(discord.InteractionMessage, msg_stub))
        await timeout_view.on_timeout()
        assert executed == 1
        assert all(
            b.disabled
            for b in timeout_view.children
            if isinstance(b, discord.ui.Button)
        )
        assert len(msg_stub.edits) == 1

    async def test_status_board_persistent_view_and_dynamic_select_after_restart(self):
        runtime, clock, _ = _make_runtime()
        try:
            alice = _member(11, "alice")
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            actor = actor_from_interaction(
                _as_interaction(_FakeInteraction(alice)), runtime.settings
            )
            status_res = await get_status_list(
                actor,
                "all",
                registry=runtime.registry,
                metrics=runtime.metrics,
                clock=clock,
                config=runtime.core_config,
            )
            board_msg = render_status_board_page(
                status_res.entries,
                status_res.collected_at,
                queue_items=status_res.queue_items,
                available_flavors=status_res.available_flavors,
                env_tag=runtime.settings.env_tag,
            )

            view_factory = build_discord_notifier_callbacks(runtime)
            board_view = view_factory(board_msg)
            assert isinstance(board_view, StatusBoardView)
            assert board_view.timeout is None
            assert board_view.is_persistent() is True

            mine_btn = next(
                b
                for b in board_view.children
                if isinstance(b, discord.ui.Button) and b.custom_id == "board:mine"
            )
            ix_mine = _FakeInteraction(alice)
            await mine_btn.callback(_as_interaction(ix_mine))
            assert ix_mine.response.defer_calls == [(True, True)]
            assert ix_mine.last_payload()["ephemeral"] is True
            assert ix_mine.original_edits == []

            # No-role user gets ephemeral error
            stranger = _FakeInteraction(_member(10, "stranger", user_role=False))
            await mine_btn.callback(_as_interaction(stranger))
            assert stranger.response.defer_calls == [(True, True)]
            assert stranger.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(stranger.last_payload())

            # Fresh restarted bot resolves DynamicItem for any status board page
            restarted_bot = MlgateDiscordBot(runtime)
            await restarted_bot.setup_hook()
            try:
                for page_num in (1, 2, 15):
                    custom_id = f"board:detail:{page_num}"
                    match = StatusBoardDetailSelect.__discord_ui_compiled_template__.fullmatch(
                        custom_id
                    )
                    assert isinstance(match, re.Match)
                    base_select = discord.ui.Select(
                        custom_id=custom_id,
                        placeholder="詳細を見るノードを選択",
                        options=[discord.SelectOption(label="gpu-01", value="gpu-01")],
                    )
                    ix = _FakeInteraction(alice, client=restarted_bot)
                    rebuilt = await StatusBoardDetailSelect.from_custom_id(
                        _as_interaction(ix),
                        cast(discord.ui.Item[discord.ui.View], base_select),
                        match,
                    )
                    assert rebuilt.custom_id == custom_id
                    rebuilt._refresh_state(  # type: ignore[arg-type]
                        _as_interaction(ix), {"values": ["gpu-01"]}
                    )
                    await rebuilt.callback(_as_interaction(ix))
                    assert ix.response.defer_calls == [(True, True)]
                    assert ix.last_payload()["ephemeral"] is True
                    assert "gpu-01" in _payload_text(ix.last_payload())
            finally:
                await restarted_bot.close()
        finally:
            runtime.close()

    async def test_status_refresh_dynamic_items_survive_restart_and_refresh_all_modes(
        self,
    ):
        runtime, clock, _ = _make_runtime()
        try:
            admin = _member(11, "alice", user_role=True, admin_role=True)
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=True,
                created_at=clock.now(),
            )
            refresh_view = StatusRefreshView(runtime)
            assert refresh_view.timeout is not None and refresh_view.timeout >= 900.0
            assert all(
                isinstance(child, StatusRefreshButton)
                for child in refresh_view.children
            )

            restarted_bot = MlgateDiscordBot(runtime)
            await restarted_bot.setup_hook()
            try:
                for custom_id, expected_text in (
                    ("status:refresh:all:0", "ML クラスタ稼働状況"),
                    ("status:refresh:mine:0", "あなたの VM"),
                    ("status:refresh:config:0", "現在のクラスタ設定"),
                    ("status:page:users:0", "全ユーザー VM・ディスク使用状況"),
                    ("status:detail:gpu-01", "gpu-01"),
                ):
                    match = (
                        StatusRefreshButton.__discord_ui_compiled_template__.fullmatch(
                            custom_id
                        )
                    )
                    assert isinstance(match, re.Match)
                    base_btn = discord.ui.Button(
                        label="更新",
                        custom_id=custom_id,
                        style=discord.ButtonStyle.primary,
                    )
                    ix = _FakeInteraction(admin, client=restarted_bot)
                    rebuilt_btn = await StatusRefreshButton.from_custom_id(
                        _as_interaction(ix),
                        cast(discord.ui.Item[discord.ui.View], base_btn),
                        match,
                    )
                    await rebuilt_btn.callback(_as_interaction(ix))
                    assert ix.response.defer_calls == [(False, False)]
                    assert expected_text in _payload_text(ix.last_payload())

                sel_match = (
                    StatusRefreshSelect.__discord_ui_compiled_template__.fullmatch(
                        "status:select"
                    )
                )
                assert isinstance(sel_match, re.Match)
                base_sel = discord.ui.Select(
                    custom_id="status:select",
                    placeholder="詳細を見るノードを選択",
                    options=[discord.SelectOption(label="gpu-01", value="gpu-01")],
                )
                ix_sel = _FakeInteraction(admin, client=restarted_bot)
                rebuilt_sel = await StatusRefreshSelect.from_custom_id(
                    _as_interaction(ix_sel),
                    cast(discord.ui.Item[discord.ui.View], base_sel),
                    sel_match,
                )
                rebuilt_sel._refresh_state(  # type: ignore[arg-type]
                    _as_interaction(ix_sel), {"values": ["gpu-01"]}
                )
                await rebuilt_sel.callback(_as_interaction(ix_sel))
                assert ix_sel.response.defer_calls == [(False, False)]
                assert "gpu-01" in _payload_text(ix_sel.last_payload())
            finally:
                await restarted_bot.close()
        finally:
            runtime.close()


class TestDiscordBotBoundaries:
    async def test_register_command_permission_modal_prefill_and_dm_blocked_fallback(
        self,
    ):
        runtime, _, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            register_cmd = cast(Any, bot.tree.get_command("register"))
            assert register_cmd is not None

            # No role -> ephemeral error, modal not opened
            stranger = _FakeInteraction(_member(10, "stranger", user_role=False))
            await register_cmd.callback(_as_interaction(stranger))
            assert stranger.response.modals == []
            assert stranger.last_payload()["ephemeral"] is True
            assert "権限がありません" in _payload_text(stranger.last_payload())

            # Authorized user -> opens RegisterModal; DM block surfaces ephemeral warning
            alice = _member(11, "alice", user_role=True)
            notifier.dm_allowed["11"] = False
            ix_open = _FakeInteraction(alice)
            await register_cmd.callback(_as_interaction(ix_open))
            assert len(ix_open.response.modals) == 1
            modal = cast(RegisterModal, ix_open.response.modals[0])

            modal.username._value = "alice"  # type: ignore[attr-defined]
            modal.ssh_keys._value = (  # type: ignore[attr-defined]
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAAliceKey001 alice@pc"
            )
            modal.ts_email._value = "alice@example.com"  # type: ignore[attr-defined]
            ix_submit = _FakeInteraction(alice)
            await modal.on_submit(_as_interaction(ix_submit))
            assert ix_submit.response.defer_calls == [(True, True)]
            assert ix_submit.last_payload()["ephemeral"] is True
            assert "ダイレクトメッセージを受け取れる設定" in _payload_text(
                ix_submit.last_payload()
            )

            # 2nd /register pre-fills existing username & email
            ix_reopen = _FakeInteraction(alice)
            await register_cmd.callback(_as_interaction(ix_reopen))
            reopened = cast(RegisterModal, ix_reopen.response.modals[0])
            assert reopened.username.default == "alice"
            assert reopened.ts_email.default == "alice@example.com"
        finally:
            await bot.close()
            runtime.close()

    async def test_bot_ready_syncs_once_and_on_message_deletes_stray_status_posts(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, _, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            sync_calls: list[int | None] = []

            async def _fake_sync(
                *, guild: discord.abc.Snowflake | None = None
            ) -> list[Any]:
                sync_calls.append(guild.id if guild is not None else None)
                return []

            monkeypatch.setattr(bot.tree, "sync", _fake_sync)
            admin_ch = _FakeChannel(_ADMIN_CH_ID)
            monkeypatch.setattr(
                bot,
                "get_channel",
                lambda cid: admin_ch if cid == _ADMIN_CH_ID else None,
            )

            await bot.on_ready()
            assert isinstance(runtime.notifier, DiscordNotifier)
            assert len(bot.persistent_views) == 1
            assert sync_calls == [_GUILD_ID]
            assert len(admin_ch.sent) == 1

            # Reconnect does not duplicate sync or startup notification
            await bot.on_ready()
            assert sync_calls == [_GUILD_ID]
            assert len(admin_ch.sent) == 1

            human_in_status = _FakeMessage(
                id=1, channel=_FakeChannel(_STATUS_CH_ID), author=_member(11, "alice")
            )
            await bot.on_message(cast(discord.Message, human_in_status))
            assert human_in_status.deleted is True

            bot_in_status = _FakeMessage(
                id=2,
                channel=_FakeChannel(_STATUS_CH_ID),
                author=_FakeMember(id=1, name="ml-gate", bot=True),
            )
            await bot.on_message(cast(discord.Message, bot_in_status))
            assert bot_in_status.deleted is False

            human_in_general = _FakeMessage(
                id=3, channel=_FakeChannel(_GENERAL_CH_ID), author=_member(11, "alice")
            )
            await bot.on_message(cast(discord.Message, human_in_general))
            assert human_in_general.deleted is False

            # NotFound / Forbidden on delete do not raise
            for status_code, exc_cls in (
                (404, discord.NotFound),
                (403, discord.Forbidden),
            ):
                err_msg = _FakeMessage(
                    id=10 + status_code,
                    channel=_FakeChannel(_STATUS_CH_ID),
                    author=_member(11, "alice"),
                    raise_on_delete=exc_cls(
                        cast(Any, _FakeHttpResponse(status_code, "err")), "err"
                    ),
                )
                await bot.on_message(cast(discord.Message, err_msg))
        finally:
            await bot.close()
            runtime.close()

    async def test_bot_ready_syncs_readme_immediately_and_idempotently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        guide = tmp_path / "docs" / "discord-readme.md"
        guide.parent.mkdir(parents=True)
        guide.write_text("## Quick Guide\n\nUse `/request`.\n", encoding="utf-8")

        runtime, clock, _ = _make_runtime(
            extra_env={
                "MLGATE_DISCORD__CHANNEL_README": str(_README_CH_ID),
                "MLGATE_PATHS__GIT_REPO_DIR": str(tmp_path),
                "MLGATE_PATHS__USER_GUIDE_PATH": "docs/discord-readme.md",
            }
        )
        # Stale console-1 record in SQLite must NOT block real channel posting
        runtime.registry.upsert_status_message(
            StatusMessageRecord(
                channel_id="channel:readme",
                page_index=0,
                message_id="console-1",
                content_hash="stale",
                updated_at=clock.now(),
            )
        )
        admin_ch = _FakeChannel(_ADMIN_CH_ID)
        readme_ch = _FakeChannel(_README_CH_ID)
        # Non-bot message in #readme must be ignored and preserved
        human_note = _FakeMessage(
            id=999,
            channel=readme_ch,
            author=_member(11, "alice"),
            content="Pinned note",
        )
        readme_ch.messages.append(human_note)
        channels = {_ADMIN_CH_ID: admin_ch, _README_CH_ID: readme_ch}

        async def _fake_sync(
            *, guild: discord.abc.Snowflake | None = None
        ) -> list[Any]:
            _ = guild
            return []

        bot = MlgateDiscordBot(runtime)
        try:
            monkeypatch.setattr(bot.tree, "sync", _fake_sync)
            monkeypatch.setattr(bot, "get_channel", lambda cid: channels.get(cid))

            # 1st on_ready sees no bot message in #readme -> posts immediately
            await bot.on_ready()
            assert len(readme_ch.sent) == 1
            assert "Quick Guide" in str(readme_ch.sent[0]["content"])
            assert human_note.deleted is False

            # Reconnect does not repost
            await bot.on_ready()
            assert len(readme_ch.sent) == 1
        finally:
            await bot.close()

        # Fresh bot sees identical message in #readme -> no repost, no edit
        bot2 = MlgateDiscordBot(runtime)
        try:
            monkeypatch.setattr(bot2.tree, "sync", _fake_sync)
            monkeypatch.setattr(bot2, "get_channel", lambda cid: channels.get(cid))
            await bot2.on_ready()
            assert len(readme_ch.sent) == 1
            assert readme_ch.messages[-1].edits == []
        finally:
            await bot2.close()

        # Updated markdown -> edits existing message in place (preserving message ID)
        guide.write_text("## Quick Guide v2\n\nUpdated.\n", encoding="utf-8")
        bot3 = MlgateDiscordBot(runtime)
        try:
            monkeypatch.setattr(bot3.tree, "sync", _fake_sync)
            monkeypatch.setattr(bot3, "get_channel", lambda cid: channels.get(cid))
            await bot3.on_ready()
            assert len(readme_ch.sent) == 1
            assert len(readme_ch.messages[-1].edits) == 1
            assert "Quick Guide v2" in readme_ch.messages[-1].content
        finally:
            await bot3.close()

        # Manually deleted on Discord with unchanged markdown -> reposts immediately
        readme_ch.messages[-1].deleted = True
        bot4 = MlgateDiscordBot(runtime)
        try:
            monkeypatch.setattr(bot4.tree, "sync", _fake_sync)
            monkeypatch.setattr(bot4, "get_channel", lambda cid: channels.get(cid))
            await bot4.on_ready()
            assert len(readme_ch.sent) == 2
            assert "Quick Guide v2" in str(readme_ch.sent[-1]["content"])
            assert human_note.deleted is False
        finally:
            await bot4.close()
            runtime.close()

    async def test_bot_ready_handles_missing_readme_channel_or_file_gracefully(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Configured channel_readme, but file missing -> no post, no crash
        runtime_missing, _, _ = _make_runtime(
            extra_env={
                "MLGATE_DISCORD__CHANNEL_README": str(_README_CH_ID),
                "MLGATE_PATHS__GIT_REPO_DIR": str(tmp_path),
                "MLGATE_PATHS__USER_GUIDE_PATH": "docs/discord-readme.md",
            }
        )
        readme_ch = _FakeChannel(_README_CH_ID)
        bot = MlgateDiscordBot(runtime_missing)
        try:

            async def _fake_sync(
                *, guild: discord.abc.Snowflake | None = None
            ) -> list[Any]:
                _ = guild
                return []

            monkeypatch.setattr(bot.tree, "sync", _fake_sync)
            monkeypatch.setattr(
                bot,
                "get_channel",
                lambda cid: readme_ch if cid == _README_CH_ID else None,
            )
            await bot.on_ready()
            assert readme_ch.sent == []
            assert runtime_missing.registry.list_status_messages("channel:readme") == []
        finally:
            await bot.close()
            runtime_missing.close()

    async def test_app_command_error_handler_replies_ephemeral_when_unresponded(self):
        runtime, _, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            ix = _FakeInteraction(_member(11, "alice", user_role=True))
            await bot.tree.on_error(
                _as_interaction(ix),
                discord.app_commands.AppCommandError("boom"),
            )
            assert ix.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(ix.last_payload())
        finally:
            await bot.close()
            runtime.close()

    async def test_rename_command_and_autocomplete_boundaries(self):
        runtime, clock, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            rename_cmd = cast(Any, bot.tree.get_command("rename"))
            assert rename_cmd is not None

            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            bob_user = runtime.registry.create_user(
                discord_id="12",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=True,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-1",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now(),
                expires_at=clock.now(),
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-old",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=102,
                ip="192.168.249.11",
                flavor="4090-1",
                image="default",
                state="destroyed",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=None,
                started_at=None,
                expires_at=None,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="bob-1",
                user_id=bob_user.id,
                node=None,
                vmid=None,
                ip="192.168.249.12",
                flavor="4090-1",
                image="default",
                state="create_queued",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=clock.now(),
                started_at=None,
                expires_at=None,
                created_at=clock.now(),
            )

            alice_member = _member(11, "alice", user_role=True)
            bob_admin = _member(12, "bob", user_role=True, admin_role=True)

            # Autocomplete lists only caller's own live VMs (never destroyed, never others even for admin)
            vm_ac = rename_cmd._params["vm"].autocomplete
            assert vm_ac is not None
            alice_choices = await vm_ac(
                _as_interaction(_FakeInteraction(alice_member)), ""
            )
            assert [c.value for c in alice_choices] == ["alice-1"]
            bob_choices = await vm_ac(_as_interaction(_FakeInteraction(bob_admin)), "")
            assert [c.value for c in bob_choices] == ["bob-1"]

            # Owner renames successfully via slash command
            ix_ok = _FakeInteraction(alice_member)
            await rename_cmd.callback(_as_interaction(ix_ok), "alice-1", "exp2")
            assert ix_ok.last_payload()["ephemeral"] is True
            text = _payload_text(ix_ok.last_payload())
            assert "`alice-1`" in text and "`alice-exp2`" in text
            assert runtime.registry.get_vm_by_name("alice-exp2") is not None

            # Unauthorized user gets ephemeral error
            ix_denied = _FakeInteraction(bob_admin)
            await rename_cmd.callback(
                _as_interaction(ix_denied), "alice-exp2", "stolen"
            )
            assert ix_denied.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(ix_denied.last_payload())
        finally:
            await bot.close()
            runtime.close()

    async def test_restart_command_and_autocomplete_boundaries(self):
        runtime, clock, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            restart_cmd = cast(Any, bot.tree.get_command("restart"))
            assert restart_cmd is not None

            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            bob_user = runtime.registry.create_user(
                discord_id="12",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=True,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-run",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now(),
                expires_at=clock.now(),
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-stop",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=102,
                ip="192.168.249.11",
                flavor="4090-1",
                image="default",
                state="stopped",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=None,
                started_at=None,
                expires_at=None,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="bob-run",
                user_id=bob_user.id,
                node="gpu-01",
                vmid=103,
                ip="192.168.249.12",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-1",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now(),
                expires_at=clock.now(),
                created_at=clock.now(),
            )

            alice_member = _member(11, "alice", user_role=True)
            bob_admin = _member(12, "bob", user_role=True, admin_role=True)

            # Autocomplete lists running VMs only (own for user, all for admin) as plain IDs
            vm_ac = restart_cmd._params["vm"].autocomplete
            assert vm_ac is not None
            alice_choices = await vm_ac(
                _as_interaction(_FakeInteraction(alice_member)), ""
            )
            assert [(c.name, c.value) for c in alice_choices] == [
                ("alice-run", "alice-run")
            ]
            admin_choices = await vm_ac(
                _as_interaction(_FakeInteraction(bob_admin)), ""
            )
            assert [(c.name, c.value) for c in admin_choices] == [
                ("alice-run", "alice-run"),
                ("bob-run", "bob-run"),
            ]

            # Owner restarts running VM via slash command
            ix_ok = _FakeInteraction(alice_member)
            await restart_cmd.callback(_as_interaction(ix_ok), "alice-run")
            assert ix_ok.last_payload()["ephemeral"] is True
            text = _payload_text(ix_ok.last_payload())
            assert "`alice-run`" in text and "再起動" in text

            # Non-admin restarting another user's VM gets ephemeral error
            ix_denied = _FakeInteraction(alice_member)
            await restart_cmd.callback(_as_interaction(ix_denied), "bob-run")
            assert ix_denied.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(ix_denied.last_payload())
        finally:
            await bot.close()
            runtime.close()


class TestUserCommandErrorAlerts:
    async def test_slash_command_errors_notify_alerts_for_non_admin_only(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, clock, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            runtime.registry.create_user(
                discord_id="12",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=True,
                created_at=clock.now(),
            )
            alice = _member(11, "alice", user_role=True, admin_role=False)
            bob_admin = _member(12, "bob", user_role=True, admin_role=True)
            request_cmd = cast(Any, bot.tree.get_command("request"))
            assert request_cmd is not None

            # 1. Domain error (ValidationError) by regular user -> alert with warning icon
            ix_domain = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="unknown-flavor", duration=None),
            )
            await request_cmd.callback(_as_interaction(ix_domain), "unknown-flavor")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 1
            assert alerts[0].message.suppress_mentions is True
            assert alerts[0].message.content.startswith("⚠️")
            assert "`/request`" in alerts[0].message.content
            assert "`@alice`" in alerts[0].message.content
            assert "ValidationError" in alerts[0].message.content
            assert "flavor=unknown-flavor" in alerts[0].message.content

            # 2. Admin triggering the same error -> no alert
            ix_admin = _FakeInteraction(
                bob_admin,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="unknown-flavor"),
            )
            await request_cmd.callback(_as_interaction(ix_admin), "unknown-flavor")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 1

            # 3. ExternalServiceError by regular user -> alert with system icon
            async def _fail_external(*args: Any, **kwargs: Any) -> Any:
                raise ExternalServiceError("Proxmox API 500")

            monkeypatch.setattr(runtime.hypervisor, "create_vm", _fail_external)
            ix_ext = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="4090-1", image="default"),
            )
            await request_cmd.callback(_as_interaction(ix_ext), "4090-1")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 2
            assert alerts[-1].message.content.startswith("🚨")
            assert "ExternalServiceError" in alerts[-1].message.content
            assert "Proxmox API 500" in alerts[-1].message.content
            assert "flavor=4090-1" in alerts[-1].message.content

            # 4. Unexpected RuntimeError by regular user -> alert with system icon
            async def _fail_runtime(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("unexpected boom")

            monkeypatch.setattr(runtime.hypervisor, "create_vm", _fail_runtime)
            ix_unexp = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="4090-1"),
            )
            await request_cmd.callback(_as_interaction(ix_unexp), "4090-1")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 3
            assert alerts[-1].message.content.startswith("🚨")
            assert "RuntimeError" in alerts[-1].message.content
            assert "unexpected boom" in alerts[-1].message.content

            # 5. Unexpected RuntimeError by admin -> still no alert
            ix_admin_unexp = _FakeInteraction(
                bob_admin,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="4090-1"),
            )
            await request_cmd.callback(_as_interaction(ix_admin_unexp), "4090-1")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 3
        finally:
            await bot.close()
            runtime.close()

    async def test_sensitive_arguments_are_redacted_in_key_add_and_register_modal(self):
        runtime, _, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            # Unregistered user invoking /key add raises PermissionDeniedError; key arg must be redacted
            alice = _member(11, "alice", user_role=True)
            key_group = cast(Any, bot.tree.get_command("key"))
            key_add_cmd = key_group.get_command("add")
            secret_like_key = "ssh-ed25519 AAAAC3SecretKeyBody12345 alice@pc"

            ix_key = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="key add"),
                namespace=SimpleNamespace(key=secret_like_key),
            )
            await key_add_cmd.callback(_as_interaction(ix_key), secret_like_key)
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 1
            assert "`/key add`" in alerts[0].message.content
            assert "key=<redacted>" in alerts[0].message.content
            assert secret_like_key not in alerts[0].message.content

            # RegisterModal failure redacts ssh_keys
            charlie = _member(13, "charlie", user_role=True)
            modal = RegisterModal(runtime)
            modal.username._value = "INVALID_UPPER"  # type: ignore[attr-defined]
            modal.ssh_keys._value = "ssh-ed25519 AAAAC3SecretMaterial charlie@pc"  # type: ignore[attr-defined]
            modal.ts_email._value = "charlie@example.com"  # type: ignore[attr-defined]
            ix_modal = _FakeInteraction(charlie)
            await modal.on_submit(_as_interaction(ix_modal))
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 2
            assert "`/register`" in alerts[-1].message.content
            assert "ssh_keys=<redacted>" in alerts[-1].message.content
            assert "AAAAC3SecretMaterial" not in alerts[-1].message.content

            # Role-less user rejected on /register -> also notified
            register_cmd = cast(Any, bot.tree.get_command("register"))
            stranger = _FakeInteraction(
                _member(10, "stranger", user_role=False, admin_role=False)
            )
            await register_cmd.callback(_as_interaction(stranger))
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 3
            assert "PermissionDeniedError" in alerts[-1].message.content
        finally:
            await bot.close()
            runtime.close()

    async def test_destroy_confirm_board_and_tree_on_error_notify_alerts(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, clock, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-1",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now(),
                expires_at=clock.now(),
                created_at=clock.now(),
            )
            alice = _member(11, "alice", user_role=True)
            bob_admin = _member(12, "bob", user_role=True, admin_role=True)
            destroy_cmd = cast(Any, bot.tree.get_command("destroy"))

            # Pre-confirm error on /destroy
            ix_missing = _FakeInteraction(alice)
            await destroy_cmd.callback(_as_interaction(ix_missing), "alice-missing")
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 1
            assert "`/destroy`" in alerts[-1].message.content
            assert "NotFoundError" in alerts[-1].message.content

            # ConfirmView execution failure on /destroy
            async def _fail_destroy(*args: Any, **kwargs: Any) -> Any:
                raise ExternalServiceError("proxmox destroy timeout")

            monkeypatch.setattr(runtime.hypervisor, "destroy_vm", _fail_destroy)
            ix_prompt = _FakeInteraction(alice)
            await destroy_cmd.callback(_as_interaction(ix_prompt), "alice-1")
            confirm_view = cast(ConfirmView, ix_prompt.last_payload()["view"])
            confirm_btn = next(
                b
                for b in confirm_view.children
                if isinstance(b, discord.ui.Button)
                and b.style == discord.ButtonStyle.danger
            )
            ix_confirm = _FakeInteraction(alice)
            await confirm_btn.callback(_as_interaction(ix_confirm))
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 2
            assert alerts[-1].message.content.startswith("🚨")
            assert "`/destroy`" in alerts[-1].message.content
            assert "proxmox destroy timeout" in alerts[-1].message.content

            # Status board button failure by regular user
            board_view = StatusBoardView(runtime)
            mine_btn = next(
                b
                for b in board_view.children
                if isinstance(b, discord.ui.Button) and b.custom_id == "board:mine"
            )
            ix_board = _FakeInteraction(_member(10, "stranger", user_role=False))
            await mine_btn.callback(_as_interaction(ix_board))
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 3
            assert "PermissionDeniedError" in alerts[-1].message.content

            # CommandTree.on_error unwraps CommandInvokeError for regular user only
            cmd_obj = cast(
                discord.app_commands.Command[Any, Any, Any],
                bot.tree.get_command("status"),
            )
            wrapped = discord.app_commands.CommandInvokeError(
                cmd_obj, ValueError("inner failure")
            )
            ix_err_user = _FakeInteraction(
                alice, command=SimpleNamespace(qualified_name="status")
            )
            await bot.tree.on_error(_as_interaction(ix_err_user), wrapped)
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 4
            assert alerts[-1].message.content.startswith("🚨")
            assert "`/status`" in alerts[-1].message.content
            assert "ValueError" in alerts[-1].message.content
            assert "inner failure" in alerts[-1].message.content

            # Admin on_error does not alert
            ix_err_admin = _FakeInteraction(
                bob_admin, command=SimpleNamespace(qualified_name="status")
            )
            await bot.tree.on_error(_as_interaction(ix_err_admin), wrapped)
            alerts = [
                n
                for n in notifier.sent
                if n.destination == "channel:alerts" and n.kind == "user_command_error"
            ]
            assert len(alerts) == 4
        finally:
            await bot.close()
            runtime.close()

    async def test_alert_delivery_failure_does_not_break_ephemeral_reply(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, clock, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )

            called = 0

            async def _broken_send(*args: Any, **kwargs: Any) -> Any:
                nonlocal called
                called += 1
                raise RuntimeError("discord channel unreachable")

            monkeypatch.setattr(notifier, "send", _broken_send)
            request_cmd = cast(Any, bot.tree.get_command("request"))
            ix = _FakeInteraction(_member(11, "alice", user_role=True))
            await request_cmd.callback(_as_interaction(ix), "unknown-flavor")
            assert called == 1
            assert ix.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(ix.last_payload())
        finally:
            await bot.close()
            runtime.close()


class TestTailscaleInviteGuardDiscord:
    async def test_pending_invite_blocks_commands_and_board_with_single_alert(self):
        runtime, clock, notifier = _make_runtime()
        ts = cast(FakeTailscaleClient, runtime.tailscale)
        ts.strict_membership = True
        bot = MlgateDiscordBot(runtime)
        try:
            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-1",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now(),
                expires_at=clock.now(),
                created_at=clock.now(),
            )
            alice = _member(11, "alice", user_role=True, admin_role=False)

            request_cmd = cast(Any, bot.tree.get_command("request"))
            key_group = cast(Any, bot.tree.get_command("key"))
            key_list_cmd = key_group.get_command("list")
            status_cmd = cast(Any, bot.tree.get_command("status"))
            destroy_cmd = cast(Any, bot.tree.get_command("destroy"))
            register_cmd = cast(Any, bot.tree.get_command("register"))

            # /request -> blocked with ephemeral invite guidance + single alert (no duplicate)
            ix_req = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor="4090-1"),
            )
            await request_cmd.callback(_as_interaction(ix_req), "4090-1")
            assert ix_req.last_payload()["ephemeral"] is True
            req_text = _payload_text(ix_req.last_payload())
            assert "❌" in req_text
            assert "Tailscale" in req_text
            assert "alice@example.com" in req_text
            assert "/register" in req_text
            all_alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(all_alerts) == 1
            assert all_alerts[0].kind == "tailscale_invite_pending"
            assert "`/request`" in all_alerts[0].message.content
            assert "`alice@example.com`" in all_alerts[0].message.content

            # /key list -> blocked + single alert
            notifier.sent.clear()
            ix_key = _FakeInteraction(
                alice, command=SimpleNamespace(qualified_name="key list")
            )
            await key_list_cmd.callback(_as_interaction(ix_key))
            assert "Tailscale" in _payload_text(ix_key.last_payload())
            all_alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(all_alerts) == 1
            assert all_alerts[0].kind == "tailscale_invite_pending"

            # /status -> blocked + single alert
            notifier.sent.clear()
            ix_status = _FakeInteraction(
                alice, command=SimpleNamespace(qualified_name="status")
            )
            await status_cmd.callback(_as_interaction(ix_status))
            assert "Tailscale" in _payload_text(ix_status.last_payload())
            all_alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(all_alerts) == 1
            assert all_alerts[0].kind == "tailscale_invite_pending"

            # /destroy -> blocked before confirm prompt + single alert
            notifier.sent.clear()
            ix_destroy = _FakeInteraction(
                alice, command=SimpleNamespace(qualified_name="destroy")
            )
            await destroy_cmd.callback(_as_interaction(ix_destroy), "alice-1")
            assert "Tailscale" in _payload_text(ix_destroy.last_payload())
            all_alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(all_alerts) == 1
            assert all_alerts[0].kind == "tailscale_invite_pending"

            # #status board [自分の VM] button -> blocked + single alert
            notifier.sent.clear()
            board_view = StatusBoardView(runtime)
            mine_btn = next(
                c
                for c in board_view.children
                if isinstance(c, discord.ui.Button) and c.custom_id == "board:mine"
            )
            ix_board = _FakeInteraction(alice)
            await mine_btn.callback(_as_interaction(ix_board))
            assert "Tailscale" in _payload_text(ix_board.last_payload())
            all_alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(all_alerts) == 1
            assert all_alerts[0].kind == "tailscale_invite_pending"

            # /register -> still opens modal (not blocked)
            notifier.sent.clear()
            ix_reg = _FakeInteraction(alice)
            await register_cmd.callback(_as_interaction(ix_reg))
            assert len(ix_reg.response.modals) == 1
            assert [n for n in notifier.sent if n.destination == "channel:alerts"] == []

            # Once alice joins Tailnet, /key list succeeds
            ts.existing_members.add("alice@example.com")
            ix_ok = _FakeInteraction(
                alice, command=SimpleNamespace(qualified_name="key list")
            )
            await key_list_cmd.callback(_as_interaction(ix_ok))
            assert "❌" not in _payload_text(ix_ok.last_payload())
        finally:
            await bot.close()
            runtime.close()

    async def test_tailscale_api_failure_during_member_check_sends_system_error_alert(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, clock, notifier = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )

            async def _ts_down(email: str) -> bool:
                _ = email
                raise ExternalServiceError("Tailscale users API returned 503")

            monkeypatch.setattr(runtime.tailscale, "is_member", _ts_down)
            key_group = cast(Any, bot.tree.get_command("key"))
            key_list_cmd = key_group.get_command("list")
            ix = _FakeInteraction(
                _member(11, "alice", user_role=True),
                command=SimpleNamespace(qualified_name="key list"),
            )
            await key_list_cmd.callback(_as_interaction(ix))
            assert "❌" in _payload_text(ix.last_payload())
            alerts = [n for n in notifier.sent if n.destination == "channel:alerts"]
            assert len(alerts) == 1
            assert alerts[0].kind == "user_command_error"
            assert alerts[0].message.content.startswith("🚨")
            assert "ExternalServiceError" in alerts[0].message.content
        finally:
            await bot.close()
            runtime.close()


class TestFlavorVramAndUserConfigViewDiscord:
    async def test_request_and_start_flavor_autocomplete_return_flavor_name_only(self):
        runtime, clock, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            runtime.registry.create_vm(
                name="alice-1",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="stopped",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=None,
                started_at=None,
                expires_at=None,
                created_at=clock.now(),
            )
            alice = _member(11, "alice", user_role=True)

            request_cmd = cast(Any, bot.tree.get_command("request"))
            req_ac = request_cmd._params["flavor"].autocomplete
            assert req_ac is not None
            req_choices = await req_ac(_as_interaction(_FakeInteraction(alice)), "")
            assert [(c.name, c.value) for c in req_choices] == [
                ("3090-1", "3090-1"),
                ("4090-1", "4090-1"),
                ("4090-2", "4090-2"),
                ("radeon-set", "radeon-set"),
            ]

            # Filtering matches flavor names only (not parenthesized descriptions)
            name_filtered = await req_ac(
                _as_interaction(_FakeInteraction(alice)), "4090"
            )
            assert [(c.name, c.value) for c in name_filtered] == [
                ("4090-1", "4090-1"),
                ("4090-2", "4090-2"),
            ]
            vram_filtered = await req_ac(
                _as_interaction(_FakeInteraction(alice)), "80GB"
            )
            assert vram_filtered == []

            # Passing the autocompleted display name directly to /request succeeds
            selected_name = next(c.name for c in req_choices if c.value == "4090-1")
            ix_req = _FakeInteraction(
                alice,
                command=SimpleNamespace(qualified_name="request"),
                namespace=SimpleNamespace(flavor=selected_name),
            )
            await request_cmd.callback(_as_interaction(ix_req), selected_name)
            assert "❌" not in _payload_text(ix_req.last_payload())
            created = [
                vm
                for vm in runtime.registry.list_vms(user_id=alice_user.id)
                if vm.name != "alice-1"
            ]
            assert len(created) == 1
            assert created[0].flavor == "4090-1"

            start_cmd = cast(Any, bot.tree.get_command("start"))
            start_ac = start_cmd._params["flavor"].autocomplete
            assert start_ac is not None
            ix_start = _FakeInteraction(alice, namespace=SimpleNamespace(vm="alice-1"))
            start_choices = await start_ac(_as_interaction(ix_start), "")
            assert [(c.name, c.value) for c in start_choices] == [
                ("4090-1", "4090-1"),
                ("4090-2", "4090-2"),
            ]
        finally:
            await bot.close()
            runtime.close()

    async def test_status_config_command_autocomplete_and_persistent_board_button(self):
        runtime, clock, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            now = clock.now()
            admin_user = runtime.registry.create_user(
                discord_id="12",
                username="admin",
                uid=20001,
                ts_email="admin@example.com",
                is_admin=True,
                created_at=now,
            )
            runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=now,
            )
            runtime.registry.set_setting(
                key="vm.max_per_user",
                scope="*",
                value="9",
                updated_by=admin_user.id,
                updated_at=now,
            )
            alice = _member(11, "alice", user_role=True, admin_role=False)

            status_cmd = cast(Any, bot.tree.get_command("status"))
            target_ac = status_cmd._params["target"].autocomplete
            assert target_ac is not None
            ac_choices = await target_ac(_as_interaction(_FakeInteraction(alice)), "")
            assert "config" in [c.value for c in ac_choices]

            # Regular user invokes /status config
            ix_cmd = _FakeInteraction(alice)
            await status_cmd.callback(_as_interaction(ix_cmd), "config")
            assert ix_cmd.last_payload()["ephemeral"] is True
            cmd_text = _payload_text(ix_cmd.last_payload())
            assert "現在のクラスタ設定" in cmd_text
            assert "vm.max_per_user" in cmd_text
            assert "`9`" in cmd_text

            # Persistent board view (as registered on bot restart with message=None) has board:config button
            persistent_view = StatusBoardView(runtime)
            assert persistent_view.is_persistent() is True
            cfg_btn = next(
                b
                for b in persistent_view.children
                if isinstance(b, discord.ui.Button) and b.custom_id == "board:config"
            )
            ix_btn = _FakeInteraction(alice)
            await cfg_btn.callback(_as_interaction(ix_btn))
            assert ix_btn.response.defer_calls == [(True, True)]
            assert ix_btn.last_payload()["ephemeral"] is True
            assert "`9`" in _payload_text(ix_btn.last_payload())

            # Role-less user is rejected on board:config button
            stranger = _FakeInteraction(_member(10, "stranger", user_role=False))
            await cfg_btn.callback(_as_interaction(stranger))
            assert stranger.last_payload()["ephemeral"] is True
            assert "❌" in _payload_text(stranger.last_payload())
        finally:
            await bot.close()
            runtime.close()


class TestAutocompletePlainIdValues:
    async def test_all_slash_command_autocompletes_return_plain_id_values(self):
        runtime, clock, _ = _make_runtime()
        bot = MlgateDiscordBot(runtime)
        try:
            now = clock.now()
            alice_user = runtime.registry.create_user(
                discord_id="11",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=now,
            )
            pending_user = runtime.registry.create_user(
                discord_id="13",
                username="charlie",
                uid=20002,
                ts_email="charlie@example.com",
                is_admin=False,
                created_at=now,
            )
            runtime.registry.schedule_user_deletion(pending_user.id, now)
            runtime.registry.add_ssh_key(
                user_id=alice_user.id,
                key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest alice@laptop",
                comment="alice@laptop",
                fingerprint="SHA256:abc123fingerprint",
                added_at=now,
            )
            runtime.registry.create_vm(
                name="alice-run",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=101,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=now,
                expires_at=now,
                created_at=now,
            )
            runtime.registry.create_vm(
                name="alice-stop",
                user_id=alice_user.id,
                node="gpu-01",
                vmid=102,
                ip="192.168.249.11",
                flavor="4090-1",
                image="default",
                state="stopped",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=None,
                started_at=None,
                expires_at=None,
                created_at=now,
            )

            alice = _member(11, "alice", user_role=True, admin_role=False)
            admin = _member(12, "admin", user_role=True, admin_role=True)

            # VM autocomplete (/shutdown, /start, /rename)
            shutdown_ac = (
                cast(Any, bot.tree.get_command("shutdown"))._params["vm"].autocomplete
            )
            shutdown_choices = await shutdown_ac(
                _as_interaction(_FakeInteraction(alice)), ""
            )
            assert [(c.name, c.value) for c in shutdown_choices] == [
                ("alice-run", "alice-run")
            ]

            start_vm_ac = (
                cast(Any, bot.tree.get_command("start"))._params["vm"].autocomplete
            )
            start_vm_choices = await start_vm_ac(
                _as_interaction(_FakeInteraction(alice)), ""
            )
            assert [(c.name, c.value) for c in start_vm_choices] == [
                ("alice-stop", "alice-stop")
            ]

            # /status target autocomplete
            status_ac = (
                cast(Any, bot.tree.get_command("status"))._params["target"].autocomplete
            )
            user_status_choices = await status_ac(
                _as_interaction(_FakeInteraction(alice)), ""
            )
            assert [(c.name, c.value) for c in user_status_choices] == [
                ("mine", "mine"),
                ("config", "config"),
                ("gpu-01", "gpu-01"),
            ]
            admin_status_choices = await status_ac(
                _as_interaction(_FakeInteraction(admin)), ""
            )
            assert [(c.name, c.value) for c in admin_status_choices] == [
                ("mine", "mine"),
                ("config", "config"),
                ("users", "users"),
                ("gpu-01", "gpu-01"),
            ]

            # /key remove autocomplete
            key_group = cast(Any, bot.tree.get_command("key"))
            key_rm_ac = (
                key_group.get_command("remove")
                ._params["fingerprint_or_id"]
                .autocomplete
            )
            key_choices = await key_rm_ac(_as_interaction(_FakeInteraction(alice)), "")
            assert [(c.name, c.value) for c in key_choices] == [
                ("SHA256:abc123fingerprint", "SHA256:abc123fingerprint")
            ]

            # /maintenance node autocomplete
            maint_ac = (
                cast(Any, bot.tree.get_command("maintenance"))
                ._params["node"]
                .autocomplete
            )
            maint_choices = await maint_ac(_as_interaction(_FakeInteraction(admin)), "")
            assert [(c.name, c.value) for c in maint_choices] == [("gpu-01", "gpu-01")]

            # /config list|set|reset key and scope autocompletes
            cfg_group = cast(Any, bot.tree.get_command("config"))
            cfg_set_key_ac = cfg_group.get_command("set")._params["key"].autocomplete
            cfg_set_keys = await cfg_set_key_ac(
                _as_interaction(_FakeInteraction(admin)), "vm.max_per_user"
            )
            assert [(c.name, c.value) for c in cfg_set_keys] == [
                ("vm.max_per_user", "vm.max_per_user")
            ]

            cfg_list_scope_ac = (
                cfg_group.get_command("list")._params["scope"].autocomplete
            )
            cfg_scopes = await cfg_list_scope_ac(
                _as_interaction(_FakeInteraction(admin)), ""
            )
            assert cfg_scopes[0].name == "*" and cfg_scopes[0].value == "*"
            assert all(c.name == c.value for c in cfg_scopes)

            # /delete and /restore user autocompletes
            delete_ac = (
                cast(Any, bot.tree.get_command("delete"))._params["user"].autocomplete
            )
            delete_choices = await delete_ac(
                _as_interaction(_FakeInteraction(admin)), ""
            )
            assert [(c.name, c.value) for c in delete_choices] == [("alice", "alice")]

            restore_ac = (
                cast(Any, bot.tree.get_command("restore"))._params["user"].autocomplete
            )
            restore_choices = await restore_ac(
                _as_interaction(_FakeInteraction(admin)), ""
            )
            assert [(c.name, c.value) for c in restore_choices] == [
                ("charlie", "charlie")
            ]
        finally:
            await bot.close()
            runtime.close()


class TestDiscordNodeReboot:
    async def test_reboot_command_admin_only_confirm_flow_and_autocomplete(self):
        runtime, _, notifier = _make_runtime()
        hv = runtime.hypervisor
        assert isinstance(hv, FakeHypervisor)
        runtime.registry.upsert_node(make_node(name="gpu-retiring", state="retiring"))
        runtime.registry.upsert_node(
            make_node(name="gpu-pending", state="pending_install")
        )
        runtime.registry.upsert_node(make_node(name="gpu-retired", state="retired"))
        alice_user = runtime.registry.create_user(
            discord_id="11",
            username="alice",
            uid=20001,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=runtime.clock.now(),
        )
        runtime.registry.create_vm(
            name="alice-1",
            user_id=alice_user.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.251.10",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=runtime.clock.now(),
            expires_at=runtime.clock.now() + timedelta(hours=1),
            created_at=runtime.clock.now(),
        )

        bot = MlgateDiscordBot(runtime)
        try:
            reboot_cmd = cast(Any, bot.tree.get_command("reboot"))
            assert reboot_cmd is not None

            alice = _member(11, "alice", user_role=True, admin_role=False)
            admin = _member(99, "admin", user_role=True, admin_role=True)

            # Autocomplete: non-admin sees nothing, admin sees active/retiring only
            reboot_ac = reboot_cmd._params["node"].autocomplete
            assert await reboot_ac(_as_interaction(_FakeInteraction(alice)), "") == []
            admin_choices = await reboot_ac(
                _as_interaction(_FakeInteraction(admin)), ""
            )
            assert [(c.name, c.value) for c in admin_choices] == [
                ("gpu-01", "gpu-01"),
                ("gpu-retiring", "gpu-retiring"),
            ]

            # Non-admin invocation rejected immediately without ConfirmView + alert sent
            ix_denied = _FakeInteraction(alice)
            await reboot_cmd.callback(_as_interaction(ix_denied), "gpu-01")
            assert ix_denied.last_payload()["ephemeral"] is True
            assert ix_denied.last_payload().get("view") is None
            assert "管理者" in _payload_text(ix_denied.last_payload())
            assert [c for c in hv.calls if c[0] == "reboot_node"] == []
            assert any(
                n.destination == "channel:alerts"
                and n.kind == "user_command_error"
                and "/reboot" in n.message.content
                for n in notifier.sent
            )

            # Non-rebootable node state rejected before ConfirmView
            ix_bad_state = _FakeInteraction(admin)
            await reboot_cmd.callback(_as_interaction(ix_bad_state), "gpu-pending")
            assert ix_bad_state.last_payload().get("view") is None
            assert "再起動できません" in _payload_text(ix_bad_state.last_payload())

            # Admin invocation opens 60s ConfirmView listing running VM; cancel does not reboot
            ix_prompt = _FakeInteraction(admin)
            await reboot_cmd.callback(_as_interaction(ix_prompt), "gpu-01")
            prompt_payload = ix_prompt.last_payload()
            assert prompt_payload["ephemeral"] is True
            assert "alice-1" in _payload_text(prompt_payload)
            view_cancel = cast(ConfirmView, prompt_payload["view"])
            assert isinstance(view_cancel, ConfirmView)

            cancel_btn = next(
                c
                for c in view_cancel.children
                if isinstance(c, discord.ui.Button)
                and c.custom_id == "cancel:reboot:gpu-01"
            )
            ix_cancel = _FakeInteraction(admin)
            await cancel_btn.callback(_as_interaction(ix_cancel))
            assert "キャンセル" in _payload_text(ix_cancel.last_payload())
            assert [c for c in hv.calls if c[0] == "reboot_node"] == []

            # Admin confirm executes reboot_node and edits message with reply
            ix_prompt2 = _FakeInteraction(admin)
            await reboot_cmd.callback(_as_interaction(ix_prompt2), "gpu-01")
            view_ok = cast(ConfirmView, ix_prompt2.last_payload()["view"])
            confirm_btn = next(
                c
                for c in view_ok.children
                if isinstance(c, discord.ui.Button)
                and c.custom_id == "confirm:reboot:gpu-01"
            )
            ix_confirm = _FakeInteraction(admin)
            await confirm_btn.callback(_as_interaction(ix_confirm))
            assert [c for c in hv.calls if c[0] == "reboot_node"] == [
                ("reboot_node", "gpu-01", {})
            ]
            assert "gpu-01" in _payload_text(ix_confirm.last_payload())
        finally:
            await bot.close()
            runtime.close()

    async def test_discord_request_start_and_change_custom_resources_and_autocomplete(
        self,
    ):
        runtime, _clock, _notifier = _make_runtime()
        hv = cast(FakeHypervisor, runtime.hypervisor)
        from mlgate_core.machines import parse_machines_data

        cfg = parse_machines_data(
            {
                "gpu_types": {"rtx4090": {"vendor": "nvidia", "vram_gb": 24}},
                "flavors": {
                    "4090-1": {
                        "gpus": {"rtx4090": 1},
                        "vcpus": 16,
                        "ram_gb": 32,
                        "disk_gb": 100,
                    },
                    "cpu-4": {
                        "gpus": {},
                        "vcpus": 4,
                        "ram_gb": 8,
                        "disk_gb": 100,
                    },
                },
                "nodes": {
                    "gpu-01": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx4090": 2},
                    }
                },
            }
        )
        seed_machines_config(runtime.registry, cfg)
        runtime.registry.upsert_node(
            make_node("gpu-01", ip="192.168.250.21", gpus={"rtx4090": 2})
        )
        runtime.registry.create_user(
            discord_id="11",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=runtime.clock.now(),
        )
        alice = _member(11, "alice", user_role=True, admin_role=False)

        bot = MlgateDiscordBot(runtime)
        try:
            req_cmd = cast(Any, bot.tree.get_command("request"))
            change_cmd = cast(Any, bot.tree.get_command("change"))
            assert req_cmd is not None and change_cmd is not None

            ix_req = _FakeInteraction(alice)
            await req_cmd.callback(
                _as_interaction(ix_req),
                "4090-1",
                None,
                "default",
                "exp",
                8,
                16,
            )
            assert "alice-exp" in _payload_text(ix_req.last_payload())
            assert "8c/16GB" in _payload_text(ix_req.last_payload())

            # /change autocomplete returns Alice's live VM and compatible flavors
            vm_ac = change_cmd._params["vm"].autocomplete
            vm_choices = await vm_ac(_as_interaction(_FakeInteraction(alice)), "")
            assert [c.value for c in vm_choices] == ["alice-exp"]

            fl_ac = change_cmd._params["flavor"].autocomplete
            fl_choices = await fl_ac(
                _as_interaction(
                    _FakeInteraction(alice, namespace=SimpleNamespace(vm="alice-exp"))
                ),
                "",
            )
            assert sorted(c.value for c in fl_choices) == ["4090-1", "cpu-4"]

            # Execute /change to switch to CPU-only with custom vcpus/ram_gb
            ix_chg = _FakeInteraction(alice)
            await change_cmd.callback(
                _as_interaction(ix_chg), "alice-exp", "cpu-4", 12, 20
            )
            assert "cpu-4 (12c/20GB)" in _payload_text(ix_chg.last_payload())
            last_start = [c for c in hv.calls if c[0] == "start_vm"][-1]
            assert last_start[2]["vcpus"] == 12 and last_start[2]["ram_gb"] == 20
            assert last_start[2]["assigned_gpus"] == []
        finally:
            await bot.close()
            runtime.close()


class TestDiscordTargetNodeAndCpuAutocomplete:
    async def test_discord_request_node_option_and_cpu_labeled_node_autocompletes(self):
        from dataclasses import replace

        from mlgate_core.machines import parse_machines_data

        runtime, _clock, _notifier = _make_runtime()
        cfg = parse_machines_data(
            {
                "gpu_types": {
                    "rtx-4060": {"vendor": "nvidia", "vram_gb": 8},
                    "rtx-5070ti": {"vendor": "nvidia", "vram_gb": 16},
                },
                "flavors": {
                    "4060-1": {
                        "gpus": {"rtx-4060": 1},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                    "5070ti-1": {
                        "gpus": {"rtx-5070ti": 1},
                        "vcpus": 8,
                        "ram_gb": 16,
                        "disk_gb": 100,
                    },
                    "cpu-4": {
                        "gpus": {},
                        "vcpus": 4,
                        "ram_gb": 8,
                        "disk_gb": 100,
                    },
                },
                "nodes": {
                    "pve-4060-a": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                    "pve-5070ti": {
                        "ip": "192.168.250.22",
                        "mac": "aa:bb:cc:dd:ee:02",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-5070ti": 1},
                    },
                    "pve-maint": {
                        "ip": "192.168.250.23",
                        "mac": "aa:bb:cc:dd:ee:03",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx-4060": 1},
                    },
                },
            }
        )
        seed_machines_config(runtime.registry, cfg)
        runtime.registry.update_node_state("gpu-01", "retired")
        n4060 = make_node(
            "pve-4060-a",
            ip="192.168.250.21",
            gpus={"rtx-4060": 1},
            cpu_cores=8,
            ram_gb=20,
        )
        n5070 = make_node(
            "pve-5070ti",
            ip="192.168.250.22",
            gpus={"rtx-5070ti": 1},
            cpu_cores=16,
            ram_gb=48,
        )
        nmaint = make_node(
            "pve-maint",
            ip="192.168.250.23",
            gpus={"rtx-4060": 1},
            cpu_cores=16,
            ram_gb=48,
            maintenance=True,
        )
        assert n4060.inventory is not None and n5070.inventory is not None
        runtime.registry.upsert_node(
            replace(
                n4060,
                inventory=replace(
                    n4060.inventory,
                    cpu_model="Intel(R) Xeon(R) CPU E5-2680 v4 @ 2.40GHz",
                ),
            )
        )
        runtime.registry.upsert_node(
            replace(
                n5070,
                inventory=replace(
                    n5070.inventory,
                    cpu_model="AMD Ryzen 7 8700G w/ Radeon 780M Graphics",
                ),
            )
        )
        runtime.registry.upsert_node(nmaint)
        runtime.registry.set_setting(
            key="vm.max_vcpus",
            scope="node:pve-4060-a",
            value="6",
            updated_by=None,
            updated_at=runtime.clock.now(),
        )
        alice_user = runtime.registry.create_user(
            discord_id="11",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=runtime.clock.now(),
        )
        alice = _member(11, "alice", user_role=True, admin_role=False)
        admin = _member(12, "admin", user_role=True, admin_role=True)

        bot = MlgateDiscordBot(runtime)
        try:
            req_cmd = cast(Any, bot.tree.get_command("request"))
            node_ac = req_cmd._params["node"].autocomplete
            assert node_ac is not None

            # CPU-only flavor lists active non-maintenance nodes with CPU display labels and node-name values
            all_choices = await node_ac(
                _as_interaction(
                    _FakeInteraction(alice, namespace=SimpleNamespace(flavor="cpu-4"))
                ),
                "",
            )
            assert [(c.name, c.value) for c in all_choices] == [
                ("pve-4060-a (Xeon E5-2680 v4)", "pve-4060-a"),
                ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti"),
            ]

            # Searching by shortened label OR raw cpu_model vendor keyword ("intel"/"amd") filters choices
            cpu_filtered = await node_ac(
                _as_interaction(
                    _FakeInteraction(alice, namespace=SimpleNamespace(flavor="cpu-4"))
                ),
                "ryzen",
            )
            assert [(c.name, c.value) for c in cpu_filtered] == [
                ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti")
            ]
            vendor_filtered = await node_ac(
                _as_interaction(
                    _FakeInteraction(alice, namespace=SimpleNamespace(flavor="cpu-4"))
                ),
                "intel",
            )
            assert [(c.name, c.value) for c in vendor_filtered] == [
                ("pve-4060-a (Xeon E5-2680 v4)", "pve-4060-a")
            ]

            # Custom vcpus/ram_gb and node-scoped vm.max_vcpus filter out nodes that cannot fit
            cap_filtered = await node_ac(
                _as_interaction(
                    _FakeInteraction(
                        alice,
                        namespace=SimpleNamespace(flavor="cpu-4", vcpus=8, ram_gb=8),
                    )
                ),
                "",
            )
            assert [(c.name, c.value) for c in cap_filtered] == [
                ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti")
            ]

            # Selected flavor restricts candidate nodes to compatible hosts
            gpu_filtered = await node_ac(
                _as_interaction(
                    _FakeInteraction(
                        alice, namespace=SimpleNamespace(flavor="5070ti-1")
                    )
                ),
                "",
            )
            assert [(c.name, c.value) for c in gpu_filtered] == [
                ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti")
            ]

            # /status target & /maintenance node & /reboot node show CPU labels while keeping node name as value
            status_ac = (
                cast(Any, bot.tree.get_command("status"))._params["target"].autocomplete
            )
            status_choices = await status_ac(
                _as_interaction(_FakeInteraction(alice)), ""
            )
            assert ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti") in [
                (c.name, c.value) for c in status_choices
            ]

            maint_ac = (
                cast(Any, bot.tree.get_command("maintenance"))
                ._params["node"]
                .autocomplete
            )
            maint_choices = await maint_ac(
                _as_interaction(_FakeInteraction(admin)), "xeon"
            )
            assert [(c.name, c.value) for c in maint_choices] == [
                ("pve-4060-a (Xeon E5-2680 v4)", "pve-4060-a")
            ]

            reboot_ac = (
                cast(Any, bot.tree.get_command("reboot"))._params["node"].autocomplete
            )
            reboot_choices = await reboot_ac(
                _as_interaction(_FakeInteraction(admin)), "8700g"
            )
            assert [(c.name, c.value) for c in reboot_choices] == [
                ("pve-5070ti (Ryzen 7 8700G)", "pve-5070ti")
            ]

            # /change flavor autocomplete respects requested_node on create_queued VMs
            runtime.registry.create_vm(
                name="alice-qpin",
                user_id=alice_user.id,
                node=None,
                vmid=None,
                ip="192.168.249.40",
                flavor="cpu-4",
                image="default",
                state="create_queued",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=runtime.clock.now(),
                started_at=None,
                expires_at=None,
                created_at=runtime.clock.now(),
                requested_node="pve-5070ti",
            )
            change_cmd = cast(Any, bot.tree.get_command("change"))
            chg_fl_ac = change_cmd._params["flavor"].autocomplete
            chg_fl_choices = await chg_fl_ac(
                _as_interaction(
                    _FakeInteraction(alice, namespace=SimpleNamespace(vm="alice-qpin"))
                ),
                "",
            )
            assert [c.value for c in chg_fl_choices] == ["5070ti-1", "cpu-4"]

            # Execute /request with explicit node pins VM onto pve-5070ti (instead of Best-Fit pve-4060-a)
            ix_req = _FakeInteraction(alice)
            await req_cmd.callback(
                _as_interaction(ix_req),
                "cpu-4",
                None,
                "default",
                "pin",
                None,
                None,
                "pve-5070ti",
            )
            assert "pve-5070ti" in _payload_text(ix_req.last_payload())
            created = runtime.registry.get_vm_by_name("alice-pin")
            assert created is not None
            assert created.node == "pve-5070ti"
            assert created.requested_node == "pve-5070ti"
        finally:
            await bot.close()
            runtime.close()
