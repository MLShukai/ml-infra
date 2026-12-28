"""Control-plane daemon hosting HTTP install server, periodic scheduler, and Discord bot."""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal, Protocol, TextIO, cast, overload

from mlgate_adapters.config import AppSettings, EnvironmentName, load_settings
from mlgate_adapters.discord import MlgateDiscordBot
from mlgate_adapters.http_install import HttpInstallServer
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_core.scheduler import (
    LAST_1H_RUN_AT_KEY,
    compute_initial_tick_delay,
    parse_iso_utc,
)
from mlgate_core.types import (
    ChannelMessage,
    DiscordMessage,
    Notification,
    Periodic1hResult,
    Periodic1mResult,
    Periodic5mResult,
    PeriodicTemplateRebuildResult,
)
from mlgate_core.usecases import (
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_template_rebuild_tasks,
)

__all__ = [
    "DaemonRunner",
    "DiscordBotFactory",
    "DiscordBotLike",
    "MlgateDaemon",
    "RuntimeFactory",
    "SchedulerLoop",
    "SleepFn",
    "TickKind",
    "main",
]

type TickKind = Literal["1m", "5m", "1h", "templates"]
type SleepFn = Callable[[float], Awaitable[None]]
type RuntimeFactory = Callable[[AppSettings], RuntimeContainer]
type DaemonRunner = Callable[[RuntimeContainer], Awaitable[None]]

_LOGGER = logging.getLogger(__name__)


class DiscordBotLike(Protocol):
    """Minimal lifecycle contract satisfied by ``MlgateDiscordBot`` and test fakes."""

    async def start(self, token: str, *, reconnect: bool = True) -> None: ...

    async def close(self) -> None: ...


type DiscordBotFactory = Callable[[RuntimeContainer], DiscordBotLike]


class _RuntimeNotifier:
    """Notifier proxy forwarding calls to ``runtime.notifier`` dynamically."""

    def __init__(self, runtime: RuntimeContainer) -> None:
        self._runtime = runtime

    async def send(self, notification: Notification) -> str | None:
        return await self._runtime.notifier.send(notification)

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        return await self._runtime.notifier.edit(channel, message_id, message)

    async def delete_message(self, channel: str, message_id: str) -> bool:
        return await self._runtime.notifier.delete_message(channel, message_id)

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        return await self._runtime.notifier.list_channel_messages(channel, limit=limit)

    async def test_dm(self, discord_id: str) -> bool:
        return await self._runtime.notifier.test_dm(discord_id)


class SchedulerLoop:
    """Periodic 1m, 5m, 1h, and template rebuild scheduler."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        interval_1m: float = 60.0,
        interval_5m: float = 300.0,
        interval_1h: float = 3600.0,
        interval_templates: float = 3600.0,
        stop_event: asyncio.Event | None = None,
        sleep_fn: SleepFn | None = None,
        status_channel_id: str = "channel:status",
    ) -> None:
        if (
            interval_1m <= 0
            or interval_5m <= 0
            or interval_1h <= 0
            or interval_templates <= 0
        ):
            raise ValueError("Scheduler intervals must be positive numbers")
        self._runtime = runtime
        self._interval_1m = interval_1m
        self._interval_5m = interval_5m
        self._interval_1h = interval_1h
        self._interval_templates = interval_templates
        self._stop_event = asyncio.Event() if stop_event is None else stop_event
        self._sleep_fn = sleep_fn
        self._status_channel_id = status_channel_id
        self._template_rebuild_lock = asyncio.Lock()
        self._run_task: asyncio.Task[None] | None = None

    @overload
    async def run_once(self, kind: Literal["1m"]) -> Periodic1mResult: ...

    @overload
    async def run_once(self, kind: Literal["5m"]) -> Periodic5mResult: ...

    @overload
    async def run_once(self, kind: Literal["1h"]) -> Periodic1hResult: ...

    @overload
    async def run_once(
        self, kind: Literal["templates"]
    ) -> PeriodicTemplateRebuildResult: ...

    async def run_once(
        self, kind: TickKind
    ) -> (
        Periodic1mResult
        | Periodic5mResult
        | Periodic1hResult
        | PeriodicTemplateRebuildResult
    ):
        """Execute a single periodic pass (``templates`` runs SSH builds outside ``mutation_lock``)."""
        rt = self._runtime
        if kind == "templates":
            async with self._template_rebuild_lock:
                return await run_template_rebuild_tasks(
                    registry=rt.registry,
                    provisioner=rt.provisioner,
                    notifier=rt.notifier,
                    clock=rt.clock,
                    config=rt.core_config,
                    state_lock=rt.mutation_lock,
                )
        async with rt.mutation_lock:
            if kind == "1m":
                return await run_1m_tasks(
                    registry=rt.registry,
                    hypervisor=rt.hypervisor,
                    smb=rt.smb,
                    tailscale=rt.tailscale,
                    metrics=rt.metrics,
                    notifier=rt.notifier,
                    clock=rt.clock,
                    status_channel_id=self._status_channel_id,
                    config=rt.core_config,
                )
            if kind == "5m":
                return await run_5m_tasks(
                    git_source=rt.git_source,
                    registry=rt.registry,
                    metrics=rt.metrics,
                    notifier=rt.notifier,
                    clock=rt.clock,
                    self_updater=rt.self_updater,
                    config=rt.core_config,
                )
            return await run_1h_tasks(
                registry=rt.registry,
                hypervisor=rt.hypervisor,
                smb=rt.smb,
                tailscale=rt.tailscale,
                metrics=rt.metrics,
                notifier=rt.notifier,
                backup=rt.backup_runner,
                clock=rt.clock,
                config=rt.core_config,
            )

    async def _wait_interval(self, interval: float) -> None:
        if self._sleep_fn is None:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                return
            return

        async def _call_sleep() -> None:
            assert self._sleep_fn is not None
            await self._sleep_fn(interval)

        sleep_task: asyncio.Task[None] = asyncio.create_task(_call_sleep())
        stop_task: asyncio.Task[Literal[True]] = asyncio.create_task(
            self._stop_event.wait()
        )
        wait_set: set[asyncio.Task[object]] = {
            cast(asyncio.Task[object], sleep_task),
            cast(asyncio.Task[object], stop_task),
        }
        try:
            _, pending = await asyncio.wait(
                wait_set,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if sleep_task.done() and not sleep_task.cancelled():
                sleep_task.result()
        except asyncio.CancelledError:
            for task in wait_set:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise

    def _initial_wait_interval(self, kind: TickKind, interval: float) -> float:
        if kind != "1h":
            return interval
        last_run_at = parse_iso_utc(
            self._runtime.registry.get_bot_state(LAST_1H_RUN_AT_KEY)
        )
        return compute_initial_tick_delay(
            interval_s=interval,
            last_run_at=last_run_at,
            now=self._runtime.clock.now(),
            min_delay_s=self._interval_1m,
        )

    async def _run_ticker(self, kind: TickKind, interval: float) -> None:
        wait_s = self._initial_wait_interval(kind, interval)
        while not self._stop_event.is_set():
            await self._wait_interval(wait_s)
            wait_s = interval
            if self._stop_event.is_set():
                break
            if (
                kind == "templates"
                and not self._runtime.settings.templates.auto_rebuild_enabled
            ):
                continue
            try:
                await self.run_once(kind)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Periodic %s task failed", kind)

    async def run(self) -> None:
        """Run ``1m``, ``5m``, ``1h``, and ``templates`` ticker loops until stopped."""
        tasks = [
            asyncio.create_task(
                self._run_ticker("1m", self._interval_1m),
                name="ml-gate-tick-1m",
            ),
            asyncio.create_task(
                self._run_ticker("5m", self._interval_5m),
                name="ml-gate-tick-5m",
            ),
            asyncio.create_task(
                self._run_ticker("1h", self._interval_1h),
                name="ml-gate-tick-1h",
            ),
            asyncio.create_task(
                self._run_ticker("templates", self._interval_templates),
                name="ml-gate-tick-templates",
            ),
        ]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def start(self) -> None:
        """Start the scheduler loop in the background (idempotent)."""
        if self._run_task is not None and not self._run_task.done():
            return
        self._run_task = asyncio.create_task(self.run(), name="ml-gate-scheduler")

    def request_stop(self) -> None:
        """Signal the scheduler loop to exit cleanly."""
        self._stop_event.set()

    async def stop(self) -> None:
        """Signal stop and wait for background ticker tasks to exit."""
        self.request_stop()
        if self._run_task is None:
            return
        task = self._run_task
        self._run_task = None
        if not task.done():
            try:
                await task
            except asyncio.CancelledError:
                pass


def _default_discord_bot_factory(runtime: RuntimeContainer) -> DiscordBotLike:
    return MlgateDiscordBot(runtime)


class MlgateDaemon:
    """Control-plane daemon orchestrating HTTP install, scheduler, and optional Discord bot."""

    def __init__(
        self,
        runtime: RuntimeContainer,
        *,
        scheduler: SchedulerLoop | None = None,
        http_server: HttpInstallServer | None = None,
        bot_factory: DiscordBotFactory | None = None,
        close_runtime: bool = True,
    ) -> None:
        self._runtime = runtime
        self._scheduler = SchedulerLoop(runtime) if scheduler is None else scheduler
        pve_password = (
            runtime.settings.pve_admin_password.get_secret_value()
            if runtime.settings.pve_admin_password is not None
            else None
        )
        self._http_server = (
            HttpInstallServer(
                host=runtime.settings.http_install.host,
                port=runtime.settings.http_install.port,
                registry=runtime.registry,
                provisioner=runtime.provisioner,
                metrics=runtime.metrics,
                notifier=_RuntimeNotifier(runtime),
                clock=runtime.clock,
                core_config=runtime.core_config,
                mutation_lock=runtime.mutation_lock,
                root_password=pve_password,
                known_hosts_path=runtime.settings.ssh.known_hosts_path,
            )
            if http_server is None
            else http_server
        )
        self._bot_factory: DiscordBotFactory = (
            _default_discord_bot_factory if bot_factory is None else bot_factory
        )
        self._close_runtime = close_runtime
        self._stop_event = asyncio.Event()
        self._bot: DiscordBotLike | None = None
        self._bot_task: asyncio.Task[None] | None = None
        self._started = False
        self._stopped = False
        self._installed_signals: list[signal.Signals] = []

    @property
    def http_port(self) -> int:
        """Return the bound TCP port of the embedded ``HttpInstallServer``."""
        return self._http_server.bound_port

    @property
    def scheduler(self) -> SchedulerLoop:
        """Return the ``SchedulerLoop`` managed by this daemon."""
        return self._scheduler

    @property
    def is_discord_enabled(self) -> bool:
        """Return whether Discord bot login is active for the current configuration."""
        return self._discord_token() is not None

    def _discord_token(self) -> str | None:
        if self._runtime.settings.notifier != "discord":
            return None
        token = self._runtime.settings.discord_token
        if token is None:
            return None
        raw = token.get_secret_value()
        return raw if raw else None

    async def start(self) -> None:
        """Start HTTP install server, periodic scheduler, and optional Discord bot."""
        if self._started:
            return
        self._stopped = False
        await self._http_server.start()
        await self._scheduler.start()

        token = self._discord_token()
        if token is not None:
            bot = self._bot_factory(self._runtime)
            self._bot = bot
            self._bot_task = asyncio.create_task(
                bot.start(token), name="ml-gate-discord"
            )
        elif self._runtime.settings.notifier == "discord":
            _LOGGER.warning(
                "notifier='discord' configured without DISCORD_TOKEN; running headless"
            )

        self._started = True

    def request_stop(self) -> None:
        """Request asynchronous shutdown of all daemon subsystems."""
        self._stop_event.set()
        self._scheduler.request_stop()

    async def stop(self) -> None:
        """Shut down Discord bot, scheduler, HTTP server, and runtime resources."""
        if self._stopped:
            return
        self._stopped = True
        self.request_stop()

        if self._bot is not None:
            try:
                await self._bot.close()
            except Exception:
                _LOGGER.exception("Failed to close Discord bot cleanly")
        if self._bot_task is not None:
            bot_task = self._bot_task
            self._bot_task = None
            if not bot_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(bot_task), timeout=1.0)
                except TimeoutError:
                    bot_task.cancel()
                except Exception:
                    pass
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await bot_task
        self._bot = None

        await self._scheduler.stop()
        await self._http_server.stop()
        self._started = False

        if self._close_runtime:
            await self._runtime.aclose()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                continue
            self._installed_signals.append(sig)

    def _remove_signal_handlers(self) -> None:
        if not self._installed_signals:
            return
        loop = asyncio.get_running_loop()
        for sig in self._installed_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)
        self._installed_signals.clear()

    async def _wait_for_termination(self) -> None:
        stop_wait = asyncio.create_task(
            self._stop_event.wait(), name="ml-gate-stop-wait"
        )
        wait_targets: set[asyncio.Task[object]] = {
            cast(asyncio.Task[object], stop_wait)
        }
        if self._bot_task is not None:
            wait_targets.add(cast(asyncio.Task[object], self._bot_task))

        try:
            done, _ = await asyncio.wait(
                wait_targets, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if not stop_wait.done():
                stop_wait.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await stop_wait

        if (
            self._bot_task is not None
            and self._bot_task in done
            and not self._stop_event.is_set()
        ):
            self._bot_task.result()

    async def run(self, *, install_signals: bool = True) -> None:
        """Start daemon subsystems, wait for shutdown or signal, and clean up."""
        if install_signals:
            self._install_signal_handlers()
        try:
            await self.start()
            await self._wait_for_termination()
        finally:
            if install_signals:
                self._remove_signal_handlers()
            await self.stop()

    async def __aenter__(self) -> "MlgateDaemon":
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ml-gate",
        description="Control-plane daemon for ml-gate.",
    )
    parser.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=None,
        help="Target environment name (defaults to ML_GATE_ENV or 'dev').",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Directory containing <env>.toml files.",
    )
    return parser


async def _default_daemon_runner(runtime: RuntimeContainer) -> None:
    await MlgateDaemon(runtime).run()


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    runtime_factory: RuntimeFactory | None = None,
    daemon_runner: DaemonRunner | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """CLI entrypoint for the ``ml-gate`` daemon."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = _build_parser()
    try:
        with contextlib.ExitStack() as stack:
            if stdout is not None:
                stack.enter_context(contextlib.redirect_stdout(out))
            if stderr is not None:
                stack.enter_context(contextlib.redirect_stderr(err))
            args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )

    try:
        settings = load_settings(
            env=cast(EnvironmentName | None, args.env),
            config_dir=cast(Path | None, args.config_dir),
            environ=environ,
        )
    except Exception as exc:
        err.write(f"error: {exc}\n")
        err.flush()
        return 2

    factory: RuntimeFactory = (
        build_runtime if runtime_factory is None else runtime_factory
    )
    try:
        runtime = factory(settings)
    except Exception as exc:
        err.write(f"error: {exc}\n")
        err.flush()
        return 1

    runner: DaemonRunner = (
        _default_daemon_runner if daemon_runner is None else daemon_runner
    )

    async def _invoke_runner() -> None:
        await runner(runtime)

    try:
        asyncio.run(_invoke_runner())
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        _LOGGER.exception("ml-gate daemon exited with error")
        err.write(f"error: {exc}\n")
        err.flush()
        return 1
    return 0
