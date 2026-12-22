"""Contract tests for the client-side Docker Tailscale + WireGuard gateway."""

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
PROXY_DIR = REPO_ROOT / "provision" / "tailscale_proxy"


def _load_compose() -> dict[str, Any]:
    raw = cast(object, yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8")))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _normalize_mapping(block: object) -> dict[str, str]:
    if isinstance(block, dict):
        return {str(k): str(v) for k, v in cast(dict[object, object], block).items()}
    if isinstance(block, list):
        result: dict[str, str] = {}
        for item in cast(list[object], block):
            key, _, val = str(item).partition("=")
            result[key] = val
        return result
    raise AssertionError(f"Unexpected mapping block: {block!r}")


class TestTailscaleProxyCompose:
    def test_compose_file_declares_single_gateway_service_and_state_volumes(self):
        assert COMPOSE_PATH.is_file()
        data = _load_compose()

        assert data["name"] == "ml-infra-tailscale-proxy"
        services = cast(dict[str, Any], data["services"])
        assert set(services) == {"ts-proxy"}

        volumes = cast(dict[str, Any], data["volumes"])
        assert set(volumes) == {
            "ml-infra-tailscale-proxy-state",
            "ml-infra-tailscale-wg-state",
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

    def test_ts_proxy_configures_tun_mode_wireguard_udp_gateway(self):
        data = _load_compose()
        svc = cast(dict[str, Any], cast(dict[str, Any], data["services"])["ts-proxy"])

        build = cast(dict[str, Any], svc["build"])
        assert build["context"] == "provision/tailscale_proxy"
        assert build["dockerfile"] == "Dockerfile"
        assert svc["restart"] == "unless-stopped"
        assert "NET_ADMIN" in cast(list[object], svc["cap_add"])
        assert "/dev/net/tun:/dev/net/tun" in cast(list[object], svc["devices"])

        sysctls = _normalize_mapping(svc["sysctls"])
        assert sysctls["net.ipv4.ip_forward"] == "1"

        env = _normalize_mapping(svc["environment"])
        assert env["TS_STATE_DIR"] == "/var/lib/tailscale"
        assert env["TS_USERSPACE"].lower() == "false"
        assert "--accept-routes" in env["TS_EXTRA_ARGS"].split()
        assert env["ML_WG_PORT"] == "${ML_WG_PORT:-51820}"
        assert env["ML_WG_MTU"] == "${ML_WG_MTU:-1280}"

        ports = [str(p) for p in cast(list[object], svc["ports"])]
        assert ports == ["127.0.0.1:${ML_WG_PORT:-51820}:51820/udp"]

        volumes = [str(v) for v in cast(list[object], svc["volumes"])]
        assert "ml-infra-tailscale-proxy-state:/var/lib/tailscale" in volumes
        assert "ml-infra-tailscale-wg-state:/var/lib/wireguard" in volumes

        hc_test = " ".join(
            str(part)
            for part in cast(
                list[object], cast(dict[str, Any], svc["healthcheck"])["test"]
            )
        )
        assert "tailscale" in hc_test
        assert "--socket=/tmp/tailscaled.sock" in hc_test
        assert "status" in hc_test

    def test_dockerfile_and_entrypoint_setup_wireguard_and_nat(self):
        dockerfile = (PROXY_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM tailscale/tailscale:stable" in dockerfile
        assert "wireguard-tools" in dockerfile
        assert "wireguard-go" in dockerfile
        assert "entrypoint.sh" in dockerfile

        entrypoint = PROXY_DIR / "entrypoint.sh"
        assert entrypoint.is_file()
        assert os.access(entrypoint, os.X_OK)

        syntax = subprocess.run(
            ["sh", "-n", str(entrypoint)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        script = entrypoint.read_text(encoding="utf-8")
        assert "wg genkey" in script
        assert "wireguard-go" in script
        assert "10.200.200.1/24" in script
        assert "10.200.200.2/32" in script
        assert "192.168.200.0/22" in script
        assert "MASQUERADE" in script
        assert "TCPMSS" in script
        assert "exec /usr/local/bin/containerboot" in script

    def test_docker_compose_config_validates_gateway_service(self):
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

        res = subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_PATH), "config", "--services"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.splitlines() == ["ts-proxy"]


class TestTailscaleProxyJustRecipes:
    def test_justfile_defines_all_tailscale_gateway_recipes(self):
        text = JUSTFILE_PATH.read_text(encoding="utf-8")
        assert (
            'set windows-shell := ["C:/Program Files/Git/bin/bash.exe", "-cu"]' in text
        )
        assert "compose.tailscale-proxy.yaml" in text
        for recipe in (
            "ts-up ",
            "ts-wg-up:",
            "ts-wg-down:",
            "ts-logs:",
            "ts-status:",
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
                ["ts-wg-up"],
                ["provision/tailscale_proxy/proxy_ctl.py", "wg-up"],
            ),
            (
                ["ts-wg-down"],
                ["provision/tailscale_proxy/proxy_ctl.py", "wg-down"],
            ),
            (
                ["ts-logs"],
                ["compose.tailscale-proxy.yaml", "logs -f", "ts-proxy"],
            ),
            (
                ["ts-status"],
                ["provision/tailscale_proxy/proxy_ctl.py", "status"],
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
    def test_just_dry_run_renders_expected_commands(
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
