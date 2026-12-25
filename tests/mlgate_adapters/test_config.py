"""Tests for environment configuration loading and declarative YAML schema isolation."""

import ipaddress
from pathlib import Path
from typing import cast

import pytest
import yaml
from pydantic import ValidationError

from mlgate_adapters.config import load_settings
from mlgate_adapters.runtime import build_core_config
from mlgate_core.machines import parse_machines_data

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
PROD_SUBNET = ipaddress.IPv4Network("192.168.200.0/22")


class TestAppSettings:
    def test_loads_repo_configs_sets_env_tag_and_isolates_test_subnet(self):
        dev = load_settings(config_dir=CONFIG_DIR, environ={})
        assert dev.env == "dev"
        assert dev.notifier == "console"
        assert dev.env_tag == "[dev]"
        assert dev.templates.auto_rebuild_enabled is False

        test = load_settings(config_dir=CONFIG_DIR, environ={"ML_GATE_ENV": "test"})
        assert test.env == "test"
        assert test.env_tag == "[test]"
        assert test.templates.auto_rebuild_enabled is False
        test_subnet = ipaddress.IPv4Network(test.network.vm_subnet_cidr, strict=False)
        assert not test_subnet.overlaps(PROD_SUBNET)
        assert ipaddress.IPv4Address(test.smb.host) not in PROD_SUBNET

        prod = load_settings(
            env="prod",
            config_dir=CONFIG_DIR,
            environ={"DISCORD_TOKEN": "prod-discord-token"},
        )
        assert prod.env == "prod"
        assert prod.notifier == "discord"
        assert prod.env_tag == ""
        assert prod.templates.auto_rebuild_enabled is True
        assert prod.templates.rebuild_hour_utc == 19

    def test_overrides_nested_fields_via_mlgate_env_vars(self):
        settings = load_settings(
            config_dir=CONFIG_DIR,
            environ={
                "MLGATE_DISCORD__CHANNEL_ADMIN": "123456789012345678",
                "MLGATE_PROXMOX__VERIFY_SSL": "true",
                "MLGATE_HTTP_INSTALL__PORT": "18880",
                "MLGATE_PATHS__SNAPSHOT_DIR": "/tmp/custom-snapshot",
            },
        )

        assert settings.discord.channel_admin == 123456789012345678
        assert settings.proxmox.verify_ssl is True
        assert settings.http_install.port == 18880
        assert settings.paths.snapshot_dir == Path("/tmp/custom-snapshot")

    def test_reads_secrets_from_environment_only_and_masks_repr(self):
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
        assert settings.pve_admin_password is not None
        assert (
            settings.pve_admin_password.get_secret_value() == "pve-admin-secret-value"
        )
        rendered = repr(settings)
        for secret in (
            "discord-secret-value",
            "ts-client-secret",
            "restic-secret-value",
            "pve-admin-secret-value",
        ):
            assert secret not in rendered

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

    def test_prod_requires_discord_token_and_discord_notifier(self, tmp_path: Path):
        with pytest.raises((ValidationError, ValueError), match="DISCORD_TOKEN"):
            load_settings(env="prod", config_dir=CONFIG_DIR, environ={})

        (tmp_path / "prod.toml").write_text('notifier = "console"\n', encoding="utf-8")
        with pytest.raises((ValidationError, ValueError), match="discord"):
            load_settings(
                env="prod",
                config_dir=tmp_path,
                environ={"DISCORD_TOKEN": "prod-discord-token"},
            )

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

    @pytest.mark.parametrize("bad_hour", [-1, 24])
    def test_rejects_out_of_range_template_rebuild_hour_utc(
        self, tmp_path: Path, bad_hour: int
    ):
        (tmp_path / "dev.toml").write_text(
            f'notifier = "console"\n[templates]\nrebuild_hour_utc = {bad_hour}\n',
            encoding="utf-8",
        )
        with pytest.raises(ValidationError):
            load_settings(env="dev", config_dir=tmp_path, environ={})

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
            "MLGATE_TAILSCALE__TAILNET=from-dotenv.ts.net\n"
            "KEY_WITHOUT_VALUE\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(cwd_dir)
        monkeypatch.delenv("TS_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.setenv("MLGATE_TAILSCALE__TAILNET", "from-os-env.ts.net")

        loaded = load_settings(env="dev", config_dir=cfg_dir)
        assert loaded.ts_oauth_client_id is not None
        assert loaded.ts_oauth_client_id.get_secret_value() == "dotenv-client-id"
        # os.environ takes precedence over .env
        assert loaded.tailscale.tailnet == "from-os-env.ts.net"

        # Passing explicit environ={} ignores .env and os.environ completely
        isolated = load_settings(env="dev", config_dir=cfg_dir, environ={})
        assert isolated.ts_oauth_client_id is None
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

    def test_loads_optional_admin_authorized_keys_into_core_config(
        self, tmp_path: Path
    ):
        missing_path = tmp_path / "missing_keys"
        s_missing = load_settings(
            config_dir=CONFIG_DIR,
            environ={"MLGATE_SSH__ADMIN_AUTHORIZED_KEYS_PATH": str(missing_path)},
        )
        assert build_core_config(s_missing).extra_admin_ssh_public_keys == ()

        keys_file = tmp_path / "admin_authorized_keys"
        keys_file.write_text(
            "# comment line\n\n"
            "ssh-ed25519 AAAAC3KeyOne admin1@host\n"
            "  ssh-ed25519 AAAAC3KeyTwo admin2@host  \n"
            "ssh-ed25519 AAAAC3KeyOne admin1@host\n",
            encoding="utf-8",
        )
        s_present = load_settings(
            config_dir=CONFIG_DIR,
            environ={"MLGATE_SSH__ADMIN_AUTHORIZED_KEYS_PATH": str(keys_file)},
        )
        assert build_core_config(s_present).extra_admin_ssh_public_keys == (
            "ssh-ed25519 AAAAC3KeyOne admin1@host",
            "ssh-ed25519 AAAAC3KeyTwo admin2@host",
        )


class TestRepoDeclarativeFiles:
    def test_machines_yaml_and_e2e_machines_yaml_parse_and_isolate_test_ips(self):
        prod_raw = yaml.safe_load(
            (REPO_ROOT / "machines.yaml").read_text(encoding="utf-8")
        )
        assert isinstance(prod_raw, dict)
        prod_cfg = parse_machines_data(cast(dict[str, object], prod_raw))
        assert len(prod_cfg.gpu_types) >= 1
        assert len(prod_cfg.flavors) >= 1

        test_raw = yaml.safe_load(
            (REPO_ROOT / "e2e" / "machines.test.yaml").read_text(encoding="utf-8")
        )
        assert isinstance(test_raw, dict)
        test_cfg = parse_machines_data(cast(dict[str, object], test_raw))
        test_settings = load_settings(
            config_dir=CONFIG_DIR, environ={"ML_GATE_ENV": "test"}
        )
        test_subnet = ipaddress.IPv4Network(
            test_settings.network.vm_subnet_cidr, strict=False
        )
        assert len(test_cfg.nodes) >= 1
        for node in test_cfg.nodes.values():
            addr = ipaddress.IPv4Address(node.ip)
            assert addr in test_subnet
            assert addr not in PROD_SUBNET
