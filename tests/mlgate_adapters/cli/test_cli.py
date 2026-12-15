"""Tests for ``mlgate_adapters.cli`` (``mlgatectl``) and ``mlgate_adapters.runtime``."""

import json
from io import StringIO
from pathlib import Path

import httpx
import pytest

import mlgate_adapters.runtime as runtime_mod
from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.config import AppSettings, SshConfig, load_settings
from mlgate_adapters.notify import MemoryNotifier
from mlgate_adapters.runtime import RuntimeContainer, SystemClock, open_runtime
from mlgate_adapters.ssh import PyinfraProvisionRunner
from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.types import BasePackages, CoreConfig, GitSyncState, MachineDef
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
    InMemoryRegistry,
    make_machine,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "config"


class _FakeCliRuntime:
    """In-memory ``RuntimeContainer`` substitute for deterministic CLI tests."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.core_config = CoreConfig(
            admin_user=settings.ssh.admin_user,
            tailnet=settings.tailscale.tailnet,
            user_guide_url=settings.docs.user_guide_url,
            env_tag=settings.env_tag,
            nvidia_driver_branch=settings.git.nvidia_driver_branch,
        )
        self.clock = FakeClock()
        self.registry = InMemoryRegistry()
        self.machine_agent = FakeMachineAgent(self.clock)
        self.key_inspector = FakeKeyInspector()
        self.provision = FakeProvisionRunner()
        self.tailscale = FakeTailscaleClient()
        self.metrics = FakeMetricsClient(self.clock)
        self.nas = FakeNasManager()
        self.backup = FakeBackupRunner()
        self.self_updater = FakeSelfUpdater()
        self.notifier = MemoryNotifier()
        self.base_packages = BasePackages(
            all=("git", "tmux"),
            tags={"remote-desktop": ("obs-studio",)},
        )
        self.machine_defs: tuple[MachineDef, ...] = (
            MachineDef(
                name="gpu-a",
                ip="192.168.250.21",
                os="debian",
                gpu="nvidia",
                gpus=1,
                shared=True,
                manual_tags=("remote-desktop",),
                sort_order=0,
            ),
        )
        self.git_source = FakeGitSource(
            GitSyncState(
                commit_sha="abc123def456",
                machines=self.machine_defs,
                base_packages=self.base_packages,
                alerts=(),
                machines_yaml_hash="h1",
                base_packages_hash="h2",
                alerts_hash="h3",
                ci_passed=True,
            )
        )
        self.closed = False

    def load_base_packages(self) -> BasePackages:
        return self.base_packages

    def load_machine_defs(self) -> tuple[MachineDef, ...]:
        return self.machine_defs

    def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


def _run_cli(
    argv: list[str],
    runtime: _FakeCliRuntime,
    *,
    environ: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    out = StringIO()
    err = StringIO()
    code = cli_main(
        argv,
        container_factory=lambda _settings: runtime,  # type: ignore[arg-type, return-value]
        environ={} if environ is None else environ,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


class TestRuntimeContainer:
    async def test_builds_and_closes_runtime_with_temp_sqlite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        captured_nas_exports: list[str | None] = []
        orig_runner = PyinfraProvisionRunner

        def _spy_runner(
            ssh_cfg: SshConfig,
            *,
            nas_export: str | None = None,
            tailscale_enabled: bool = True,
            skip_hardware_gpu_when_absent: bool = False,
        ) -> PyinfraProvisionRunner:
            captured_nas_exports.append(nas_export)
            return orig_runner(
                ssh_cfg,
                nas_export=nas_export,
                tailscale_enabled=tailscale_enabled,
                skip_hardware_gpu_when_absent=skip_hardware_gpu_when_absent,
            )

        monkeypatch.setattr(runtime_mod, "PyinfraProvisionRunner", _spy_runner)

        settings = load_settings(
            env="dev",
            config_dir=CONFIG_DIR,
            environ={
                "MLGATES_PATHS__REGISTRY_DB": str(tmp_path / "registry.db"),
                "MLGATES_PATHS__SNAPSHOT_DIR": str(tmp_path / "snapshot"),
                "MLGATES_PATHS__GIT_REPO_DIR": str(REPO_ROOT),
                "MLGATES_PATHS__NAS_EXPORT": "192.168.250.10:/volume1/ml",
            },
        )
        clock = SystemClock()
        assert clock.now().tzinfo is not None

        async with open_runtime(settings) as container:
            assert isinstance(container, RuntimeContainer)
            assert container.core_config.env_tag == "[dev]"
            assert container.settings.paths.nas_export == "192.168.250.10:/volume1/ml"
            assert captured_nas_exports == ["192.168.250.10:/volume1/ml"]
            base = container.load_base_packages()
            assert "git" in base.all
            mdefs = container.load_machine_defs()
            assert isinstance(mdefs, tuple)


class TestMlgatectlCli:
    def test_check_config_outputs_json_summary(self):
        out = StringIO()
        err = StringIO()
        code = cli_main(
            ["check-config", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={},
            stdout=out,
            stderr=err,
        )
        assert code == 0
        payload = json.loads(out.getvalue())
        assert payload["env"] == "dev"
        assert payload["notifier"] == "console"

    def test_check_tailscale_requires_oauth_credentials(self):
        out = StringIO()
        err = StringIO()
        code = cli_main(
            [
                "--json",
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
            ],
            environ={},
            stdout=out,
            stderr=err,
        )
        assert code == 1
        payload = json.loads(out.getvalue())
        assert payload["ok"] is False
        assert payload["error_type"] == "ValidationError"
        assert "TS_OAUTH_CLIENT_ID" in payload["error"]

        out_txt = StringIO()
        err_txt = StringIO()
        code_txt = cli_main(
            ["check-tailscale", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            environ={},
            stdout=out_txt,
            stderr=err_txt,
        )
        assert code_txt == 1
        assert "TS_OAUTH_CLIENT_ID" in err_txt.getvalue()

    def test_check_tailscale_outputs_json_and_summary(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "secret-tok",
                        "expires_in": 3600,
                        "scope": "devices:core device_invites",
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/dev.example.ts.net/devices"
            ):
                return httpx.Response(
                    200,
                    json={
                        "devices": [
                            {"id": "d-1", "hostname": "laptop", "tags": []},
                            {"id": "d-2", "hostname": "gpu-1", "tags": ["tag:ml"]},
                        ]
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/device/d-1/device-invites"
            ):
                return httpx.Response(200, content=b"null")
            return httpx.Response(404)

        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        creds_env = {
            "TS_OAUTH_CLIENT_ID": "secret-cid",
            "TS_OAUTH_CLIENT_SECRET": "secret-csec",
        }

        rt_json = _FakeCliRuntime(settings)
        rt_json.tailscale = HttpxTailscaleClient(  # type: ignore[assignment]
            tailnet=settings.tailscale.tailnet,
            client_id="secret-cid",
            client_secret="secret-csec",
            transport=httpx.MockTransport(handler),
        )
        code_json, out_json, err_json = _run_cli(
            [
                "--json",
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
            ],
            rt_json,
            environ=creds_env,
        )
        assert code_json == 0
        assert err_json == ""
        assert rt_json.closed is True
        for secret in ("secret-tok", "secret-cid", "secret-csec"):
            assert secret not in out_json
        payload = json.loads(out_json)
        assert payload["ok"] is True
        assert payload["result"] == {
            "tailnet": "dev.example.ts.net",
            "oauth_ok": True,
            "granted_scopes": ["devices:core", "device_invites"],
            "total_devices": 2,
            "untagged_devices": 1,
            "tagged_devices": 1,
            "device_invites_ok": True,
            "checked_device_hostname": "laptop",
        }

        rt_txt = _FakeCliRuntime(settings)
        rt_txt.tailscale = HttpxTailscaleClient(  # type: ignore[assignment]
            tailnet=settings.tailscale.tailnet,
            client_id="secret-cid",
            client_secret="secret-csec",
            transport=httpx.MockTransport(handler),
        )
        code_txt, out_txt, err_txt = _run_cli(
            ["check-tailscale", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            rt_txt,
            environ=creds_env,
        )
        assert code_txt == 0
        assert err_txt == ""
        assert "tailscale ok: tailnet=dev.example.ts.net" in out_txt
        assert "devices=2 (untagged=1)" in out_txt
        assert "device_invites_ok=True" in out_txt
        for secret in ("secret-tok", "secret-cid", "secret-csec"):
            assert secret not in out_txt

    def test_check_tailscale_fails_on_insufficient_scope_or_http_error(self):
        def read_only_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "secret-tok",
                        "expires_in": 3600,
                        "scope": "devices:core device_invites:read",
                    },
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/v2/tailnet/dev.example.ts.net/devices"
            ):
                return httpx.Response(200, json={"devices": []})
            return httpx.Response(404)

        def http_error_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v2/oauth/token":
                return httpx.Response(401, json={"message": "unauthorized"})
            return httpx.Response(404)

        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        creds_env = {
            "TS_OAUTH_CLIENT_ID": "secret-cid",
            "TS_OAUTH_CLIENT_SECRET": "secret-csec",
        }

        rt_ro = _FakeCliRuntime(settings)
        rt_ro.tailscale = HttpxTailscaleClient(  # type: ignore[assignment]
            tailnet=settings.tailscale.tailnet,
            client_id="secret-cid",
            client_secret="secret-csec",
            transport=httpx.MockTransport(read_only_handler),
        )
        code_ro, out_ro, err_ro = _run_cli(
            [
                "--json",
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
            ],
            rt_ro,
            environ=creds_env,
        )
        assert code_ro == 1
        assert err_ro == ""
        assert rt_ro.closed is True
        ro_payload = json.loads(out_ro)
        assert ro_payload["ok"] is False
        assert ro_payload["error_type"] == "ValidationError"
        assert "device_invites:read" in ro_payload["error"]

        rt_err = _FakeCliRuntime(settings)
        rt_err.tailscale = HttpxTailscaleClient(  # type: ignore[assignment]
            tailnet=settings.tailscale.tailnet,
            client_id="secret-cid",
            client_secret="secret-csec",
            transport=httpx.MockTransport(http_error_handler),
        )
        code_err, out_err, err_err = _run_cli(
            ["check-tailscale", "--env", "dev", "--config-dir", str(CONFIG_DIR)],
            rt_err,
            environ=creds_env,
        )
        assert code_err == 1
        assert out_err == ""
        assert "401" in err_err
        for secret in ("secret-tok", "secret-cid", "secret-csec"):
            assert secret not in err_err

        # Injected container without check_connectivity fails cleanly instead of hitting network
        rt_fake = _FakeCliRuntime(settings)
        code_fake, out_fake, _ = _run_cli(
            [
                "--json",
                "check-tailscale",
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
            ],
            rt_fake,
            environ=creds_env,
        )
        assert code_fake == 1
        assert rt_fake.closed is True
        assert json.loads(out_fake)["error_type"] == "ValidationError"

    @pytest.mark.parametrize(
        "argv_tail",
        [
            ["--as", "alice", "status"],
            ["--admin", "status"],
            ["--no-role", "status"],
            ["status", "--admin"],
            ["status", "--no-role"],
        ],
    )
    def test_rejects_impersonation_flags_in_prod_before_runtime_build(
        self, argv_tail: list[str]
    ):
        out = StringIO()
        err = StringIO()
        built = False

        def _fail_if_called(_settings: AppSettings) -> RuntimeContainer:
            nonlocal built
            built = True
            raise AssertionError("RuntimeContainer.build must not be called")

        code = cli_main(
            [
                "--env",
                "prod",
                "--config-dir",
                str(CONFIG_DIR),
                "--json",
                *argv_tail,
            ],
            container_factory=_fail_if_called,
            environ={"DISCORD_TOKEN": "prod-token"},
            stdout=out,
            stderr=err,
        )
        assert code != 0
        assert built is False
        data = json.loads(out.getvalue())
        assert data["ok"] is False
        assert data["error_type"] == "ValidationError"
        assert "prod" in data["error"]
        assert err.getvalue() == ""

    def test_prod_as_flag_fails_cleanly_with_default_runtime_factory(self):
        out = StringIO()
        err = StringIO()
        code = cli_main(
            [
                "--env",
                "prod",
                "--config-dir",
                str(CONFIG_DIR),
                "--as",
                "alice",
                "status",
            ],
            environ={"DISCORD_TOKEN": "prod-token"},
            stdout=out,
            stderr=err,
        )
        assert code != 0
        assert "prod" in err.getvalue()

    def test_subcommand_admin_flag_matches_top_level_admin_flag(self):
        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        rt = _FakeCliRuntime(settings)
        rt.registry.upsert_machine(make_machine("gpu-a"))

        code_before, out_before, _ = _run_cli(
            [
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--admin",
                "--json",
                "status",
            ],
            rt,
        )
        code_after, out_after, _ = _run_cli(
            [
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--json",
                "status",
                "--admin",
            ],
            rt,
        )
        assert code_before == 0
        assert code_after == 0
        assert json.loads(out_before) == json.loads(out_after)

    def test_unregistered_as_user_register_and_no_role_denial(self):
        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        rt = _FakeCliRuntime(settings)

        # Invalid username format for --as
        bad_code, _, bad_err = _run_cli(
            [
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--as",
                "BadName!",
                "status",
            ],
            rt,
        )
        assert bad_code != 0
        assert "Invalid --as" in bad_err

        # Unregistered --as alice register derives discord_id = "cli:alice"
        code, out, _ = _run_cli(
            [
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--as",
                "alice",
                "--json",
                "register",
                "--ts-email",
                "alice@example.com",
                "--key",
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAliceTestKey alice@laptop",
            ],
            rt,
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["result"]["user"]["discord_id"] == "cli:alice"
        assert payload["result"]["user"]["username"] == "alice"
        assert rt.nas.dirs["alice"] == 20000

        # --no-role denies commands
        denied_code, denied_out, _ = _run_cli(
            [
                "--env",
                "dev",
                "--config-dir",
                str(CONFIG_DIR),
                "--as",
                "alice",
                "--no-role",
                "--json",
                "key",
                "list",
            ],
            rt,
        )
        assert denied_code != 0
        assert json.loads(denied_out)["ok"] is False

    def test_full_user_and_admin_command_routing(self):
        settings = load_settings(env="dev", config_dir=CONFIG_DIR, environ={})
        rt = _FakeCliRuntime(settings)
        rt.registry.upsert_machine(
            make_machine("gpu-a", tags=("nvidia", "debian", "remote-desktop"))
        )
        base_flags = ["--env", "dev", "--config-dir", str(CONFIG_DIR)]

        # Register alice
        code, _, _ = _run_cli(
            [
                *base_flags,
                "--as",
                "alice",
                "register",
                "--ts-email",
                "alice@example.com",
                "--key",
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAlicePrimaryKey1 alice-1",
            ],
            rt,
        )
        assert code == 0

        # Key add / list / remove
        code, out, _ = _run_cli(
            [
                *base_flags,
                "--as",
                "alice",
                "--json",
                "key",
                "add",
                "--key",
                "ssh-ed25519 BBBBB3NzaC1lZDI1NTE5AAAAIAliceSecondKey2 alice-2",
            ],
            rt,
        )
        assert code == 0
        assert json.loads(out)["result"]["added_count"] == 1

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "key", "list"], rt
        )
        assert code == 0
        assert len(json.loads(out)["result"]["keys"]) == 2

        code, _, _ = _run_cli(
            [*base_flags, "--as", "alice", "key", "remove", "alice-2"], rt
        )
        assert code == 0

        # Request with desktop, desktop off, status list & detail, release, wipe
        code, out, _ = _run_cli(
            [
                *base_flags,
                "--as",
                "alice",
                "--json",
                "request",
                "gpu-a",
                "2d",
                "--desktop",
            ],
            rt,
        )
        assert code == 0
        req_data = json.loads(out)["result"]
        assert req_data["outcomes"][0]["status"] == "acquired"
        assert req_data["outcomes"][0]["desktop_credentials"]["rdp_port"] == 3389

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "status", "gpu-a"], rt
        )
        assert code == 0
        assert json.loads(out)["result"]["machine"]["name"] == "gpu-a"

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "status", "all"], rt
        )
        assert code == 0
        assert len(json.loads(out)["result"]["entries"]) == 1

        code, _, _ = _run_cli(
            [*base_flags, "--as", "alice", "desktop", "off", "gpu-a"], rt
        )
        assert code == 0

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "release", "gpu-a"], rt
        )
        assert code == 0
        assert json.loads(out)["result"]["outcomes"][0]["status"] == "released"

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "wipe", "gpu-a"], rt
        )
        assert code == 0
        assert json.loads(out)["result"]["outcomes"][0]["account_purged"] is True

        # Package lifecycle
        code, out, _ = _run_cli(
            [
                *base_flags,
                "--as",
                "alice",
                "--json",
                "package",
                "request",
                "ripgrep",
                "--target",
                "gpu-a",
                "--reason",
                "search",
            ],
            rt,
        )
        assert code == 0
        pkg_id = json.loads(out)["result"]["package"]["id"]

        code, out, _ = _run_cli(
            [*base_flags, "--json", "package", "approve", str(pkg_id)], rt
        )
        assert code == 0
        assert json.loads(out)["result"]["approved"] is True

        code, out, _ = _run_cli(
            [*base_flags, "--as", "alice", "--json", "package", "list"], rt
        )
        assert code == 0
        assert len(json.loads(out)["result"]["items"]) == 1

        code, _, _ = _run_cli(
            [*base_flags, "package", "add", "htop-extra", "--target", "gpu-a"], rt
        )
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "package", "remove", "htop-extra"], rt)
        assert code == 0

        code, out, _ = _run_cli(
            [
                *base_flags,
                "--as",
                "alice",
                "--json",
                "package",
                "request",
                "htop-extra",
            ],
            rt,
        )
        assert code == 0
        rej_id = json.loads(out)["result"]["package"]["id"]
        code, out, _ = _run_cli(
            [
                *base_flags,
                "--json",
                "package",
                "reject",
                str(rej_id),
                "--reason",
                "not needed",
            ],
            rt,
        )
        assert code == 0
        assert json.loads(out)["result"]["approved"] is False

        # Config set / list / reset
        code, _, _ = _run_cli(
            [*base_flags, "config", "set", "request.default_duration", "2d"], rt
        )
        assert code == 0
        code, out, _ = _run_cli([*base_flags, "--json", "config", "list"], rt)
        assert code == 0
        items = {i["key"]: i["value"] for i in json.loads(out)["result"]["items"]}
        assert items["request.default_duration"] == "2d"
        code, _, _ = _run_cli(
            [*base_flags, "config", "reset", "request.default_duration"], rt
        )
        assert code == 0

        # Delete / restore / maintenance
        code, _, _ = _run_cli([*base_flags, "delete", "alice", "--grace-days", "7"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "restore", "alice"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "maintenance", "gpu-a", "on"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "maintenance", "gpu-a", "off"], rt)
        assert code == 0

        # Machine admin commands, tick, backup
        code, _, _ = _run_cli([*base_flags, "machine", "sync"], rt)
        assert code == 0
        code, _, _ = _run_cli(
            [*base_flags, "machine", "onboard", "gpu-a", "--ts-device-id", "dev-1"],
            rt,
        )
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "machine", "driver-upgrade", "gpu-a"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "machine", "reconcile-accounts"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "machine", "retire", "gpu-a"], rt)
        assert code == 0
        code, _, _ = _run_cli([*base_flags, "tick", "--which", "all"], rt)
        assert code == 0
        code, out, _ = _run_cli([*base_flags, "--json", "backup"], rt)
        assert code == 0
        assert json.loads(out)["result"]["local_ok"] is True
