"""Tests for ``mlgate_adapters.daemon`` (scheduler loops and headless execution)."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from mlgate_adapters.config import AppSettings, load_settings
from mlgate_adapters.daemon import DaemonRunner, SchedulerLoop, main as daemon_main
from mlgate_adapters.notify import MemoryNotifier
from mlgate_core.types import (
    AdminRoleSyncResult,
    AgentEvent,
    BasePackages,
    CoreConfig,
    GitSyncState,
    MachineDef,
)
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeGitSource,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeSelfUpdater,
    FakeTailscaleClient,
    InMemoryRegistry,
    make_machine,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "config"


class _FakeSchedulerRuntime:
    """In-memory ``SchedulerContext`` for deterministic daemon tests."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.core_config = CoreConfig(env_tag=settings.env_tag)
        self.clock = FakeClock()
        self.registry = InMemoryRegistry()
        self.machine_agent = FakeMachineAgent(self.clock)
        self.tailscale = FakeTailscaleClient()
        self.metrics = FakeMetricsClient(self.clock)
        self.nas = FakeNasManager()
        self.backup = FakeBackupRunner()
        self.self_updater = FakeSelfUpdater()
        self.notifier = MemoryNotifier()
        self.base_packages = BasePackages(all=("git", "tmux"), tags={})
        self.git_source = FakeGitSource(
            GitSyncState(
                commit_sha="sha-daemon-1",
                machines=(
                    MachineDef(
                        name="gpu-a",
                        ip="192.168.250.21",
                        os="debian",
                        gpu="nvidia",
                        gpus=1,
                        shared=True,
                    ),
                ),
                base_packages=self.base_packages,
                alerts=(),
                machines_yaml_hash="mh1",
                base_packages_hash="bh1",
                alerts_hash="ah1",
                ci_passed=True,
            )
        )
        self.closed = False

    def load_base_packages(self) -> BasePackages:
        return self.base_packages

    async def aclose(self) -> None:
        self.closed = True


class TestDaemonScheduler:
    async def test_run_once_dispatches_1m_5m_1h_7d_and_admin_sync(self):
        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        rt = _FakeSchedulerRuntime(settings)
        rt.registry.upsert_machine(make_machine("gpu-a"))
        user = rt.registry.create_user(
            discord_id="101",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=rt.clock.now(),
        )
        # Seed: 1m event, debounced backup due, 1h due deletion, 7d pending pkg
        rt.machine_agent.events_by_machine["gpu-a"] = [
            AgentEvent(
                seq=1,
                at=rt.clock.now(),
                kind="expired",
                user="alice",
                payload={"user": "alice"},
            )
        ]
        rt.registry.set_bot_state(
            "next_backup_due_at",
            (rt.clock.now() - timedelta(seconds=1)).isoformat(),
        )
        rt.registry.schedule_user_deletion(user.id, rt.clock.now() - timedelta(hours=1))
        rt.registry.create_package(
            name="ripgrep",
            target="all",
            state="pending",
            reason="search",
            requested_by=user.id,
            requested_at=rt.clock.now() - timedelta(days=8),
        )

        admin_sync_calls = 0

        async def _admin_sync() -> AdminRoleSyncResult:
            nonlocal admin_sync_calls
            admin_sync_calls += 1
            return AdminRoleSyncResult(updated_users=(), pushed_machines=())

        loop = SchedulerLoop(rt, admin_sync_fn=_admin_sync)
        res = await loop.run_once()

        assert res.res_1m.events.events_processed == 1
        assert res.res_1m.status_sync is not None
        assert res.res_1m.backup_ran is True
        assert res.res_5m.git_synced is True
        assert res.res_5m.self_update is not None
        assert len(res.res_1h.due_deletions.processed) == 1
        assert res.res_7d.reminded_packages == ("ripgrep",)
        assert admin_sync_calls == 1
        # 1m debounced backup + 1h regular backup
        assert rt.backup.runs == 2

    async def test_run_forever_and_headless_daemon_runner_stop_cleanly(
        self, tmp_path: Path
    ):
        settings = load_settings(
            env="dev",
            config_dir=CONFIG_DIR,
            environ={
                "MLGATES_PATHS__REGISTRY_DB": str(tmp_path / "reg.db"),
                "MLGATES_PATHS__SNAPSHOT_DIR": str(tmp_path / "snap"),
            },
        )
        rt = _FakeSchedulerRuntime(settings)
        runner = DaemonRunner(
            settings,
            interval_1m_s=0.01,
            interval_5m_s=0.01,
            interval_1h_s=0.01,
            interval_7d_s=0.01,
            container_factory=lambda _s: rt,  # type: ignore[arg-type, return-value]
        )

        stop_event = asyncio.Event()

        async def _stop_soon() -> None:
            await asyncio.sleep(0.03)
            stop_event.set()

        await asyncio.gather(runner.run(stop_event=stop_event), _stop_soon())
        assert rt.closed is True
        assert rt.backup.runs >= 1

    async def test_discord_notifier_without_token_raises_value_error(
        self, tmp_path: Path
    ):
        (tmp_path / "dev.toml").write_text('notifier = "discord"\n', encoding="utf-8")
        settings = load_settings(env="dev", config_dir=tmp_path, environ={})
        runner = DaemonRunner(settings)
        with pytest.raises(ValueError, match="DISCORD_TOKEN"):
            await runner.run()

    def test_daemon_main_once_runs_headless_with_temp_db(self, tmp_path: Path):
        code = daemon_main(
            ["--once", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={
                "MLGATES_PATHS__REGISTRY_DB": str(tmp_path / "reg.db"),
                "MLGATES_PATHS__SNAPSHOT_DIR": str(tmp_path / "snap"),
                "MLGATES_PATHS__GIT_REPO_DIR": str(REPO_ROOT),
            },
        )
        assert code == 0
