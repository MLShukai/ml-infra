"""Tests for ``machines.yaml``, ``provision/pve_iso/``, and ``provision/smb_container/``."""

import configparser
import os
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from mlgate_core.machines import parse_machines_data

REPO_ROOT = Path(__file__).resolve().parents[2]
MACHINES_YAML = REPO_ROOT / "machines.yaml"
BUILD_ISO_SH = REPO_ROOT / "provision" / "pve_iso" / "build_iso.sh"
SMB_DIR = REPO_ROOT / "provision" / "smb_container"


class TestMachinesYaml:
    def test_machines_yaml_parses_with_v2_schema(self):
        raw = cast(object, yaml.safe_load(MACHINES_YAML.read_text(encoding="utf-8")))
        assert isinstance(raw, dict)
        cfg = parse_machines_data(cast(dict[str, object], raw))

        assert "pve-3070-a" in cfg.nodes
        assert cfg.nodes["pve-3070-a"].ip == "192.168.200.201"
        assert cfg.nodes["pve-3070-a"].mac == "98:03:9b:c7:1e:d4"
        assert set(cfg.gpu_types) == {
            "rtx-4060",
            "rtx-5070ti",
            "rtx-4090",
            "rtx-3070",
            "radeon-pro-r9700",
            "rx-9060xt",
        }
        assert cfg.gpu_types["rtx-4090"].vendor == "nvidia"
        assert cfg.gpu_types["rtx-4090"].vram_gb == 24
        assert cfg.gpu_types["radeon-pro-r9700"].vendor == "amd"
        assert cfg.gpu_types["radeon-pro-r9700"].vram_gb == 32

        assert {
            "4060-1",
            "4060-2",
            "radeon-set",
            "5070ti-1",
            "4090-1",
            "4090-2",
            "4090-4",
            "4090-6",
            "3070-1",
            "3070-2",
            "3070-4",
            "3070-8",
        }.issubset(set(cfg.flavors))
        assert cfg.flavors["radeon-set"].gpus == {
            "radeon-pro-r9700": 1,
            "rx-9060xt": 1,
        }


class TestBuildIsoScript:
    def test_build_iso_is_executable_and_valid_bash(self):
        assert BUILD_ISO_SH.is_file()
        assert os.access(BUILD_ISO_SH, os.X_OK)

        syntax = subprocess.run(
            ["bash", "-n", str(BUILD_ISO_SH)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

    def test_build_iso_contains_http_fetch_and_no_secrets_or_node_ips(self):
        text = BUILD_ISO_SH.read_text(encoding="utf-8")
        assert "--fetch-from http" in text
        assert "/pve-install" in text
        assert "ssh-ed25519" not in text
        assert "ssh-rsa" not in text
        assert "PRIVATE KEY" not in text
        assert "password" not in text.lower()
        assert "192.168.200.2:" in text
        assert "192.168.200.21" not in text

    def test_build_iso_errors_when_assistant_missing(self, tmp_path: Path):
        src_iso = tmp_path / "source.iso"
        src_iso.write_bytes(b"iso")
        out_iso = tmp_path / "out.iso"

        empty_bin = tmp_path / "empty_bin"
        empty_bin.mkdir()
        env = {
            "PATH": f"{empty_bin}:/usr/bin:/bin",
            "SOURCE_ISO": str(src_iso),
            "OUTPUT_ISO": str(out_iso),
        }
        # Only verify missing assistant if not installed in system /usr/bin:/bin.
        if (Path("/usr/bin/proxmox-auto-install-assistant")).exists() or (
            Path("/bin/proxmox-auto-install-assistant")
        ).exists():
            pytest.skip("proxmox-auto-install-assistant installed globally")

        result = subprocess.run(
            [str(BUILD_ISO_SH)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "proxmox-auto-install-assistant" in result.stderr

    def test_build_iso_errors_when_source_iso_missing(self, tmp_path: Path):
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        assistant = fake_bin / "proxmox-auto-install-assistant"
        assistant.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        assistant.chmod(0o755)

        result = subprocess.run(
            [
                str(BUILD_ISO_SH),
                "--source",
                str(tmp_path / "missing.iso"),
                "--output",
                str(tmp_path / "out.iso"),
            ],
            env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0
        assert "missing.iso" in result.stderr

    def test_build_iso_invokes_mock_assistant_with_expected_args(self, tmp_path: Path):
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        log_file = tmp_path / "args.log"
        assistant = fake_bin / "proxmox-auto-install-assistant"
        assistant.write_text(
            f'#!/usr/bin/env bash\nprintf \'%s\\n\' "$@" > {str(log_file)!r}\ntouch "$8"\n',
            encoding="utf-8",
        )
        assistant.chmod(0o755)

        src_iso = tmp_path / "pve.iso"
        src_iso.write_bytes(b"fake-iso")
        out_iso = tmp_path / "nested" / "pve-auto.iso"
        fetch_url = "http://192.168.250.2:8880/pve-install"

        result = subprocess.run(
            [
                str(BUILD_ISO_SH),
                "--source",
                str(src_iso),
                "--output",
                str(out_iso),
                "--url",
                fetch_url,
            ],
            env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert out_iso.is_file()
        recorded = log_file.read_text(encoding="utf-8").splitlines()
        assert recorded == [
            "prepare-iso",
            str(src_iso),
            "--fetch-from",
            "http",
            "--url",
            fetch_url,
            "--output",
            str(out_iso),
        ]


class TestSmbContainer:
    def test_dockerfile_installs_packages_and_configures_ssh_keys_only(self):
        dockerfile = (SMB_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM debian:" in dockerfile
        for pkg in (
            "samba",
            "openssh-server",
            "ca-certificates",
            "python3",
            "tini",
        ):
            assert pkg in dockerfile
        for directory in (
            "/srv/ml/users",
            "/srv/ml/datasets",
            "/var/lib/ml-smb",
            "/var/lib/ml-smb/ssh_host_keys",
            "/run/sshd",
        ):
            assert directory in dockerfile
        assert "chmod 1777 /srv/ml/datasets" in dockerfile
        assert "PasswordAuthentication no" in dockerfile
        assert "PidFile /run/ml-smb-ctl.pid" in dockerfile
        assert "rm -f /etc/ssh/ssh_host_*_key" in dockerfile
        assert "cp -p /usr/sbin/sshd /usr/local/sbin/ml-smb-ctl" in dockerfile
        assert "ln -s /usr/sbin/sshd" not in dockerfile
        assert "19999" in dockerfile

    def test_smb_conf_defines_smb3_nas_and_datasets(self):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(SMB_DIR / "smb.conf", encoding="utf-8")

        assert set(parser.sections()) >= {"global", "nas", "datasets"}

        global_sec = parser["global"]
        assert global_sec["server min protocol"] == "SMB3"
        assert global_sec["map to guest"] == "never"
        assert global_sec["unix extensions"] == "no"
        assert global_sec["ea support"] == "yes"

        nas_sec = parser["nas"]
        assert nas_sec["path"] == "/srv/ml/users/%U"
        assert nas_sec["browsable"] == "no"
        assert nas_sec["read only"] == "no"
        assert nas_sec["valid users"] == "%U"
        assert nas_sec["force user"] == "%U"
        assert nas_sec["force group"] == "%U"
        assert nas_sec["create mask"] == "0600"
        assert nas_sec["directory mask"] == "0700"

        datasets_sec = parser["datasets"]
        assert datasets_sec["path"] == "/srv/ml/datasets"
        assert datasets_sec["browsable"] == "yes"
        assert datasets_sec["read only"] == "no"
        assert "@mlusers" in datasets_sec["valid users"]
        assert datasets_sec["force create mode"] == "0644"
        assert datasets_sec["force directory mode"] == "0755"

    def test_entrypoint_is_executable_valid_bash_and_rehydrates_accounts(self):
        entrypoint = SMB_DIR / "entrypoint.sh"
        assert entrypoint.is_file()
        assert os.access(entrypoint, os.X_OK)

        syntax = subprocess.run(
            ["bash", "-n", str(entrypoint)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        text = entrypoint.read_text(encoding="utf-8")
        assert "chmod 0755 /srv/ml/users" in text
        assert "chmod 1777 /srv/ml/datasets" in text
        assert "groupadd -g 19999 mlusers" in text
        assert "/etc/ml-smb/authorized_keys" in text
        assert "/var/lib/ml-smb/users.json" in text
        assert "/var/lib/ml-smb/ssh_host_keys" in text
        assert "smbpasswd" in text
        assert '"-s"' in text and '"-a"' in text
        assert "/usr/local/sbin/ml-smb-ctl" in text
        assert "/usr/sbin/sshd" not in text
        assert "-D" in text and "-e" in text
        assert "/run/ml-smb-ctl.pid" in text
        assert "trap " in text and "TERM" in text and "INT" in text
        assert "smbd --foreground --no-process-group" in text

    def test_compose_smb_yaml_configures_macvlan_volumes_and_healthcheck(self):
        compose_path = SMB_DIR / "compose.smb.yaml"
        raw = cast(
            dict[str, Any],
            yaml.safe_load(compose_path.read_text(encoding="utf-8")),
        )
        services = cast(dict[str, Any], raw["services"])
        assert "ml-smb" in services
        svc = cast(dict[str, Any], services["ml-smb"])

        volumes = [str(v) for v in cast(list[object], svc["volumes"])]
        for expected_mount in (
            ":/srv/ml/users",
            ":/srv/ml/datasets",
            ":/var/lib/samba/private",
            ":/etc/samba",
            ":/var/lib/ml-smb",
        ):
            assert any(expected_mount in v for v in volumes), expected_mount

        svc_networks = cast(dict[str, Any], svc["networks"])
        ml_lan_cfg = cast(dict[str, Any], svc_networks["ml_lan"])
        assert "192.168.200.3" in str(ml_lan_cfg["ipv4_address"])

        healthcheck = cast(dict[str, Any], svc["healthcheck"])
        hc_test = " ".join(
            str(part) for part in cast(list[object], healthcheck["test"])
        )
        assert "testparm" in hc_test or "smbclient" in hc_test
        assert "smbcontrol smbd ping" in hc_test
        assert "/run/ml-smb-ctl.pid" in hc_test
        assert "ml-smb-ctl" in hc_test
        assert "$" not in hc_test

        top_networks = cast(dict[str, Any], raw["networks"])
        ml_lan = cast(dict[str, Any], top_networks["ml_lan"])
        assert ml_lan["driver"] == "macvlan"
        assert "MACVLAN_PARENT" in str(
            cast(dict[str, Any], ml_lan["driver_opts"])["parent"]
        )
        ipam_cfg = cast(list[dict[str, Any]], ml_lan["ipam"]["config"])[0]
        assert "192.168.200.0/22" in str(ipam_cfg["subnet"])
        assert "192.168.200.1" in str(ipam_cfg["gateway"])


class TestSmbUpdaterArtifacts:
    def test_dockerfile_updater_installs_runtime_and_copies_script(self):
        dockerfile_path = SMB_DIR / "Dockerfile.updater"
        assert dockerfile_path.is_file()
        text = dockerfile_path.read_text(encoding="utf-8")
        assert "FROM docker:" in text
        for pkg in ("python3", "git", "ca-certificates", "tini"):
            assert pkg in text
        assert "COPY updater.py /usr/local/bin/updater.py" in text
        assert "/usr/local/bin/updater.py" in text

    def test_compose_defines_ml_smb_updater_without_macvlan(self):
        compose_path = SMB_DIR / "compose.smb.yaml"
        raw = cast(
            dict[str, Any],
            yaml.safe_load(compose_path.read_text(encoding="utf-8")),
        )
        services = cast(dict[str, Any], raw["services"])
        assert "ml-smb-updater" in services
        updater_svc = cast(dict[str, Any], services["ml-smb-updater"])

        assert updater_svc["container_name"] == "ml-smb-updater"
        assert updater_svc["restart"] == "unless-stopped"
        assert "networks" not in updater_svc

        volumes = [str(v) for v in cast(list[object], updater_svc["volumes"])]
        assert any("/var/run/docker.sock:/var/run/docker.sock" in v for v in volumes)
        assert any(":/var/lib/ml-smb" in v for v in volumes)

        env = cast(dict[str, Any], updater_svc["environment"])
        for key in (
            "ML_SMB_AUTO_UPDATE",
            "ML_SMB_UPDATE_INTERVAL_SECONDS",
            "ML_SMB_AUTHORIZED_KEYS",
            "MACVLAN_PARENT",
            "SMB_USERS_VOLUME",
            "SMB_DATASETS_VOLUME",
            "SMB_STATE_VOLUME",
        ):
            assert key in env, key
