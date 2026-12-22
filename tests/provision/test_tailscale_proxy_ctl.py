"""Unit and contract tests for ``provision/tailscale_proxy/proxy_ctl.py``."""

import json
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from provision.tailscale_proxy.proxy_ctl import (
    DEFAULT_WG_CONFIG,
    main,
    run_down,
    run_status,
    run_up,
    run_wg_toggle,
)

_SAMPLE_CLIENT_CONF = (
    "[Interface]\n"
    "PrivateKey = fake-client-private-key\n"
    "Address = 10.200.200.2/32\n"
    "MTU = 1280\n\n"
    "[Peer]\n"
    "PublicKey = fake-server-public-key\n"
    "Endpoint = 127.0.0.1:51820\n"
    "AllowedIPs = 10.200.200.1/32, 192.168.200.0/22\n"
    "PersistentKeepalive = 25\n"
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


class TestRunUpAndConfigExport:
    def test_default_wg_config_name_fits_linux_ifname_limit(self):
        assert DEFAULT_WG_CONFIG.parent == Path("artifacts")
        assert DEFAULT_WG_CONFIG.suffix == ".conf"
        assert len(DEFAULT_WG_CONFIG.stem) <= 15

    def test_run_up_builds_waits_for_login_and_exports_private_wg_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        wg_config = tmp_path / "artifacts" / "ml-infra-wg.conf"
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
            if "cat" in cmd:
                return _completed(cmd, returncode=0, stdout=_SAMPLE_CLIENT_CONF)
            raise AssertionError(f"Unexpected command: {cmd}")

        now = [0.0]
        run_up(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            wg_config=wg_config,
            timeout_seconds=30.0,
            runner=runner,
            monotonic=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
            platform="darwin",
        )

        assert calls[0] == [
            "docker",
            "compose",
            "-f",
            "compose.tailscale-proxy.yaml",
            "up",
            "-d",
            "--build",
        ]
        assert wg_config.is_file()
        assert stat.S_IMODE(wg_config.stat().st_mode) == 0o600
        assert wg_config.read_text(encoding="utf-8") == _SAMPLE_CLIENT_CONF

        out = capsys.readouterr().out
        assert "https://login.tailscale.com/a/example123" in out
        assert "ML Infra" in out
        assert "100.64.0.42" in out
        assert str(wg_config) in out

    def test_run_up_falls_back_to_logs_for_auth_url(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        wg_config = tmp_path / "ml-infra-wg.conf"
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
                        {"BackendState": "Running", "TailscaleIPs": ["100.64.0.77"]}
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
                    stdout="To authenticate, visit:\n  https://login.tailscale.com/a/fromlogs\n",
                )
            if "cat" in cmd:
                return _completed(cmd, returncode=0, stdout=_SAMPLE_CLIENT_CONF)
            raise AssertionError(f"Unexpected command: {cmd}")

        now = [0.0]
        run_up(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            wg_config=wg_config,
            timeout_seconds=30.0,
            runner=runner,
            monotonic=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
            platform="linux",
        )

        out = capsys.readouterr().out
        assert "https://login.tailscale.com/a/fromlogs" in out
        assert "just ts-wg-up" in out

    def test_run_up_times_out_without_writing_wg_config(self, tmp_path: Path):
        wg_config = tmp_path / "ml-infra-wg.conf"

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
                wg_config=wg_config,
                timeout_seconds=2.0,
                runner=runner,
                monotonic=lambda: now[0],
                sleep=lambda s: now.__setitem__(0, now[0] + s),
            )

        assert not wg_config.exists()


class TestRunDownStatusAndWgToggle:
    def test_run_down_keeps_wg_config_by_default_and_removes_on_volumes_reset(
        self, tmp_path: Path
    ):
        wg_config = tmp_path / "ml-infra-wg.conf"
        wg_config.write_text(_SAMPLE_CLIENT_CONF, encoding="utf-8")
        calls: list[list[str]] = []

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return _completed(args, returncode=0)

        run_down(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            wg_config=wg_config,
            remove_volumes=False,
            runner=runner,
        )
        assert calls[-1] == [
            "docker",
            "compose",
            "-f",
            "compose.tailscale-proxy.yaml",
            "down",
        ]
        assert wg_config.exists()

        run_down(
            compose_file=Path("compose.tailscale-proxy.yaml"),
            wg_config=wg_config,
            remove_volumes=True,
            runner=runner,
        )
        assert calls[-1] == [
            "docker",
            "compose",
            "-f",
            "compose.tailscale-proxy.yaml",
            "down",
            "-v",
        ]
        assert not wg_config.exists()

    def test_run_status_prints_tailscale_and_wireguard_outputs(
        self, capsys: pytest.CaptureFixture[str]
    ):
        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            cmd = list(args)
            if "tailscale" in cmd:
                return _completed(cmd, stdout="100.64.0.42 ml-infra-gw linux -")
            if "wg" in cmd:
                return _completed(cmd, stdout="interface: wg0\n  listening port: 51820")
            raise AssertionError(f"Unexpected command: {cmd}")

        run_status(compose_file=Path("compose.tailscale-proxy.yaml"), runner=runner)
        out = capsys.readouterr().out
        assert "100.64.0.42" in out
        assert "interface: wg0" in out

    def test_run_wg_toggle_invokes_sudo_wg_quick_on_unix(self, tmp_path: Path):
        wg_config = tmp_path / "ml-infra-wg.conf"
        wg_config.write_text(_SAMPLE_CLIENT_CONF, encoding="utf-8")
        calls: list[list[str]] = []

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return _completed(args, returncode=0)

        run_wg_toggle(
            "up",
            wg_config=wg_config,
            which=lambda name: f"/usr/bin/{name}",
            runner=runner,
            platform="linux",
            geteuid=lambda: 1000,
        )
        assert calls == [["sudo", "/usr/bin/wg-quick", "up", str(wg_config.resolve())]]

    def test_run_wg_toggle_on_macos_uses_homebrew_bash_and_preserves_path(
        self, tmp_path: Path
    ):
        wg_config = tmp_path / "ml-infra-wg.conf"
        wg_config.write_text(_SAMPLE_CLIENT_CONF, encoding="utf-8")
        fake_brew_bin = tmp_path / "opt" / "homebrew" / "bin"
        fake_brew_bin.mkdir(parents=True)
        fake_bash = fake_brew_bin / "bash"
        fake_bash.write_text("", encoding="utf-8")
        fake_wg_quick = fake_brew_bin / "wg-quick"
        fake_wg_quick.write_text("", encoding="utf-8")

        calls: list[list[str]] = []

        def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return _completed(args, returncode=0)

        run_wg_toggle(
            "up",
            wg_config=wg_config,
            which=lambda name: str(fake_wg_quick) if name == "wg-quick" else None,
            runner=runner,
            platform="darwin",
            geteuid=lambda: 1000,
            macos_bash_candidates=(fake_bash,),
        )
        assert len(calls) == 1
        cmd = calls[0]
        assert cmd[:2] == ["sudo", "env"]
        assert cmd[2].startswith(f"PATH={fake_brew_bin}:")
        assert cmd[3:] == [
            str(fake_bash),
            str(fake_wg_quick),
            "up",
            str(wg_config.resolve()),
        ]

    def test_run_wg_toggle_on_macos_errors_when_bash4_missing(self, tmp_path: Path):
        wg_config = tmp_path / "ml-infra-wg.conf"
        wg_config.write_text(_SAMPLE_CLIENT_CONF, encoding="utf-8")
        fake_wg_quick = tmp_path / "isolated_bin" / "wg-quick"
        with pytest.raises(RuntimeError, match="brew install bash"):
            run_wg_toggle(
                "up",
                wg_config=wg_config,
                which=lambda name: str(fake_wg_quick) if name == "wg-quick" else None,
                platform="darwin",
                macos_bash_candidates=(tmp_path / "missing-bash",),
            )

    def test_run_wg_toggle_errors_clearly_when_config_or_wg_quick_missing(
        self, tmp_path: Path
    ):
        with pytest.raises(RuntimeError, match="just ts-up"):
            run_wg_toggle("up", wg_config=tmp_path / "missing.conf", platform="linux")

        wg_config = tmp_path / "ml-infra-wg.conf"
        wg_config.write_text(_SAMPLE_CLIENT_CONF, encoding="utf-8")
        with pytest.raises(RuntimeError, match="wg-quick"):
            run_wg_toggle(
                "up",
                wg_config=wg_config,
                which=lambda _: None,
                platform="darwin",
            )

        with pytest.raises(RuntimeError, match="WireGuard"):
            run_wg_toggle("up", wg_config=wg_config, platform="win32")

    def test_cli_returns_nonzero_when_wg_config_missing(self, tmp_path: Path):
        rc = main(["wg-up", "--wg-config", str(tmp_path / "missing.conf")])
        assert rc == 1
