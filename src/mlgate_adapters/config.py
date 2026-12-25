"""Application settings loader backed by TOML files and environment variables."""

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self, cast, override

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

type EnvironmentName = Literal["dev", "test", "prod"]
type NotifierKind = Literal["discord", "console", "memory"]

_VALID_ENVIRONMENTS: frozenset[str] = frozenset({"dev", "test", "prod"})
_ENV_OVERRIDE_PREFIX = "MLGATE_"
_ENV_NESTED_DELIMITER = "__"
_SECRET_ENV_MAP: dict[str, str] = {
    "DISCORD_TOKEN": "discord_token",
    "TS_OAUTH_CLIENT_ID": "ts_oauth_client_id",
    "TS_OAUTH_CLIENT_SECRET": "ts_oauth_client_secret",
    "RESTIC_PASSWORD": "restic_password",
    "PVE_ADMIN_PASSWORD": "pve_admin_password",
}
_FORBIDDEN_TOML_KEYS: frozenset[str] = frozenset(
    {name.lower() for name in _SECRET_ENV_MAP.values()}
    | {name.lower() for name in _SECRET_ENV_MAP}
)


class DiscordConfig(BaseModel):
    """Discord server, role, and channel identifiers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    guild_id: int | None = None
    role_user: int | None = None
    role_admin: int | None = None
    channel_status: int | None = None
    channel_activity: int | None = None
    channel_general: int | None = None
    channel_readme: int | None = None
    channel_admin: int | None = None
    channel_alerts: int | None = None


class PathsConfig(BaseModel):
    """Filesystem paths for the registry database, git definitions, and secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    registry_db: Path = Path("/tmp/ml-gate-dev/registry.db")
    machines_yaml: Path = Path("machines.yaml")
    alerts_dir: Path = Path("alerts")
    user_guide_path: Path = Path("docs/discord-readme.md")
    git_repo_dir: Path = Path(".")
    prometheus_node_targets_path: Path | None = None
    prometheus_vm_targets_path: Path | None = None
    prometheus_alerts_dir: Path | None = None
    storage_textfile_path: Path | None = None
    backup_textfile_path: Path | None = None
    snapshot_dir: Path = Path("/tmp/ml-gate-dev/snapshot")
    pve_tokens_file: Path = Path("/tmp/ml-gate-dev/pve-tokens.json")
    smb_users_file: Path = Path("/tmp/ml-gate-dev/smb-users.json")


class ProxmoxConfig(BaseModel):
    """Proxmox VE REST API and QEMU Guest Agent polling settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verify_ssl: bool = False
    timeout_s: float = 30.0
    task_poll_interval_s: float = 1.0
    qga_poll_timeout_s: float = 120.0


class HttpInstallConfig(BaseModel):
    """HTTP server settings for unattended Proxmox installation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "0.0.0.0"
    port: int = 8880


class SmbConfig(BaseModel):
    """SSH connection settings for the ``ml-smb`` Samba gateway."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "192.168.200.3"
    ssh_user: str = "root"
    ssh_port: int = 22


class PrometheusConfig(BaseModel):
    """Prometheus HTTP API connection settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str = "http://127.0.0.1:9090"
    reload_url: str | None = None


class TailscaleConfig(BaseModel):
    """Tailscale API and tailnet settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tailnet: str = "dev.example.ts.net"
    api_base_url: str = "https://api.tailscale.com"


class SshConfig(BaseModel):
    """SSH account and key paths used by ``ml-gate``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    admin_user: str = "gop"
    private_key_path: Path | None = None
    known_hosts_path: Path | None = None
    port: int = 22
    backup_sftp_key_path: Path | None = None
    admin_authorized_keys_path: Path | None = None


class BackupConfig(BaseModel):
    """Restic repository locations for local NAS and remote SFTP backups."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    local_repo: Path | None = None
    remote_repo: str | None = None


class GitConfig(BaseModel):
    """Git synchronization and self-update settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    remote: str = "origin"
    branch: str = "main"
    github_repo: str | None = None
    self_update_enabled: bool = False


class TemplatesConfig(BaseModel):
    """Scheduled VM base-image template rebuild settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    auto_rebuild_enabled: bool = False
    rebuild_hour_utc: int | None = Field(default=19, ge=0, le=23)


class DocsConfig(BaseModel):
    """Documentation link references surfaced by Discord commands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    user_guide_url: str | None = None


class NetworkConfig(BaseModel):
    """Cluster network topology, firewall CIDRs, and VM static IP pool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ml_gate_ip: str = "192.168.200.2"
    smb_ip: str = "192.168.200.3"
    gateway_ip: str = "192.168.200.1"
    vm_subnet_cidr: str = "192.168.200.0/22"
    corp_subnet_cidr: str = "192.168.100.0/23"
    vm_ip_range_start: str = "192.168.201.1"
    vm_ip_range_end: str = "192.168.203.254"


class AppSettings(BaseSettings):
    """Validated runtime configuration for ``ml-gate`` and ``mlgatectl``."""

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    env: EnvironmentName = "dev"
    notifier: NotifierKind = "console"
    discord: DiscordConfig = DiscordConfig()
    paths: PathsConfig = PathsConfig()
    proxmox: ProxmoxConfig = ProxmoxConfig()
    http_install: HttpInstallConfig = HttpInstallConfig()
    smb: SmbConfig = SmbConfig()
    prometheus: PrometheusConfig = PrometheusConfig()
    tailscale: TailscaleConfig = TailscaleConfig()
    ssh: SshConfig = SshConfig()
    backup: BackupConfig = BackupConfig()
    git: GitConfig = GitConfig()
    templates: TemplatesConfig = TemplatesConfig()
    docs: DocsConfig = DocsConfig()
    network: NetworkConfig = NetworkConfig()

    discord_token: SecretStr | None = None
    ts_oauth_client_id: SecretStr | None = None
    ts_oauth_client_secret: SecretStr | None = None
    restic_password: SecretStr | None = None
    pve_admin_password: SecretStr | None = None

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # All file and environment resolution happens explicitly in load_settings()
        # so tests never inherit ambient host environment variables.
        return (init_settings,)

    @property
    def env_tag(self) -> str:
        """Suffix appended to outgoing messages outside production."""
        return "" if self.env == "prod" else f"[{self.env}]"

    @model_validator(mode="after")
    def _validate_production_requirements(self) -> Self:
        if self.env != "prod":
            return self
        if self.notifier != "discord":
            raise ValueError("notifier must be 'discord' when ML_GATE_ENV='prod'")
        if self.discord_token is None or not self.discord_token.get_secret_value():
            raise ValueError(
                "DISCORD_TOKEN environment variable is required when ML_GATE_ENV='prod'"
            )
        return self


def _default_config_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "config"


def _load_dotenv_fallback(base_dir: Path) -> dict[str, str]:
    for candidate in (Path.cwd() / ".env", base_dir.parent / ".env"):
        if candidate.is_file():
            raw = dotenv_values(candidate)
            return {key: val for key, val in raw.items() if val is not None}
    return {}


def _resolve_env_name(
    env: EnvironmentName | None, environ: Mapping[str, str]
) -> EnvironmentName:
    raw = env if env is not None else environ.get("ML_GATE_ENV", "dev")
    if raw not in _VALID_ENVIRONMENTS:
        raise ValueError(
            f"Invalid ML_GATE_ENV={raw!r}; expected one of 'dev', 'test', 'prod'"
        )
    return cast(EnvironmentName, raw)


def _assert_no_secrets_in_toml(node: object, source_name: str) -> None:
    if not isinstance(node, dict):
        return
    mapping = cast(dict[str, object], node)
    for key, value in mapping.items():
        if key.lower() in _FORBIDDEN_TOML_KEYS:
            raise ValueError(
                f"Secret '{key}' must be provided via environment variables only, "
                f"not in {source_name}"
            )
        _assert_no_secrets_in_toml(value, source_name)


def _apply_nested_override(
    target: dict[str, object], keys: list[str], value: str
) -> None:
    cursor = target
    for part in keys[:-1]:
        existing = cursor.get(part)
        if not isinstance(existing, dict):
            nested: dict[str, object] = {}
            cursor[part] = nested
            cursor = nested
        else:
            cursor = cast(dict[str, object], existing)
    cursor[keys[-1]] = value


def load_settings(
    env: EnvironmentName | None = None,
    *,
    config_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> AppSettings:
    """Load and validate ``AppSettings`` for the selected environment."""
    base_dir = _default_config_dir() if config_dir is None else config_dir
    if environ is None:
        effective_env: Mapping[str, str] = {
            **_load_dotenv_fallback(base_dir),
            **os.environ,
        }
    else:
        effective_env = environ
    resolved_env = _resolve_env_name(env, effective_env)
    toml_path = base_dir / f"{resolved_env}.toml"

    if not toml_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {toml_path}")

    parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    _assert_no_secrets_in_toml(parsed, toml_path.name)

    merged: dict[str, object] = dict(parsed)
    merged["env"] = resolved_env

    for raw_key, raw_val in effective_env.items():
        if raw_key.startswith(_ENV_OVERRIDE_PREFIX):
            parts = [
                segment.lower()
                for segment in raw_key.removeprefix(_ENV_OVERRIDE_PREFIX).split(
                    _ENV_NESTED_DELIMITER
                )
                if segment
            ]
            if parts:
                _apply_nested_override(merged, parts, raw_val)

    for env_key, field_name in _SECRET_ENV_MAP.items():
        secret_val = effective_env.get(env_key)
        if secret_val:
            merged[field_name] = secret_val

    return AppSettings.model_validate(merged)
