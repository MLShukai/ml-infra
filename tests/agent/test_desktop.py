"""Tests for ``agent/desktop.py`` remote desktop lifecycle."""

from pathlib import Path

import pytest

from agent.desktop import (
    RDP_PORT,
    SUNSHINE_PORT,
    build_nft_rules,
    disable_desktop,
    enable_desktop,
    generate_password,
    render_gdm_custom_conf,
)
from agent.system import CommandResult
from tests.agent.conftest import FakeCommandRunner


class TestDesktopPureHelpers:
    def test_render_gdm_custom_conf_updates_existing_and_clears_autologin(self):
        original = (
            "[daemon]\nWaylandEnable=true\nAutomaticLoginEnable=False\n\n[security]\n"
        )
        enabled = render_gdm_custom_conf(original, autologin_user="alice")
        assert "WaylandEnable=true" in enabled
        assert "AutomaticLoginEnable=True" in enabled
        assert "AutomaticLogin=alice" in enabled
        assert "[security]" in enabled

        disabled = render_gdm_custom_conf(enabled, autologin_user=None)
        assert "AutomaticLoginEnable=False" in disabled
        assert "AutomaticLogin=alice" not in disabled

    def test_render_gdm_custom_conf_creates_daemon_section_if_absent(self):
        created = render_gdm_custom_conf("", autologin_user="bob")
        assert "[daemon]" in created
        assert "AutomaticLogin=bob" in created

    def test_build_nft_rules_opens_and_closes_expected_ports(self):
        opened = build_nft_rules(open_ports=True)
        assert "add table inet mlgate\n" in opened
        assert "flush table inet mlgate\n" in opened
        assert "priority 0" in opened
        assert "mlgate_desktop" not in opened
        assert "3389" in opened
        assert "47990" in opened
        assert "47998-48000" in opened
        assert " accept" in opened

        closed = build_nft_rules(open_ports=False)
        assert "add table inet mlgate\n" in closed
        assert " drop" in closed

    def test_generate_password_returns_unique_high_entropy_strings(self):
        p1 = generate_password()
        p2 = generate_password()
        assert len(p1) == 20
        assert p1 != p2


class TestDesktopLifecycle:
    def test_enable_and_disable_desktop_orchestration(
        self, tmp_path: Path, fake_runner: FakeCommandRunner
    ):
        fake_runner.add_user("alice", 20001)
        gdm_conf = tmp_path / "gdm3" / "custom.conf"
        gdm_conf.parent.mkdir(parents=True, exist_ok=True)
        gdm_conf.write_text("[daemon]\nWaylandEnable=true\n", encoding="utf-8")

        creds = enable_desktop(fake_runner, "alice", gdm_conf_path=gdm_conf)

        assert creds.user == "alice"
        assert creds.rdp_port == RDP_PORT
        assert creds.sunshine_port == SUNSHINE_PORT
        assert len(creds.password) >= 16
        assert "AutomaticLogin=alice" in gdm_conf.read_text(encoding="utf-8")

        commands = [call.args for call in fake_runner.calls]
        assert ("systemctl", "isolate", "graphical.target") in commands
        assert (
            "systemctl",
            "--machine",
            "alice@.host",
            "--user",
            "restart",
            "sunshine",
        ) in commands
        assert any(
            call.args == ("nft", "-f", "-") and "accept" in (call.input_text or "")
            for call in fake_runner.calls
        )

        # Terminate only graphical sessions (not tty SSH session) on disable.
        fake_runner.calls.clear()
        fake_runner.when(
            ["loginctl", "list-sessions"],
            CommandResult(
                returncode=0,
                stdout="10 20001 alice seat0 wayland\n11 20001 alice - pts/0\n",
            ),
        )
        fake_runner.when(
            ["loginctl", "show-session", "10"],
            CommandResult(returncode=0, stdout="wayland\n"),
        )
        fake_runner.when(
            ["loginctl", "show-session", "11"],
            CommandResult(returncode=0, stdout="tty\n"),
        )

        disable_desktop(
            fake_runner,
            "alice",
            terminate_session=True,
            gdm_conf_path=gdm_conf,
        )

        assert "AutomaticLogin=alice" not in gdm_conf.read_text(encoding="utf-8")
        assert "AutomaticLoginEnable=False" in gdm_conf.read_text(encoding="utf-8")
        term_calls = [
            c.args
            for c in fake_runner.calls
            if c.args[:2] == ("loginctl", "terminate-session")
        ]
        assert term_calls == [("loginctl", "terminate-session", "10")]
        assert any(
            c.args == ("systemctl", "isolate", "multi-user.target")
            for c in fake_runner.calls
        )
        assert any(
            c.args == ("nft", "-f", "-") and "drop" in (c.input_text or "")
            for c in fake_runner.calls
        )

    def test_enable_desktop_requires_existing_os_user(
        self, tmp_path: Path, fake_runner: FakeCommandRunner
    ):
        with pytest.raises(RuntimeError, match="missing OS user"):
            enable_desktop(fake_runner, "alice", gdm_conf_path=tmp_path / "custom.conf")
