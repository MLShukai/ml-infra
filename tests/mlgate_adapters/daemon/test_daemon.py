"""Unit and integration contract tests for ``mlgate_adapters.daemon``."""

import asyncio
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import override

import httpx
import pytest

from mlgate_adapters.config import AppSettings, load_settings
from mlgate_adapters.daemon import MlgateDaemon, SchedulerLoop, main as daemon_main
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_core.types import (
    Actor,
    AlertRuleFile,
    BackupResult,
    GitSyncState,
    Node,
    Notification,
    VmImage,
)
from mlgate_core.usecases import request_vm
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeGitSource,
    FakeHypervisor,
    FakeKeyInspector,
    FakeMetricsClient,
    FakeNodeProvisioner,
    FakeNotifier,
    FakeSelfUpdater,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
    sample_machines_config,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "config"


class _TrackableBackupRunner(FakeBackupRunner):
    def __init__(self) -> None:
        super().__init__()
        self.closed = False
        self.lock_observations: list[bool] = []
        self._lock: asyncio.Lock | None = None

    def attach_lock(self, lock: asyncio.Lock) -> None:
        self._lock = lock

    @override
    async def run_backup(self) -> BackupResult:
        if self._lock is not None:
            self.lock_observations.append(self._lock.locked())
        return await super().run_backup()

    async def aclose(self) -> None:
        self.closed = True


class _LockInspectingGitSource(FakeGitSource):
    def __init__(
        self,
        state: GitSyncState,
        lock: asyncio.Lock,
        *,
        fail_times: int = 0,
    ) -> None:
        super().__init__(state)
        self._lock = lock
        self._fail_times = fail_times
        self.calls = 0
        self.lock_observations: list[bool] = []

    @override
    def fetch_and_check(self) -> GitSyncState:
        self.calls += 1
        self.lock_observations.append(self._lock.locked())
        if self.calls <= self._fail_times:
            raise RuntimeError(f"transient git fetch failure #{self.calls}")
        return super().fetch_and_check()


class _YieldingHypervisor(FakeHypervisor):
    """Fake ``Hypervisor`` that yields inside ``create_vm`` to verify lock serialization."""

    def __init__(self, lock: asyncio.Lock) -> None:
        super().__init__()
        self._lock = lock
        self.in_flight = 0
        self.max_in_flight = 0
        self.lock_observations: list[bool] = []

    @override
    async def create_vm(
        self,
        node: Node,
        *,
        vmid: int,
        name: str,
        template_vmid: int,
        flavor,
        image: VmImage,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        assigned_gpus,
        extra_pools,
        firewall_rules,
    ) -> None:
        self.lock_observations.append(self._lock.locked())
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0.015)
            await super().create_vm(
                node,
                vmid=vmid,
                name=name,
                template_vmid=template_vmid,
                flavor=flavor,
                image=image,
                ip_cidr=ip_cidr,
                gateway=gateway,
                username=username,
                ssh_keys=ssh_keys,
                assigned_gpus=assigned_gpus,
                extra_pools=extra_pools,
                firewall_rules=firewall_rules,
            )
        finally:
            self.in_flight -= 1

    @override
    async def get_vm_status(self, node: Node, *, vmid: int):
        self.lock_observations.append(self._lock.locked())
        await asyncio.sleep(0.01)
        return await super().get_vm_status(node, vmid=vmid)


class _YieldingNotifier(FakeNotifier):
    """Fake ``Notifier`` checking lock state and yielding briefly on send."""

    def __init__(self, lock: asyncio.Lock) -> None:
        super().__init__()
        self._lock = lock
        self.lock_observations: list[bool] = []

    @override
    async def send(self, notification: Notification) -> str | None:
        self.lock_observations.append(self._lock.locked())
        await asyncio.sleep(0.01)
        return await super().send(notification)


class _FlakyMetricsClient(FakeMetricsClient):
    """Fake ``MetricsClient`` that optionally raises on ``query_cluster_metrics``."""

    def __init__(self, clock: FakeClock, lock: asyncio.Lock) -> None:
        super().__init__(clock)
        self._lock = lock
        self.query_calls = 0
        self.lock_observations: list[bool] = []

    @override
    async def query_cluster_metrics(self, nodes: Sequence[Node], running_vms):
        self.query_calls += 1
        self.lock_observations.append(self._lock.locked())
        return await super().query_cluster_metrics(nodes, running_vms)


class _FakeDiscordBot:
    """In-memory fake matching ``DiscordBotLike``."""

    def __init__(self, runtime: RuntimeContainer) -> None:
        self.runtime = runtime
        self.started_tokens: list[str] = []
        self.closed = False
        self._stop_event = asyncio.Event()

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        _ = reconnect
        self.started_tokens.append(token)
        await self._stop_event.wait()

    async def close(self) -> None:
        self.closed = True
        self._stop_event.set()


def _make_settings(
    tmp_path: Path,
    *,
    notifier: str = "console",
    port: int = 0,
    extra_env: Mapping[str, str] | None = None,
) -> AppSettings:
    env_map: dict[str, str] = {
        "ML_GATE_ENV": "test",
        "MLGATE_NOTIFIER": notifier,
        "MLGATE_HTTP_INSTALL__HOST": "127.0.0.1",
        "MLGATE_HTTP_INSTALL__PORT": str(port),
        "MLGATE_PATHS__REGISTRY_DB": str(tmp_path / "registry.db"),
        "MLGATE_PATHS__SNAPSHOT_DIR": str(tmp_path / "snapshot"),
        "MLGATE_PATHS__PVE_TOKENS_FILE": str(tmp_path / "pve-tokens.json"),
        "MLGATE_PATHS__SMB_USERS_FILE": str(tmp_path / "smb-users.json"),
    }
    if extra_env:
        env_map.update(extra_env)
    return load_settings(config_dir=CONFIG_DIR, environ=env_map)


def _make_runtime(
    tmp_path: Path,
    *,
    notifier_mode: str = "console",
    extra_env: Mapping[str, str] | None = None,
    seed_cluster: bool = True,
    hypervisor: FakeHypervisor | None = None,
    notifier: FakeNotifier | None = None,
    git_source: FakeGitSource | None = None,
    backup_runner: FakeBackupRunner | None = None,
    metrics: FakeMetricsClient | None = None,
) -> tuple[RuntimeContainer, FakeClock, FakeHypervisor, FakeNotifier]:
    settings = _make_settings(tmp_path, notifier=notifier_mode, extra_env=extra_env)
    clock = FakeClock()
    lock = asyncio.Lock()
    machines = sample_machines_config()

    resolved_hv = _YieldingHypervisor(lock) if hypervisor is None else hypervisor
    resolved_notifier = _YieldingNotifier(lock) if notifier is None else notifier
    resolved_metrics = _FlakyMetricsClient(clock, lock) if metrics is None else metrics
    resolved_git = (
        _LockInspectingGitSource(
            GitSyncState(
                commit_sha="abc123",
                machines_config=machines,
                alerts=(
                    AlertRuleFile(filename="mlgate.rules.yml", content="groups: []\n"),
                ),
                machines_yaml_hash="mh-1",
                alerts_hash="ah-1",
                ci_passed=True,
            ),
            lock,
        )
        if git_source is None
        else git_source
    )
    if backup_runner is None:
        trackable_bk = _TrackableBackupRunner()
        trackable_bk.attach_lock(lock)
        resolved_backup: FakeBackupRunner = trackable_bk
    else:
        resolved_backup = backup_runner

    runtime = build_runtime(
        settings,
        clock=clock,
        hypervisor=resolved_hv,
        smb=FakeSmbGateway(),
        tailscale=FakeTailscaleClient(),
        metrics=resolved_metrics,
        provisioner=FakeNodeProvisioner(),
        notifier=resolved_notifier,
        key_inspector=FakeKeyInspector(),
        git_source=resolved_git,
        backup_runner=resolved_backup,
        self_updater=FakeSelfUpdater(),
        mutation_lock=lock,
    )

    if seed_cluster:
        runtime.registry.set_bot_state("machines_config_json", machines.to_json())
        for node_name, node_def in machines.nodes.items():
            runtime.registry.upsert_node(
                make_node(
                    node_name,
                    ip=node_def.ip,
                    mac=node_def.mac,
                    install_disk=node_def.install_disk,
                    gpus=dict(node_def.gpus),
                    extra_pools=dict(node_def.extra_pools),
                    allow_flavors=node_def.allow_flavors,
                    pci_devices=node_def.pci_devices,
                )
            )

    return runtime, clock, resolved_hv, resolved_notifier


class TestSchedulerLoop:
    async def test_run_once_1m_5m_1h_hold_mutation_lock(self, tmp_path: Path):
        runtime, clock, hv, _ = _make_runtime(tmp_path)
        try:
            user = runtime.registry.create_user(
                discord_id="1001",
                username="alice",
                uid=20001,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            due_user = runtime.registry.create_user(
                discord_id="1002",
                username="bob",
                uid=20002,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=clock.now(),
            )
            runtime.registry.schedule_user_deletion(
                due_user.id, clock.now() - timedelta(minutes=1)
            )
            runtime.registry.create_vm(
                name="alice-1",
                user_id=user.id,
                node="gpu-01",
                vmid=100,
                ip="192.168.249.10",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=clock.now() - timedelta(minutes=50),
                expires_at=clock.now() + timedelta(minutes=10),
                created_at=clock.now() - timedelta(minutes=50),
            )
            hv.vm_statuses[("gpu-01", 100)] = "running"

            scheduler = SchedulerLoop(runtime)

            res_1m = await scheduler.run_once("1m")
            assert res_1m.expiring_notified == 1
            assert isinstance(hv, _YieldingHypervisor)
            assert hv.lock_observations and all(hv.lock_observations)

            res_5m = await scheduler.run_once("5m")
            assert res_5m.git_synced is True
            git_src = runtime.git_source
            assert isinstance(git_src, _LockInspectingGitSource)
            assert git_src.lock_observations and all(git_src.lock_observations)

            res_1h = await scheduler.run_once("1h")
            assert len(res_1h.due_deletions.processed) == 1
            bk = runtime.backup_runner
            assert isinstance(bk, _TrackableBackupRunner)
            assert bk.lock_observations and all(bk.lock_observations)
        finally:
            await runtime.aclose()

    async def test_loop_isolates_tick_exceptions_and_continues(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        runtime, clock, _, notifier = _make_runtime(tmp_path)
        try:
            flaky_git = _LockInspectingGitSource(
                GitSyncState(
                    commit_sha="sha-ok",
                    machines_config=sample_machines_config(),
                    alerts=(),
                    machines_yaml_hash="mh-ok",
                    alerts_hash="ah-ok",
                    ci_passed=True,
                ),
                runtime.mutation_lock,
                fail_times=1,
            )
            runtime.git_source = flaky_git

            stop_event = asyncio.Event()
            sleep_calls: dict[float, int] = {}

            async def fake_sleep(seconds: float) -> None:
                sleep_calls[seconds] = sleep_calls.get(seconds, 0) + 1
                await asyncio.sleep(0)
                if seconds == 5.0 and sleep_calls[5.0] >= 3:
                    stop_event.set()

            scheduler = SchedulerLoop(
                runtime,
                interval_1m=1.0,
                interval_5m=5.0,
                interval_1h=60.0,
                stop_event=stop_event,
                sleep_fn=fake_sleep,
            )

            with caplog.at_level(logging.ERROR):
                await asyncio.wait_for(scheduler.run(), timeout=3.0)

            assert flaky_git.calls >= 2
            assert any(
                "Periodic 5m task failed" in rec.message for rec in caplog.records
            )
            assert runtime.registry.get_bot_state("last_git_sha") == "sha-ok"
            # Verify 1m ticks also ran without disruption while 5m failed.
            assert sleep_calls.get(1.0, 0) >= 2
            _ = (clock, notifier)
        finally:
            await runtime.aclose()


class TestMlgateDaemonLifecycle:
    async def test_headless_daemon_healthz_and_clean_stop(self, tmp_path: Path):
        runtime, _, _, _ = _make_runtime(tmp_path, notifier_mode="console")
        daemon = MlgateDaemon(runtime)
        assert daemon.is_discord_enabled is False

        await daemon.start()
        try:
            port = daemon.http_port
            assert port > 0
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
        finally:
            await daemon.stop()

        bk = runtime.backup_runner
        assert isinstance(bk, _TrackableBackupRunner)
        assert bk.closed is True

        # Second stop is a safe idempotent no-op, and port is no longer listening.
        await daemon.stop()
        with pytest.raises(RuntimeError):
            _ = daemon.http_port

    async def test_discord_enabled_mode_starts_and_closes_bot(self, tmp_path: Path):
        runtime, _, _, _ = _make_runtime(
            tmp_path,
            notifier_mode="discord",
            extra_env={"DISCORD_TOKEN": "fake-bot-token"},
        )
        created_bots: list[_FakeDiscordBot] = []

        def fake_bot_factory(rt: RuntimeContainer) -> _FakeDiscordBot:
            bot = _FakeDiscordBot(rt)
            created_bots.append(bot)
            return bot

        async with MlgateDaemon(runtime, bot_factory=fake_bot_factory) as daemon:
            assert daemon.is_discord_enabled is True
            await asyncio.sleep(0)
            assert len(created_bots) == 1
            assert created_bots[0].started_tokens == ["fake-bot-token"]

        assert created_bots[0].closed is True

    async def test_daemon_run_handles_cancellation_and_closes_runtime(
        self, tmp_path: Path
    ):
        runtime, _, _, _ = _make_runtime(tmp_path, notifier_mode="console")
        daemon = MlgateDaemon(runtime)
        task = asyncio.create_task(daemon.run(install_signals=False))

        while True:
            try:
                port = daemon.http_port
                break
            except RuntimeError:
                await asyncio.sleep(0.005)
        assert port > 0

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        bk = runtime.backup_runner
        assert isinstance(bk, _TrackableBackupRunner)
        assert bk.closed is True

    async def test_daemon_run_handles_sigterm_cleanly(self, tmp_path: Path):
        runtime, _, _, _ = _make_runtime(tmp_path, notifier_mode="console")
        daemon = MlgateDaemon(runtime)
        task = asyncio.create_task(daemon.run(install_signals=True))

        while True:
            try:
                _ = daemon.http_port
                break
            except RuntimeError:
                await asyncio.sleep(0.005)

        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(task, timeout=3.0)

        bk = runtime.backup_runner
        assert isinstance(bk, _TrackableBackupRunner)
        assert bk.closed is True


class TestConcurrencySerialization:
    async def test_concurrent_http_install_scheduler_and_vm_requests_share_lock(
        self, tmp_path: Path
    ):
        runtime, clock, hv, notifier = _make_runtime(tmp_path)
        assert isinstance(hv, _YieldingHypervisor)
        assert isinstance(notifier, _YieldingNotifier)

        # Put gpu-02 into pending_install for the concurrent /pve-install race test,
        # leaving gpu-01 (2x rtx4090) active so 2x 4090-1 run and the 3rd queues.
        gpu2 = runtime.registry.get_node("gpu-02")
        assert gpu2 is not None
        runtime.registry.upsert_node(
            make_node(
                gpu2.name,
                ip=gpu2.ip,
                mac="aa:bb:cc:dd:ee:02",
                state="pending_install",
                install_locked=False,
                install_disk=gpu2.install_disk,
                gpus=dict(gpu2.gpus),
                extra_pools=dict(gpu2.extra_pools),
            )
        )

        alice = runtime.registry.create_user(
            discord_id="2001",
            username="alice",
            uid=20001,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        bob = runtime.registry.create_user(
            discord_id="2002",
            username="bob",
            uid=20002,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        charlie = runtime.registry.create_user(
            discord_id="2003",
            username="charlie",
            uid=20003,
            ts_email="charlie@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        for uid in (alice.id, bob.id, charlie.id):
            runtime.registry.add_ssh_key(
                user_id=uid,
                key="ssh-ed25519 AAAAC3NzaC1lZDI1AAAA key@host",
                comment="key@host",
                fingerprint=f"SHA256:fp-{uid}",
                added_at=clock.now(),
            )

        async def _request_for(discord_id: str, username: str):
            actor = Actor(
                discord_id=discord_id,
                has_user_role=True,
                has_admin_role=False,
                username=username,
            )
            async with runtime.mutation_lock:
                return await request_vm(
                    actor,
                    "4090-1",
                    "2h",
                    "default",
                    None,
                    registry=runtime.registry,
                    hypervisor=runtime.hypervisor,
                    smb=runtime.smb,
                    tailscale=runtime.tailscale,
                    metrics=runtime.metrics,
                    notifier=runtime.notifier,
                    clock=runtime.clock,
                    config=runtime.core_config,
                )

        async with MlgateDaemon(runtime) as daemon:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{daemon.http_port}"
            ) as client:
                install_1 = client.post(
                    "/pve-install", json={"macs": ["aa:bb:cc:dd:ee:02"]}
                )
                install_2 = client.post(
                    "/pve-install", json={"macs": ["aa:bb:cc:dd:ee:02"]}
                )
                req_a = _request_for("2001", "alice")
                req_b = _request_for("2002", "bob")
                req_c = _request_for("2003", "charlie")
                tick_1m = daemon.scheduler.run_once("1m")

                (
                    resp_1,
                    resp_2,
                    vm_res_a,
                    vm_res_b,
                    vm_res_c,
                    _,
                ) = await asyncio.gather(
                    install_1,
                    install_2,
                    req_a,
                    req_b,
                    req_c,
                    tick_1m,
                )

                # 1. No second-pass install_locked bypass: exactly one 200 and one 403.
                statuses = sorted([resp_1.status_code, resp_2.status_code])
                assert statuses == [200, 403]
                locked_node = runtime.registry.get_node("gpu-02")
                assert locked_node is not None
                assert locked_node.install_locked is True
                assert locked_node.state == "installing"
                assert len(runtime.registry.list_live_vm_ips()) == 3

        # 2. No overlapping Hypervisor.create_vm calls while lock is held.
        assert hv.max_in_flight == 1
        assert hv.lock_observations and all(hv.lock_observations)
        assert notifier.lock_observations and all(notifier.lock_observations)

        # 3. Distinct VM IPs (no double IP allocation across concurrent requests).
        ips = [vm_res_a.vm.ip, vm_res_b.vm.ip, vm_res_c.vm.ip]
        assert len(set(ips)) == 3
        states = sorted([vm_res_a.vm.state, vm_res_b.vm.state, vm_res_c.vm.state])
        assert states == ["create_queued", "running", "running"]


class TestDaemonMainCli:
    def test_main_help_returns_zero(self):
        out = StringIO()
        err = StringIO()
        code = daemon_main(["--help"], stdout=out, stderr=err)
        assert code == 0
        assert "ml-gate" in out.getvalue()

    def test_main_invalid_env_arg_returns_two(self):
        out = StringIO()
        err = StringIO()
        code = daemon_main(["--env", "staging"], stdout=out, stderr=err)
        assert code == 2
        assert "invalid choice" in err.getvalue()

    def test_main_missing_config_dir_returns_two(self, tmp_path: Path):
        out = StringIO()
        err = StringIO()
        code = daemon_main(
            ["--env", "test", "--config-dir", str(tmp_path / "missing")],
            environ={},
            stdout=out,
            stderr=err,
        )
        assert code == 2
        assert "Configuration file not found" in err.getvalue()

    def test_main_prod_without_discord_token_returns_two(self):
        out = StringIO()
        err = StringIO()
        code = daemon_main(
            ["--env", "prod", "--config-dir", str(CONFIG_DIR)],
            environ={},
            stdout=out,
            stderr=err,
        )
        assert code == 2
        assert "DISCORD_TOKEN" in err.getvalue()

    def test_main_valid_invokes_factory_and_runner_returns_zero(self, tmp_path: Path):
        captured_settings: list[AppSettings] = []
        ran_with: list[RuntimeContainer] = []

        def fake_factory(settings: AppSettings) -> RuntimeContainer:
            captured_settings.append(settings)
            return build_runtime(
                settings,
                hypervisor=FakeHypervisor(),
                smb=FakeSmbGateway(),
                tailscale=FakeTailscaleClient(),
                metrics=FakeMetricsClient(FakeClock()),
                provisioner=FakeNodeProvisioner(),
                notifier=FakeNotifier(),
                key_inspector=FakeKeyInspector(),
                git_source=FakeGitSource(
                    GitSyncState(
                        commit_sha="0001",
                        machines_config=None,
                        alerts=(),
                        machines_yaml_hash="mh-1",
                        alerts_hash="ah-1",
                    )
                ),
                backup_runner=FakeBackupRunner(),
                self_updater=FakeSelfUpdater(),
            )

        async def fake_runner(runtime: RuntimeContainer) -> None:
            ran_with.append(runtime)
            await runtime.aclose()

        code = daemon_main(
            ["--env", "test", "--config-dir", str(CONFIG_DIR)],
            environ={
                "MLGATE_PATHS__REGISTRY_DB": str(tmp_path / "reg.db"),
                "MLGATE_PATHS__SNAPSHOT_DIR": str(tmp_path / "snap"),
                "MLGATE_PATHS__PVE_TOKENS_FILE": str(tmp_path / "pve.json"),
                "MLGATE_PATHS__SMB_USERS_FILE": str(tmp_path / "smb.json"),
            },
            runtime_factory=fake_factory,
            daemon_runner=fake_runner,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        assert code == 0
        assert len(captured_settings) == 1
        assert captured_settings[0].env == "test"
        assert len(ran_with) == 1

    def test_main_runner_exception_returns_one(self, tmp_path: Path):
        err = StringIO()

        def fake_factory(settings: AppSettings) -> RuntimeContainer:
            return build_runtime(
                settings,
                hypervisor=FakeHypervisor(),
                smb=FakeSmbGateway(),
                tailscale=FakeTailscaleClient(),
                metrics=FakeMetricsClient(FakeClock()),
                provisioner=FakeNodeProvisioner(),
                notifier=FakeNotifier(),
                key_inspector=FakeKeyInspector(),
                git_source=FakeGitSource(
                    GitSyncState(
                        commit_sha="0001",
                        machines_config=None,
                        alerts=(),
                        machines_yaml_hash="mh-1",
                        alerts_hash="ah-1",
                    )
                ),
                backup_runner=FakeBackupRunner(),
                self_updater=FakeSelfUpdater(),
            )

        async def failing_runner(runtime: RuntimeContainer) -> None:
            await runtime.aclose()
            raise RuntimeError("daemon boom")

        code = daemon_main(
            ["--env", "test", "--config-dir", str(CONFIG_DIR)],
            environ={
                "MLGATE_PATHS__REGISTRY_DB": str(tmp_path / "reg.db"),
                "MLGATE_PATHS__SNAPSHOT_DIR": str(tmp_path / "snap"),
                "MLGATE_PATHS__PVE_TOKENS_FILE": str(tmp_path / "pve.json"),
                "MLGATE_PATHS__SMB_USERS_FILE": str(tmp_path / "smb.json"),
            },
            runtime_factory=fake_factory,
            daemon_runner=failing_runner,
            stdout=StringIO(),
            stderr=err,
        )
        assert code == 1
        assert "daemon boom" in err.getvalue()

    def test_main_keyboard_interrupt_returns_zero(self, tmp_path: Path):
        def fake_factory(settings: AppSettings) -> RuntimeContainer:
            return build_runtime(
                settings,
                hypervisor=FakeHypervisor(),
                smb=FakeSmbGateway(),
                tailscale=FakeTailscaleClient(),
                metrics=FakeMetricsClient(FakeClock()),
                provisioner=FakeNodeProvisioner(),
                notifier=FakeNotifier(),
                key_inspector=FakeKeyInspector(),
                git_source=FakeGitSource(
                    GitSyncState(
                        commit_sha="0001",
                        machines_config=None,
                        alerts=(),
                        machines_yaml_hash="mh-1",
                        alerts_hash="ah-1",
                    )
                ),
                backup_runner=FakeBackupRunner(),
                self_updater=FakeSelfUpdater(),
            )

        async def interrupted_runner(runtime: RuntimeContainer) -> None:
            await runtime.aclose()
            raise KeyboardInterrupt

        code = daemon_main(
            ["--env", "test", "--config-dir", str(CONFIG_DIR)],
            environ={
                "MLGATE_PATHS__REGISTRY_DB": str(tmp_path / "reg.db"),
                "MLGATE_PATHS__SNAPSHOT_DIR": str(tmp_path / "snap"),
                "MLGATE_PATHS__PVE_TOKENS_FILE": str(tmp_path / "pve.json"),
                "MLGATE_PATHS__SMB_USERS_FILE": str(tmp_path / "smb.json"),
            },
            runtime_factory=fake_factory,
            daemon_runner=interrupted_runner,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        assert code == 0

    async def test_cross_process_mutation_lock_serializes_distinct_instances(
        self, tmp_path: Path
    ):
        from mlgate_adapters.runtime import CrossProcessMutationLock

        lock_path = tmp_path / "registry.db.lock"
        lock_a = CrossProcessMutationLock(lock_path)
        lock_b = CrossProcessMutationLock(lock_path)
        events: list[str] = []

        async with lock_a:
            assert lock_a.locked()
            events.append("a_acquired")

            async def _acquire_b() -> None:
                async with lock_b:
                    events.append("b_acquired")

            task_b = asyncio.create_task(_acquire_b())
            await asyncio.sleep(0.05)
            assert events == ["a_acquired"]
            events.append("a_releasing")

        await task_b
        assert events == ["a_acquired", "a_releasing", "b_acquired"]
        assert not lock_a.locked()
        assert not lock_b.locked()

    def test_import_daemon_emits_no_cryptography_deprecation_warnings(self):
        proc = subprocess.run(
            [sys.executable, "-c", "import mlgate_adapters.daemon"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "CryptographyDeprecationWarning" not in proc.stderr
