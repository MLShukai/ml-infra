"""Unit and contract tests for ``mlgate_adapters.cli`` (``mlgatectl``)."""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from io import StringIO
from pathlib import Path
from typing import cast, override

import httpx
import pytest

from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import AppSettings, load_settings
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_core.machines import ExtraPoolDef, ExtraPoolName, FlavorDef, MachinesConfig
from mlgate_core.types import (
    AlertRuleFile,
    BackupResult,
    GitSyncState,
    Node,
    NodeGpuInfo,
    NodeInventory,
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
    settings: AppSettings
    runtime: RuntimeContainer
    clock: FakeClock
    hypervisor: FakeHypervisor
    smb: FakeSmbGateway
    tailscale: FakeTailscaleClient
    metrics: FakeMetricsClient
    provisioner: FakeNodeProvisioner
    notifier: FakeNotifier
    backup: FakeBackupRunner
    git_source: FakeGitSource
    machines: MachinesConfig


def _make_settings(
    tmp_path: Path,
    *,
    env: str = "test",
    extra_environ: dict[str, str] | None = None,
) -> AppSettings:
    db_path = tmp_path / "registry.db"
    snap_dir = tmp_path / "snapshot"
    tokens_file = tmp_path / "pve-tokens.json"
    smb_file = tmp_path / "smb-users.json"
    env_map: dict[str, str] = {
        "ML_GATE_ENV": env,
        "MLGATE_PATHS__REGISTRY_DB": str(db_path),
        "MLGATE_PATHS__SNAPSHOT_DIR": str(snap_dir),
        "MLGATE_PATHS__PVE_TOKENS_FILE": str(tokens_file),
        "MLGATE_PATHS__SMB_USERS_FILE": str(smb_file),
    }
    if env == "prod":
        env_map["DISCORD_TOKEN"] = "prod-test-token"
    if extra_environ:
        env_map.update(extra_environ)
    return load_settings(config_dir=CONFIG_DIR, environ=env_map)


def _make_harness(
    tmp_path: Path,
    *,
    env: str = "test",
    seed_cluster: bool = True,
    extra_environ: dict[str, str] | None = None,
) -> _CliHarness:
    settings = _make_settings(tmp_path, env=env, extra_environ=extra_environ)
    clock = FakeClock()
    hypervisor = FakeHypervisor()
    smb = FakeSmbGateway()
    tailscale = FakeTailscaleClient()
    metrics = FakeMetricsClient(clock)
    provisioner = FakeNodeProvisioner()
    notifier = FakeNotifier()
    key_inspector = FakeKeyInspector()
    backup = FakeBackupRunner()
    self_updater = FakeSelfUpdater()
    machines = sample_machines_config()
    git_source = FakeGitSource(
        GitSyncState(
            commit_sha="deadbeef0001",
            machines_config=machines,
            alerts=(
                AlertRuleFile(filename="mlgate.rules.yml", content="groups: []\n"),
            ),
            machines_yaml_hash="mh-1",
            alerts_hash="ah-1",
            ci_passed=True,
        )
    )

    runtime = build_runtime(
        settings,
        clock=clock,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        provisioner=provisioner,
        notifier=notifier,
        key_inspector=key_inspector,
        git_source=git_source,
        backup_runner=backup,
        self_updater=self_updater,
    )

    if seed_cluster:
        runtime.registry.set_bot_state("machines_config_json", machines.to_json())
        for node_name, node_def in machines.nodes.items():
            node = make_node(
                node_name,
                ip=node_def.ip,
                mac=node_def.mac,
                install_disk=node_def.install_disk,
                gpus=dict(node_def.gpus),
                extra_pools=dict(node_def.extra_pools),
                allow_flavors=node_def.allow_flavors,
                pci_devices=node_def.pci_devices,
            )
            runtime.registry.upsert_node(node)

    return _CliHarness(
        settings=settings,
        runtime=runtime,
        clock=clock,
        hypervisor=hypervisor,
        smb=smb,
        tailscale=tailscale,
        metrics=metrics,
        provisioner=provisioner,
        notifier=notifier,
        backup=backup,
        git_source=git_source,
        machines=machines,
    )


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
    inp = StringIO(stdin_text)
    code = cli_main(
        argv,
        runtime_override=harness.runtime if harness is not None else None,
        environ=environ,
        stdout=out,
        stderr=err,
        stdin=inp,
        tailscale_transport=tailscale_transport,
    )
    return code, out.getvalue(), err.getvalue()


class TestCliConfigAndTailscale:
    def test_check_config_human_and_json(self):
        code_human, out_human, err_human = _run_cli(
            ["check-config", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={},
        )
        assert code_human == 0
        assert err_human == ""
        assert "env=dev" in out_human
        assert "tailnet=dev.example.ts.net" in out_human

        code_json, out_json, err_json = _run_cli(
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
        assert code_json == 0
        assert err_json == ""
        payload = cast(dict[str, object], json.loads(out_json))
        assert payload["ok"] is True
        result = cast(dict[str, object], payload["result"])
        assert result["env"] == "test"
        assert result["env_tag"] == "[test]"
        assert result["tailnet"] == "test.example.ts.net"

    def test_check_config_missing_dir_returns_nonzero(self, tmp_path: Path):
        code, out, err = _run_cli(
            ["--json", "check-config", "--env", "dev", "--config-dir", str(tmp_path)],
            environ={},
        )
        assert code == 2
        assert err == ""
        payload = cast(dict[str, object], json.loads(out))
        assert payload["ok"] is False
        assert "not found" in str(payload["error"])

    def test_check_tailscale_requires_oauth_credentials_without_fake(self):
        code, out, _ = _run_cli(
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
        assert code == 1
        payload = cast(dict[str, object], json.loads(out))
        assert payload["ok"] is False
        assert "TS_OAUTH_CLIENT_ID" in str(payload["error"])

    def test_check_tailscale_live_httpx_mock_transport_and_fake_runtime(
        self, tmp_path: Path
    ):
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

        transport = httpx.MockTransport(handler)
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
            tailscale_transport=transport,
        )
        assert code == 0
        assert err == ""
        assert "super-secret-val" not in out
        assert "secret-access-token" not in out
        payload = cast(dict[str, object], json.loads(out))
        assert payload["ok"] is True
        res = cast(dict[str, object], payload["result"])
        assert res["oauth_ok"] is True
        assert res["acl_ok"] is True
        assert res["granted_scopes"] == ["policy_file:write", "users:read"]

        # With FakeTailscaleClient injected via build_runtime
        harness = _make_harness(tmp_path)
        try:
            code_fake, out_fake, _ = _run_cli(["check-tailscale"], harness)
            assert code_fake == 0
            assert "tailscale ok:" in out_fake
        finally:
            harness.runtime.close()


class TestCliProdGuardAndActorSimulation:
    @pytest.mark.parametrize(
        "sim_flags",
        [
            ["--as", "111222333"],
            ["--admin"],
            ["--no-role"],
        ],
    )
    def test_prod_rejects_simulation_flags(self, tmp_path: Path, sim_flags: list[str]):
        # Via environ ML_GATE_ENV=prod + --config-dir
        code, out, err = _run_cli(
            [*sim_flags, "check-config", "--config-dir", str(CONFIG_DIR)],
            environ={"ML_GATE_ENV": "prod", "DISCORD_TOKEN": "prod-tok"},
        )
        assert code == 1
        assert out == ""
        assert "prod" in err

        # Via --json + runtime_override with prod settings
        harness = _make_harness(tmp_path, env="prod", seed_cluster=False)
        try:
            code_j, out_j, _ = _run_cli([*sim_flags, "--json", "status"], harness)
            assert code_j == 1
            payload = cast(dict[str, object], json.loads(out_j))
            assert payload["ok"] is False
            assert "prod" in str(payload["error"])
        finally:
            harness.runtime.close()

    def test_actor_roles_and_flag_placement(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            # --no-role rejected on register and admin commands
            code, out, _ = _run_cli(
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
            assert code == 1
            assert (
                cast(dict[str, object], json.loads(out))["error_type"]
                == "PermissionDeniedError"
            )

            # Register regular user with --as (global flags after subcommand too)
            code, out, _ = _run_cli(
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
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            # Regular user (--as 1001 without --admin) rejected on admin commands
            for admin_cmd in (
                ["maintenance", "gpu-01", "on"],
                ["config", "list"],
                ["node", "sync"],
                ["tick", "1m"],
                ["backup"],
            ):
                code_adm, out_adm, _ = _run_cli(
                    ["--as", "1001", "--json", *admin_cmd], harness
                )
                assert code_adm == 1
                assert (
                    cast(dict[str, object], json.loads(out_adm))["error_type"]
                    == "PermissionDeniedError"
                )

            # Default operator actor has admin permissions (cli-operator)
            code_op, out_op, _ = _run_cli(["--json", "config", "list"], harness)
            assert code_op == 0
            assert cast(dict[str, object], json.loads(out_op))["ok"] is True

            # --admin and --no-role cannot be combined
            code_bad, _, err_bad = _run_cli(["--admin", "--no-role", "status"], harness)
            assert code_bad == 1
            assert "cannot be used together" in err_bad
        finally:
            harness.runtime.close()


class TestCliUserAndVmLifecycle:
    def test_full_user_and_vm_lifecycle_json_and_human(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            key_file = tmp_path / "alice_key.pub"
            key_file.write_text(_KEY_2 + "\n", encoding="utf-8")

            # 1. register
            code, out, _ = _run_cli(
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
                ],
                harness,
            )
            assert code == 0
            reg_payload = cast(dict[str, object], json.loads(out))
            assert reg_payload["ok"] is True
            reg_res = cast(dict[str, object], reg_payload["result"])
            assert reg_res["is_update"] is False
            assert cast(dict[str, object], reg_res["user"])["username"] == "alice"

            # 2. key add (--key-file), key list, key remove
            code, out, _ = _run_cli(
                ["--as", "2001", "key", "add", "--key-file", str(key_file)],
                harness,
            )
            assert code == 0
            assert "追加: 1 件" in out

            code, out, _ = _run_cli(["--as", "2001", "--json", "key", "list"], harness)
            assert code == 0
            keys_result = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            keys_list = cast(list[dict[str, object]], keys_result["keys"])
            assert len(keys_list) == 2

            code, out, _ = _run_cli(
                ["--as", "2001", "--json", "key", "remove", str(keys_list[1]["id"])],
                harness,
            )
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            # 3. request (desktop image)
            code, out, _ = _run_cli(
                [
                    "--as",
                    "2001",
                    "--json",
                    "request",
                    "4090-1",
                    "--duration",
                    "2h",
                    "--image",
                    "desktop",
                    "--name",
                    "train",
                ],
                harness,
            )
            assert code == 0
            req_payload = cast(dict[str, object], json.loads(out))
            assert req_payload["ok"] is True
            vm_data = cast(
                dict[str, object],
                cast(dict[str, object], req_payload["result"])["vm"],
            )
            assert vm_data["name"] == "alice-train"
            assert vm_data["state"] == "running"
            assert vm_data["image"] == "desktop"

            # 4. desktop credentials re-issue
            code, out, _ = _run_cli(["--as", "2001", "desktop", "alice-train"], harness)
            assert code == 0
            assert "alice-train" in out
            assert "[test]" in out

            # 5. extend
            code, out, _ = _run_cli(
                ["--as", "2001", "--json", "extend", "alice-train", "2h"],
                harness,
            )
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            # 6. status (cluster, mine, node detail)
            code, out, _ = _run_cli(["--as", "2001", "status"], harness)
            assert code == 0
            assert "ML クラスタ稼働状況" in out

            code, out, _ = _run_cli(
                ["--as", "2001", "--json", "status", "mine"], harness
            )
            assert code == 0
            st_mine = cast(dict[str, object], json.loads(out))
            assert cast(dict[str, object], st_mine["result"])["mode"] == "mine"

            code, out, _ = _run_cli(["--admin", "--json", "status", "users"], harness)
            assert code == 0
            st_users = cast(dict[str, object], json.loads(out))
            assert cast(dict[str, object], st_users["result"])["mode"] == "users"

            code, out, _ = _run_cli(
                ["--as", "2001", "--json", "status", "gpu-01"], harness
            )
            assert code == 0
            st_node = cast(dict[str, object], json.loads(out))
            st_node_res = cast(dict[str, object], st_node["result"])
            assert cast(dict[str, object], st_node_res["node"])["name"] == "gpu-01"

            # 7. shutdown
            code, out, _ = _run_cli(
                ["--as", "2001", "shutdown", "alice-train"], harness
            )
            assert code == 0
            assert "停止" in out

            # 8. clone
            code, out, _ = _run_cli(
                ["--as", "2001", "--json", "clone", "alice-train", "exp2"],
                harness,
            )
            assert code == 0
            clone_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert (
                cast(dict[str, object], clone_res["cloned_vm"])["name"] == "alice-exp2"
            )

            # 9. start with flavor/duration change
            code, out, _ = _run_cli(
                [
                    "--as",
                    "2001",
                    "--json",
                    "start",
                    "alice-train",
                    "--duration",
                    "4h",
                    "--flavor",
                    "4090-2",
                ],
                harness,
            )
            assert code == 0
            start_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert start_res["status"] == "running"
            assert start_res["flavor_changed"] is True

            # 10. destroy confirmation guard & execution
            code_no_yes, out_no_yes, _ = _run_cli(
                ["--as", "2001", "--json", "destroy", "alice-train"],
                harness,
            )
            assert code_no_yes == 1
            assert "--yes" in str(json.loads(out_no_yes)["error"])

            code_declined, _, err_declined = _run_cli(
                ["--as", "2001", "destroy", "alice-train"],
                harness,
                stdin_text="n\n",
            )
            assert code_declined == 1
            assert "キャンセル" in err_declined

            code_prompt_ok, out_prompt_ok, _ = _run_cli(
                ["--as", "2001", "destroy", "alice-exp2"],
                harness,
                stdin_text="y\n",
            )
            assert code_prompt_ok == 0
            assert "破棄" in out_prompt_ok

            code_yes, out_yes, _ = _run_cli(
                ["--as", "2001", "--json", "destroy", "alice-train", "--yes"],
                harness,
            )
            assert code_yes == 0
            assert (
                cast(
                    dict[str, object],
                    cast(dict[str, object], json.loads(out_yes))["result"],
                )["previous_state"]
                == "running"
            )
        finally:
            harness.runtime.close()

    def test_register_repeatable_keys_email_update_and_raw_image(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            code, out, _ = _run_cli(
                [
                    "--as",
                    "2099",
                    "--json",
                    "register",
                    "--username",
                    "carol",
                    "--email",
                    "carol@example.com",
                    "--key",
                    _KEY_1,
                    "--key",
                    _KEY_2,
                ],
                harness,
            )
            assert code == 0
            res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert len(cast(list[object], res["key_results"])) == 2

            # 2nd register updates email without needing keys
            code_upd, out_upd, _ = _run_cli(
                [
                    "--as",
                    "2099",
                    "--json",
                    "register",
                    "--username",
                    "carol",
                    "--email",
                    "carol-new@example.com",
                ],
                harness,
            )
            assert code_upd == 0
            upd_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out_upd))["result"],
            )
            assert upd_res["is_update"] is True
            assert upd_res["ts_email_changed"] is True

            # request --image raw
            code_raw, out_raw, _ = _run_cli(
                [
                    "--as",
                    "2099",
                    "--json",
                    "request",
                    "4090-1",
                    "--image",
                    "raw",
                ],
                harness,
            )
            assert code_raw == 0
            raw_vm = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out_raw))["result"],
            )
            assert cast(dict[str, object], raw_vm["vm"])["image"] == "raw"
        finally:
            harness.runtime.close()


class TestCliAdminAndOperations:
    def test_admin_user_node_config_tick_and_backup_commands(self, tmp_path: Path):
        harness = _make_harness(tmp_path)
        try:
            # Register user alice and provision one running VM
            assert (
                _run_cli(
                    [
                        "--as",
                        "3001",
                        "register",
                        "--username",
                        "alice",
                        "--email",
                        "alice@example.com",
                        "--key",
                        _KEY_1,
                    ],
                    harness,
                )[0]
                == 0
            )
            assert (
                _run_cli(
                    ["--as", "3001", "request", "4090-1", "--name", "box"],
                    harness,
                )[0]
                == 0
            )

            # maintenance on / off
            code, out, _ = _run_cli(["--json", "maintenance", "gpu-01", "on"], harness)
            assert code == 0
            mnt_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert mnt_res["maintenance"] is True

            code, out, _ = _run_cli(["maintenance", "gpu-01", "off"], harness)
            assert code == 0
            assert "メンテナンスを終了" in out

            # config list / set / reset
            code, out, _ = _run_cli(
                [
                    "--json",
                    "config",
                    "set",
                    "request.default_duration",
                    "12h",
                    "--scope",
                    "4090-1",
                ],
                harness,
            )
            assert code == 0
            cfg_set = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert cfg_set["scope"] == "flavor:4090-1"
            assert cfg_set["new_value"] == "12h"

            code, out, _ = _run_cli(
                ["--json", "config", "list", "--scope", "flavor:4090-1"],
                harness,
            )
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            code, out, _ = _run_cli(
                [
                    "--json",
                    "config",
                    "reset",
                    "request.default_duration",
                    "--scope",
                    "4090-1",
                ],
                harness,
            )
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            # delete (with --yes) and restore
            code, out, _ = _run_cli(
                ["--json", "delete", "alice", "--days", "7", "--yes"],
                harness,
            )
            assert code == 0
            del_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert del_res["stopped_vms"] == ["alice-box"]
            assert "alice" in harness.smb.disabled

            code, out, _ = _run_cli(["--json", "restore", "alice"], harness)
            assert code == 0
            assert "alice" not in harness.smb.disabled

            # node sync / onboard / unlock-install / retire
            code, out, _ = _run_cli(["--json", "node", "sync"], harness)
            assert code == 0
            assert cast(dict[str, object], json.loads(out))["ok"] is True

            pending = make_node(
                "gpu-new",
                ip="192.168.250.29",
                mac="aa:bb:cc:dd:ee:29",
                state="pending_install",
                install_locked=True,
                gpus={},
                with_inventory=False,
            )
            harness.runtime.registry.upsert_node(pending)

            code, out, _ = _run_cli(["node", "unlock-install", "gpu-new"], harness)
            assert code == 0
            assert "pending_install" in out
            unlocked = harness.runtime.registry.get_node("gpu-new")
            assert unlocked is not None and unlocked.install_locked is False

            harness.provisioner.inventories["gpu-new"] = NodeInventory(
                cpu_cores=32,
                ram_gb=128,
                gpus=(),
                iommu_isolated=True,
            )
            code, out, _ = _run_cli(["--json", "node", "onboard", "gpu-new"], harness)
            assert code == 0
            onb_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert cast(dict[str, object], onb_res["node"])["state"] == "active"

            # Failed onboard returns exit 1 with structured result
            harness.provisioner.fail_at_step = "3_vfio"
            code_fail, out_fail, _ = _run_cli(
                ["--json", "node", "onboard", "gpu-new"], harness
            )
            assert code_fail == 1
            fail_payload = cast(dict[str, object], json.loads(out_fail))
            assert fail_payload["ok"] is False
            assert "result" in fail_payload
            harness.provisioner.fail_at_step = None

            code, out, _ = _run_cli(["--json", "node", "retire", "gpu-new"], harness)
            assert code == 0
            ret_res = cast(
                dict[str, object],
                cast(dict[str, object], json.loads(out))["result"],
            )
            assert ret_res["completed"] is True

            # tick 1m / 5m / 1h
            harness.clock.advance(timedelta(minutes=5))
            for which in ("1m", "5m", "1h"):
                code_t, out_t, _ = _run_cli(["--json", "tick", which], harness)
                assert code_t == 0
                assert cast(dict[str, object], json.loads(out_t))["ok"] is True

            # backup success & failure
            code_b, out_b, _ = _run_cli(["--json", "backup"], harness)
            assert code_b == 0
            assert cast(dict[str, object], json.loads(out_b))["ok"] is True

            harness.backup.next_result = BackupResult(
                local_ok=False, remote_ok=True, local_error="disk full"
            )
            code_bf, out_bf, _ = _run_cli(["--json", "backup"], harness)
            assert code_bf == 1
            bf_payload = cast(dict[str, object], json.loads(out_bf))
            assert bf_payload["ok"] is False
            assert "disk full" in str(bf_payload["error"])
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


class TestCliMutationLock:
    def test_mutating_commands_acquire_runtime_mutation_lock(self, tmp_path: Path):
        settings = _make_settings(tmp_path)
        clock = FakeClock()
        hypervisor = _LockCheckingHypervisor()
        machines = sample_machines_config()
        runtime = build_runtime(
            settings,
            clock=clock,
            hypervisor=hypervisor,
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
                    alerts=(),
                    machines_yaml_hash="mh-1",
                    alerts_hash="ah-1",
                )
            ),
            backup_runner=FakeBackupRunner(),
            self_updater=FakeSelfUpdater(),
        )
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
        hypervisor.lock_ref = runtime.mutation_lock

        try:
            out = StringIO()
            err = StringIO()
            assert (
                cli_main(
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
                    runtime_override=runtime,
                    stdout=out,
                    stderr=err,
                )
                == 0
            )
            assert (
                cli_main(
                    ["--as", "4001", "request", "4090-1"],
                    runtime_override=runtime,
                    stdout=out,
                    stderr=err,
                )
                == 0
            )
            assert hypervisor.lock_states == [True]
            assert not runtime.mutation_lock.locked()
        finally:
            runtime.close()
