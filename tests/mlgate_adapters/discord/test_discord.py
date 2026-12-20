"""Contract tests for ``mlgate_adapters.discord``."""

import re
from dataclasses import dataclass, field
from pathlib import Path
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
    StatusRefreshView,
    actor_from_interaction,
    build_discord_notifier_callbacks,
    to_discord_kwargs,
)
from mlgate_adapters.notify import DiscordNotifier
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_core.machines import MachinesConfig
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
)
from mlgate_core.usecases.status import get_status_list
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeKeyInspector,
    FakeMetricsClient,
    FakeNotifier,
    FakeRegistry,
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
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.modals: list[discord.ui.Modal] = []
        self.deferred: list[bool] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        _ = thinking
        self._done = True
        self.deferred.append(ephemeral)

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


class _FakeNamespace:
    def __init__(self, **values: object) -> None:
        for k, v in values.items():
            setattr(self, k, v)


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
        namespace: dict[str, object] | None = None,
        data: dict[str, object] | None = None,
    ) -> None:
        self.user = user
        self.client = client
        self.response = _FakeInteractionResponse()
        self.followup = _FakeFollowup()
        self.namespace = _FakeNamespace(**(namespace or {}))
        self.data = data or {}
        self.original_edits: list[dict[str, Any]] = []
        self.original_msg = _FakeInteractionMessage()

    async def edit_original_response(self, **kwargs: Any) -> _FakeInteractionMessage:
        self.original_edits.append(kwargs)
        return self.original_msg

    async def original_response(self) -> _FakeInteractionMessage:
        return self.original_msg

    def all_sent(self) -> list[dict[str, Any]]:
        return [*self.response.sent_messages, *self.followup.sent_messages]

    def last_payload(self) -> dict[str, Any]:
        sent = self.all_sent()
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

    async def send(self, content: str | None = None, **kwargs: Any) -> "_FakeMessage":
        self.sent.append({"content": content, **kwargs})
        return _FakeMessage(
            id=len(self.sent),
            channel=self,
            author=_FakeMember(id=0, name="bot", bot=True),
            content=content or "",
        )


@dataclass
class _FakeMessage:
    id: int
    channel: _FakeChannel
    author: _FakeMember
    content: str = "hello"
    deleted: bool = False
    raise_on_delete: Exception | None = None
    delete_calls: int = field(default=0)

    async def delete(self) -> None:
        self.delete_calls += 1
        if self.raise_on_delete is not None:
            raise self.raise_on_delete
        self.deleted = True


def _make_settings() -> AppSettings:
    repo_root = Path(__file__).resolve().parents[3]
    return load_settings(
        "test",
        config_dir=repo_root / "config",
        environ={
            "ML_GATE_ENV": "test",
            "MLGATE_NOTIFIER": "memory",
            "MLGATE_DISCORD__GUILD_ID": str(_GUILD_ID),
            "MLGATE_DISCORD__ROLE_USER": str(_USER_ROLE_ID),
            "MLGATE_DISCORD__ROLE_ADMIN": str(_ADMIN_ROLE_ID),
            "MLGATE_DISCORD__CHANNEL_STATUS": str(_STATUS_CH_ID),
            "MLGATE_DISCORD__CHANNEL_GENERAL": str(_GENERAL_CH_ID),
            "MLGATE_DISCORD__CHANNEL_ADMIN": str(_ADMIN_CH_ID),
        },
    )


def _make_runtime_bundle() -> tuple[
    RuntimeContainer,
    FakeClock,
    FakeRegistry,
    FakeHypervisor,
    FakeSmbGateway,
    FakeTailscaleClient,
    FakeMetricsClient,
    FakeNotifier,
    MachinesConfig,
]:
    settings = _make_settings()
    clock = FakeClock()
    registry = FakeRegistry()
    hypervisor = FakeHypervisor()
    smb = FakeSmbGateway()
    tailscale = FakeTailscaleClient()
    metrics = FakeMetricsClient(clock)
    notifier = FakeNotifier()
    key_inspector = FakeKeyInspector()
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
        host_reserved_ram_gb=4,
    )
    machines_cfg = seed_machines_config(registry)
    registry.upsert_node(make_node("gpu-01", ip="192.168.250.21", gpus={"rtx4090": 2}))
    registry.upsert_node(
        make_node(
            "amd-set",
            ip="192.168.250.23",
            gpus={"radeon-pro": 1, "mi100": 1},
            allow_flavors=("radeon-set",),
        )
    )
    runtime = build_runtime(
        settings,
        clock=clock,
        registry=registry,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        notifier=notifier,
        key_inspector=key_inspector,
        core_config=core_config,
    )
    return (
        runtime,
        clock,
        registry,
        hypervisor,
        smb,
        tailscale,
        metrics,
        notifier,
        machines_cfg,
    )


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


def _get_cmd(bot: MlgateDiscordBot, name: str) -> Any:
    cmd = bot.tree.get_command(name)
    assert cmd is not None, f"Missing command /{name}"
    return cmd


def _get_subcmd(bot: MlgateDiscordBot, group: str, sub: str) -> Any:
    grp = bot.tree.get_command(group)
    assert grp is not None, f"Missing command group /{group}"
    subcmd = cast(Any, grp).get_command(sub)
    assert subcmd is not None, f"Missing subcommand /{group} {sub}"
    return subcmd


def _payload_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    if payload.get("content"):
        parts.append(str(payload["content"]))
    for emb in payload.get("embeds") or ():
        if getattr(emb, "title", None):
            parts.append(str(emb.title))
        if getattr(emb, "description", None):
            parts.append(str(emb.description))
        for f in getattr(emb, "fields", ()):
            parts.append(f"{f.name}: {f.value}")
    return "\n".join(parts)


async def _register_user(
    bot: MlgateDiscordBot,
    runtime: RuntimeContainer,
    member: _FakeMember,
    username: str,
    email: str,
    key: str = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAATestKeyUser01 test@host",
) -> None:
    modal = RegisterModal(runtime)
    modal.username._value = username  # type: ignore[attr-defined]  # simulate modal text input
    modal.ssh_keys._value = key  # type: ignore[attr-defined]
    modal.ts_email._value = email  # type: ignore[attr-defined]
    ix = _FakeInteraction(member)
    await modal.on_submit(_as_interaction(ix))
    assert ix.last_payload()["ephemeral"] is True
    assert runtime.registry.get_user_by_username(username) is not None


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

    def test_accepts_app_settings(self):
        settings = _make_settings()
        ix = _FakeInteraction(_member(77, "bob", user_role=True, admin_role=True))

        actor = actor_from_interaction(_as_interaction(ix), settings)

        assert actor.has_user_role is True
        assert actor.has_admin_role is True


class TestTranslator:
    def test_converts_embeds_view_and_suppress_mentions(self):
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
        assert embeds is not None
        assert len(embeds) == 1
        assert isinstance(embeds[0], discord.Embed)
        assert embeds[0].title == "Status"
        assert embeds[0].fields[0].name == "GPU"
        assert embeds[0].footer.text == "footer-text"

        am = kwargs.get("allowed_mentions")
        assert isinstance(am, discord.AllowedMentions)
        assert am.users is False and am.roles is False and am.everyone is False

        view = kwargs.get("view")
        assert isinstance(view, discord.ui.View)
        assert len(view.children) == 2

    def test_allows_mentions_when_not_suppressed_and_omits_ephemeral(self):
        msg = DiscordMessage(content="hi", ephemeral=True, suppress_mentions=False)

        kwargs = to_discord_kwargs(msg, include_ephemeral=False)

        assert "ephemeral" not in kwargs
        am = kwargs.get("allowed_mentions")
        assert isinstance(am, discord.AllowedMentions)
        assert am.users is True and am.roles is True


class TestDiscordCommandsAndModals:
    async def test_register_command_modal_and_dm_blocked_fallback(self):
        runtime, _, registry, _, _, _, _, notifier, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        register_cmd = _get_cmd(bot, "register")

        # No role -> ephemeral error, modal not opened
        stranger = _FakeInteraction(_member(10, "stranger", user_role=False))
        await register_cmd.callback(_as_interaction(stranger))
        assert stranger.response.modals == []
        assert stranger.last_payload()["ephemeral"] is True
        assert "権限がありません" in _payload_text(stranger.last_payload())

        # With ml-user role -> opens RegisterModal
        alice = _member(11, "alice", user_role=True)
        notifier.dm_allowed["11"] = False
        ix_open = _FakeInteraction(alice)
        await register_cmd.callback(_as_interaction(ix_open))
        assert len(ix_open.response.modals) == 1
        modal = ix_open.response.modals[0]
        assert isinstance(modal, RegisterModal)

        modal.username._value = "alice"  # type: ignore[attr-defined]  # simulate modal text input
        modal.ssh_keys._value = (  # type: ignore[attr-defined]
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAAliceKey001 alice@pc"
        )
        modal.ts_email._value = "alice@example.com"  # type: ignore[attr-defined]
        ix_submit = _FakeInteraction(alice)
        await modal.on_submit(_as_interaction(ix_submit))

        payload = ix_submit.last_payload()
        assert payload["ephemeral"] is True
        text = _payload_text(payload)
        assert "alice" in text
        assert "ダイレクトメッセージを受け取れる設定" in text
        assert registry.get_user_by_username("alice") is not None

        # 2nd /register pre-fills existing username & email
        ix_reopen = _FakeInteraction(alice)
        await register_cmd.callback(_as_interaction(ix_reopen))
        reopened_modal = cast(RegisterModal, ix_reopen.response.modals[0])
        assert reopened_modal.username.default == "alice"
        assert reopened_modal.ts_email.default == "alice@example.com"

    async def test_key_commands_and_autocomplete(self):
        runtime, *_ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")

        key_add = _get_subcmd(bot, "key", "add")
        key_list = _get_subcmd(bot, "key", "list")
        key_remove = _get_subcmd(bot, "key", "remove")

        ix_add = _FakeInteraction(alice)
        await key_add.callback(
            _as_interaction(ix_add),
            "ssh-ed25519 AAAASecondKey002NzaC1lZDI1NTE5 alice@laptop",
        )
        assert ix_add.last_payload()["ephemeral"] is True
        assert "追加: 1 件" in _payload_text(ix_add.last_payload())

        ix_list = _FakeInteraction(alice)
        await key_list.callback(_as_interaction(ix_list))
        assert ix_list.last_payload()["ephemeral"] is True
        assert "2 本" in _payload_text(ix_list.last_payload())

        ac_fn = key_remove._params["fingerprint_or_id"].autocomplete
        choices = await ac_fn(_as_interaction(_FakeInteraction(alice)), "laptop")
        assert len(choices) == 1
        assert choices[0].value.startswith("SHA256:")

        ix_rm = _FakeInteraction(alice)
        await key_remove.callback(_as_interaction(ix_rm), choices[0].value)
        assert ix_rm.last_payload()["ephemeral"] is True
        assert "削除しました" in _payload_text(ix_rm.last_payload())

        # Removing last key renders MlgateError cleanly
        choices_last = await ac_fn(_as_interaction(_FakeInteraction(alice)), "")
        ix_rm_last = _FakeInteraction(alice)
        await key_remove.callback(_as_interaction(ix_rm_last), choices_last[0].value)
        assert ix_rm_last.last_payload()["ephemeral"] is True
        assert "❌" in _payload_text(ix_rm_last.last_payload())

    async def test_vm_lifecycle_commands_and_autocompletes(self):
        runtime, _, registry, _, _, _, _, notifier, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")
        notifier.dm_allowed["11"] = False

        req_cmd = _get_cmd(bot, "request")
        shutdown_cmd = _get_cmd(bot, "shutdown")
        start_cmd = _get_cmd(bot, "start")
        extend_cmd = _get_cmd(bot, "extend")
        clone_cmd = _get_cmd(bot, "clone")
        desktop_cmd = _get_cmd(bot, "desktop")

        # Flavor autocomplete
        req_ac = req_cmd._params["flavor"].autocomplete
        f_choices = await req_ac(_as_interaction(_FakeInteraction(alice)), "4090")
        assert {c.value for c in f_choices} == {"4090-1", "4090-2"}

        # /request desktop VM with DM blocked -> ephemeral fallback has creds & guide
        ix_req = _FakeInteraction(alice)
        await req_cmd.callback(
            _as_interaction(ix_req), "4090-1", "1d", "desktop", "desk"
        )
        req_payload = ix_req.last_payload()
        assert req_payload["ephemeral"] is True
        req_text = _payload_text(req_payload)
        assert "alice-desk" in req_text
        assert "一時パスワード" in req_text
        assert "https://example.invalid/guide" in req_text

        # /desktop re-issues password into ephemeral when DM blocked
        desk_ac = desktop_cmd._params["vm"].autocomplete
        d_choices = await desk_ac(_as_interaction(_FakeInteraction(alice)), "")
        assert [c.value for c in d_choices] == ["alice-desk"]
        ix_desk = _FakeInteraction(alice)
        await desktop_cmd.callback(_as_interaction(ix_desk), "alice-desk")
        assert ix_desk.last_payload()["ephemeral"] is True
        assert "一時パスワード" in _payload_text(ix_desk.last_payload())

        # /extend
        ext_ac = extend_cmd._params["vm"].autocomplete
        assert [
            c.value
            for c in await ext_ac(_as_interaction(_FakeInteraction(alice)), "desk")
        ] == ["alice-desk"]
        ix_ext = _FakeInteraction(alice)
        await extend_cmd.callback(_as_interaction(ix_ext), "alice-desk", "6h")
        assert ix_ext.last_payload()["ephemeral"] is True
        assert "延長しました" in _payload_text(ix_ext.last_payload())

        # /shutdown
        sd_ac = shutdown_cmd._params["vm"].autocomplete
        assert [
            c.value for c in await sd_ac(_as_interaction(_FakeInteraction(alice)), "")
        ] == ["alice-desk"]
        ix_sd = _FakeInteraction(alice)
        await shutdown_cmd.callback(_as_interaction(ix_sd), "alice-desk")
        assert ix_sd.last_payload()["ephemeral"] is True
        assert "解放しました" in _payload_text(ix_sd.last_payload())

        # /clone stopped VM
        clone_ac = clone_cmd._params["source_vm"].autocomplete
        assert [
            c.value
            for c in await clone_ac(_as_interaction(_FakeInteraction(alice)), "")
        ] == ["alice-desk"]
        ix_clone = _FakeInteraction(alice)
        await clone_cmd.callback(_as_interaction(ix_clone), "alice-desk", "copy")
        assert ix_clone.last_payload()["ephemeral"] is True
        assert "alice-copy" in _payload_text(ix_clone.last_payload())
        assert registry.get_vm_by_name("alice-copy") is not None

        # /start autocomplete filters flavor by VM's node
        start_vm_ac = start_cmd._params["vm"].autocomplete
        assert {
            c.value
            for c in await start_vm_ac(_as_interaction(_FakeInteraction(alice)), "")
        } == {"alice-desk", "alice-copy"}
        start_fl_ac = start_cmd._params["flavor"].autocomplete
        s_flavors = await start_fl_ac(
            _as_interaction(_FakeInteraction(alice, namespace={"vm": "alice-desk"})),
            "",
        )
        assert {c.value for c in s_flavors} == {"4090-1", "4090-2"}

        ix_start = _FakeInteraction(alice)
        await start_cmd.callback(
            _as_interaction(ix_start), "alice-desk", "12h", "4090-2"
        )
        assert ix_start.last_payload()["ephemeral"] is True
        assert "4090-2" in _payload_text(ix_start.last_payload())

    async def test_destroy_confirm_view_author_check_cancel_execute_and_timeout(self):
        runtime, _, registry, _, _, _, _, _, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        bob = _member(12, "bob")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")
        await _register_user(bot, runtime, bob, "bob", "bob@example.com")

        req_cmd = _get_cmd(bot, "request")
        await req_cmd.callback(
            _as_interaction(_FakeInteraction(alice)), "4090-1", "1d", "default", "box"
        )
        assert registry.get_vm_by_name("alice-box") is not None

        destroy_cmd = _get_cmd(bot, "destroy")
        ix_prompt = _FakeInteraction(alice)
        await destroy_cmd.callback(_as_interaction(ix_prompt), "alice-box")
        prompt_payload = ix_prompt.last_payload()
        assert prompt_payload["ephemeral"] is True
        view = prompt_payload["view"]
        assert isinstance(view, ConfirmView)
        assert view.timeout == 60.0

        buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
        confirm_btn = next(b for b in buttons if b.style == discord.ButtonStyle.danger)
        cancel_btn = next(
            b for b in buttons if b.style == discord.ButtonStyle.secondary
        )

        # Other user cannot click confirm
        ix_intruder = _FakeInteraction(bob)
        allowed = await view.interaction_check(_as_interaction(ix_intruder))
        assert allowed is False
        assert ix_intruder.last_payload()["ephemeral"] is True
        assert "権限がありません" in _payload_text(ix_intruder.last_payload())
        assert registry.get_vm_by_name("alice-box") is not None

        # Direct callback invocation by intruder is also blocked
        ix_intruder_btn = _FakeInteraction(bob)
        await confirm_btn.callback(_as_interaction(ix_intruder_btn))
        assert "権限がありません" in _payload_text(ix_intruder_btn.last_payload())
        assert registry.get_vm_by_name("alice-box") is not None

        # Cancel leaves VM intact
        ix_cancel = _FakeInteraction(alice)
        await cancel_btn.callback(_as_interaction(ix_cancel))
        assert "キャンセル" in _payload_text(ix_cancel.last_payload())
        assert registry.get_vm_by_name("alice-box") is not None

        # Re-open confirm & click confirm -> destroys VM under mutation_lock
        ix_prompt2 = _FakeInteraction(alice)
        await destroy_cmd.callback(_as_interaction(ix_prompt2), "alice-box")
        view2 = cast(ConfirmView, ix_prompt2.last_payload()["view"])
        confirm_btn2 = next(
            b
            for b in view2.children
            if isinstance(b, discord.ui.Button)
            and b.style == discord.ButtonStyle.danger
        )
        ix_exec = _FakeInteraction(alice)
        await confirm_btn2.callback(_as_interaction(ix_exec))
        assert "破棄" in _payload_text(ix_exec.last_payload())
        assert registry.get_vm_by_name("alice-box") is None

        # Timeout disables buttons cleanly
        called = False

        async def _unused() -> DiscordMessage:
            nonlocal called
            called = True
            return DiscordMessage(content="ok")

        timeout_view = ConfirmView(author_id=11, on_confirm=_unused)
        msg_stub = _FakeInteractionMessage()
        timeout_view.bind_message(cast(discord.InteractionMessage, msg_stub))
        await timeout_view.on_timeout()
        assert called is False
        assert all(
            b.disabled
            for b in timeout_view.children
            if isinstance(b, discord.ui.Button)
        )
        assert len(msg_stub.edits) == 1

    async def test_status_command_and_refresh_button(self):
        runtime, clock, _, _, _, _, _, _, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")

        status_cmd = _get_cmd(bot, "status")
        ac = status_cmd._params["target"].autocomplete
        ac_choices = await ac(_as_interaction(_FakeInteraction(alice)), "")
        assert any(c.value == "mine" for c in ac_choices)
        assert any(c.value == "gpu-01" for c in ac_choices)

        ix_status = _FakeInteraction(alice)
        await status_cmd.callback(_as_interaction(ix_status), None)
        payload = ix_status.last_payload()
        assert payload["ephemeral"] is True
        view = payload["view"]
        assert isinstance(view, StatusRefreshView)

        refresh_btn = next(
            b
            for b in view.children
            if isinstance(b, discord.ui.Button)
            and (b.custom_id or "").startswith("status:refresh:")
        )
        clock.advance(clock.now() - clock.now())
        ix_refresh = _FakeInteraction(alice)
        await refresh_btn.callback(_as_interaction(ix_refresh))
        assert len(ix_refresh.original_edits) == 1
        assert isinstance(ix_refresh.original_edits[0]["view"], StatusRefreshView)

        # /status mine and /status <node>
        ix_mine = _FakeInteraction(alice)
        await status_cmd.callback(_as_interaction(ix_mine), "mine")
        assert ix_mine.last_payload()["ephemeral"] is True
        assert "あなたの VM" in _payload_text(ix_mine.last_payload())

        ix_node = _FakeInteraction(alice)
        await status_cmd.callback(_as_interaction(ix_node), "gpu-01")
        assert ix_node.last_payload()["ephemeral"] is True
        assert "gpu-01" in _payload_text(ix_node.last_payload())

        # /status users: non-admin denied and hidden from autocomplete; admin allowed
        assert not any(c.value == "users" for c in ac_choices)
        ix_users_denied = _FakeInteraction(alice)
        await status_cmd.callback(_as_interaction(ix_users_denied), "users")
        assert ix_users_denied.last_payload()["ephemeral"] is True
        assert "管理者" in _payload_text(ix_users_denied.last_payload())

        admin = _member(99, "admin", user_role=True, admin_role=True)
        admin_ac = await ac(_as_interaction(_FakeInteraction(admin)), "")
        assert any(c.value == "users" for c in admin_ac)
        ix_users_ok = _FakeInteraction(admin)
        await status_cmd.callback(_as_interaction(ix_users_ok), "users")
        assert ix_users_ok.last_payload()["ephemeral"] is True
        assert "全ユーザー VM・ディスク使用状況" in _payload_text(
            ix_users_ok.last_payload()
        )

    async def test_admin_commands_delete_restore_maintenance_and_config(self):
        runtime, _, registry, _, _, _, _, _, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice", user_role=True, admin_role=False)
        admin = _member(99, "admin", user_role=True, admin_role=True)
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")

        delete_cmd = _get_cmd(bot, "delete")
        restore_cmd = _get_cmd(bot, "restore")
        maint_cmd = _get_cmd(bot, "maintenance")
        cfg_list = _get_subcmd(bot, "config", "list")
        cfg_set = _get_subcmd(bot, "config", "set")
        cfg_reset = _get_subcmd(bot, "config", "reset")

        # Non-admin denied with ephemeral MlgateError
        ix_denied = _FakeInteraction(alice)
        await delete_cmd.callback(_as_interaction(ix_denied), "alice", 14)
        assert ix_denied.last_payload()["ephemeral"] is True
        assert "❌" in _payload_text(ix_denied.last_payload())

        # Admin /delete -> 60s ConfirmView -> executes delete_user
        ix_del = _FakeInteraction(admin)
        await delete_cmd.callback(_as_interaction(ix_del), "alice", 14)
        del_payload = ix_del.last_payload()
        assert del_payload["ephemeral"] is True
        del_view = cast(ConfirmView, del_payload["view"])
        assert del_view.timeout == 60.0

        # Bob cannot confirm admin's /delete prompt
        bob = _member(12, "bob", user_role=True, admin_role=True)
        assert (
            await del_view.interaction_check(_as_interaction(_FakeInteraction(bob)))
            is False
        )

        del_btn = next(
            b
            for b in del_view.children
            if isinstance(b, discord.ui.Button)
            and b.style == discord.ButtonStyle.danger
        )
        ix_del_ok = _FakeInteraction(admin)
        await del_btn.callback(_as_interaction(ix_del_ok))
        assert "削除予定を登録しました" in _payload_text(ix_del_ok.last_payload())
        alice_rec = registry.get_user_by_username("alice")
        assert alice_rec is not None and alice_rec.delete_at is not None

        # /restore autocomplete & execution
        restore_ac = restore_cmd._params["user"].autocomplete
        r_choices = await restore_ac(_as_interaction(_FakeInteraction(admin)), "")
        assert [c.value for c in r_choices] == ["alice"]
        ix_res = _FakeInteraction(admin)
        await restore_cmd.callback(_as_interaction(ix_res), "alice")
        assert ix_res.last_payload()["ephemeral"] is True
        assert "復元しました" in _payload_text(ix_res.last_payload())

        # /maintenance
        ix_maint = _FakeInteraction(admin)
        await maint_cmd.callback(_as_interaction(ix_maint), "gpu-01", "on")
        assert ix_maint.last_payload()["ephemeral"] is True
        assert "メンテナンスを開始" in _payload_text(ix_maint.last_payload())
        n = registry.get_node("gpu-01")
        assert n is not None and n.maintenance is True

        # /config list, set, reset + autocomplete
        set_scope_ac = cfg_set._params["scope"].autocomplete
        vm_max_scopes = await set_scope_ac(
            _as_interaction(
                _FakeInteraction(admin, namespace={"key": "vm.max_per_user"})
            ),
            "",
        )
        assert [c.value for c in vm_max_scopes] == ["*"]

        ix_cfg_set = _FakeInteraction(admin)
        await cfg_set.callback(_as_interaction(ix_cfg_set), "vm.max_per_user", "8", "*")
        assert ix_cfg_set.last_payload()["ephemeral"] is True
        assert "8" in _payload_text(ix_cfg_set.last_payload())

        ix_cfg_list = _FakeInteraction(admin)
        await cfg_list.callback(_as_interaction(ix_cfg_list), None)
        assert ix_cfg_list.last_payload()["ephemeral"] is True
        assert "vm.max_per_user" in _payload_text(ix_cfg_list.last_payload())

        ix_cfg_reset = _FakeInteraction(admin)
        await cfg_reset.callback(_as_interaction(ix_cfg_reset), "vm.max_per_user", "*")
        assert ix_cfg_reset.last_payload()["ephemeral"] is True
        assert "上書きを解除" in _payload_text(ix_cfg_reset.last_payload())


class TestStatusBoardAndBot:
    async def test_status_board_view_callbacks_and_notifier_factory(self):
        runtime, clock, registry, _, _, _, metrics, _, _ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")

        actor = actor_from_interaction(
            _as_interaction(_FakeInteraction(alice)), runtime.settings
        )
        status_res = await get_status_list(
            actor,
            "all",
            registry=registry,
            metrics=metrics,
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
        detail_sel = next(
            s
            for s in board_view.children
            if isinstance(s, StatusBoardDetailSelect)
            and s.custom_id.startswith("board:detail:")
        )

        # Clicking [自分の VM] sends ephemeral reply without modifying board
        ix_mine = _FakeInteraction(alice)
        await mine_btn.callback(_as_interaction(ix_mine))
        mine_payload = ix_mine.last_payload()
        assert mine_payload["ephemeral"] is True
        assert "あなたの VM" in _payload_text(mine_payload)
        assert ix_mine.original_edits == []

        # Selecting a node in SelectMenu sends ephemeral node detail without modifying board
        ix_detail = _FakeInteraction(alice)
        detail_sel._refresh_state(_as_interaction(ix_detail), {"values": ["gpu-01"]})  # type: ignore[arg-type]  # exercise discord.py Select value dispatch
        await detail_sel.callback(_as_interaction(ix_detail))
        detail_payload = ix_detail.last_payload()
        assert detail_payload["ephemeral"] is True
        assert "gpu-01" in _payload_text(detail_payload)
        assert ix_detail.original_edits == []

        # User without role gets ephemeral error
        stranger = _FakeInteraction(_member(10, "stranger", user_role=False))
        await mine_btn.callback(_as_interaction(stranger))
        assert stranger.last_payload()["ephemeral"] is True
        assert "❌" in _payload_text(stranger.last_payload())

    async def test_bot_ready_binds_notifier_syncs_guild_deletes_stray_and_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        runtime, *_ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)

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
        assert "起動しました" in (admin_ch.sent[0]["content"] or "")

        # Reconnect does not re-sync redundantly or duplicate startup notification
        await bot.on_ready()
        assert sync_calls == [_GUILD_ID]
        assert len(admin_ch.sent) == 1

        # Stray human message in #ml-status is deleted
        human_in_status = _FakeMessage(
            id=1,
            channel=_FakeChannel(_STATUS_CH_ID),
            author=_member(11, "alice"),
        )
        await bot.on_message(cast(discord.Message, human_in_status))
        assert human_in_status.deleted is True

        # Bot message in #ml-status is preserved
        bot_in_status = _FakeMessage(
            id=2,
            channel=_FakeChannel(_STATUS_CH_ID),
            author=_FakeMember(id=1, name="ml-gate", bot=True),
        )
        await bot.on_message(cast(discord.Message, bot_in_status))
        assert bot_in_status.deleted is False

        # Human message in #ml-general is preserved
        human_in_general = _FakeMessage(
            id=3,
            channel=_FakeChannel(_GENERAL_CH_ID),
            author=_member(11, "alice"),
        )
        await bot.on_message(cast(discord.Message, human_in_general))
        assert human_in_general.deleted is False

        # NotFound / Forbidden on delete do not crash
        missing_msg = _FakeMessage(
            id=4,
            channel=_FakeChannel(_STATUS_CH_ID),
            author=_member(11, "alice"),
            raise_on_delete=discord.NotFound(
                cast(Any, _FakeHttpResponse(404, "Not Found")), "missing"
            ),
        )
        await bot.on_message(cast(discord.Message, missing_msg))

        forbidden_msg = _FakeMessage(
            id=5,
            channel=_FakeChannel(_STATUS_CH_ID),
            author=_member(11, "alice"),
            raise_on_delete=discord.Forbidden(
                cast(Any, _FakeHttpResponse(403, "Forbidden")), "no perms"
            ),
        )
        await bot.on_message(cast(discord.Message, forbidden_msg))

        await bot.close()

    async def test_status_board_detail_dynamic_item_works_for_any_page_after_restart(
        self,
    ):
        runtime, *_ = _make_runtime_bundle()
        bot = MlgateDiscordBot(runtime)
        alice = _member(11, "alice")
        await _register_user(bot, runtime, alice, "alice", "alice@example.com")

        # Simulate fresh bot restart: setup_hook registers DynamicItem for any page
        restarted_bot = MlgateDiscordBot(runtime)
        await restarted_bot.setup_hook()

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
            rebuilt._refresh_state(_as_interaction(ix), {"values": ["gpu-01"]})  # type: ignore[arg-type]  # simulate Discord select dispatch
            await rebuilt.callback(_as_interaction(ix))

            payload = ix.last_payload()
            assert payload["ephemeral"] is True
            assert "gpu-01" in _payload_text(payload)

        await bot.close()
        await restarted_bot.close()
