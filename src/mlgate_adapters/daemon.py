"""Daemon entrypoint (``ml-gates``) running periodic schedulers and Discord Bot."""

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from mlgate_adapters.config import AppSettings, EnvironmentName, load_settings
from mlgate_adapters.discord import MlgateDiscordBot
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_core.ports import (
    BackupRunner,
    Clock,
    GitSource,
    MachineAgent,
    MetricsClient,
    NasManager,
    Notifier,
    Registry,
    SelfUpdater,
    TailscaleClient,
)
from mlgate_core.types import (
    AdminRoleSyncResult,
    BasePackages,
    CoreConfig,
    Periodic1hResult,
    Periodic1mResult,
    Periodic5mResult,
    Reminder7dResult,
)
from mlgate_core.usecases import (
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_7d_reminders,
)

_LOGGER = logging.getLogger(__name__)

type AdminSyncFn = Callable[[], Awaitable[AdminRoleSyncResult | None]]


class SchedulerContext(Protocol):
    """Minimal runtime port surface required by ``SchedulerLoop``."""

    @property
    def core_config(self) -> CoreConfig: ...

    @property
    def clock(self) -> Clock: ...

    @property
    def registry(self) -> Registry: ...

    @property
    def machine_agent(self) -> MachineAgent: ...

    @property
    def tailscale(self) -> TailscaleClient: ...

    @property
    def metrics(self) -> MetricsClient: ...

    @property
    def git_source(self) -> GitSource: ...

    @property
    def nas(self) -> NasManager: ...

    @property
    def backup(self) -> BackupRunner: ...

    @property
    def self_updater(self) -> SelfUpdater: ...

    @property
    def notifier(self) -> Notifier: ...

    def load_base_packages(self) -> BasePackages: ...


@dataclass(frozen=True, slots=True)
class DaemonCycleResult:
    """Combined outcome of one 1m/5m/1h/7d sweep."""

    res_1m: Periodic1mResult
    res_5m: Periodic5mResult
    res_1h: Periodic1hResult
    res_7d: Reminder7dResult


async def _wait_or_stop(stop_event: asyncio.Event, timeout_s: float) -> bool:
    """Return True if ``stop_event`` is set before ``timeout_s`` elapses."""
    if stop_event.is_set():
        return True
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout_s)
        return True
    except TimeoutError:
        return stop_event.is_set()


class SchedulerLoop:
    """Concurrent periodic scheduler for 1m, 5m, 1h, and 7d control-plane tasks."""

    def __init__(
        self,
        context: SchedulerContext,
        *,
        interval_1m_s: float = 60.0,
        interval_5m_s: float = 300.0,
        interval_1h_s: float = 3600.0,
        interval_7d_s: float = 3600.0,
        status_channel_id: str = "channel:status",
        admin_sync_fn: AdminSyncFn | None = None,
    ) -> None:
        self._ctx = context
        self._interval_1m_s = interval_1m_s
        self._interval_5m_s = interval_5m_s
        self._interval_1h_s = interval_1h_s
        self._interval_7d_s = interval_7d_s
        self._status_channel_id = status_channel_id
        self._admin_sync_fn = admin_sync_fn

    async def run_1m_cycle(self) -> Periodic1mResult:
        """Execute one 1-minute task sweep."""
        return await run_1m_tasks(
            registry=self._ctx.registry,
            machine_agent=self._ctx.machine_agent,
            metrics=self._ctx.metrics,
            notifier=self._ctx.notifier,
            backup=self._ctx.backup,
            clock=self._ctx.clock,
            status_channel_id=self._status_channel_id,
            config=self._ctx.core_config,
        )

    async def run_5m_cycle(self) -> Periodic5mResult:
        """Execute one 5-minute git sync and self-update check."""
        return await run_5m_tasks(
            git_source=self._ctx.git_source,
            registry=self._ctx.registry,
            machine_agent=self._ctx.machine_agent,
            tailscale=self._ctx.tailscale,
            metrics=self._ctx.metrics,
            notifier=self._ctx.notifier,
            clock=self._ctx.clock,
            self_updater=self._ctx.self_updater,
            config=self._ctx.core_config,
        )

    async def run_1h_cycle(self) -> Periodic1hResult:
        """Execute one 1-hour admin sync, deletions, retries, and backup."""
        if self._admin_sync_fn is not None:
            await self._admin_sync_fn()
        return await run_1h_tasks(
            base_packages=self._ctx.load_base_packages(),
            registry=self._ctx.registry,
            machine_agent=self._ctx.machine_agent,
            nas=self._ctx.nas,
            tailscale=self._ctx.tailscale,
            metrics=self._ctx.metrics,
            notifier=self._ctx.notifier,
            backup=self._ctx.backup,
            clock=self._ctx.clock,
            config=self._ctx.core_config,
        )

    async def run_7d_cycle(self) -> Reminder7dResult:
        """Execute one 7-day pending-package reminder check."""
        return await run_7d_reminders(
            registry=self._ctx.registry,
            notifier=self._ctx.notifier,
            clock=self._ctx.clock,
            config=self._ctx.core_config,
        )

    async def run_once(self) -> DaemonCycleResult:
        """Execute one cycle of each periodic cadence sequentially."""
        res_1m = await self.run_1m_cycle()
        res_5m = await self.run_5m_cycle()
        res_1h = await self.run_1h_cycle()
        res_7d = await self.run_7d_cycle()
        return DaemonCycleResult(
            res_1m=res_1m,
            res_5m=res_5m,
            res_1h=res_1h,
            res_7d=res_7d,
        )

    async def _run_periodic_loop(
        self,
        name: str,
        interval_s: float,
        fn: Callable[[], Awaitable[object]],
        stop_event: asyncio.Event,
    ) -> None:
        while not stop_event.is_set():
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Periodic task '%s' raised an unexpected error", name)
            if await _wait_or_stop(stop_event, interval_s):
                break

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Run all periodic loops concurrently until ``stop_event`` or cancellation."""
        effective_stop = stop_event if stop_event is not None else asyncio.Event()
        await asyncio.gather(
            self._run_periodic_loop(
                "1m", self._interval_1m_s, self.run_1m_cycle, effective_stop
            ),
            self._run_periodic_loop(
                "5m", self._interval_5m_s, self.run_5m_cycle, effective_stop
            ),
            self._run_periodic_loop(
                "1h", self._interval_1h_s, self.run_1h_cycle, effective_stop
            ),
            self._run_periodic_loop(
                "7d", self._interval_7d_s, self.run_7d_cycle, effective_stop
            ),
        )


class DaemonRunner:
    """Lifecycle coordinator for headless or Discord-connected ``ml-gates``."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        interval_1m_s: float = 60.0,
        interval_5m_s: float = 300.0,
        interval_1h_s: float = 3600.0,
        interval_7d_s: float = 3600.0,
        container_factory: Callable[[AppSettings], RuntimeContainer] | None = None,
    ) -> None:
        self._settings = settings
        self._interval_1m_s = interval_1m_s
        self._interval_5m_s = interval_5m_s
        self._interval_1h_s = interval_1h_s
        self._interval_7d_s = interval_7d_s
        self._container_factory = container_factory

    def _build_headless_container(self) -> RuntimeContainer:
        if self._container_factory is not None:
            return self._container_factory(self._settings)
        return RuntimeContainer.build(self._settings)

    async def run_once(self) -> DaemonCycleResult:
        """Build runtime, execute a single full scheduler cycle, and close."""
        container = self._build_headless_container()
        try:
            scheduler = SchedulerLoop(
                container,
                interval_1m_s=self._interval_1m_s,
                interval_5m_s=self._interval_5m_s,
                interval_1h_s=self._interval_1h_s,
                interval_7d_s=self._interval_7d_s,
            )
            return await scheduler.run_once()
        finally:
            await container.aclose()

    async def run(self, *, stop_event: asyncio.Event | None = None) -> None:
        """Run headless scheduler or Discord Bot + scheduler until stopped."""
        effective_stop = stop_event if stop_event is not None else asyncio.Event()

        if self._settings.notifier == "discord":
            token_secret = self._settings.discord_token
            if token_secret is None or not token_secret.get_secret_value():
                raise ValueError("DISCORD_TOKEN is required when notifier == 'discord'")
            token = token_secret.get_secret_value()
            bot = MlgateDiscordBot(self._settings)
            container = RuntimeContainer.build(
                self._settings,
                discord_client=bot,
                view_factory=bot.build_view,
                discord_health_check=bot.health_check,
            )
            bot.bind_container(container)
            scheduler = SchedulerLoop(
                container,
                interval_1m_s=self._interval_1m_s,
                interval_5m_s=self._interval_5m_s,
                interval_1h_s=self._interval_1h_s,
                interval_7d_s=self._interval_7d_s,
                admin_sync_fn=bot.sync_guild_admins,
            )

            async def _run_bot() -> None:
                try:
                    await bot.start(token)
                finally:
                    effective_stop.set()

            async def _watch_stop() -> None:
                await effective_stop.wait()
                if not bot.is_closed():
                    await bot.close()

            try:
                await asyncio.gather(
                    _run_bot(),
                    scheduler.run_forever(effective_stop),
                    _watch_stop(),
                )
            finally:
                effective_stop.set()
                if not bot.is_closed():
                    await bot.close()
                await container.aclose()
            return

        container = self._build_headless_container()
        scheduler = SchedulerLoop(
            container,
            interval_1m_s=self._interval_1m_s,
            interval_5m_s=self._interval_5m_s,
            interval_1h_s=self._interval_1h_s,
            interval_7d_s=self._interval_7d_s,
        )
        try:
            await scheduler.run_forever(effective_stop)
        finally:
            await container.aclose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ml-gates",
        description="Run the ml-gates control-plane daemon and periodic scheduler.",
    )
    parser.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=None,
        help="Target environment name (defaults to ML_GATES_ENV or 'dev').",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Directory containing <env>.toml files.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=False,
        help="Execute one 1m/5m/1h/7d scheduler cycle headlessly and exit.",
    )
    return parser


async def _run_daemon_with_signals(runner: DaemonRunner) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    await runner.run(stop_event=stop_event)


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Entrypoint for the ``ml-gates`` daemon."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    env_arg = cast(EnvironmentName | None, args.env)
    settings = load_settings(
        env=env_arg,
        config_dir=cast(Path | None, args.config_dir),
        environ=environ,
    )
    runner = DaemonRunner(settings)
    if args.once:
        asyncio.run(runner.run_once())
        return 0

    try:
        asyncio.run(_run_daemon_with_signals(runner))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
