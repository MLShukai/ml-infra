"""Contract tests for the client-side Docker Tailscale proxy compose file."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = REPO_ROOT / "compose.tailscale-proxy.yaml"
JUSTFILE_PATH = REPO_ROOT / "justfile"

_SUNSHINE_TCP_PORTS = (47984, 47989, 47990, 48010)
_SUNSHINE_UDP_PORTS = (47998, 47999, 48000, 48002, 48010)


def _load_compose() -> dict[str, Any]:
    raw = cast(object, yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8")))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _normalize_env(env_block: object) -> dict[str, str]:
    if isinstance(env_block, dict):
        return {
            str(k): str(v) for k, v in cast(dict[object, object], env_block).items()
        }
    if isinstance(env_block, list):
        result: dict[str, str] = {}
        for item in cast(list[object], env_block):
            key, _, val = str(item).partition("=")
            result[key] = val
        return result
    raise AssertionError(f"Unexpected environment block: {env_block!r}")


class TestTailscaleProxyCompose:
    def test_compose_file_declares_expected_services_and_volumes(self):
        assert COMPOSE_PATH.is_file()
        data = _load_compose()

        assert data["name"] == "ml-infra-tailscale-proxy"
        services = cast(dict[str, Any], data["services"])
        assert set(services) == {"ts-proxy", "ts-desktop"}

        volumes = cast(dict[str, Any], data["volumes"])
        assert set(volumes) == {
            "ml-infra-tailscale-proxy-state",
            "ml-infra-tailscale-desktop-state",
        }

    def test_all_published_ports_bind_to_loopback_and_no_secrets_or_privileged(self):
        text = COMPOSE_PATH.read_text(encoding="utf-8")
        assert "tskey-" not in text
        assert "PRIVATE KEY" not in text

        data = _load_compose()
        services = cast(dict[str, Any], data["services"])
        for svc_name, svc_obj in services.items():
            svc = cast(dict[str, Any], svc_obj)
            assert not svc.get("privileged", False), svc_name
            ports = [str(p) for p in cast(list[object], svc.get("ports", []))]
            assert ports, f"{svc_name} must publish at least one loopback port"
            for mapping in ports:
                assert mapping.startswith("127.0.0.1:"), (
                    f"{svc_name} port must bind to 127.0.0.1 only: {mapping}"
                )

    def test_ts_proxy_configures_userspace_socks5_http_proxy_with_accept_routes(self):
        data = _load_compose()
        svc = cast(dict[str, Any], cast(dict[str, Any], data["services"])["ts-proxy"])

        assert "profiles" not in svc
        assert str(svc["image"]).startswith("tailscale/tailscale:")
        assert svc["restart"] == "unless-stopped"
        assert "cap_add" not in svc
        assert "devices" not in svc
        assert "sysctls" not in svc

        env = _normalize_env(svc["environment"])
        assert env["TS_STATE_DIR"] == "/var/lib/tailscale"
        assert env["TS_USERSPACE"].lower() == "true"
        assert env["TS_SOCKS5_SERVER"] == "0.0.0.0:1055"
        assert env["TS_OUTBOUND_HTTP_PROXY_LISTEN"] == "0.0.0.0:1056"
        assert "--accept-routes" in env["TS_EXTRA_ARGS"].split()

        ports = [str(p) for p in cast(list[object], svc["ports"])]
        assert any(p.endswith(":1055") or p.endswith(":1055/tcp") for p in ports)
        assert any(p.endswith(":1056") or p.endswith(":1056/tcp") for p in ports)

        volumes = [str(v) for v in cast(list[object], svc["volumes"])]
        assert "ml-infra-tailscale-proxy-state:/var/lib/tailscale" in volumes

        hc_test = " ".join(
            str(part)
            for part in cast(
                list[object], cast(dict[str, Any], svc["healthcheck"])["test"]
            )
        )
        assert "tailscale" in hc_test
        assert "--socket=/tmp/tailscaled.sock" in hc_test
        assert "status" in hc_test

    def test_ts_desktop_configures_desktop_profile_egress_for_sunshine_and_rdp(self):
        data = _load_compose()
        svc = cast(dict[str, Any], cast(dict[str, Any], data["services"])["ts-desktop"])

        assert svc["profiles"] == ["desktop"]
        assert str(svc["image"]).startswith("tailscale/tailscale:")
        assert svc["restart"] == "unless-stopped"
        assert "NET_ADMIN" in cast(list[object], svc["cap_add"])
        assert "/dev/net/tun:/dev/net/tun" in cast(list[object], svc["devices"])

        sysctls = _normalize_env(svc["sysctls"])
        assert sysctls["net.ipv4.ip_forward"] == "1"

        env = _normalize_env(svc["environment"])
        assert env["TS_STATE_DIR"] == "/var/lib/tailscale"
        assert env["TS_USERSPACE"].lower() == "false"
        assert env["TS_TAILNET_TARGET_IP"] == "${ML_DESKTOP_HOST:-}"
        assert "--accept-routes" in env["TS_EXTRA_ARGS"].split()

        entrypoint = " ".join(
            str(part) for part in cast(list[object], svc["entrypoint"])
        )
        assert "$${TS_TAILNET_TARGET_IP:?" in entrypoint
        assert "exec /usr/local/bin/containerboot" in entrypoint

        volumes = [str(v) for v in cast(list[object], svc["volumes"])]
        assert "ml-infra-tailscale-desktop-state:/var/lib/tailscale" in volumes

        ports = [str(p) for p in cast(list[object], svc["ports"])]
        assert any(p.endswith(":3389/tcp") for p in ports)
        for tcp_port in _SUNSHINE_TCP_PORTS:
            assert f"127.0.0.1:{tcp_port}:{tcp_port}/tcp" in ports
        for udp_port in _SUNSHINE_UDP_PORTS:
            assert f"127.0.0.1:{udp_port}:{udp_port}/udp" in ports

        hc_test = " ".join(
            str(part)
            for part in cast(
                list[object], cast(dict[str, Any], svc["healthcheck"])["test"]
            )
        )
        assert "tailscale" in hc_test
        assert "--socket=/tmp/tailscaled.sock" in hc_test
        assert "status" in hc_test

    def test_docker_compose_config_validates_default_and_desktop_profiles(self):
        if shutil.which("docker") is None:
            pytest.skip("docker CLI not installed")
        probe = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            pytest.skip("docker compose plugin not available")

        default_res = subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "--services"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert default_res.returncode == 0, default_res.stderr
        assert default_res.stdout.splitlines() == ["ts-proxy"]

        desktop_env = {**os.environ, "ML_DESKTOP_HOST": "198.51.100.10"}
        desktop_res = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(COMPOSE_PATH),
                "--profile",
                "desktop",
                "config",
                "--services",
            ],
            env=desktop_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert desktop_res.returncode == 0, desktop_res.stderr
        assert set(desktop_res.stdout.splitlines()) == {"ts-proxy", "ts-desktop"}


class TestTailscaleProxyJustRecipes:
    def test_justfile_defines_all_tailscale_proxy_recipes(self):
        text = JUSTFILE_PATH.read_text(encoding="utf-8")
        assert (
            'set windows-shell := ["C:/Program Files/Git/bin/bash.exe", "-cu"]' in text
        )
        assert "compose.tailscale-proxy.yaml" in text
        for recipe in (
            "ts-up ",
            "ts-logs ",
            "ts-status ",
            "ts-desktop ",
            "ts-desktop-stop:",
            "ts-down ",
        ):
            assert recipe in text, recipe

    @pytest.mark.parametrize(
        ("args", "expected_substrings"),
        [
            (
                ["ts-up"],
                [
                    "provision/tailscale_proxy/proxy_ctl.py",
                    "up",
                    "--compose-file",
                    "compose.tailscale-proxy.yaml",
                ],
            ),
            (
                ["ts-logs"],
                [
                    "compose.tailscale-proxy.yaml",
                    "--profile desktop",
                    "logs -f",
                    "ts-proxy",
                ],
            ),
            (
                ["ts-logs", "ts-desktop"],
                ["compose.tailscale-proxy.yaml", "logs -f", "ts-desktop"],
            ),
            (
                ["ts-status"],
                [
                    "compose.tailscale-proxy.yaml",
                    "exec",
                    "ts-proxy",
                    "tailscale --socket=/tmp/tailscaled.sock status",
                ],
            ),
            (
                ["ts-desktop", "198.51.100.10"],
                [
                    "ML_DESKTOP_HOST=",
                    "198.51.100.10",
                    "compose.tailscale-proxy.yaml",
                    "--profile desktop",
                    "up -d",
                ],
            ),
            (
                ["ts-desktop-stop"],
                [
                    "compose.tailscale-proxy.yaml",
                    "--profile desktop",
                    "stop ts-desktop",
                ],
            ),
            (
                ["ts-down"],
                [
                    "provision/tailscale_proxy/proxy_ctl.py",
                    "down",
                    "--compose-file",
                    "compose.tailscale-proxy.yaml",
                ],
            ),
            (
                ["ts-down", "-v"],
                [
                    "provision/tailscale_proxy/proxy_ctl.py",
                    "down",
                    "--compose-file",
                    "compose.tailscale-proxy.yaml",
                    "-v",
                ],
            ),
        ],
    )
    def test_just_dry_run_renders_expected_compose_commands(
        self, args: list[str], expected_substrings: list[str]
    ):
        if shutil.which("just") is None:
            pytest.skip("just CLI not installed")
        res = subprocess.run(
            ["just", "--dry-run", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        rendered = res.stdout + res.stderr
        for expected in expected_substrings:
            assert expected in rendered, f"{expected!r} not in {rendered!r}"
