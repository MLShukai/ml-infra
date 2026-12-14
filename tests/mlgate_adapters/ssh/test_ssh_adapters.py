"""Tests for ``OpenSshKeyInspector``, ``AsyncSshMachineAgent``, and ``PyinfraProvisionRunner``."""

import asyncio
import json
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

import mlgate_adapters.ssh.agent_client as agent_client_mod
from mlgate_adapters.config import SshConfig
from mlgate_adapters.ssh import (
    AsyncSshMachineAgent,
    OpenSshKeyInspector,
    PyinfraProvisionRunner,
    SshCommandResult,
)
from mlgate_core.errors import ValidationError
from mlgate_core.ports import KeyInspector, MachineAgent, ProvisionRunner
from mlgate_core.types import BasePackages, Machine, MachineDef
from provision.deploys import MachineProvisionSpec


def _make_machine(
    name: str = "gpu-a",
    *,
    ip: str = "192.168.250.21",
    gpu: str = "nvidia",
    gpus: int = 2,
    tags: tuple[str, ...] = ("nvidia", "multigpu", "debian"),
) -> Machine:
    return Machine(
        name=name,
        ip=ip,
        ts_device_id="ts-1",
        tags=tags,
        state="active",
        onboard_step="10_publish",
        inventory=None,
        enabled=True,
        events_seq=0,
        config_synced=True,
        packages_synced=True,
        admins_synced=True,
        os="debian",
        gpu=gpu,
        gpus=gpus,
        shared=True,
        display="nvidia",
        sort_order=1,
    )


class TestOpenSshKeyInspector:
    def test_satisfies_protocol_and_validates_generated_ed25519_key(
        self, tmp_path: Path
    ):
        key_path = tmp_path / "test_ed25519"
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "alice@laptop",
                "-f",
                str(key_path),
            ],
            check=True,
            capture_output=True,
        )
        pub_line = key_path.with_suffix(".pub").read_text(encoding="utf-8").strip()
        parts = pub_line.split()
        no_comment_line = f"{parts[0]} {parts[1]}"

        inspector: KeyInspector = OpenSshKeyInspector()
        with_comment = inspector.inspect(pub_line)
        assert with_comment.algorithm == "ssh-ed25519"
        assert with_comment.bits == 256
        assert with_comment.base64_data == parts[1]
        assert with_comment.comment == "alice@laptop"
        assert with_comment.fingerprint.startswith("SHA256:")

        without_comment = inspector.inspect(no_comment_line)
        assert without_comment.fingerprint == with_comment.fingerprint
        assert without_comment.comment is None

    @pytest.mark.parametrize(
        "bad_key",
        [
            "",
            "   ",
            "ssh-ed25519",
            "ssh-ed25519 not-valid-base64",
            "ssh-ed25519 AAAA\nssh-ed25519 BBBB",
        ],
    )
    def test_rejects_invalid_keys(self, bad_key: str):
        inspector = OpenSshKeyInspector()
        with pytest.raises(ValidationError):
            inspector.inspect(bad_key)


class TestAsyncSshMachineAgent:
    async def test_account_and_config_commands_send_expected_args_and_stdin(self):
        recorded: list[tuple[str, list[str], str | None]] = []

        async def fake_exec(
            machine: Machine, args: Sequence[str], stdin_data: str | None
        ) -> SshCommandResult:
            arg_list = list(args)
            recorded.append((machine.name, arg_list, stdin_data))
            cmd = arg_list[0]
            if cmd == "account-create":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {"ok": True, "user": "alice", "uid": 20000, "created": True}
                    ),
                )
            if cmd in {"keys-set", "account-enable"}:
                return SshCommandResult(
                    0, json.dumps({"ok": True, "user": "alice", "count": 2})
                )
            if cmd == "admins-set":
                return SshCommandResult(0, json.dumps({"ok": True, "count": 2}))
            if cmd == "account-disable":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "user": "alice",
                            "released": True,
                            "emitted_seqs": [4, 5],
                        }
                    ),
                )
            if cmd == "account-purge":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "user": "alice",
                            "purged": True,
                            "emitted_seqs": [6],
                        }
                    ),
                )
            if cmd == "accounts":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "accounts": [{"user": "alice", "uid": 20000}],
                        }
                    ),
                )
            if cmd == "config-set":
                return SshCommandResult(0, json.dumps({"ok": True}))
            raise AssertionError(f"Unexpected command: {arg_list}")

        agent: MachineAgent = AsyncSshMachineAgent(SshConfig(), executor=fake_exec)
        amd_machine = _make_machine("gpu-amd", gpu="amd")
        nv_machine = _make_machine("gpu-nv", gpu="nvidia")

        res_create_amd = await agent.account_create(
            amd_machine, "alice", 20000, ["ssh-ed25519 AAAA"]
        )
        assert res_create_amd.created is True
        assert recorded[-1][1] == ["account-create", "alice", "20000", "--amd"]
        assert recorded[-1][2] == "ssh-ed25519 AAAA\n"

        await agent.account_create(nv_machine, "alice", 20000, ["ssh-ed25519 AAAA"])
        assert recorded[-1][1] == ["account-create", "alice", "20000"]

        res_keys = await agent.keys_set(nv_machine, "alice", ["k1", "k2"])
        assert res_keys.count == 2
        assert recorded[-1][2] == "k1\nk2\n"

        res_enable = await agent.account_enable(nv_machine, "alice", ["k1", "k2"])
        assert res_enable.count == 2

        res_admins = await agent.admins_set(nv_machine, ["gop", "alice"])
        assert res_admins.count == 2
        assert recorded[-1][2] == "gop\nalice\n"

        res_disable = await agent.account_disable(nv_machine, "alice")
        assert res_disable.released is True
        assert res_disable.emitted_seqs == (4, 5)

        res_purge = await agent.account_purge(nv_machine, "alice")
        assert res_purge.purged is True
        assert res_purge.emitted_seqs == (6,)

        accts = await agent.accounts(nv_machine)
        assert len(accts) == 1
        assert accts[0].user == "alice"
        assert accts[0].uid == 20000

        await agent.config_set(nv_machine, {"gpu": "nvidia", "remote_desktop": False})
        assert json.loads(recorded[-1][2] or "{}") == {
            "gpu": "nvidia",
            "remote_desktop": False,
        }

    async def test_occupancy_events_and_package_contracts(self):
        async def fake_exec(
            machine: Machine, args: Sequence[str], stdin_data: str | None
        ) -> SshCommandResult:
            cmd = args[0]
            if cmd == "request":
                if args[1] == "bob":
                    return SshCommandResult(
                        0,
                        json.dumps(
                            {
                                "ok": False,
                                "error_code": "already_queued",
                                "position": 2,
                                "message": "already queued",
                            }
                        ),
                    )
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "status": "acquired",
                            "expires": "2026-12-15T12:00:00Z",
                            "leftover_killed": ["carol"],
                            "desktop": True,
                            "desktop_credentials": {
                                "user": "alice",
                                "rdp_port": 3389,
                                "sunshine_port": 47990,
                                "password": "secret-pw",
                            },
                            "desktop_error": None,
                            "emitted_seqs": [7],
                        }
                    ),
                )
            if cmd == "release":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "status": "released",
                            "emitted_seqs": [8],
                        }
                    ),
                )
            if cmd == "wipe":
                return SshCommandResult(
                    0,
                    json.dumps({"ok": True, "user": "alice", "emitted_seqs": [9]}),
                )
            if cmd == "maintenance":
                return SshCommandResult(
                    0,
                    json.dumps({"ok": True, "maintenance": args[1] == "on"}),
                )
            if cmd == "desktop":
                if args[1] == "on":
                    return SshCommandResult(
                        0,
                        json.dumps(
                            {
                                "ok": True,
                                "state": "on",
                                "user": "alice",
                                "rdp_port": 3389,
                                "sunshine_port": 47990,
                                "password": "pw2",
                            }
                        ),
                    )
                return SshCommandResult(
                    0, json.dumps({"ok": True, "state": "off", "user": "alice"})
                )
            if cmd == "events":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "events": [
                                {
                                    "seq": 10,
                                    "at": "2026-12-14T12:00:00Z",
                                    "kind": "expired",
                                    "user": "alice",
                                    "payload": {"reason": "timeout"},
                                }
                            ],
                            "last_seq": 10,
                        }
                    ),
                )
            if cmd == "pkg-check":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "name": "ripgrep",
                            "found": True,
                            "version": "14.1.0-1",
                            "description": "fast grep",
                            "is_base": False,
                        }
                    ),
                )
            if cmd == "pkg-check-remove":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "name": "curl",
                            "safe": False,
                            "blocked_by_base": ["curl"],
                        }
                    ),
                )
            if cmd == "pkg-apply":
                assert json.loads(stdin_data or "{}") == {
                    "base": ["git"],
                    "extra": ["ripgrep"],
                }
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "results": [
                                {
                                    "name": "ripgrep",
                                    "state": "installed",
                                    "version": "14.1.0-1",
                                    "message": "installed",
                                }
                            ],
                        }
                    ),
                )
            if cmd == "status":
                return SshCommandResult(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "state": {
                                "version": 1,
                                "holder": {
                                    "user": "alice",
                                    "since": "2026-12-14T00:00:00Z",
                                    "expires": "2026-12-15T00:00:00Z",
                                },
                                "queue": [{"user": "bob", "duration_s": 3600}],
                                "maintenance": False,
                            },
                        }
                    ),
                )
            raise AssertionError(f"Unexpected args: {args}")

        agent = AsyncSshMachineAgent(SshConfig(), executor=fake_exec)
        machine = _make_machine()

        req_ok = await agent.request(machine, "alice", 3600, desktop=True)
        assert req_ok.ok is True
        assert req_ok.status == "acquired"
        assert req_ok.expires == datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
        assert req_ok.leftover_killed == ("carol",)
        assert req_ok.desktop is not None
        assert req_ok.desktop.password == "secret-pw"
        assert req_ok.emitted_seqs == (7,)

        req_rej = await agent.request(machine, "bob", 3600)
        assert req_rej.ok is False
        assert req_rej.error_code == "already_queued"
        assert req_rej.position == 2

        rel = await agent.release(machine, "alice", admin=True)
        assert rel.status == "released"
        assert rel.emitted_seqs == (8,)

        wiped = await agent.wipe(machine, "alice")
        assert wiped.emitted_seqs == (9,)

        assert await agent.maintenance(machine, True) is True

        desk_on = await agent.desktop(machine, "on", "alice")
        assert desk_on.state == "on"
        assert desk_on.credentials is not None
        assert desk_on.credentials.password == "pw2"

        desk_off = await agent.desktop(machine, "off", "alice")
        assert desk_off.state == "off"
        assert desk_off.credentials is None

        evs = await agent.events(machine, 9)
        assert evs.last_seq == 10
        assert evs.events[0].kind == "expired"

        pchk = await agent.pkg_check(machine, "ripgrep")
        assert pchk.found is True
        assert pchk.version == "14.1.0-1"

        premove = await agent.pkg_check_remove(machine, "curl")
        assert premove.safe is False
        assert premove.blocked_by_base == ("curl",)

        papply = await agent.pkg_apply(machine, ["git"], ["ripgrep"])
        assert papply.results[0].state == "installed"

        st = await agent.status(machine)
        assert st.holder == "alice"
        assert st.queue == ("bob",)
        assert st.maintenance is False

    async def test_raises_on_nonzero_exit_or_invalid_json(self):
        async def failing_exec(
            machine: Machine, args: Sequence[str], stdin_data: str | None
        ) -> SshCommandResult:
            return SshCommandResult(1, "", "connection refused")

        agent = AsyncSshMachineAgent(SshConfig(), executor=failing_exec)
        with pytest.raises(RuntimeError, match="connection refused"):
            await agent.status(_make_machine())

    async def test_pkg_apply_uses_at_least_600s_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        recorded_timeouts: list[float | None] = []

        class _FakeProc:
            def __init__(self, payload: dict[str, object]) -> None:
                self.stdout = json.dumps(payload)
                self.stderr = ""
                self.exit_status = 0

        class _FakeConn:
            async def run(
                self, cmd: str, input: str | None = None, check: bool = False
            ) -> _FakeProc:
                if "pkg-apply" in cmd:
                    return _FakeProc({"ok": True, "results": []})
                return _FakeProc(
                    {
                        "ok": True,
                        "state": {
                            "version": 1,
                            "holder": None,
                            "queue": [],
                            "maintenance": False,
                        },
                    }
                )

        class _FakeConnectCtx:
            async def __aenter__(self) -> _FakeConn:
                return _FakeConn()

            async def __aexit__(self, *args: object) -> None:
                return None

        def _fake_connect(**kwargs: object) -> _FakeConnectCtx:
            return _FakeConnectCtx()

        orig_wait_for = asyncio.wait_for

        async def _spy_wait_for(coro: object, timeout: float | None = None) -> object:
            recorded_timeouts.append(timeout)
            return await orig_wait_for(coro, timeout=timeout)  # type: ignore[arg-type]

        monkeypatch.setattr(agent_client_mod.asyncssh, "connect", _fake_connect)
        monkeypatch.setattr(agent_client_mod.asyncio, "wait_for", _spy_wait_for)

        machine = _make_machine()
        agent_default = AsyncSshMachineAgent(SshConfig(), timeout_s=60.0)
        await agent_default.status(machine)
        await agent_default.pkg_apply(machine, ["git"], [])
        assert recorded_timeouts == [60.0, 600.0]

        agent_long = AsyncSshMachineAgent(SshConfig(), timeout_s=900.0)
        await agent_long.pkg_apply(machine, ["git"], [])
        assert recorded_timeouts[-1] == 900.0


class TestPyinfraProvisionRunner:
    async def test_onboard_steps_probe_deploy_and_tailscale_url(self):
        recorded_specs: list[MachineProvisionSpec] = []
        recorded_modules: list[list[str]] = []
        admin_cmds: list[list[str]] = []
        steps: list[str] = []

        def fake_probe(ip: str, **kwargs: object) -> dict[str, object]:
            return {
                "ip": ip,
                "os": {"id": "debian", "version_id": "13", "pretty_name": "Debian 13"},
                "inferred_gpu": "nvidia",
                "inferred_gpus": 2,
            }

        def fake_deploy(
            spec: MachineProvisionSpec,
            *,
            modules: Sequence[str] | None = None,
            on_step: object = None,
        ) -> dict[str, object]:
            recorded_specs.append(spec)
            mod_list = list(modules or ())
            recorded_modules.append(mod_list)
            if callable(on_step):
                for mod in mod_list:
                    on_step(mod)
            return {"succeeded": True, "modules": mod_list}

        async def fake_admin_cmd(
            ip: str,
            admin_user: str,
            port: int,
            key: Path | None,
            argv: Sequence[str],
        ) -> tuple[int, str, str]:
            cmd = list(argv)
            admin_cmds.append(cmd)
            if cmd[:2] == ["sudo", "-n"]:
                return 0, "", ""
            if cmd == ["tailscale", "status", "--json"]:
                return 0, json.dumps({"BackendState": "NeedsLogin"}), ""
            if "tailscale" in cmd and "up" in cmd:
                return (
                    0,
                    "To authenticate, visit:\n\thttps://login.tailscale.com/a/abc123\n",
                    "",
                )
            return 0, "", ""

        runner: ProvisionRunner = PyinfraProvisionRunner(
            SshConfig(admin_user="gop", port=22),
            nas_export="192.168.250.11:/srv/nfs/ml",
            probe_fn=fake_probe,
            deploy_fn=fake_deploy,
            admin_cmd_fn=fake_admin_cmd,
        )

        mdef = MachineDef(
            name="t-ml-1",
            ip="192.168.250.21",
            os="debian",
            gpu="nvidia",
            gpus=2,
            shared=True,
            manual_tags=("remote-desktop",),
        )
        base_pkgs = BasePackages(
            all=("curl", "git"),
            tags={"remote-desktop": ("obs-studio",), "other": ("ignored",)},
        )

        res = await runner.run_onboard_steps(
            mdef,
            admin_user="gop",
            base_packages=base_pkgs,
            nvidia_driver_branch="580",
            ssh_public_key="ssh-ed25519 AAAA mlgate",
            admins=("gop", "alice"),
            config_payload={"gpu": "nvidia", "remote_desktop": True},
            on_step=steps.append,
        )

        assert res.os_match is True
        assert res.inventory["gpu"] == "nvidia"
        assert res.inventory["gpus"] == 2
        assert res.ts_login_url == "https://login.tailscale.com/a/abc123"
        assert recorded_specs[0].base_packages == ("curl", "git", "obs-studio")
        assert recorded_modules[0] == [
            "base",
            "gpu_nvidia",
            "docker",
            "mlgate",
            "nas",
            "monitoring",
            "tailscale",
            "remote_desktop",
        ]
        assert "1_connect" in steps
        assert "3_inventory" in steps
        assert "8_tailscale" in steps
        assert "11_remote_desktop" in steps

    async def test_onboard_stops_on_os_mismatch_without_deploy(self):
        deploy_called = False

        def fake_probe(ip: str, **kwargs: object) -> dict[str, object]:
            return {
                "ip": ip,
                "os": {
                    "id": "ubuntu",
                    "version_id": "24.04",
                    "pretty_name": "Ubuntu 24.04",
                },
            }

        def fake_deploy(
            spec: MachineProvisionSpec, **kwargs: object
        ) -> dict[str, object]:
            nonlocal deploy_called
            deploy_called = True
            return {"succeeded": True}

        async def fake_admin_cmd(
            ip: str, admin_user: str, port: int, key: Path | None, argv: Sequence[str]
        ) -> tuple[int, str, str]:
            return 0, "", ""

        runner = PyinfraProvisionRunner(
            SshConfig(),
            probe_fn=fake_probe,
            deploy_fn=fake_deploy,
            admin_cmd_fn=fake_admin_cmd,
        )
        mdef = MachineDef(
            name="t-ubuntu",
            ip="192.168.250.31",
            os="debian",
            gpu="none",
            gpus=0,
            shared=True,
        )
        res = await runner.run_onboard_steps(
            mdef,
            admin_user="gop",
            base_packages=BasePackages(all=(), tags={}),
            nvidia_driver_branch="580",
            ssh_public_key="ssh-ed25519 AAAA",
            admins=("gop",),
            config_payload={},
        )
        assert res.os_match is False
        assert "Ubuntu" in (res.os_detail or "")
        assert deploy_called is False

    async def test_deploy_agent_and_upgrade_driver(self):
        calls: list[tuple[str, list[str], str]] = []
        admin_cmds: list[list[str]] = []

        def fake_deploy(
            spec: MachineProvisionSpec,
            *,
            modules: Sequence[str] | None = None,
            on_step: object = None,
        ) -> dict[str, object]:
            mod_list = list(modules or ())
            calls.append((spec.name, mod_list, spec.nvidia_driver_branch))
            if spec.name == "gpu-down":
                raise RuntimeError("unreachable")
            return {"succeeded": True}

        async def fake_admin_cmd(
            ip: str, admin_user: str, port: int, key: Path | None, argv: Sequence[str]
        ) -> tuple[int, str, str]:
            admin_cmds.append(list(argv))
            return 0, "", ""

        runner = PyinfraProvisionRunner(
            SshConfig(),
            deploy_fn=fake_deploy,
            admin_cmd_fn=fake_admin_cmd,
        )
        m_ok = _make_machine("gpu-ok")
        m_down = _make_machine("gpu-down")

        deploy_res = await runner.deploy_agent([m_ok, m_down], admin_user="gop")
        assert deploy_res == {"gpu-ok": True, "gpu-down": False}
        assert calls[0] == ("gpu-ok", ["mlgate"], "580")

        upgraded = await runner.upgrade_driver(
            m_ok, admin_user="gop", nvidia_driver_branch="580"
        )
        assert upgraded is True
        assert calls[-1] == ("gpu-ok", ["gpu_nvidia"], "580")
        assert ["sudo", "-n", "systemctl", "reboot"] in admin_cmds

    @pytest.mark.parametrize(
        ("pci_gpus", "expected_skip", "expected_gpu_mod"),
        [
            ([], True, None),
            ([{"vendor": "aspeed", "description": "ASPEED"}], True, None),
            ([{"vendor": "nvidia", "description": "RTX 4090"}], False, "gpu_nvidia"),
            ([{"vendor": "amd", "description": "MI250"}], False, "gpu_amd"),
        ],
    )
    async def test_tailscale_disabled_and_skip_hardware_gpu_when_absent(
        self,
        pci_gpus: list[dict[str, str]],
        expected_skip: bool,
        expected_gpu_mod: str | None,
    ):
        recorded_specs: list[MachineProvisionSpec] = []
        recorded_modules: list[list[str]] = []
        admin_cmds: list[list[str]] = []

        def fake_probe(ip: str, **kwargs: object) -> dict[str, object]:
            return {
                "ip": ip,
                "os": {"id": "debian", "version_id": "13", "pretty_name": "Debian 13"},
                "pci_gpus": pci_gpus,
            }

        def fake_deploy(
            spec: MachineProvisionSpec,
            *,
            modules: Sequence[str] | None = None,
            on_step: object = None,
        ) -> dict[str, object]:
            recorded_specs.append(spec)
            mod_list = list(modules or ())
            recorded_modules.append(mod_list)
            return {"succeeded": True, "modules": mod_list}

        async def fake_admin_cmd(
            ip: str, admin_user: str, port: int, key: Path | None, argv: Sequence[str]
        ) -> tuple[int, str, str]:
            cmd = list(argv)
            admin_cmds.append(cmd)
            return 0, "", ""

        declared_gpu = "amd" if expected_gpu_mod == "gpu_amd" else "nvidia"
        runner = PyinfraProvisionRunner(
            SshConfig(admin_user="gop", port=22),
            nas_export="192.168.250.11:/srv/nas",
            probe_fn=fake_probe,
            deploy_fn=fake_deploy,
            admin_cmd_fn=fake_admin_cmd,
            tailscale_enabled=False,
            skip_hardware_gpu_when_absent=True,
        )
        mdef = MachineDef(
            name="t-ml-2",
            ip="192.168.250.22",
            os="debian",
            gpu=declared_gpu,
            gpus=1,
            shared=True,
            manual_tags=("remote-desktop",),
        )
        res = await runner.run_onboard_steps(
            mdef,
            admin_user="gop",
            base_packages=BasePackages(all=("curl",), tags={}),
            nvidia_driver_branch="580",
            ssh_public_key="ssh-ed25519 AAAA mlgate",
            admins=("gop",),
            config_payload={},
        )

        assert res.os_match is True
        assert res.ts_login_url is None
        assert recorded_specs[0].skip_hardware_gpu is expected_skip
        assert "tailscale" not in recorded_modules[0]
        assert not any("tailscale" in cmd for cmd in admin_cmds)
        if expected_skip:
            assert "gpu_nvidia" not in recorded_modules[0]
            assert "gpu_amd" not in recorded_modules[0]
            assert "remote_desktop" not in recorded_modules[0]
        else:
            assert expected_gpu_mod in recorded_modules[0]
            assert "remote_desktop" in recorded_modules[0]
