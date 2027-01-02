"""Contract tests for ``mlgate_adapters.cli`` (``mlgatectl``) boundaries and guards."""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import cast, override

import httpx
import pytest

from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import AppSettings, load_settings
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_core.machines import ExtraPoolDef, ExtraPoolName, FlavorDef
from mlgate_core.types import (
    AlertRuleFile,
    GitSyncState,
    Node,
    NodeGpuInfo,
    VmImage,
)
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

_KEY_1 = "ssh-ed25519 AAAAC3NzaC1lZDI1Key1 alice@laptop"
_KEY_2 = "ssh-ed25519 AAAAC3NzaC1lZDI2Key2 alice@workstation"


@dataclass
class _CliHarness:
    runtime: RuntimeContainer
    hypervisor: FakeHypervisor


def _make_settings(tmp_path: Path, *, env: str = "test") -> AppSettings:
    env_map: dict[str, str] = {
        "ML_GATE_ENV": env,
        "MLGATE_PATHS__REGISTRY_DB": str(tmp_path / "registry.db"),
        "MLGATE_PATHS__SNAPSHOT_DIR": str(tmp_path / "snapshot"),
        "MLGATE_PATHS__PVE_TOKENS_FILE": str(tmp_path / "pve-tokens.json"),
        "MLGATE_PATHS__SMB_USERS_FILE": str(tmp_path / "smb-users.json"),
    }
    if env == "prod":
        env_map["DISCORD_TOKEN"] = "prod-test-token"
    return load_settings(config_dir=CONFIG_DIR, environ=env_map)


def _make_harness(
    tmp_path: Path,
    *,
    env: str = "test",
    seed_cluster: bool = True,
    hypervisor: FakeHypervisor | None = None,
) -> _CliHarness:
    settings = _make_settings(tmp_path, env=env)
    clock = FakeClock()
    hv = FakeHypervisor() if hypervisor is None else hypervisor
    machines = sample_machines_config()
    runtime = build_runtime(
        settings,
        clock=clock,
        hypervisor=hv,
        smb=FakeSmbGateway(),
        tailscale=FakeTailscaleClient(),
        metrics=FakeMetricsClient(clock),
        provisioner=FakeNodeProvisioner(),
        notifier=FakeNotifier(),
        key_inspector=FakeKeyInspector(),
        git_source=FakeGitSource(
            GitSyncState(
                commit_sha="deadbeef0001",
                machines_config=machines,
                alerts=(AlertRuleFile("mlgate.rules.yml", "groups: []\n"),),
                machines_yaml_hash="mh-1",
                alerts_hash="ah-1",
                ci_passed=True,
            )
        ),
        backup_runner=FakeBackupRunner(),
        self_updater=FakeSelfUpdater(),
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
    return _CliHarness(runtime=runtime, hypervisor=hv)


def _run_cli(
    argv: list[str],
    harness: _CliHarness | None = None,
    *,
    environ: dict[str, str] | None = None,
    stdin_text: str = "",
    tailscale_transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[int, str, str]:
    out = StringIO()
    err = StringIO()
    code = cli_main(
        argv,
        runtime_override=harness.runtime if harness is not None else None,
        environ=environ,
        stdout=out,
        stderr=err,
        stdin=StringIO(stdin_text),
        tailscale_transport=tailscale_transport,
    )
    return code, out.getvalue(), err.getvalue()


class TestCliConfigAndTailscale:
    def test_check_config_human_json_and_missing_dir(self, tmp_path: Path):
        code_h, out_h, err_h = _run_cli(
            ["check-config", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={},
        )
        assert code_h == 0 and err_h == ""
        assert "env=dev" in out_h

        code_j, out_j, err_j = _run_cli(
            [
                "check-config",
                "--env",
                "test",
                "--config-dir",
                str(CONFIG_DIR),
                "--json",
            ],
            environ={},
        )
        assert code_j == 0 and err_j == ""
        payload = cast(dict[str, object], json.loads(out_j))
        assert payload["ok"] is True
        assert cast(dict[str, object], payload["result"])["env_tag"] == "[test]"

        code_missing, out_missing, _ = _run_cli(
            ["--json", "check-config", "--env", "dev", "--config-dir", str(tmp_path)],
            environ={},
        )
        assert code_missing == 2
        assert cast(dict[str, object], json.loads(out_missing))["ok"] is False

    def test_check_tailscale_requires_oauth_and_never_leaks_secrets(self):
        code_no_creds, out_no_creds, _ = _run_cli(
            [
                "--json",
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
            ],
            environ={},
        )
        assert code_no_creds == 1
        assert "TS_OAUTH_CLIENT_ID" in str(json.loads(out_no_creds)["error"])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "secret-access-token",
                        "scope": "policy_file:write users:read",
                    },
                )
            if request.url.path == "/api/v2/tailnet/dev.example.ts.net/acl":
                assert (
                    request.headers.get("Authorization") == "Bearer secret-access-token"
                )
                return httpx.Response(200, json={"acls": []})
            return httpx.Response(404)

        code, out, err = _run_cli(
            [
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--json",
            ],
            environ={
                "TS_OAUTH_CLIENT_ID": "super-secret-id",
                "TS_OAUTH_CLIENT_SECRET": "super-secret-val",
            },
            tailscale_transport=httpx.MockTransport(handler),
        )
        assert code == 0 and err == ""
        assert "super-secret-val" not in out
        assert "secret-access-token" not in out
        payload = cast(dict[str, object], json.loads(out))
        assert payload["ok"] is True
        res = cast(dict[str, object], payload["result"])
        assert res["oauth_ok"] is True and res["acl_ok"] is True


class TestCliProdGuardAndActorSimulation:
    @pytest.mark.parametrize(
        "sim_flags",
        [["--as", "111222333"], ["--admin"], ["--no-role"]],
    )
    def test_prod_rejects_simulation_flags(self, tmp_path: Path, sim_flags: list[str]):
        code, out, err = _run_cli(
            [*sim_flags, "check-config", "--config-dir", str(CONFIG_DIR)],
            environ={"ML_GATE_ENV": "prod", "DISCORD_TOKEN": "prod-tok"},
        )
        assert code == 1 and out == "" and "prod" in err

        harness = _make_harness(tmp_path, env="prod", seed_cluster=False)
        try:
            code_j, out_j, _ = _run_cli([*sim_flags, "--json", "status"], harness)
            assert code_j == 1
            payload = cast(dict[str, object], json.loads(out_j))
            assert payload["ok"] is False and "prod" in str(payload["error"])
        finally:
            harness.runtime.close()

    def test_actor_role_resolution_and_flag_placement(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            # --no-role denied with structured error_type
            code_nr, out_nr, _ = _run_cli(
                [
                    "--no-role",
                    "--json",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_nr == 1
            assert json.loads(out_nr)["error_type"] == "PermissionDeniedError"

            # Global flags accepted after subcommand too
            code_reg, out_reg, _ = _run_cli(
                [
                    "register",
                    "--as",
                    "1001",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                    "--json",
                ],
                harness,
            )
            assert code_reg == 0 and json.loads(out_reg)["ok"] is True

            # Regular user denied on admin command; default operator allowed
            code_adm, out_adm, _ = _run_cli(
                ["--as", "1001", "--json", "config", "list"], harness
            )
            assert code_adm == 1
            assert json.loads(out_adm)["error_type"] == "PermissionDeniedError"

            code_op, out_op, _ = _run_cli(["--json", "config", "list"], harness)
            assert code_op == 0 and json.loads(out_op)["ok"] is True

            # --admin and --no-role cannot be combined
            code_bad, _, err_bad = _run_cli(["--admin", "--no-role", "status"], harness)
            assert code_bad == 1 and "cannot be used together" in err_bad
        finally:
            harness.runtime.close()


class TestCliInputAndConfirmationGuards:
    def test_key_file_repeatable_keys_removed_raw_image_and_destroy_confirmation(
        self, tmp_path: Path
    ):
        harness = _make_harness(tmp_path)
        try:
            key_file = tmp_path / "alice_key.pub"
            key_file.write_text(_KEY_2 + "\n", encoding="utf-8")

            # Repeatable --key and --key-file inputs
            code_reg, out_reg, _ = _run_cli(
                [
                    "--as",
                    "2001",
                    "--json",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                    "--key-file",
                    str(key_file),
                ],
                harness,
            )
            assert code_reg == 0
            reg_res = cast(dict[str, object], json.loads(out_reg)["result"])
            assert len(cast(list[object], reg_res["key_results"])) == 2

            # Removed --image raw is rejected at CLI argument boundary
            code_raw, _, err_raw = _run_cli(
                ["--as", "2001", "--json", "request", "4090-1", "--image", "raw"],
                harness,
            )
            assert code_raw != 0
            assert "raw" in err_raw or "invalid choice" in err_raw

            # Provision a VM to verify destructive confirmation guards
            assert (
                _run_cli(
                    ["--as", "2001", "--json", "request", "4090-1", "--name", "box"],
                    harness,
                )[0]
                == 0
            )

            # --json mode requires --yes
            code_no_yes, out_no_yes, _ = _run_cli(
                ["--as", "2001", "--json", "destroy", "alice-box"], harness
            )
            assert code_no_yes == 1 and "--yes" in str(json.loads(out_no_yes)["error"])

            # Interactive mode respects 'n' cancel and 'y' confirm
            code_declined, _, err_declined = _run_cli(
                ["--as", "2001", "destroy", "alice-box"],
                harness,
                stdin_text="n\n",
            )
            assert code_declined == 1 and "キャンセル" in err_declined
            assert harness.runtime.registry.get_vm_by_name("alice-box") is not None

            code_ok, _, _ = _run_cli(
                ["--as", "2001", "destroy", "alice-box"],
                harness,
                stdin_text="y\n",
            )
            assert code_ok == 0
            assert harness.runtime.registry.get_vm_by_name("alice-box") is None
        finally:
            harness.runtime.close()


class _LockCheckingHypervisor(FakeHypervisor):
    def __init__(self) -> None:
        super().__init__()
        self.lock_ref: asyncio.Lock | None = None
        self.lock_states: list[bool] = []

    @override
    async def create_vm(
        self,
        node: Node,
        *,
        vmid: int,
        name: str,
        template_vmid: int,
        flavor: FlavorDef,
        image: VmImage,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        assigned_gpus: Sequence[NodeGpuInfo],
        extra_pools: Mapping[ExtraPoolName, ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        if self.lock_ref is not None:
            self.lock_states.append(self.lock_ref.locked())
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

    @override
    async def rename_vm(self, node: Node, *, vmid: int, new_name: str) -> None:
        if self.lock_ref is not None:
            self.lock_states.append(self.lock_ref.locked())
        await super().rename_vm(node, vmid=vmid, new_name=new_name)

    @override
    async def shutdown_vm(self, node: Node, *, vmid: int, timeout_s: int) -> None:
        if self.lock_ref is not None:
            self.lock_states.append(self.lock_ref.locked())
        await super().shutdown_vm(node, vmid=vmid, timeout_s=timeout_s)

    @override
    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
        firewall_rules: Sequence[dict[str, object]] | None = None,
    ) -> None:
        if self.lock_ref is not None:
            self.lock_states.append(self.lock_ref.locked())
        await super().start_vm(
            node,
            vmid=vmid,
            flavor=flavor,
            assigned_gpus=assigned_gpus,
            firewall_rules=firewall_rules,
        )


class TestCliMutationLock:
    def test_mutating_commands_acquire_runtime_mutation_lock(self, tmp_path: Path):
        hv = _LockCheckingHypervisor()
        harness = _make_harness(tmp_path, hypervisor=hv)
        hv.lock_ref = harness.runtime.mutation_lock
        try:
            assert (
                _run_cli(
                    [
                        "--as",
                        "4001",
                        "register",
                        "--username",
                        "bob",
                        "--email",
                        "bob@example.com",
                        "--key",
                        _KEY_1,
                    ],
                    harness,
                )[0]
                == 0
            )
            assert _run_cli(["--as", "4001", "request", "4090-1"], harness)[0] == 0
            assert hv.lock_states == [True]
            assert not harness.runtime.mutation_lock.locked()
        finally:
            harness.runtime.close()

    def test_node_rebuild_templates_and_tick_templates_cli_contracts(
        self, tmp_path: Path
    ):
        harness = _make_harness(tmp_path)
        lock_during_build: list[bool] = []
        prov = harness.runtime.provisioner
        assert isinstance(prov, FakeNodeProvisioner)
        prov.on_rebuild_hook = lambda _node: lock_during_build.append(
            harness.runtime.mutation_lock.locked()
        )
        try:
            # Non-admin denied
            code_denied, out_denied, _ = _run_cli(
                ["--as", "1001", "--json", "node", "rebuild-templates", "gpu-01"],
                harness,
            )
            assert code_denied == 1
            assert json.loads(out_denied)["error_type"] == "PermissionDeniedError"

            # Single-node manual rebuild succeeds without holding mutation_lock during build
            code_one, out_one, _ = _run_cli(
                ["--json", "node", "rebuild-templates", "gpu-01"], harness
            )
            assert code_one == 0
            payload_one = json.loads(out_one)
            assert payload_one["ok"] is True
            assert payload_one["result"]["node"]["name"] == "gpu-01"
            assert lock_during_build == [False]
            assert not harness.runtime.mutation_lock.locked()

            # --all rebuilds all active nodes
            code_all, out_all, _ = _run_cli(
                ["--json", "node", "rebuild-templates", "--all"], harness
            )
            assert code_all == 0
            payload_all = json.loads(out_all)
            assert payload_all["ok"] is True
            assert len(payload_all["result"]["rebuilt"]) >= 1

            # tick templates --force works via tick entrypoint
            code_tick, out_tick, _ = _run_cli(
                ["--json", "tick", "templates", "--force"], harness
            )
            assert code_tick == 0
            assert json.loads(out_tick)["ok"] is True
        finally:
            harness.runtime.close()

    def test_node_wipe_extra_cli_contracts(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        prov = harness.runtime.provisioner
        assert isinstance(prov, FakeNodeProvisioner)
        harness.runtime.registry.update_node_state("gpu-01", "onboarding")
        prov.wipe_results[("gpu-01", "fast")] = "/dev/nvme1n1"
        try:
            # Non-admin denied
            code_denied, out_denied, _ = _run_cli(
                [
                    "--as",
                    "1001",
                    "--json",
                    "node",
                    "wipe-extra",
                    "gpu-01",
                    "fast",
                    "--yes",
                ],
                harness,
            )
            assert code_denied == 1
            assert json.loads(out_denied)["error_type"] == "PermissionDeniedError"

            # --json requires --yes
            code_no_yes, out_no_yes, _ = _run_cli(
                ["--json", "node", "wipe-extra", "gpu-01", "fast"], harness
            )
            assert code_no_yes == 1
            assert "--yes" in str(json.loads(out_no_yes)["error"])
            assert prov.wipe_calls == []

            # Interactive cancel does not execute wipe
            code_cancel, _, err_cancel = _run_cli(
                ["node", "wipe-extra", "gpu-01", "fast"],
                harness,
                stdin_text="n\n",
            )
            assert code_cancel == 1
            assert "キャンセル" in err_cancel
            assert prov.wipe_calls == []

            # --yes executes wipe and outputs JSON result
            code_ok, out_ok, _ = _run_cli(
                ["--json", "node", "wipe-extra", "gpu-01", "fast", "--yes"],
                harness,
            )
            assert code_ok == 0
            payload = json.loads(out_ok)
            assert payload["ok"] is True
            assert payload["result"]["pool"] == "fast"
            assert payload["result"]["resolved_device"] == "/dev/nvme1n1"
            assert prov.wipe_calls == [("gpu-01", "fast")]
        finally:
            harness.runtime.close()

    def test_node_reboot_cli_contracts(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        hv = harness.runtime.hypervisor
        assert isinstance(hv, FakeHypervisor)
        try:
            # Non-admin denied
            code_denied, out_denied, _ = _run_cli(
                ["--as", "1001", "--json", "node", "reboot", "gpu-01", "--yes"],
                harness,
            )
            assert code_denied == 1
            assert json.loads(out_denied)["error_type"] == "PermissionDeniedError"
            assert [c for c in hv.calls if c[0] == "reboot_node"] == []

            # --json requires --yes
            code_no_yes, out_no_yes, _ = _run_cli(
                ["--json", "node", "reboot", "gpu-01"], harness
            )
            assert code_no_yes == 1
            assert "--yes" in str(json.loads(out_no_yes)["error"])
            assert [c for c in hv.calls if c[0] == "reboot_node"] == []

            # Interactive cancel does not reboot
            code_cancel, _, err_cancel = _run_cli(
                ["node", "reboot", "gpu-01"],
                harness,
                stdin_text="n\n",
            )
            assert code_cancel == 1
            assert "キャンセル" in err_cancel
            assert [c for c in hv.calls if c[0] == "reboot_node"] == []

            # --yes executes reboot and outputs JSON result
            code_ok, out_ok, _ = _run_cli(
                ["--json", "node", "reboot", "gpu-01", "--yes"],
                harness,
            )
            assert code_ok == 0
            payload = json.loads(out_ok)
            assert payload["ok"] is True
            assert payload["result"]["node"]["name"] == "gpu-01"
            assert [c for c in hv.calls if c[0] == "reboot_node"] == [
                ("reboot_node", "gpu-01", {})
            ]
        finally:
            harness.runtime.close()

    def test_rename_vm_cli_human_json_and_mutation_lock(self, tmp_path: Path):
        hv = _LockCheckingHypervisor()
        harness = _make_harness(tmp_path, hypervisor=hv)
        hv.lock_ref = harness.runtime.mutation_lock
        try:
            code_reg, _, _ = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0
            code_req, _, _ = _run_cli(
                ["--as", "1001", "request", "4090-1", "--name", "old"],
                harness,
            )
            assert code_req == 0
            hv.lock_states.clear()

            code_j, out_j, err_j = _run_cli(
                ["--as", "1001", "--json", "rename", "alice-old", "new1"],
                harness,
            )
            assert code_j == 0 and err_j == ""
            assert hv.lock_states == [True]
            assert not harness.runtime.mutation_lock.locked()
            payload = cast(dict[str, object], json.loads(out_j))
            assert payload["ok"] is True
            res = cast(dict[str, object], payload["result"])
            assert res["old_name"] == "alice-old"
            assert res["new_name"] == "alice-new1"

            code_h, out_h, err_h = _run_cli(
                ["--as", "1001", "rename", "alice-new1", "new2"],
                harness,
            )
            assert code_h == 0 and err_h == ""
            assert hv.lock_states == [True, True]
            assert "alice-new1" in out_h and "alice-new2" in out_h
        finally:
            harness.runtime.close()

    def test_restart_vm_cli_human_json_and_mutation_lock(self, tmp_path: Path):
        hv = _LockCheckingHypervisor()
        harness = _make_harness(tmp_path, hypervisor=hv)
        hv.lock_ref = harness.runtime.mutation_lock
        try:
            code_reg, _, _ = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0
            code_req, _, _ = _run_cli(
                ["--as", "1001", "request", "4090-1", "--name", "box"],
                harness,
            )
            assert code_req == 0
            hv.lock_states.clear()

            code_j, out_j, err_j = _run_cli(
                ["--as", "1001", "--json", "restart", "alice-box"],
                harness,
            )
            assert code_j == 0 and err_j == ""
            assert hv.lock_states == [True, True]
            assert not harness.runtime.mutation_lock.locked()
            payload = cast(dict[str, object], json.loads(out_j))
            assert payload["ok"] is True
            res = cast(dict[str, object], payload["result"])
            vm_obj = cast(dict[str, object], res["vm"])
            assert vm_obj["name"] == "alice-box"
            assert vm_obj["state"] == "running"

            hv.lock_states.clear()
            code_h, out_h, err_h = _run_cli(
                ["--as", "1001", "restart", "alice-box"],
                harness,
            )
            assert code_h == 0 and err_h == ""
            assert hv.lock_states == [True, True]
            assert "alice-box" in out_h and "再起動" in out_h
        finally:
            harness.runtime.close()

    def test_tailscale_invite_pending_blocks_non_register_commands_and_alerts(
        self, tmp_path: Path
    ):
        harness = _make_harness(tmp_path)
        ts = cast(FakeTailscaleClient, harness.runtime.tailscale)
        notifier = cast(FakeNotifier, harness.runtime.notifier)
        ts.strict_membership = True
        try:
            code_reg, _, err_reg = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0 and err_reg == ""
            notifier.sent.clear()

            for argv in (
                ["--as", "1001", "status"],
                ["--as", "1001", "key", "list"],
                ["--as", "1001", "request", "4090-1"],
            ):
                notifier.sent.clear()
                code, _, err = _run_cli(argv, harness)
                assert code == 1
                assert "Tailscale" in err
                assert "alice@example.com" in err
                alerts = [
                    n
                    for n in notifier.sent
                    if n.destination == "channel:alerts"
                    and n.kind == "tailscale_invite_pending"
                ]
                assert len(alerts) == 1

            # Register update remains allowed while invite is pending
            code_upd, _, err_upd = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice-fixed@example.com",
                ],
                harness,
            )
            assert code_upd == 0 and err_upd == ""

            # After joining Tailnet, commands succeed
            ts.existing_members.add("alice-fixed@example.com")
            code_ok, out_ok, err_ok = _run_cli(
                ["--as", "1001", "key", "list"],
                harness,
            )
            assert code_ok == 0 and err_ok == ""
            assert "alice" in out_ok
        finally:
            harness.runtime.close()

    def test_status_config_cli_readable_by_regular_user_in_human_and_json(
        self, tmp_path: Path
    ):
        harness = _make_harness(tmp_path)
        try:
            code_reg, _, err_reg = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0 and err_reg == ""

            code_set, _, err_set = _run_cli(
                ["--admin", "config", "set", "vm.max_per_user", "7"],
                harness,
            )
            assert code_set == 0 and err_set == ""

            code_h, out_h, err_h = _run_cli(
                ["--as", "1001", "status", "config"],
                harness,
            )
            assert code_h == 0 and err_h == ""
            assert "現在のクラスタ設定" in out_h
            assert "vm.max_per_user" in out_h
            assert "7" in out_h

            code_j, out_j, err_j = _run_cli(
                ["--as", "1001", "--json", "status", "config"],
                harness,
            )
            assert code_j == 0 and err_j == ""
            payload = cast(dict[str, object], json.loads(out_j))
            assert payload["ok"] is True
            res = cast(dict[str, object], payload["result"])
            assert res["mode"] == "config"
            assert res["vm_limit"] == 7
        finally:
            harness.runtime.close()

    def test_cli_request_start_and_change_with_custom_vcpus_ram_gb(
        self, tmp_path: Path
    ):
        harness = _make_harness(tmp_path)
        try:
            code_reg, _, err_reg = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0 and err_reg == ""

            code_req, out_req, err_req = _run_cli(
                [
                    "--as",
                    "1001",
                    "--json",
                    "request",
                    "4090-1",
                    "--name",
                    "custom1",
                    "--vcpus",
                    "4",
                    "--ram-gb",
                    "16",
                ],
                harness,
            )
            assert code_req == 0 and err_req == ""
            req_payload = cast(dict[str, object], json.loads(out_req))
            vm_data = cast(
                dict[str, object], cast(dict[str, object], req_payload["result"])["vm"]
            )
            assert vm_data["vcpus"] == 4 and vm_data["ram_gb"] == 16

            code_chg, out_chg, err_chg = _run_cli(
                [
                    "--as",
                    "1001",
                    "--json",
                    "change",
                    "alice-custom1",
                    "--vcpus",
                    "6",
                    "--ram-gb",
                    "24",
                ],
                harness,
            )
            assert code_chg == 0 and err_chg == ""
            chg_payload = cast(dict[str, object], json.loads(out_chg))
            chg_res = cast(dict[str, object], chg_payload["result"])
            assert chg_res["restarted"] is True
            assert chg_res["effective_vcpus"] == 6
            assert chg_res["effective_ram_gb"] == 24
        finally:
            harness.runtime.close()


class TestCliRequestTargetNode:
    def test_cli_request_with_target_node(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            code_reg, _, err_reg = _run_cli(
                [
                    "--as",
                    "1001",
                    "register",
                    "--username",
                    "alice",
                    "--email",
                    "alice@example.com",
                    "--key",
                    _KEY_1,
                ],
                harness,
            )
            assert code_reg == 0 and err_reg == ""

            code_req, out_req, err_req = _run_cli(
                [
                    "--as",
                    "1001",
                    "--json",
                    "request",
                    "4090-1",
                    "--name",
                    "pinned",
                    "--node",
                    "gpu-01",
                ],
                harness,
            )
            assert code_req == 0 and err_req == ""
            req_payload = cast(dict[str, object], json.loads(out_req))
            vm_data = cast(
                dict[str, object], cast(dict[str, object], req_payload["result"])["vm"]
            )
            assert vm_data["node"] == "gpu-01"
            assert vm_data["requested_node"] == "gpu-01"
        finally:
            harness.runtime.close()
