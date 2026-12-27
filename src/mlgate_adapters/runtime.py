"""Runtime dependency container and composition root for ``mlgate_adapters``."""

import asyncio
import fcntl
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol, override, runtime_checkable

from mlgate_adapters.config import AppSettings
from mlgate_adapters.git import GitSelfUpdater, LocalGitSource, ResticBackupRunner
from mlgate_adapters.notify import ConsoleNotifier, MemoryNotifier
from mlgate_adapters.prometheus import HttpxMetricsClient
from mlgate_adapters.proxmox import HttpxProxmoxHypervisor, PveTokenStore
from mlgate_adapters.smb import AsyncSshSmbGateway
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_adapters.ssh import OpenSshKeyInspector
from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.errors import ExternalServiceError
from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    Hypervisor,
    KeyInspector,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
    SelfUpdater,
    SmbGateway,
    TailscaleClient,
)
from mlgate_core.types import (
    BackupResult,
    ChannelMessage,
    CoreConfig,
    DiscordMessage,
    Node,
    Notification,
    UpdateResult,
)
from provision.node_onboard import ProxmoxNodeProvisioner

__all__ = [
    "CrossProcessMutationLock",
    "RuntimeContainer",
    "SystemClock",
    "build_core_config",
    "build_runtime",
]


class CrossProcessMutationLock(asyncio.Lock):
    """``asyncio.Lock`` extended with ``fcntl.flock`` exclusion across OS processes."""

    def __init__(self, lock_path: Path) -> None:
        super().__init__()
        self._lock_path = lock_path
        self._fd: int | None = None

    @override
    async def acquire(self) -> Literal[True]:
        """Acquire both the in-process coroutine lock and OS-level ``flock``."""
        await super().acquire()
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            self._fd = fd
        except BaseException:
            super().release()
            raise
        return True

    @override
    def release(self) -> None:
        """Release the OS-level ``flock`` and in-process coroutine lock."""
        fd = self._fd
        self._fd = None
        try:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            super().release()


class SystemClock:
    """UTC wall-clock implementation of ``mlgate_core.ports.Clock``."""

    def now(self) -> datetime:
        """Return the current UTC timestamp."""
        return datetime.now(UTC)


class _UnconfiguredBackupRunner:
    """Fallback ``BackupRunner`` when a non-SQLite ``Registry`` is injected."""

    async def run_backup(self) -> BackupResult:
        raise ExternalServiceError(
            "ResticBackupRunner requires SqliteRegistry or an explicit backup_runner"
        )


class _UnconfiguredSelfUpdater:
    """Fallback ``SelfUpdater`` when a non-SQLite ``Registry`` is injected."""

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        active_nodes: Sequence[Node],
    ) -> UpdateResult:
        _ = (commit_sha, active_nodes)
        raise ExternalServiceError(
            "GitSelfUpdater requires SqliteRegistry or an explicit self_updater"
        )


class _DelegatingNotifier:
    """Mutable ``Notifier`` proxy allowing runtime replacement via ``set_notifier``."""

    def __init__(self, target: Notifier) -> None:
        self._target = target

    def set_target(self, target: Notifier) -> None:
        self._target = target

    async def send(self, notification: Notification) -> str | None:
        return await self._target.send(notification)

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        return await self._target.edit(channel, message_id, message)

    async def delete_message(self, channel: str, message_id: str) -> bool:
        return await self._target.delete_message(channel, message_id)

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        return await self._target.list_channel_messages(channel, limit=limit)

    async def test_dm(self, discord_id: str) -> bool:
        return await self._target.test_dm(discord_id)


@runtime_checkable
class _SyncClosable(Protocol):
    def close(self) -> None: ...


@runtime_checkable
class _AsyncClosable(Protocol):
    async def aclose(self) -> None: ...


def _read_optional_ssh_public_key(private_key_path: Path | None) -> str:
    if private_key_path is None:
        return ""
    pub_path = Path(f"{private_key_path}.pub")
    try:
        if not pub_path.is_file():
            return ""
        return pub_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _read_optional_authorized_keys_file(keys_path: Path | None) -> tuple[str, ...]:
    if keys_path is None:
        return ()
    try:
        if not keys_path.is_file():
            return ()
        lines = keys_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    keys: list[str] = []
    seen: set[str] = set()
    for raw_line in lines:
        cleaned = raw_line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            keys.append(cleaned)
    return tuple(keys)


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
        onboard_ssh_public_key=_read_optional_ssh_public_key(
            settings.ssh.private_key_path
        ),
        extra_admin_ssh_public_keys=_read_optional_authorized_keys_file(
            settings.ssh.admin_authorized_keys_path
        ),
        ml_gate_ip=settings.network.ml_gate_ip,
        http_install_port=settings.http_install.port,
        smb_ip=settings.network.smb_ip,
        gateway_ip=settings.network.gateway_ip,
        vm_subnet_cidr=settings.network.vm_subnet_cidr,
        corp_subnet_cidr=settings.network.corp_subnet_cidr,
        vm_ip_range_start=settings.network.vm_ip_range_start,
        vm_ip_range_end=settings.network.vm_ip_range_end,
        templates_auto_rebuild_enabled=settings.templates.auto_rebuild_enabled,
        templates_rebuild_hour_utc=settings.templates.rebuild_hour_utc,
    )


@dataclass(slots=True)
class RuntimeContainer:
    """Wired adapter instances and shared ``mutation_lock`` for ``ml-gate``."""

    settings: AppSettings
    core_config: CoreConfig
    clock: Clock
    registry: Registry
    hypervisor: Hypervisor
    smb: SmbGateway
    tailscale: TailscaleClient
    metrics: MetricsClient
    provisioner: NodeProvisioner
    notifier: Notifier
    key_inspector: KeyInspector
    git_source: GitSource
    backup_runner: BackupRunner
    self_updater: SelfUpdater
    mutation_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    token_store: PveTokenStore | None = None
    _notifier_proxy: _DelegatingNotifier | None = field(
        default=None, repr=False, compare=False
    )
    _close_tasks: set[asyncio.Task[None]] = field(
        default_factory=set[asyncio.Task[None]], repr=False, compare=False
    )

    def set_notifier(self, notifier: Notifier) -> None:
        """Replace the active ``Notifier`` (e.g. bind ``DiscordNotifier`` at startup)."""
        self.notifier = notifier
        if self._notifier_proxy is not None:
            self._notifier_proxy.set_target(notifier)

    def _iter_components(self) -> tuple[object, ...]:
        return (
            self.registry,
            self.hypervisor,
            self.smb,
            self.tailscale,
            self.metrics,
            self.provisioner,
            self.notifier,
            self.key_inspector,
            self.git_source,
            self.backup_runner,
            self.self_updater,
        )

    async def aclose(self) -> None:
        """Close SQLite and async HTTP client resources."""
        for component in self._iter_components():
            if isinstance(component, _AsyncClosable):
                await component.aclose()
            elif isinstance(component, _SyncClosable):
                component.close()

    def close(self) -> None:
        """Close SQLite and HTTP client resources cleanly."""
        async_targets: list[_AsyncClosable] = []
        for component in self._iter_components():
            if isinstance(component, _SyncClosable):
                component.close()
            elif isinstance(component, _AsyncClosable):
                async_targets.append(component)

        if not async_targets:
            return

        async def _close_all() -> None:
            for target in async_targets:
                await target.aclose()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_close_all())
        else:
            task = loop.create_task(_close_all())
            self._close_tasks.add(task)
            task.add_done_callback(self._close_tasks.discard)


def _select_default_notifier(settings: AppSettings) -> Notifier:
    if settings.notifier == "memory":
        return MemoryNotifier(env_tag=settings.env_tag)
    # Both "console" and unbound "discord" start with ConsoleNotifier until a
    # Discord client binds DiscordNotifier via RuntimeContainer.set_notifier().
    return ConsoleNotifier()


def build_runtime(
    settings: AppSettings,
    *,
    clock: Clock | None = None,
    registry: Registry | None = None,
    token_store: PveTokenStore | None = None,
    hypervisor: Hypervisor | None = None,
    smb: SmbGateway | None = None,
    tailscale: TailscaleClient | None = None,
    metrics: MetricsClient | None = None,
    provisioner: NodeProvisioner | None = None,
    notifier: Notifier | None = None,
    key_inspector: KeyInspector | None = None,
    git_source: GitSource | None = None,
    backup_runner: BackupRunner | None = None,
    self_updater: SelfUpdater | None = None,
    core_config: CoreConfig | None = None,
    mutation_lock: asyncio.Lock | None = None,
) -> RuntimeContainer:
    """Instantiate and wire all adapters for ``AppSettings`` with optional overrides."""
    resolved_clock: Clock = SystemClock() if clock is None else clock
    resolved_core_config = (
        build_core_config(settings) if core_config is None else core_config
    )

    if registry is None:
        sqlite_registry = SqliteRegistry(settings.paths.registry_db)
        sqlite_registry.run_migrations()
        resolved_registry: Registry = sqlite_registry
    else:
        resolved_registry = registry

    resolved_token_store = (
        PveTokenStore(settings.paths.pve_tokens_file)
        if token_store is None
        else token_store
    )

    resolved_hypervisor: Hypervisor = (
        HttpxProxmoxHypervisor(
            resolved_token_store,
            verify_ssl=settings.proxmox.verify_ssl,
            timeout_s=settings.proxmox.timeout_s,
            task_poll_interval_s=settings.proxmox.task_poll_interval_s,
            qga_poll_timeout_s=settings.proxmox.qga_poll_timeout_s,
        )
        if hypervisor is None
        else hypervisor
    )

    resolved_smb: SmbGateway = (
        AsyncSshSmbGateway(
            settings.smb.host,
            settings.paths.smb_users_file,
            ssh_user=settings.smb.ssh_user,
            ssh_port=settings.smb.ssh_port,
            private_key_path=settings.ssh.private_key_path,
            known_hosts_path=settings.ssh.known_hosts_path,
        )
        if smb is None
        else smb
    )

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
    resolved_tailscale: TailscaleClient = (
        HttpxTailscaleClient(
            settings.tailscale.tailnet,
            ts_client_id,
            ts_client_secret,
            api_base_url=settings.tailscale.api_base_url,
        )
        if tailscale is None
        else tailscale
    )

    resolved_metrics: MetricsClient = (
        HttpxMetricsClient(
            base_url=settings.prometheus.url,
            reload_url=settings.prometheus.reload_url,
            node_targets_path=settings.paths.prometheus_node_targets_path,
            vm_targets_path=settings.paths.prometheus_vm_targets_path,
            alerts_dir=settings.paths.prometheus_alerts_dir,
            storage_textfile_path=settings.paths.storage_textfile_path,
            clock=resolved_clock,
        )
        if metrics is None
        else metrics
    )

    resolved_provisioner: NodeProvisioner = (
        ProxmoxNodeProvisioner(
            hypervisor=resolved_hypervisor,
            token_store=resolved_token_store,
            core_config=resolved_core_config,
            ssh_port=settings.ssh.port,
            private_key_path=settings.ssh.private_key_path,
            known_hosts_path=settings.ssh.known_hosts_path,
        )
        if provisioner is None
        else provisioner
    )

    resolved_notifier = (
        _select_default_notifier(settings) if notifier is None else notifier
    )
    notifier_proxy = _DelegatingNotifier(resolved_notifier)

    resolved_key_inspector: KeyInspector = (
        OpenSshKeyInspector() if key_inspector is None else key_inspector
    )

    resolved_git_source: GitSource = (
        LocalGitSource(
            settings.paths.git_repo_dir,
            machines_yaml=settings.paths.machines_yaml,
            alerts_dir=settings.paths.alerts_dir,
            user_guide_path=settings.paths.user_guide_path,
            remote=settings.git.remote,
            branch=settings.git.branch,
            pull=(settings.env == "prod"),
            github_repo=settings.git.github_repo,
        )
        if git_source is None
        else git_source
    )

    if backup_runner is not None:
        resolved_backup_runner: BackupRunner = backup_runner
    elif isinstance(resolved_registry, SqliteRegistry):
        resolved_backup_runner = ResticBackupRunner(
            registry=resolved_registry,
            snapshot_dir=settings.paths.snapshot_dir,
            local_repo=settings.backup.local_repo,
            remote_repo=settings.backup.remote_repo,
            restic_password=(
                settings.restic_password.get_secret_value()
                if settings.restic_password is not None
                else None
            ),
            backup_sftp_key_path=settings.ssh.backup_sftp_key_path,
            backup_textfile_path=settings.paths.backup_textfile_path,
            extra_paths=(
                settings.paths.pve_tokens_file,
                settings.paths.smb_users_file,
            ),
            clock=resolved_clock,
        )
    else:
        resolved_backup_runner = _UnconfiguredBackupRunner()

    if self_updater is not None:
        resolved_self_updater: SelfUpdater = self_updater
    elif isinstance(resolved_registry, SqliteRegistry):
        resolved_self_updater = GitSelfUpdater(
            repo_dir=settings.paths.git_repo_dir,
            registry=resolved_registry,
            snapshot_dir=settings.paths.snapshot_dir,
            notifier=notifier_proxy,
            github_repo=settings.git.github_repo,
            enabled=settings.git.self_update_enabled,
            restart_service=(settings.env == "prod"),
            env_tag=settings.env_tag,
        )
    else:
        resolved_self_updater = _UnconfiguredSelfUpdater()

    if mutation_lock is not None:
        resolved_lock: asyncio.Lock = mutation_lock
    elif str(settings.paths.registry_db) != ":memory:":
        resolved_lock = CrossProcessMutationLock(
            Path(f"{settings.paths.registry_db}.lock")
        )
    else:
        resolved_lock = asyncio.Lock()

    return RuntimeContainer(
        settings=settings,
        core_config=resolved_core_config,
        clock=resolved_clock,
        registry=resolved_registry,
        hypervisor=resolved_hypervisor,
        smb=resolved_smb,
        tailscale=resolved_tailscale,
        metrics=resolved_metrics,
        provisioner=resolved_provisioner,
        notifier=resolved_notifier,
        key_inspector=resolved_key_inspector,
        git_source=resolved_git_source,
        backup_runner=resolved_backup_runner,
        self_updater=resolved_self_updater,
        mutation_lock=resolved_lock,
        token_store=resolved_token_store,
        _notifier_proxy=notifier_proxy,
    )
