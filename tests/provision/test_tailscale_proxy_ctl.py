"""Unit and contract tests for ``provision/tailscale_proxy/proxy_ctl.py``."""

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from provision.tailscale_proxy.proxy_ctl import (
    BLOCK_END,
    BLOCK_START,
    detect_socks5_proxy_command,
    install_ssh_config,
    main,
    remove_ssh_config,
    render_ssh_config_block,
    run_down,
    run_up,
)


def _completed(
    args: Sequence[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(args),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class TestSshConfigManagement:
    def test_install_creates_ssh_dir_and_config_with_secure_permissions(
        self, tmp_path: Path
    ):
        ssh_config = tmp_path / "ssh_home" / "config"
        proxy_cmd = "nc -X 5 -x 127.0.0.1:1055 %h %p"

        changed = install_ssh_config(ssh_config, proxy_cmd)

        assert changed is True
        assert ssh_config.is_file()
        assert stat.S_IMODE(ssh_config.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(ssh_config.stat().st_mode) == 0o600

        text = ssh_config.read_text(encoding="utf-8")
        assert BLOCK_START in text
        assert BLOCK_END in text
        assert (
            "Match host 192.168.200.*,192.168.201.*,192.168.202.*,192.168.203.*"
            in text
        )
        assert f"    ProxyCommand {proxy_cmd}" in text

    def test_install_is_idempotent_and_preserves_existing_entries(
        self, tmp_path: Path
    ):
        ssh_config = tmp_path / "config"
        existing = (
            "Host ml-1\n"
            "    HostName 192.168.201.12\n"
            "    User alice\n\n"
            "Host github.com\n"
            "    User git\n"
        )
        ssh_config.write_text(existing, encoding="utf-8")

        first = install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")
        second = install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")
        updated = install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:2055 %h %p")

        assert first is True
        assert second is False
        assert updated is True

        text = ssh_config.read_text(encoding="utf-8")
        assert text.count(BLOCK_START) == 1
        assert text.count(BLOCK_END) == 1
        assert "Host ml-1\n    HostName 192.168.201.12\n    User alice\n" in text
        assert "Host github.com\n    User git\n" in text
        assert "127.0.0.1:2055" in text
        assert "127.0.0.1:1055" not in text

    def test_remove_deletes_only_managed_block_and_is_idempotent(
        self, tmp_path: Path
    ):
        ssh_config = tmp_path / "config"
        existing = "Host ml-1\n    HostName 192.168.201.12\n    User alice\n"
        ssh_config.write_text(existing, encoding="utf-8")

        install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")
        removed = remove_ssh_config(ssh_config)
        removed_again = remove_ssh_config(ssh_config)

        assert removed is True
        assert removed_again is False
        assert ssh_config.read_text(encoding="utf-8") == existing

    def test_remove_on_missing_file_is_noop(self, tmp_path: Path):
        assert remove_ssh_config(tmp_path / "nonexistent") is False

    def test_broken_marker_block_raises_instead_of_corrupting_file(
        self, tmp_path: Path
    ):
        ssh_config = tmp_path / "config"
        broken = f"Host keep\n    User bob\n\n{BLOCK_START}\nMatch host *\n"
        ssh_config.write_text(broken, encoding="utf-8")

        with pytest.raises(ValueError, match="unterminated"):
            install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")

        assert ssh_config.read_text(encoding="utf-8") == broken

    def test_openssh_evaluates_proxy_command_for_alias_and_ip_only(
        self, tmp_path: Path
    ):
        if shutil.which("ssh") is None:
            pytest.skip("ssh CLI not installed")

        ssh_config = tmp_path / "config"
        ssh_config.write_text(
            "Host ml-1\n    HostName 192.168.201.12\n    User alice\n",
            encoding="utf-8",
        )
        install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")

        for target, expected in (
            ("ml-1", "proxycommand nc -X 5 -x 127.0.0.1:1055 %h %p"),
            ("alice@192.168.201.12", "proxycommand nc -X 5 -x 127.0.0.1:1055 %h %p"),
            ("example.com", None),
        ):
            res = subprocess.run(
                ["ssh", "-G", "-F", str(ssh_config), target],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, res.stderr
            proxy_lines = [
                line
                for line in res.stdout.splitlines()
                if line.startswith("proxycommand ")
            ]
            if expected is None:
                assert proxy_lines == []
            else:
                assert proxy_lines == [expected]

    def test_render_block_rejects_multiline_proxy_command(self):
        with pytest.raises(ValueError, match="single line"):
            render_ssh_config_block("nc -X 5\nHost *")


class TestDetectProxyCommand:
    def test_prefers_openbsd_nc_with_x_flag(self):
        def which(name: str) -> str | None:
            return "/usr/bin/nc" if name == "nc" else None

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            assert args == ["/usr/bin/nc", "-h"]
            return _completed(args, returncode=1, stderr="usage: nc [-X proxy_version]")

        cmd = detect_socks5_proxy_command(1055, which=which, runner=runner)
        assert cmd == "nc -X 5 -x 127.0.0.1:1055 %h %p"

    def test_falls_back_to_ncat_when_nc_lacks_socks_support(self):
        def which(name: str) -> str | None:
            return {"nc": "/usr/bin/nc", "ncat": "/usr/bin/ncat"}.get(name)

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            return _completed(args, returncode=0, stdout="GNU netcat help without socks")

        cmd = detect_socks5_proxy_command(1055, which=which, runner=runner)
        assert cmd == "ncat --proxy-type socks5 --proxy 127.0.0.1:1055 %h %p"

    def test_falls_back_to_connect_when_nc_and_ncat_absent(self):
        def which(name: str) -> str | None:
            return "/usr/bin/connect" if name == "connect" else None

        cmd = detect_socks5_proxy_command(1055, which=which, platform="linux")
        assert cmd == "connect -S 127.0.0.1:1055 %h %p"

    def test_windows_uses_quoted_git_for_windows_connect_path(self, tmp_path: Path):
        fake_connect = tmp_path / "Program Files" / "Git" / "mingw64" / "bin" / "connect.exe"
        fake_connect.parent.mkdir(parents=True)
        fake_connect.write_text("", encoding="utf-8")

        cmd = detect_socks5_proxy_command(
            1055,
            which=lambda _: None,
            platform="win32",
            windows_git_connect=fake_connect,
        )
        assert cmd == f'"{fake_connect.as_posix()}" -S 127.0.0.1:1055 %h %p'

    def test_raises_when_no_socks_helper_is_available(self, tmp_path: Path):
        with pytest.raises(RuntimeError, match="SOCKS5"):
            detect_socks5_proxy_command(
                1055,
                which=lambda _: None,
                platform="linux",
                windows_git_connect=tmp_path / "missing.exe",
            )

    @pytest.mark.parametrize("bad_port", [0, -1, 65536])
    def test_rejects_invalid_port(self, bad_port: int):
        with pytest.raises(ValueError, match="port"):
            detect_socks5_proxy_command(bad_port)


class TestRunUpAndDown:
    def test_run_up_starts_proxy_waits_for_login_and_installs_ssh_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        ssh_config = tmp_path / "config"
        calls: list[list[str]] = []
        status_responses = iter(
            [
                _completed([], returncode=1, stderr="socket not ready"),
                _completed(
                    [],
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "BackendState": "NeedsLogin",
                            "AuthURL": "https://login.tailscale.com/a/example123",
                        }
                    ),
                ),
                _completed(
                    [],
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "BackendState": "Running",
                            "TailscaleIPs": ["100.64.0.42"],
                        }
                    ),
                ),
            ]
        )

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            cmd = list(args)
            calls.append(cmd)
            if "up" in cmd:
                return _completed(cmd, returncode=0)
            if "status" in cmd:
                return next(status_responses)
            raise AssertionError(f"Unexpected command: {cmd}")

        now = [0.0]

        def monotonic() -> float:
            return now[0]

        def sleep(seconds: float) -> None:
            now[0] += seconds

        run_up(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            ssh_config=ssh_config,
            port=1055,
            proxy_command="nc -X 5 -x 127.0.0.1:1055 %h %p",
            timeout_seconds=30.0,
            runner=runner,
            monotonic=monotonic,
            sleep=sleep,
        )

        assert calls[0] == [
            "docker",
            "compose",
            "-f",
            "compose.tailscale-proxy.yaml",
            "up",
            "-d",
        ]
        assert ssh_config.is_file()
        assert "127.0.0.1:1055" in ssh_config.read_text(encoding="utf-8")

        out = capsys.readouterr().out
        assert "https://login.tailscale.com/a/example123" in out
        assert "ML Infra" in out
        assert "100.64.0.42" in out

    def test_run_up_falls_back_to_logs_for_auth_url_when_status_has_empty_url(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        ssh_config = tmp_path / "config"
        status_responses = iter(
            [
                _completed(
                    [],
                    returncode=0,
                    stdout=json.dumps({"BackendState": "NeedsLogin", "AuthURL": ""}),
                ),
                _completed(
                    [],
                    returncode=0,
                    stdout=json.dumps(
                        {"BackendState": "Running", "TailscaleIPs": ["100.64.0.99"]}
                    ),
                ),
            ]
        )

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            cmd = list(args)
            if "up" in cmd:
                return _completed(cmd, returncode=0)
            if "status" in cmd:
                return next(status_responses)
            if "logs" in cmd:
                return _completed(
                    cmd,
                    returncode=0,
                    stdout="To authenticate, visit:\n\thttps://login.tailscale.com/a/fromlogs\n",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        now = [0.0]
        run_up(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            ssh_config=ssh_config,
            port=1055,
            proxy_command="nc -X 5 -x 127.0.0.1:1055 %h %p",
            timeout_seconds=30.0,
            runner=runner,
            monotonic=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        )

        out = capsys.readouterr().out
        assert "https://login.tailscale.com/a/fromlogs" in out

    def test_run_up_times_out_without_modifying_ssh_config(self, tmp_path: Path):
        ssh_config = tmp_path / "config"

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            cmd = list(args)
            if "up" in cmd:
                return _completed(cmd, returncode=0)
            return _completed(
                cmd,
                returncode=0,
                stdout=json.dumps(
                    {
                        "BackendState": "NeedsLogin",
                        "AuthURL": "https://login.tailscale.com/a/stuck",
                    }
                ),
            )

        now = [0.0]
        with pytest.raises(TimeoutError, match="Tailscale"):
            run_up(
                compose_file=Path("compose.tailscale-proxy.yaml"),
                ssh_config=ssh_config,
                port=1055,
                proxy_command="nc -X 5 -x 127.0.0.1:1055 %h %p",
                timeout_seconds=2.0,
                runner=runner,
                monotonic=lambda: now[0],
                sleep=lambda s: now.__setitem__(0, now[0] + s),
            )

        assert not ssh_config.exists()

    def test_run_down_stops_compose_and_removes_ssh_config_block(self, tmp_path: Path):
        ssh_config = tmp_path / "config"
        ssh_config.write_text("Host keep\n    User alice\n", encoding="utf-8")
        install_ssh_config(ssh_config, "nc -X 5 -x 127.0.0.1:1055 %h %p")

        calls: list[list[str]] = []

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return _completed(args, returncode=0)

        run_down(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            ssh_config=ssh_config,
            remove_volumes=True,
            runner=runner,
        )

        assert calls == [
            [
                "docker",
                "compose",
                "-f",
                "compose.tailscale-proxy.yaml",
                "--profile",
                "desktop",
                "down",
                "-v",
            ]
        ]
        assert ssh_config.read_text(encoding="utf-8") == "Host keep\n    User alice\n"

    def test_cli_ssh_install_and_remove_round_trip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        ssh_config = tmp_path / "config"
        monkeypatch.delenv("ML_TS_SOCKS5_PORT", raising=False)

        rc_install = main(
            [
                "ssh-install",
                "--ssh-config",
                str(ssh_config),
                "--proxy-command",
                "nc -X 5 -x 127.0.0.1:1055 %h %p",
            ]
        )
        assert rc_install == 0
        assert BLOCK_START in ssh_config.read_text(encoding="utf-8")

        rc_remove = main(["ssh-remove", "--ssh-config", str(ssh_config)])
        assert rc_remove == 0
        assert BLOCK_START not in ssh_config.read_text(encoding="utf-8")
        assert os.path.exists(ssh_config)
