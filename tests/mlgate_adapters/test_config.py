"""Tests for environment configuration loading and repository declarative files."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"


class TestAppSettings:
    def test_loads_dev_defaults_from_repo_config(self):
        settings = load_settings(config_dir=CONFIG_DIR, environ={})

        assert settings.env == "dev"
        assert settings.notifier == "console"
        assert settings.env_tag == "[dev]"
        assert settings.ssh.agent_user == "mlgate"
        assert settings.ssh.admin_user == "gop"
        assert settings.ssh.port == 22
        assert settings.ssh.backup_sftp_key_path is None
        assert settings.paths.git_repo_dir == Path(".")
        assert settings.paths.prometheus_targets_path is None
        assert settings.paths.prometheus_alerts_dir is None
        assert settings.paths.snapshot_dir == Path("/tmp/ml-gates-dev/snapshot")
        assert settings.paths.backup_textfile_path is None
        assert settings.paths.nas_export is None
        assert settings.prometheus.reload_url is None
        assert settings.git.remote == "origin"
        assert settings.git.branch == "main"
        assert settings.git.github_repo is None
        assert settings.git.self_update_enabled is False
        assert settings.git.agent_deploy_enabled is False
        assert settings.git.nvidia_driver_branch == "580"
        assert settings.docs.user_guide_url is None

    def test_selects_environment_via_ml_gates_env(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={"ML_GATES_ENV": "test"},
        )

        assert settings.env == "test"
        assert settings.env_tag == "[test]"
        assert settings.paths.snapshot_dir == Path("/tmp/ml-gates-test/snapshot")
        assert settings.git.self_update_enabled is False
        assert settings.git.agent_deploy_enabled is False

    def test_overrides_nested_fields_via_mlgates_env_vars(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={
                "MLGATES_DISCORD__CHANNEL_ADMIN": "123456789012345678",
                "MLGATES_DISCORD__CHANNEL_GENERAL": "223456789012345678",
                "MLGATES_PROMETHEUS__URL": "http://127.0.0.1:19090",
                "MLGATES_PROMETHEUS__RELOAD_URL": "http://127.0.0.1:19090/-/reload",
                "MLGATES_SSH__PORT": "2222",
                "MLGATES_SSH__BACKUP_SFTP_KEY_PATH": "/tmp/sftp_key",
                "MLGATES_PATHS__SNAPSHOT_DIR": "/tmp/custom-snapshot",
                "MLGATES_PATHS__NAS_EXPORT": "192.168.250.10:/volume1/ml",
                "MLGATES_GIT__SELF_UPDATE_ENABLED": "true",
                "MLGATES_GIT__NVIDIA_DRIVER_BRANCH": "580",
                "MLGATES_DOCS__USER_GUIDE_URL": "https://discord.com/channels/1/2/3",
            },
        )

        assert settings.discord.channel_admin == 123456789012345678
        assert settings.discord.channel_general == 223456789012345678
        assert settings.prometheus.url == "http://127.0.0.1:19090"
        assert settings.prometheus.reload_url == "http://127.0.0.1:19090/-/reload"
        assert settings.ssh.port == 2222
        assert settings.ssh.backup_sftp_key_path == Path("/tmp/sftp_key")
        assert settings.paths.snapshot_dir == Path("/tmp/custom-snapshot")
        assert settings.paths.nas_export == "192.168.250.10:/volume1/ml"
        assert settings.git.self_update_enabled is True
        assert settings.git.nvidia_driver_branch == "580"
        assert settings.docs.user_guide_url == "https://discord.com/channels/1/2/3"

    def test_rejects_removed_channel_commands_setting(self):
        with pytest.raises(ValueError, match="channel_commands"):
            load_settings(
                config_dir=CONFIG_DIR,
                environ={"MLGATES_DISCORD__CHANNEL_COMMANDS": "123456"},
            )

    def test_reads_secrets_from_environment_only(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={
                "DISCORD_TOKEN": "discord-secret-value",
                "TS_OAUTH_CLIENT_ID": "ts-client-id",
                "TS_OAUTH_CLIENT_SECRET": "ts-client-secret",
                "RESTIC_PASSWORD": "restic-secret-value",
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
        assert "discord-secret-value" not in repr(settings)

    @pytest.mark.parametrize(
        "secret_key",
        [
            "discord_token",
            "ts_oauth_client_id",
            "ts_oauth_client_secret",
            "restic_password",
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
        assert settings.tailscale.tailnet == "tailf96df.ts.net"
        assert settings.paths.git_repo_dir == Path("/etc/ml-gates/ml-infra")
        assert settings.paths.nas_export == "192.168.200.11:/volume1/public"
        assert settings.paths.prometheus_targets_path == Path(
            "/etc/prometheus/targets/mlgate.json"
        )
        assert settings.paths.prometheus_alerts_dir == Path("/etc/prometheus/rules")
        assert settings.paths.snapshot_dir == Path("/var/lib/ml-gates/snapshot")
        assert settings.paths.backup_textfile_path == Path(
            "/var/lib/prometheus/node-exporter/mlgate_backup.prom"
        )
        assert settings.prometheus.reload_url == "http://127.0.0.1:9090/-/reload"
        assert settings.ssh.backup_sftp_key_path == Path(
            "/etc/ml-gates/ssh/backup_sftp_ed25519"
        )
        assert settings.backup.local_repo == Path("/nas-admin/backup/ml-gates")
        assert (
            settings.backup.remote_repo
            == "sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup"
        )
        assert settings.git.github_repo == "MLShukai/ml-infra"
        assert settings.git.self_update_enabled is True
        assert settings.git.agent_deploy_enabled is True
        assert settings.git.nvidia_driver_branch == "580"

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
            "MLGATES_TAILSCALE__TAILNET=from-dotenv.ts.net\n"
            "KEY_WITHOUT_VALUE\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(cwd_dir)
        monkeypatch.delenv("TS_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("TS_OAUTH_CLIENT_SECRET", raising=False)
        monkeypatch.setenv("MLGATES_TAILSCALE__TAILNET", "from-os-env.ts.net")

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
    def test_machines_yaml_has_top_level_machines_mapping(self):
        raw = yaml.safe_load((REPO_ROOT / "machines.yaml").read_text(encoding="utf-8"))

        assert isinstance(raw, dict)
        assert "machines" in raw
        assert isinstance(raw["machines"], dict)

    def test_base_packages_yaml_matches_spec(self):
        raw = yaml.safe_load(
            (REPO_ROOT / "packages" / "base.yaml").read_text(encoding="utf-8")
        )

        assert isinstance(raw, dict)
        all_pkgs = raw["all"]
        assert "build-essential" in all_pkgs
        assert "ffmpeg" in all_pkgs
        assert "tmux" in all_pkgs
        assert "steam-installer" not in all_pkgs

        rd_pkgs = raw["tags"]["remote-desktop"]
        assert "obs-studio" in rd_pkgs
        assert "v4l2loopback-dkms" in rd_pkgs
        assert "steam-installer" not in rd_pkgs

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
            "MachineDown",
            "MlgateTickStale",
            "DiskUsageHigh",
            "GpuTemperatureHigh",
            "NasNotMounted",
            "BackupStale",
        }
