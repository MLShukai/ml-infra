"""Tests for environment configuration loading and repository declarative files."""

from pathlib import Path
from typing import cast

import pytest
import yaml
from pydantic import ValidationError

from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import load_settings
from mlgate_core.machines import parse_machines_data

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"


class TestAppSettings:
    def test_loads_dev_defaults_from_repo_config(self):
        settings = load_settings(config_dir=CONFIG_DIR, environ={})

        assert settings.env == "dev"
        assert settings.notifier == "console"
        assert settings.env_tag == "[dev]"
        assert settings.ssh.admin_user == "gop"
        assert settings.ssh.port == 22
        assert settings.ssh.backup_sftp_key_path is None
        assert settings.paths.registry_db == Path("/tmp/ml-gate-dev/registry.db")
        assert settings.paths.git_repo_dir == Path(".")
        assert settings.paths.prometheus_node_targets_path is None
        assert settings.paths.prometheus_vm_targets_path is None
        assert settings.paths.prometheus_alerts_dir is None
        assert settings.paths.storage_textfile_path is None
        assert settings.paths.snapshot_dir == Path("/tmp/ml-gate-dev/snapshot")
        assert settings.paths.backup_textfile_path is None
        assert settings.paths.pve_tokens_file == Path(
            "/tmp/ml-gate-dev/pve-tokens.json"
        )
        assert settings.paths.smb_users_file == Path("/tmp/ml-gate-dev/smb-users.json")
        assert settings.proxmox.verify_ssl is False
        assert settings.proxmox.timeout_s == 30.0
        assert settings.proxmox.task_poll_interval_s == 1.0
        assert settings.proxmox.qga_poll_timeout_s == 120.0
        assert settings.http_install.host == "0.0.0.0"
        assert settings.http_install.port == 8880
        assert settings.smb.host == "127.0.0.1"
        assert settings.smb.ssh_user == "root"
        assert settings.smb.ssh_port == 22
        assert settings.prometheus.reload_url is None
        assert settings.git.remote == "origin"
        assert settings.git.branch == "main"
        assert settings.git.github_repo is None
        assert settings.git.self_update_enabled is False
        assert settings.docs.user_guide_url is None
        assert settings.network.corp_subnet_cidr == "192.168.100.0/23"
        assert settings.network.vm_subnet_cidr == "192.168.248.0/22"

    def test_selects_environment_via_ml_gate_env(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={"ML_GATE_ENV": "test"},
        )

        assert settings.env == "test"
        assert settings.env_tag == "[test]"
        assert settings.paths.registry_db == Path("/tmp/ml-gate-test/registry.db")
        assert settings.paths.snapshot_dir == Path("/tmp/ml-gate-test/snapshot")
        assert settings.paths.pve_tokens_file == Path(
            "/tmp/ml-gate-test/pve-tokens.json"
        )
        assert settings.paths.smb_users_file == Path("/tmp/ml-gate-test/smb-users.json")
        assert settings.smb.host == "192.168.250.3"
        assert settings.network.ml_gate_ip == "192.168.250.2"
        assert settings.network.vm_ip_range_start == "192.168.249.1"
        assert settings.network.vm_ip_range_end == "192.168.249.254"
        assert settings.git.self_update_enabled is False

    def test_overrides_nested_fields_via_mlgate_env_vars(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={
                "MLGATE_DISCORD__CHANNEL_ADMIN": "123456789012345678",
                "MLGATE_DISCORD__CHANNEL_GENERAL": "223456789012345678",
                "MLGATE_PROXMOX__VERIFY_SSL": "true",
                "MLGATE_HTTP_INSTALL__PORT": "18880",
                "MLGATE_SMB__SSH_PORT": "2222",
                "MLGATE_PROMETHEUS__URL": "http://127.0.0.1:19090",
                "MLGATE_PROMETHEUS__RELOAD_URL": "http://127.0.0.1:19090/-/reload",
                "MLGATE_SSH__PORT": "2222",
                "MLGATE_SSH__BACKUP_SFTP_KEY_PATH": "/tmp/sftp_key",
                "MLGATE_PATHS__SNAPSHOT_DIR": "/tmp/custom-snapshot",
                "MLGATE_GIT__SELF_UPDATE_ENABLED": "true",
                "MLGATE_DOCS__USER_GUIDE_URL": "https://discord.com/channels/1/2/3",
                "MLGATE_NETWORK__CORP_SUBNET_CIDR": "10.20.0.0/16",
            },
        )

        assert settings.discord.channel_admin == 123456789012345678
        assert settings.discord.channel_general == 223456789012345678
        assert settings.proxmox.verify_ssl is True
        assert settings.http_install.port == 18880
        assert settings.smb.ssh_port == 2222
        assert settings.prometheus.url == "http://127.0.0.1:19090"
        assert settings.prometheus.reload_url == "http://127.0.0.1:19090/-/reload"
        assert settings.ssh.port == 2222
        assert settings.ssh.backup_sftp_key_path == Path("/tmp/sftp_key")
        assert settings.paths.snapshot_dir == Path("/tmp/custom-snapshot")
        assert settings.git.self_update_enabled is True
        assert settings.docs.user_guide_url == "https://discord.com/channels/1/2/3"
        assert settings.network.corp_subnet_cidr == "10.20.0.0/16"

    def test_rejects_removed_channel_commands_setting(self):
        with pytest.raises(ValueError, match="channel_commands"):
            load_settings(
                config_dir=CONFIG_DIR,
                environ={"MLGATE_DISCORD__CHANNEL_COMMANDS": "123456"},
            )

    def test_reads_secrets_from_environment_only(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={
                "DISCORD_TOKEN": "discord-secret-value",
                "TS_OAUTH_CLIENT_ID": "ts-client-id",
                "TS_OAUTH_CLIENT_SECRET": "ts-client-secret",
                "RESTIC_PASSWORD": "restic-secret-value",
                "PVE_ADMIN_PASSWORD": "pve-admin-secret-value",
            },
        )

        assert settings.discord_token is not None
        assert settings.discord_token.get_secret_value() == "discord-secret-value"
        assert settings.ts_oauth_client_id is not None
        assert settings.ts_oauth_client_id.get_secret_value() == "ts-client-id"
        assert settings.ts_oauth_client_secret is not None
        assert settings.ts_oauth_client_secret.get_secret_value() == "ts-client-secret"
        assert settings.restic_password is not None
        assert settings.restic_password.get_secret_value() == "restic-secret-value"
        assert settings.pve_admin_password is not None
        assert (
            settings.pve_admin_password.get_secret_value() == "pve-admin-secret-value"
        )
        assert "discord-secret-value" not in repr(settings)
        assert "pve-admin-secret-value" not in repr(settings)

    @pytest.mark.parametrize(
        "secret_key",
        [
            "discord_token",
            "ts_oauth_client_id",
            "ts_oauth_client_secret",
            "restic_password",
            "pve_admin_password",
        ],
    )
    def test_rejects_secrets_written_in_toml_file(
        self, tmp_path: Path, secret_key: str
    ):
        (tmp_path / "dev.toml").write_text(
            f'notifier = "console"\n{secret_key} = "leaked-in-toml"\n',
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="environment"):
            load_settings(env="dev", config_dir=tmp_path, environ={})

    def test_prod_requires_discord_token_and_discord_notifier(self):
        with pytest.raises((ValidationError, ValueError), match="DISCORD_TOKEN"):
            load_settings(env="prod", config_dir=CONFIG_DIR, environ={})

        settings = load_settings(
            env="prod",
            config_dir=CONFIG_DIR,
            environ={"DISCORD_TOKEN": "prod-discord-token"},
        )
        assert settings.env == "prod"
        assert settings.notifier == "discord"
        assert settings.env_tag == ""
        assert settings.tailscale.tailnet == "tail070ef0.ts.net"
        assert settings.paths.registry_db == Path("/var/lib/ml-gate/registry.db")
        assert settings.paths.git_repo_dir == Path("/etc/ml-gate/ml-infra")
        assert settings.paths.prometheus_node_targets_path == Path(
            "/etc/prometheus/targets/pve_nodes.json"
        )
        assert settings.paths.prometheus_vm_targets_path == Path(
            "/etc/prometheus/targets/ml_vms.json"
        )
        assert settings.paths.prometheus_alerts_dir == Path("/etc/prometheus/rules")
        assert settings.paths.storage_textfile_path == Path(
            "/var/lib/prometheus/node-exporter/mlgate_node_storage.prom"
        )
        assert settings.paths.snapshot_dir == Path("/var/lib/ml-gate/snapshot")
        assert settings.paths.backup_textfile_path == Path(
            "/var/lib/prometheus/node-exporter/mlgate_backup.prom"
        )
        assert settings.paths.pve_tokens_file == Path("/etc/ml-gate/pve-tokens.json")
        assert settings.paths.smb_users_file == Path("/etc/ml-gate/smb-users.json")
        assert settings.prometheus.reload_url == "http://127.0.0.1:9090/-/reload"
        assert settings.ssh.backup_sftp_key_path == Path(
            "/etc/ml-gate/ssh/backup_sftp_ed25519"
        )
        assert settings.backup.local_repo == Path("/nas-admin/backup/ml-gate")
        assert (
            settings.backup.remote_repo
            == "sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup"
        )
        assert settings.git.github_repo == "MLShukai/ml-infra"
        assert settings.git.self_update_enabled is True
        assert settings.network.ml_gate_ip == "192.168.200.2"
        assert settings.network.smb_ip == "192.168.200.3"
        assert settings.network.gateway_ip == "192.168.200.1"
        assert settings.network.vm_subnet_cidr == "192.168.200.0/22"
        assert settings.network.corp_subnet_cidr == "192.168.100.0/23"
        assert settings.network.vm_ip_range_start == "192.168.201.1"
        assert settings.network.vm_ip_range_end == "192.168.203.254"

    def test_rejects_unknown_config_keys_and_enforces_immutability(
        self, tmp_path: Path
    ):
        (tmp_path / "dev.toml").write_text(
            'notifier = "console"\n[git]\nunknown_option = true\n',
            encoding="utf-8",
        )

        with pytest.raises(ValidationError):
            load_settings(env="dev", config_dir=tmp_path, environ={})

        settings = load_settings(config_dir=CONFIG_DIR, environ={})
        with pytest.raises(ValidationError):
            setattr(settings.git, "branch", "other")

    def test_cli_check_config_succeeds_for_dev(self):
        exit_code = cli_main(
            ["check-config", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={},
        )

        assert exit_code == 0

    def test_loads_dotenv_fallback_only_when_environ_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        repo_dir = tmp_path / "repo"
        cfg_dir = repo_dir / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "dev.toml").write_text('notifier = "console"\n', encoding="utf-8")
        (repo_dir / ".env").write_text(
            "TS_OAUTH_CLIENT_ID=repo-dotenv-id\n", encoding="utf-8"
        )

        cwd_dir = tmp_path / "cwd"
        cwd_dir.mkdir()
        (cwd_dir / ".env").write_text(
            "TS_OAUTH_CLIENT_ID=dotenv-client-id\n"
            "TS_OAUTH_CLIENT_SECRET=dotenv-client-secret\n"
            "MLGATE_TAILSCALE__TAILNET=from-dotenv.ts.net\n"
            "KEY_WITHOUT_VALUE\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(cwd_dir)
        monkeypatch.delenv("TS_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("TS_OAUTH_CLIENT_SECRET", raising=False)
        monkeypatch.setenv("MLGATE_TAILSCALE__TAILNET", "from-os-env.ts.net")

        loaded = load_settings(env="dev", config_dir=cfg_dir)
        assert loaded.ts_oauth_client_id is not None
        assert loaded.ts_oauth_client_id.get_secret_value() == "dotenv-client-id"
        assert loaded.ts_oauth_client_secret is not None
        assert (
            loaded.ts_oauth_client_secret.get_secret_value() == "dotenv-client-secret"
        )
        # os.environ takes precedence over .env
        assert loaded.tailscale.tailnet == "from-os-env.ts.net"

        # Passing explicit environ={} ignores .env and os.environ completely
        isolated = load_settings(env="dev", config_dir=cfg_dir, environ={})
        assert isolated.ts_oauth_client_id is None
        assert isolated.ts_oauth_client_secret is None
        assert isolated.tailscale.tailnet == "dev.example.ts.net"

        # When cwd has no .env, fallback checks base_dir.parent / ".env"
        empty_cwd = tmp_path / "empty-cwd"
        empty_cwd.mkdir()
        monkeypatch.chdir(empty_cwd)
        from_repo_dotenv = load_settings(env="dev", config_dir=cfg_dir)
        assert from_repo_dotenv.ts_oauth_client_id is not None
        assert (
            from_repo_dotenv.ts_oauth_client_id.get_secret_value() == "repo-dotenv-id"
        )


class TestRepoDeclarativeFiles:
    def test_machines_yaml_matches_v2_schema(self):
        raw = yaml.safe_load((REPO_ROOT / "machines.yaml").read_text(encoding="utf-8"))

        assert isinstance(raw, dict)
        assert {"gpu_types", "nodes", "flavors"} <= set(raw)
        assert isinstance(raw["gpu_types"], dict)
        assert isinstance(raw["nodes"], dict)
        assert isinstance(raw["flavors"], dict)

        parsed = parse_machines_data(cast(dict[str, object], raw))
        assert len(parsed.gpu_types) >= 1
        assert all(
            g.power_limit_watts is not None and g.power_limit_watts > 0
            for g in parsed.gpu_types.values()
        )
        assert len(parsed.flavors) >= 1

    def test_prometheus_alert_rules_cover_all_spec_alerts(self):
        raw = yaml.safe_load(
            (REPO_ROOT / "alerts" / "mlgate.rules.yml").read_text(encoding="utf-8")
        )

        rules = [
            rule["alert"]
            for group in raw["groups"]
            for rule in group["rules"]
            if "alert" in rule
        ]
        assert set(rules) == {
            "NodeDown",
            "NodeStorageHigh",
            "GpuTemperatureHigh",
            "GpuPowerLimitExceeded",
            "BackupStale",
        }
