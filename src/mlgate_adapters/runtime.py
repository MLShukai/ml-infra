"""Runtime dependency container wiring ``AppSettings`` to core ports and adapters."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

import discord

from mlgate_adapters.config import AppSettings
from mlgate_adapters.git import (
    GitSelfUpdater,
    LocalGitSource,
    LocalNasManager,
    ResticBackupRunner,
    YamlConfigParser,
)
from mlgate_adapters.git.updater import HealthCheckFn
from mlgate_adapters.notify import (
    ConsoleNotifier,
    DiscordNotifier,
    MemoryNotifier,
    ViewFactory,
)
from mlgate_adapters.prometheus import HttpxMetricsClient
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_adapters.ssh import (
    AsyncSshMachineAgent,
    OpenSshKeyInspector,
    PyinfraProvisionRunner,
)
from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    KeyInspector,
    MachineAgent,
    MetricsClient,
    NasManager,
    Notifier,
    ProvisionRunner,
    Registry,
    SelfUpdater,
    TailscaleClient,
)
from mlgate_core.types import BasePackages, CoreConfig, MachineDef


class SystemClock:
    """UTC wall-clock implementation of ``mlgate_core.ports.Clock``."""

    def now(self) -> datetime:
        """Return the current UTC timestamp."""
        return datetime.now(UTC)


def _read_onboard_public_key(private_key_path: Path | None) -> str:
    if private_key_path is None:
        return ""
    pub_path = private_key_path.with_name(f"{private_key_path.name}.pub")
    if pub_path.is_file():
        return pub_path.read_text(encoding="utf-8").strip()
    return ""


def _resolve_repo_subpath(repo_dir: Path, configured: Path) -> Path:
    if configured.is_absolute():
        return configured
    candidate = repo_dir / configured
    if candidate.exists() or not configured.exists():
        return candidate
    return configured


def build_core_config(settings: AppSettings) -> CoreConfig:
    """Build pure ``CoreConfig`` from validated ``AppSettings``."""
    return CoreConfig(
        admin_user=settings.ssh.admin_user,
        tailnet=settings.tailscale.tailnet,
        user_guide_url=settings.docs.user_guide_url,
        env_tag=settings.env_tag,
        admin_role_id=(
            str(settings.discord.role_admin)
            if settings.discord.role_admin is not None
            else None
        ),
        nvidia_driver_branch=settings.git.nvidia_driver_branch,
        onboard_ssh_public_key=_read_onboard_public_key(settings.ssh.private_key_path),
    )


@dataclass(slots=True)
class RuntimeContainer:
    """Constructed control-plane ports and lifecycle handles."""

    settings: AppSettings
    core_config: CoreConfig
    clock: Clock
    registry: Registry
    machine_agent: MachineAgent
    key_inspector: KeyInspector
    provision: ProvisionRunner
    tailscale: TailscaleClient
    metrics: MetricsClient
    git_source: GitSource
    nas: NasManager
    backup: BackupRunner
    self_updater: SelfUpdater
    notifier: Notifier
    _sqlite_registry: SqliteRegistry | None = None
    _closable_clients: tuple[HttpxTailscaleClient | HttpxMetricsClient, ...] = ()
    _yaml_parser: YamlConfigParser = field(default_factory=YamlConfigParser)

    @classmethod
    def build(
        cls,
        settings: AppSettings,
        *,
        discord_client: discord.Client | None = None,
        view_factory: ViewFactory | None = None,
        git_pull: bool | None = None,
        discord_health_check: HealthCheckFn | None = None,
    ) -> Self:
        """Instantiate SQLite registry (running migrations) and all adapters."""
        clock = SystemClock()
        core_config = build_core_config(settings)

        sqlite_registry = SqliteRegistry(settings.paths.registry_db)
        sqlite_registry.run_migrations()

        ts_client_id = (
            settings.ts_oauth_client_id.get_secret_value()
            if settings.ts_oauth_client_id is not None
            else ""
        )
        ts_client_secret = (
            settings.ts_oauth_client_secret.get_secret_value()
            if settings.ts_oauth_client_secret is not None
            else ""
        )
        tailscale_enabled = (settings.env == "prod") or bool(
            ts_client_id and ts_client_secret
        )
        skip_hardware_gpu_when_absent = settings.env == "test"

        machine_agent = AsyncSshMachineAgent(settings.ssh)
        key_inspector = OpenSshKeyInspector()
        provision = PyinfraProvisionRunner(
            settings.ssh,
            nas_export=settings.paths.nas_export,
            tailscale_enabled=tailscale_enabled,
            skip_hardware_gpu_when_absent=skip_hardware_gpu_when_absent,
        )
        tailscale = HttpxTailscaleClient(
            tailnet=settings.tailscale.tailnet,
            api_base_url=settings.tailscale.api_base_url,
            client_id=ts_client_id,
            client_secret=ts_client_secret,
            clock=clock,
        )
        metrics = HttpxMetricsClient(
            base_url=settings.prometheus.url,
            reload_url=settings.prometheus.reload_url,
            targets_path=settings.paths.prometheus_targets_path,
            alerts_dir=settings.paths.prometheus_alerts_dir,
            clock=clock,
        )

        pull_enabled = (settings.env == "prod") if git_pull is None else git_pull
        git_source = LocalGitSource(
            settings.paths.git_repo_dir,
            machines_yaml=settings.paths.machines_yaml,
            base_packages_yaml=settings.paths.base_packages_yaml,
            alerts_dir=settings.paths.alerts_dir,
            remote=settings.git.remote,
            branch=settings.git.branch,
            pull=pull_enabled,
            github_repo=settings.git.github_repo,
        )

        nas_root = (
            settings.paths.nas_admin_root
            if settings.paths.nas_admin_root is not None
            else Path(f"/tmp/ml-gates-{settings.env}/nas-admin")
        )
        nas = LocalNasManager.from_nas_admin_root(nas_root)

        notifier: Notifier
        if discord_client is not None:
            notifier = DiscordNotifier(
                discord_client,
                settings.discord,
                view_factory=view_factory,
            )
        elif settings.notifier == "memory":
            notifier = MemoryNotifier()
        else:
            notifier = ConsoleNotifier()

        restic_password = (
            settings.restic_password.get_secret_value()
            if settings.restic_password is not None
            else None
        )
        backup = ResticBackupRunner(
            registry=sqlite_registry,
            snapshot_dir=settings.paths.snapshot_dir,
            local_repo=settings.backup.local_repo,
            remote_repo=settings.backup.remote_repo,
            restic_password=restic_password,
            backup_sftp_key_path=settings.ssh.backup_sftp_key_path,
            backup_textfile_path=settings.paths.backup_textfile_path,
            clock=clock,
        )

        self_updater = GitSelfUpdater(
            repo_dir=settings.paths.git_repo_dir,
            registry=sqlite_registry,
            snapshot_dir=settings.paths.snapshot_dir,
            machine_agent=machine_agent,
            provision=provision,
            notifier=notifier,
            github_repo=settings.git.github_repo,
            enabled=settings.git.self_update_enabled,
            agent_deploy_enabled=settings.git.agent_deploy_enabled,
            admin_user=settings.ssh.admin_user,
            env_tag=settings.env_tag,
            discord_health_check=discord_health_check,
        )

        return cls(
            settings=settings,
            core_config=core_config,
            clock=clock,
            registry=sqlite_registry,
            machine_agent=machine_agent,
            key_inspector=key_inspector,
            provision=provision,
            tailscale=tailscale,
            metrics=metrics,
            git_source=git_source,
            nas=nas,
            backup=backup,
            self_updater=self_updater,
            notifier=notifier,
            _sqlite_registry=sqlite_registry,
            _closable_clients=(tailscale, metrics),
        )

    def load_base_packages(self) -> BasePackages:
        """Load and validate ``packages/base.yaml`` from the configured path."""
        path = _resolve_repo_subpath(
            self.settings.paths.git_repo_dir,
            self.settings.paths.base_packages_yaml,
        )
        return self._yaml_parser.parse_base_packages_file(path)

    def load_machine_defs(self) -> tuple[MachineDef, ...]:
        """Load and validate ``machines.yaml`` from the configured path."""
        path = _resolve_repo_subpath(
            self.settings.paths.git_repo_dir,
            self.settings.paths.machines_yaml,
        )
        return self._yaml_parser.parse_machines_file(path)

    def close(self) -> None:
        """Synchronously close the SQLite registry connection."""
        if self._sqlite_registry is not None:
            self._sqlite_registry.close()

    async def aclose(self) -> None:
        """Close async HTTP clients and the SQLite registry."""
        for client in self._closable_clients:
            await client.aclose()
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()


@asynccontextmanager
async def open_runtime(
    settings: AppSettings,
    *,
    discord_client: discord.Client | None = None,
    view_factory: ViewFactory | None = None,
    git_pull: bool | None = None,
) -> AsyncGenerator[RuntimeContainer]:
    """Async context manager yielding a built ``RuntimeContainer`` and closing it."""
    container = RuntimeContainer.build(
        settings,
        discord_client=discord_client,
        view_factory=view_factory,
        git_pull=git_pull,
    )
    try:
        yield container
    finally:
        await container.aclose()
