"""Challenger Gate 2 headless CLI & agent-to-core contract regression probes."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from io import StringIO
from pathlib import Path

from agent.cli import main as agent_main
from agent.system import CommandResult
from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import AppSettings, SshConfig
from mlgate_adapters.notify import MemoryNotifier
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_adapters.ssh import AsyncSshMachineAgent, SshCommandResult
from mlgate_core.types import (
    Actor,
    BasePackages,
    CoreConfig,
    GitSyncState,
    Machine,
    MachineDef,
)
from mlgate_core.usecases.occupancy import release_machines, request_machines
from mlgate_core.usecases.periodic import poll_events_1m
from mlgate_core.usecases.users import register
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeGitSource,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeProvisionRunner,
    FakeSelfUpdater,
    FakeTailscaleClient,
    make_machine,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "config"


class _SqliteBackedCliRuntime:
    """Headless ``RuntimeContainer`` backed by real temp SQLite and fake ports."""

    def __init__(
        self,
        settings: AppSettings,
        db_path: Path,
        clock: FakeClock,
        machine_agent: FakeMachineAgent,
        key_inspector: FakeKeyInspector,
        provision: FakeProvisionRunner,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        nas: FakeNasManager,
        backup: FakeBackupRunner,
        self_updater: FakeSelfUpdater,
        notifier: MemoryNotifier,
    ) -> None:
        self.settings = settings
        self.core_config = CoreConfig(
            admin_user=settings.ssh.admin_user,
            tailnet=settings.tailscale.tailnet,
            user_guide_url=settings.docs.user_guide_url,
            env_tag=settings.env_tag,
            nvidia_driver_branch=settings.git.nvidia_driver_branch,
        )
        self.clock = clock
        self.registry = SqliteRegistry(db_path)
        self.machine_agent = machine_agent
        self.key_inspector = key_inspector
        self.provision = provision
        self.tailscale = tailscale
        self.metrics = metrics
        self.nas = nas
        self.backup = backup
        self.self_updater = self_updater
        self.notifier = notifier
        self.base_packages = BasePackages(all=("git", "tmux"), tags={})
        self.machine_defs = (
            MachineDef(
                name="gpu-a",
                ip="192.168.250.21",
                os="debian",
                gpu="nvidia",
                gpus=1,
                shared=True,
                sort_order=0,
            ),
        )
        self.git_source = FakeGitSource(
            GitSyncState(
                commit_sha="sha-cli",
                machines=self.machine_defs,
                base_packages=self.base_packages,
                alerts=(),
                machines_yaml_hash="mh",
                base_packages_hash="bh",
                alerts_hash="ah",
                ci_passed=True,
            )
        )

    def load_base_packages(self) -> BasePackages:
        return self.base_packages

    def load_machine_defs(self) -> tuple[MachineDef, ...]:
        return self.machine_defs

    def close(self) -> None:
        self.registry.close()

    async def aclose(self) -> None:
        self.registry.close()


class _FakeAgentRunner:
    """Minimal ``CommandRunner`` allowing real ``agent.cli.main`` execution."""

    def __init__(self) -> None:
        self.uids: dict[str, int] = {"alice": 20000, "bob": 20001}

    def run(
        self,
        args: Sequence[str],
        *,
        input_text: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> CommandResult:
        return CommandResult(returncode=0, stdout="", stderr="")

    def lookup_uid(self, user: str) -> int | None:
        return self.uids.get(user)

    def list_mlusers(self, group_name: str = "mlusers") -> list[tuple[str, int]]:
        return list(self.uids.items())


def _run_cli(
    argv: list[str],
    db_path: Path,
    clock: FakeClock,
    machine_agent: FakeMachineAgent,
    key_inspector: FakeKeyInspector,
    provision: FakeProvisionRunner,
    tailscale: FakeTailscaleClient,
    metrics: FakeMetricsClient,
    nas: FakeNasManager,
    backup: FakeBackupRunner,
    self_updater: FakeSelfUpdater,
    notifier: MemoryNotifier,
) -> tuple[int, dict[str, object], str]:
    out = StringIO()
    err = StringIO()

    def _factory(settings: AppSettings) -> _SqliteBackedCliRuntime:
        return _SqliteBackedCliRuntime(
            settings,
            db_path,
            clock,
            machine_agent,
            key_inspector,
            provision,
            tailscale,
            metrics,
            nas,
            backup,
            self_updater,
            notifier,
        )

    code = cli_main(
        argv,
        container_factory=_factory,  # type: ignore[arg-type]
        environ={},
        stdout=out,
        stderr=err,
    )
    payload = json.loads(out.getvalue()) if out.getvalue().strip() else {}
    return code, payload, err.getvalue()


class TestHeadlessMlgatectlWorkflow:
    def test_full_sqlite_backed_as_alice_workflow_in_test_env(self, tmp_path: Path):
        db_path = tmp_path / "registry.db"
        seed = SqliteRegistry(db_path)
        seed.upsert_machine(make_machine("gpu-a"))
        seed.close()

        clock = FakeClock()
        machine_agent = FakeMachineAgent(clock)
        key_inspector = FakeKeyInspector()
        provision = FakeProvisionRunner()
        tailscale = FakeTailscaleClient()
        metrics = FakeMetricsClient(clock)
        nas = FakeNasManager()
        backup = FakeBackupRunner()
        self_updater = FakeSelfUpdater()
        notifier = MemoryNotifier()

        def invoke(argv: list[str]) -> tuple[int, dict[str, object], str]:
            return _run_cli(
                ["--env", "test", "--config-dir", str(CONFIG_DIR), *argv],
                db_path,
                clock,
                machine_agent,
                key_inspector,
                provision,
                tailscale,
                metrics,
                nas,
                backup,
                self_updater,
                notifier,
            )

        # 1. register
        code, reg_json, _ = invoke(
            [
                "--as",
                "alice",
                "--json",
                "register",
                "--ts-email",
                "alice@example.com",
                "--key",
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAliceCliKey1 alice@pc",
            ]
        )
        assert code == 0 and reg_json["ok"] is True

        # 2. request
        code, req_json, _ = invoke(
            ["--as", "alice", "--json", "request", "gpu-a", "2d"]
        )
        assert code == 0 and req_json["ok"] is True
        assert machine_agent.holders["gpu-a"][0] == "alice"

        # 3. --no-role rejected while occupancy remains active
        code, norole_json, _ = invoke(
            ["--as", "alice", "--no-role", "--json", "status", "all"]
        )
        assert code != 0 and norole_json["ok"] is False
        assert machine_agent.holders["gpu-a"][0] == "alice"

        # 4. status (list + detail)
        code, st_list, _ = invoke(["--as", "alice", "--json", "status", "all"])
        assert code == 0 and st_list["ok"] is True
        code, st_det, _ = invoke(["--as", "alice", "--json", "status", "gpu-a"])
        assert code == 0 and st_det["ok"] is True

        # 5. release
        code, rel_json, _ = invoke(["--as", "alice", "--json", "release", "gpu-a"])
        assert code == 0 and rel_json["ok"] is True
        assert "gpu-a" not in machine_agent.holders

        # 6. delete -> blocks alice -> restore -> alice can request again
        code, del_json, _ = invoke(["--json", "delete", "alice", "--grace-days", "7"])
        assert code == 0 and del_json["ok"] is True

        code, blocked_json, _ = invoke(
            ["--as", "alice", "--json", "request", "gpu-a", "1d"]
        )
        assert code != 0 and blocked_json["ok"] is False

        code, rst_json, _ = invoke(["--json", "restore", "alice"])
        assert code == 0 and rst_json["ok"] is True

        code, req2_json, _ = invoke(
            ["--as", "alice", "--json", "request", "gpu-a", "1d"]
        )
        assert code == 0 and req2_json["ok"] is True

    def test_real_subprocess_check_config_and_prod_as_rejection(self, tmp_path: Path):
        cfg_dir = tmp_path / "config"
        shutil.copytree(CONFIG_DIR, cfg_dir)
        env_clean = {
            k: v for k, v in os.environ.items() if not k.startswith("MLGATES_")
        }
        env_clean["ML_GATES_ENV"] = "dev"

        mlgatectl_bin = str(Path(sys.executable).with_name("mlgatectl"))
        check_proc = subprocess.run(
            [
                mlgatectl_bin,
                "check-config",
                "--env",
                "dev",
                "--config-dir",
                str(cfg_dir),
            ],
            cwd=tmp_path,
            env=env_clean,
            capture_output=True,
            text=True,
            check=False,
        )
        assert check_proc.returncode == 0
        summary = json.loads(check_proc.stdout)
        assert summary["env"] == "dev"
        assert summary["env_tag"] == "[dev]"

        prod_env = {
            **env_clean,
            "ML_GATES_ENV": "prod",
            "DISCORD_TOKEN": "dummy-prod-token",
            "MLGATES_PATHS__REGISTRY_DB": str(tmp_path / "prod-probe.db"),
        }
        prod_proc = subprocess.run(
            [
                mlgatectl_bin,
                "--env",
                "prod",
                "--config-dir",
                str(cfg_dir),
                "--as",
                "alice",
                "--json",
                "status",
            ],
            cwd=tmp_path,
            env=prod_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert prod_proc.returncode != 0
        prod_payload = json.loads(prod_proc.stdout)
        assert prod_payload["ok"] is False
        assert "prod" in prod_payload["error"]


class TestAgentCoreEventContractRegression:
    def _build_agent_wired_env(
        self, tmp_path: Path
    ) -> tuple[
        SqliteRegistry,
        AsyncSshMachineAgent,
        FakeTailscaleClient,
        MemoryNotifier,
        FakeKeyInspector,
        FakeNasManager,
        FakeClock,
        CoreConfig,
        Machine,
        Callable[[], int],
    ]:
        root = tmp_path / "etc"
        var = tmp_path / "var"
        prom = tmp_path / "prom" / "mlgate.prom"
        root.mkdir()
        var.mkdir()
        prom.parent.mkdir()
        (root / "config.json").write_text(
            json.dumps(
                {
                    "notify_expiring_before_s": 3600,
                    "kill_term_grace_s": 10,
                    "gpu": "nvidia",
                    "remote_desktop": True,
                }
            ),
            encoding="utf-8",
        )
        clock = FakeClock()
        runner = _FakeAgentRunner()

        async def _executor(
            machine: Machine, args: list[str] | tuple[str, ...], stdin_data: str | None
        ) -> SshCommandResult:
            out = StringIO()
            rc = agent_main(
                [
                    "--root",
                    str(root),
                    "--var-dir",
                    str(var),
                    "--prom-path",
                    str(prom),
                    *args,
                ],
                runner=runner,
                now=clock.now(),
                stdin=StringIO(stdin_data or ""),
                stdout=out,
                proc_root=tmp_path / "proc",
                boot_id_path=tmp_path / "boot_id",
                reboot_required_path=tmp_path / "reboot-required",
                nas_path=tmp_path / "nas",
                gdm_conf_path=tmp_path / "gdm.conf",
                apt_lists_dir=tmp_path / "apt-lists",
            )
            return SshCommandResult(returncode=rc, stdout=out.getvalue())

        reg = SqliteRegistry(tmp_path / "registry.db")
        agent = AsyncSshMachineAgent(SshConfig(), executor=_executor)  # type: ignore[arg-type]
        ts = FakeTailscaleClient()
        notifier = MemoryNotifier()
        ki = FakeKeyInspector()
        nas = FakeNasManager()
        cfg = CoreConfig(env_tag="[dev]", tailnet="dev.ts.net")
        machine = make_machine("gpu-a", tags=("nvidia", "debian", "remote-desktop"))
        reg.upsert_machine(machine)

        def _run_tick() -> int:
            return agent_main(
                [
                    "--root",
                    str(root),
                    "--var-dir",
                    str(var),
                    "--prom-path",
                    str(prom),
                    "tick",
                ],
                runner=runner,
                now=clock.now(),
                stdin=StringIO(""),
                stdout=StringIO(),
                proc_root=tmp_path / "proc",
                boot_id_path=tmp_path / "boot_id",
                reboot_required_path=tmp_path / "reboot-required",
                nas_path=tmp_path / "nas",
                gdm_conf_path=tmp_path / "gdm.conf",
                apt_lists_dir=tmp_path / "apt-lists",
            )

        return reg, agent, ts, notifier, ki, nas, clock, cfg, machine, _run_tick

    async def test_release_handover_with_real_agent_delivers_holder_names_and_desktop_dm(
        self, tmp_path: Path
    ):
        reg, agent, ts, notifier, ki, nas, clock, cfg, _, _ = (
            self._build_agent_wired_env(tmp_path)
        )
        try:
            alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
            bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
            await register(
                alice,
                "alice",
                "ssh-ed25519 AAAAC3Alice",
                "a@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await register(
                bob,
                "bob",
                "ssh-ed25519 AAAAC3Bob",
                "b@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await request_machines(
                alice,
                "gpu-a",
                "1d",
                registry=reg,
                machine_agent=agent,
                tailscale=ts,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await request_machines(
                bob,
                "gpu-a",
                "1d",
                desktop=True,
                registry=reg,
                machine_agent=agent,
                tailscale=ts,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )

            notifier.clear()
            rel = await release_machines(
                alice,
                "gpu-a",
                registry=reg,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            assert rel.outcomes[0].new_holder == "bob"
            assert any(
                n.destination == "dm:d-alice" and n.kind == "handover"
                for n in notifier.sent
            )
            assert any(
                n.destination == "dm:d-bob" and n.kind == "handover"
                for n in notifier.sent
            )
            assert any(
                n.destination == "dm:d-bob" and n.kind == "desktop_credentials"
                for n in notifier.sent
            )
            assert any(
                n.destination == "channel:activity"
                and "@alice" in n.message.content
                and "@bob" in n.message.content
                for n in notifier.sent
            )
        finally:
            reg.close()

    async def test_tick_expiry_handover_with_real_agent_notifies_old_and_new_holder(
        self, tmp_path: Path
    ):
        reg, agent, ts, notifier, ki, nas, clock, cfg, _, run_tick = (
            self._build_agent_wired_env(tmp_path)
        )
        try:
            alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
            bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
            await register(
                alice,
                "alice",
                "ssh-ed25519 AAAAC3Alice",
                "a@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await register(
                bob,
                "bob",
                "ssh-ed25519 AAAAC3Bob",
                "b@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await request_machines(
                alice,
                "gpu-a",
                "1h",
                registry=reg,
                machine_agent=agent,
                tailscale=ts,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await request_machines(
                bob,
                "gpu-a",
                "1h",
                registry=reg,
                machine_agent=agent,
                tailscale=ts,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )

            clock.advance(timedelta(hours=2))
            assert run_tick() == 0
            notifier.clear()
            await poll_events_1m(
                registry=reg,
                machine_agent=agent,
                notifier=notifier,
                config=cfg,
            )
            assert any(
                n.destination == "dm:d-alice" and n.kind == "handover"
                for n in notifier.sent
            )
            assert any(
                n.destination == "dm:d-bob" and n.kind == "handover"
                for n in notifier.sent
            )
            assert any(
                n.destination == "channel:activity"
                and "@alice から @bob" in n.message.content
                for n in notifier.sent
            )
        finally:
            reg.close()

    async def test_booked_event_crash_recovery_from_real_agent_identifies_requester(
        self, tmp_path: Path
    ):
        reg, agent, ts, notifier, ki, nas, clock, cfg, machine, _ = (
            self._build_agent_wired_env(tmp_path)
        )
        try:
            alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
            bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
            await register(
                alice,
                "alice",
                "ssh-ed25519 AAAAC3Alice",
                "a@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )
            await register(
                bob,
                "bob",
                "ssh-ed25519 AAAAC3Bob",
                "b@example.com",
                registry=reg,
                key_inspector=ki,
                nas=nas,
                tailscale=ts,
                machine_agent=agent,
                notifier=notifier,
                clock=clock,
                config=cfg,
            )

            await agent.request(machine, "alice", 3600)
            await agent.request(machine, "bob", 3600)

            notifier.clear()
            await poll_events_1m(
                registry=reg,
                machine_agent=agent,
                notifier=notifier,
                config=cfg,
            )
            assert any(
                n.destination == "dm:d-alice"
                and n.kind == "booked"
                and "bob" in n.message.content
                for n in notifier.sent
            )
            assert any(
                n.destination == "channel:activity"
                and n.kind == "booked"
                and "@bob" in n.message.content
                for n in notifier.sent
            )
        finally:
            reg.close()
