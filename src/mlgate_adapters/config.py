"""Application settings loader backed by TOML files and environment variables."""

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self, cast, override

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

type EnvironmentName = Literal["dev", "test", "prod"]
type NotifierKind = Literal["discord", "console", "memory"]

_VALID_ENVIRONMENTS: frozenset[str] = frozenset({"dev", "test", "prod"})
_ENV_OVERRIDE_PREFIX = "MLGATES_"
_ENV_NESTED_DELIMITER = "__"
_SECRET_ENV_MAP: dict[str, str] = {
    "DISCORD_TOKEN": "discord_token",
    "TS_OAUTH_CLIENT_ID": "ts_oauth_client_id",
    "TS_OAUTH_CLIENT_SECRET": "ts_oauth_client_secret",
    "RESTIC_PASSWORD": "restic_password",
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
    channel_commands: int | None = None
    channel_admin: int | None = None
    channel_alerts: int | None = None


class PathsConfig(BaseModel):
    """Filesystem paths for the registry database, git definitions, and NAS mount."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    registry_db: Path = Path("/tmp/ml-gates-dev/registry.db")
    machines_yaml: Path = Path("machines.yaml")
    base_packages_yaml: Path = Path("packages/base.yaml")
    alerts_dir: Path = Path("alerts")
    nas_admin_root: Path | None = None
    git_repo_dir: Path = Path(".")
    prometheus_targets_path: Path | None = None
    prometheus_alerts_dir: Path | None = None
    snapshot_dir: Path = Path("/tmp/ml-gates-dev/snapshot")
    backup_textfile_path: Path | None = None
    nas_export: str | None = None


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
    """SSH account and key paths used by ml-gates to reach ML machines."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_user: str = "mlgate"
    admin_user: str = "gop"
    private_key_path: Path | None = None
    known_hosts_path: Path | None = None
    port: int = 22
    backup_sftp_key_path: Path | None = None


class BackupConfig(BaseModel):
    """Restic repository locations for local NAS and remote SFTP backups."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    local_repo: Path | None = None
    remote_repo: str | None = None


class GitConfig(BaseModel):
    """Git synchronization, self-update, and driver branch settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    remote: str = "origin"
    branch: str = "main"
    github_repo: str | None = None
    self_update_enabled: bool = False
    agent_deploy_enabled: bool = False
    nvidia_driver_branch: str = "580"


class DocsConfig(BaseModel):
    """Documentation link references surfaced by Discord commands."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    user_guide_url: str | None = None


class AppSettings(BaseSettings):
    """Validated runtime configuration for ml-gates and mlgatectl."""

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    env: EnvironmentName = "dev"
    notifier: NotifierKind = "console"
    discord: DiscordConfig = DiscordConfig()
    paths: PathsConfig = PathsConfig()
    prometheus: PrometheusConfig = PrometheusConfig()
    tailscale: TailscaleConfig = TailscaleConfig()
    ssh: SshConfig = SshConfig()
    backup: BackupConfig = BackupConfig()
    git: GitConfig = GitConfig()
    docs: DocsConfig = DocsConfig()

    discord_token: SecretStr | None = None
    ts_oauth_client_id: SecretStr | None = None
    ts_oauth_client_secret: SecretStr | None = None
    restic_password: SecretStr | None = None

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
            raise ValueError("notifier must be 'discord' when ML_GATES_ENV='prod'")
        if self.discord_token is None or not self.discord_token.get_secret_value():
            raise ValueError(
                "DISCORD_TOKEN environment variable is required when ML_GATES_ENV='prod'"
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
    raw = env if env is not None else environ.get("ML_GATES_ENV", "dev")
    if raw not in _VALID_ENVIRONMENTS:
        raise ValueError(
            f"Invalid ML_GATES_ENV={raw!r}; expected one of 'dev', 'test', 'prod'"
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
