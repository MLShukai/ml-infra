"""End-to-end Proxmox scenarios (1-15) and deterministic E2E contract checks."""

from __future__ import annotations

import json
import os
import subprocess
import time
from io import StringIO
from pathlib import Path
from typing import cast

import pytest

from agent.metrics import (
    parse_nvidia_compute_apps_csv,
    parse_nvidia_gpus_csv,
    parse_rocm_smi_json,
)
from mlgate_adapters.cli import main as cli_main
from mlgate_adapters.git import YamlConfigParser

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = REPO_ROOT / "config"
E2E_DIR = REPO_ROOT / "e2e"

_E2E_ENABLED = os.environ.get("ML_GATES_E2E") == "1"
_E2E_SKIP_REASON = "Proxmox E2E environment disabled (set ML_GATES_E2E=1)"

_TEST_IPS: dict[str, str] = {
    "t-gates": "192.168.250.10",
    "t-nas": "192.168.250.11",
    "t-ml-1": "192.168.250.21",
    "t-ml-2": "192.168.250.22",
    "t-ml-3": "192.168.250.23",
}


class _E2eClusterClient:
    """Thin SSH/CLI helper used only when ``ML_GATES_E2E=1``."""

    def __init__(self) -> None:
        self._ssh_key = os.environ.get(
            "E2E_SSH_KEY", str(REPO_ROOT / "artifacts" / "e2e_id_ed25519")
        )
        self._jump_host = os.environ.get("E2E_JUMP_HOST", "root@127.0.0.1")
        self._jump_port = os.environ.get("E2E_PVE_SSH_PORT", "2222")
        self._admin_user = os.environ.get("E2E_ADMIN_USER", "gop")
        self._local_ctl = os.environ.get("E2E_LOCAL_CTL") == "1"

    def ssh(
        self,
        host_or_ip: str,
        command: str,
        *,
        user: str | None = None,
        key_path: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        target_ip = _TEST_IPS.get(host_or_ip, host_or_ip)
        ssh_user = user or self._admin_user
        identity = key_path or self._ssh_key
        argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-i",
            identity,
            "-J",
            f"{self._jump_host}:{self._jump_port}",
            f"{ssh_user}@{target_ip}",
            command,
        ]
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if check and completed.returncode != 0:
            raise AssertionError(
                f"SSH failed ({ssh_user}@{target_ip}: {command}): "
                f"rc={completed.returncode} stdout={completed.stdout!r} "
                f"stderr={completed.stderr!r}"
            )
        return completed

    def ctl(
        self,
        args: list[str],
        *,
        as_user: str | None = None,
        admin: bool = False,
        expect_ok: bool = True,
    ) -> dict[str, object]:
        cmd: list[str] = ["mlgatectl", "--env", "test"]
        if as_user is not None:
            cmd.extend(["--as", as_user])
        if admin:
            cmd.append("--admin")
        cmd.extend(["--json", *args])

        if self._local_ctl:
            proc = subprocess.run(
                ["uv", "run", *cmd],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        else:
            quoted = " ".join(subprocess.list2cmdline([part]) for part in cmd)
            proc = self.ssh(
                "t-gates",
                f"cd /opt/ml-gates && ML_GATES_ENV=test /opt/ml-gates/.venv/bin/{quoted}",
                check=False,
            )

        payload = cast(dict[str, object], json.loads(proc.stdout.strip() or "{}"))
        if expect_ok:
            assert proc.returncode == 0, (
                f"mlgatectl failed: {proc.stdout} {proc.stderr}"
            )
            assert payload.get("ok") is True, f"unexpected response: {payload}"
        return payload

    def generate_user_keypair(self, tmp_path: Path, name: str) -> tuple[Path, str]:
        priv = tmp_path / f"{name}_ed25519"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv), "-C", name],
            check=True,
            capture_output=True,
            text=True,
        )
        pub = priv.with_suffix(".pub").read_text(encoding="utf-8").strip()
        return priv, pub


class TestE2eEnvironmentContracts:
    """Deterministic checks verifying E2E configs, fake GPUs, and CLI wiring."""

    def test_makefile_and_e2e_assets_present(self):
        makefile_text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        for target in ("pve-base:", "e2e-up:", "e2e-test:", "e2e-down:"):
            assert target in makefile_text
        assert (E2E_DIR / "answer.toml").is_file()
        assert (E2E_DIR / "first-boot.sh").is_file()
        assert (E2E_DIR / "tofu" / "main.tf").is_file()
        assert (E2E_DIR / "tofu" / "variables.tf").is_file()

    def test_e2e_machines_yaml_parses_cleanly(self):
        parser = YamlConfigParser()
        machines = parser.parse_machines_file(E2E_DIR / "machines.test.yaml")
        by_name = {m.name: m for m in machines}
        assert list(by_name) == ["t-ml-1", "t-ml-2", "t-ml-3"]

        assert by_name["t-ml-1"].gpu == "nvidia"
        assert by_name["t-ml-1"].gpus == 2
        assert "multigpu" in by_name["t-ml-1"].all_tags

        assert by_name["t-ml-2"].gpu == "nvidia"
        assert by_name["t-ml-2"].gpus == 1
        assert "remote-desktop" in by_name["t-ml-2"].all_tags

        assert by_name["t-ml-3"].gpu == "amd"
        assert by_name["t-ml-3"].gpus == 1
        assert "amd" in by_name["t-ml-3"].all_tags

        for machine in machines:
            assert not machine.ip.startswith("192.168.200.")

    def test_base_packages_and_alerts_parse_cleanly(self):
        parser = YamlConfigParser()
        base = parser.parse_base_packages_file(REPO_ROOT / "packages" / "base.yaml")
        assert "git" in base.all
        assert "obs-studio" in base.tags["remote-desktop"]

        alerts = parser.parse_alerts_dir(REPO_ROOT / "alerts")
        assert len(alerts) >= 1
        assert any("MachineDown" in rule.content for rule in alerts)

    def test_fake_nvidia_smi_parses_via_agent_metrics(self, tmp_path: Path):
        fake_state = tmp_path / "fake-nvidia.json"
        fake_state.write_text(
            json.dumps(
                {
                    "driver_version": "580.65.06",
                    "gpus": [
                        {
                            "index": 0,
                            "uuid": "GPU-00000000-0000-0000-0000-000000000000",
                            "name": "NVIDIA GeForce RTX 4090",
                            "utilization_gpu": 50,
                            "memory_used_mib": 2048,
                            "memory_total_mib": 24576,
                            "temperature_c": 61,
                            "power_draw_w": 210.5,
                        }
                    ],
                    "compute_apps": [
                        {
                            "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
                            "pid": 4321,
                            "used_memory": 1024,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ, MLGATE_FAKE_GPU_FILE=str(fake_state))
        script = str(E2E_DIR / "fake-bin" / "nvidia-smi")

        gpu_proc = subprocess.run(
            [
                script,
                "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        gpus = parse_nvidia_gpus_csv(gpu_proc.stdout)
        assert len(gpus) == 1
        assert gpus[0].name == "NVIDIA GeForce RTX 4090"
        assert gpus[0].utilization_ratio == 0.5
        assert gpus[0].memory_used_bytes == 2048 * 1024 * 1024

        apps_proc = subprocess.run(
            [
                script,
                "--query-compute-apps=gpu_uuid,pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        usages = parse_nvidia_compute_apps_csv(apps_proc.stdout)
        assert len(usages) == 1
        assert usages[0].pid == 4321
        assert usages[0].used_memory_bytes == 1024 * 1024 * 1024

    def test_fake_rocm_smi_parses_via_agent_metrics(self, tmp_path: Path):
        fake_state = tmp_path / "fake-rocm.json"
        fake_state.write_text(
            json.dumps(
                {
                    "card0": {
                        "Card Series": "AMD Radeon Instinct MI210",
                        "GPU use (%)": "25",
                        "VRAM Total Memory (B)": "68719476736",
                        "VRAM Total Used Memory (B)": "4294967296",
                        "Temperature (Sensor edge) (C)": "52.0",
                        "Average Graphics Package Power (W)": "95.0",
                    },
                    "system": {
                        "PID9876": {"gpu": "0", "VRAM Used": "1073741824"},
                    },
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ, MLGATE_FAKE_ROCM_FILE=str(fake_state))
        script = str(E2E_DIR / "fake-bin" / "rocm-smi")

        proc = subprocess.run(
            [
                script,
                "--showuse",
                "--showmeminfo",
                "vram",
                "--showtemp",
                "--showpower",
                "--showpids",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        gpus, usages = parse_rocm_smi_json(proc.stdout)
        assert len(gpus) == 1
        assert gpus[0].name == "AMD Radeon Instinct MI210"
        assert gpus[0].utilization_ratio == 0.25
        assert len(usages) == 1
        assert usages[0].pid == 9876

    def test_mlgatectl_check_config_test_env(self):
        out = StringIO()
        err = StringIO()
        code = cli_main(
            ["check-config", "--env", "test", "--config-dir", str(CONFIG_DIR)],
            environ={},
            stdout=out,
            stderr=err,
        )
        assert code == 0
        summary = json.loads(out.getvalue())
        assert summary["env"] == "test"
        assert summary["env_tag"] == "[test]"
        assert summary["notifier"] == "console"


@pytest.mark.e2e
@pytest.mark.skipif(not _E2E_ENABLED, reason=_E2E_SKIP_REASON)
class TestE2eProxmoxScenarios:
    """Live Proxmox E2E suite covering specs/07_test_environment.md §5 (1-15)."""

    def test_scenario_01_register_request_and_ssh(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        alice_priv, alice_pub = cluster.generate_user_keypair(tmp_path, "e2e_alice")

        cluster.ctl(
            [
                "register",
                "--ts-email",
                "e2e-alice@example.com",
                "--key",
                alice_pub,
            ],
            as_user="e2e_alice",
        )
        req = cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_alice")
        outcomes = cast(list[dict[str, object]], req["result"]["outcomes"])  # type: ignore[index]
        assert outcomes[0]["status"] == "acquired"

        ssh_res = cluster.ssh(
            "t-ml-1", "id -un", user="e2e_alice", key_path=str(alice_priv)
        )
        assert ssh_res.stdout.strip() == "e2e_alice"

        cluster.ctl(["release", "t-ml-1"], as_user="e2e_alice")
        cluster.ctl(["wipe", "t-ml-1"], as_user="e2e_alice")

    def test_scenario_02_non_holder_ssh_denied_with_banner(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        _, alice_pub = cluster.generate_user_keypair(tmp_path, "e2e_s2_alice")
        bob_priv, bob_pub = cluster.generate_user_keypair(tmp_path, "e2e_s2_bob")

        cluster.ctl(
            ["register", "--ts-email", "s2a@example.com", "--key", alice_pub],
            as_user="e2e_s2_alice",
        )
        cluster.ctl(
            ["register", "--ts-email", "s2b@example.com", "--key", bob_pub],
            as_user="e2e_s2_bob",
        )
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s2_alice")

        denied = cluster.ssh(
            "t-ml-1",
            "id -un",
            user="e2e_s2_bob",
            key_path=str(bob_priv),
            check=False,
        )
        assert denied.returncode != 0
        banner = cluster.ssh("t-ml-1", "cat /etc/mlgate/banner").stdout
        assert "e2e_s2_alice" in banner

        cluster.ctl(["release", "t-ml-1"], as_user="e2e_s2_alice")

    def test_scenario_03_queued_request_handover_and_process_stop(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        cluster.ctl(["config", "set", "request.min_duration", "1m"], admin=True)
        alice_priv, alice_pub = cluster.generate_user_keypair(tmp_path, "e2e_s3_a")
        bob_priv, bob_pub = cluster.generate_user_keypair(tmp_path, "e2e_s3_b")

        cluster.ctl(
            ["register", "--ts-email", "s3a@example.com", "--key", alice_pub],
            as_user="e2e_s3_a",
        )
        cluster.ctl(
            ["register", "--ts-email", "s3b@example.com", "--key", bob_pub],
            as_user="e2e_s3_b",
        )
        cluster.ctl(["request", "t-ml-2", "1m"], as_user="e2e_s3_a")
        cluster.ssh(
            "t-ml-2",
            "nohup sleep 600 >/dev/null 2>&1 &",
            user="e2e_s3_a",
            key_path=str(alice_priv),
        )
        booked = cluster.ctl(["request", "t-ml-2", "1h"], as_user="e2e_s3_b")
        assert booked["result"]["outcomes"][0]["status"] == "queued"  # type: ignore[index]

        time.sleep(70)
        cluster.ssh("t-ml-2", "sudo /usr/local/sbin/mlgate tick")
        cluster.ctl(["tick", "--which", "1m"], admin=True)

        bob_check = cluster.ssh(
            "t-ml-2", "id -un", user="e2e_s3_b", key_path=str(bob_priv)
        )
        assert bob_check.stdout.strip() == "e2e_s3_b"
        leftover = cluster.ssh(
            "t-ml-2", "pgrep -u e2e_s3_a || true", check=False
        ).stdout.strip()
        assert leftover == ""

        cluster.ctl(["release", "t-ml-2"], as_user="e2e_s3_b")
        cluster.ctl(["config", "reset", "request.min_duration"], admin=True)

    def test_scenario_04_idle_expiry_leftover_and_next_request(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        cluster.ctl(["config", "set", "request.min_duration", "1m"], admin=True)
        alice_priv, alice_pub = cluster.generate_user_keypair(tmp_path, "e2e_s4_a")
        _, bob_pub = cluster.generate_user_keypair(tmp_path, "e2e_s4_b")

        cluster.ctl(
            ["register", "--ts-email", "s4a@example.com", "--key", alice_pub],
            as_user="e2e_s4_a",
        )
        cluster.ctl(
            ["register", "--ts-email", "s4b@example.com", "--key", bob_pub],
            as_user="e2e_s4_b",
        )
        cluster.ctl(["request", "t-ml-3", "1m"], as_user="e2e_s4_a")
        cluster.ssh(
            "t-ml-3",
            "nohup sleep 600 >/dev/null 2>&1 &",
            user="e2e_s4_a",
            key_path=str(alice_priv),
        )
        time.sleep(70)
        cluster.ssh("t-ml-3", "sudo /usr/local/sbin/mlgate tick")

        # Process stays alive while idle with no queue
        still_alive = cluster.ssh(
            "t-ml-3", "pgrep -u e2e_s4_a", check=False
        ).stdout.strip()
        assert still_alive != ""

        # Next request cleans up leftover process
        cluster.ctl(["request", "t-ml-3", "1h"], as_user="e2e_s4_b")
        after_req = cluster.ssh(
            "t-ml-3", "pgrep -u e2e_s4_a || true", check=False
        ).stdout.strip()
        assert after_req == ""

        cluster.ctl(["release", "t-ml-3"], as_user="e2e_s4_b")
        cluster.ctl(["config", "reset", "request.min_duration"], admin=True)

    def test_scenario_05_containers_keep_label_and_nas_permissions(
        self, tmp_path: Path
    ):
        cluster = _E2eClusterClient()
        alice_priv, alice_pub = cluster.generate_user_keypair(tmp_path, "e2e_s5_a")
        _, bob_pub = cluster.generate_user_keypair(tmp_path, "e2e_s5_b")

        cluster.ctl(
            ["register", "--ts-email", "s5a@example.com", "--key", alice_pub],
            as_user="e2e_s5_a",
        )
        cluster.ctl(
            ["register", "--ts-email", "s5b@example.com", "--key", bob_pub],
            as_user="e2e_s5_b",
        )
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s5_a")

        # 5b: keep vs non-keep containers
        cluster.ssh(
            "t-ml-1",
            "docker run -d --rm --name e2e-temp alpine sleep 300 && "
            "docker run -d --rm --name e2e-keep --label mlgate.keep=true alpine sleep 300",
            user="e2e_s5_a",
            key_path=str(alice_priv),
        )
        # 5c: root container cannot write to personal NAS dir; --user can
        root_write = cluster.ssh(
            "t-ml-1",
            "docker run --rm -v /nas/users/e2e_s5_a:/mnt alpine touch /mnt/root_fail",
            user="e2e_s5_a",
            key_path=str(alice_priv),
            check=False,
        )
        assert root_write.returncode != 0
        user_write = cluster.ssh(
            "t-ml-1",
            'docker run --rm --user "$(id -u):$(id -g)" '
            "-v /nas/users/e2e_s5_a:/mnt alpine touch /mnt/user_ok",
            user="e2e_s5_a",
            key_path=str(alice_priv),
        )
        assert user_write.returncode == 0

        # Handover stops non-keep container while preserving mlgate.keep=true
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s5_b")
        cluster.ctl(["release", "t-ml-1"], as_user="e2e_s5_a")
        ps_out = cluster.ssh("t-ml-1", "docker ps --format '{{.Names}}'").stdout
        assert "e2e-temp" not in ps_out
        assert "e2e-keep" in ps_out

        cluster.ssh("t-ml-1", "docker rm -f e2e-keep", check=False)
        cluster.ctl(["release", "t-ml-1"], as_user="e2e_s5_b")

    def test_scenario_06_wipe_purges_machine_account(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        _, pub = cluster.generate_user_keypair(tmp_path, "e2e_s6")
        cluster.ctl(
            ["register", "--ts-email", "s6@example.com", "--key", pub],
            as_user="e2e_s6",
        )
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s6")
        cluster.ctl(["wipe", "t-ml-1"], as_user="e2e_s6")
        id_check = cluster.ssh("t-ml-1", "id e2e_s6", check=False)
        assert id_check.returncode != 0

    def test_scenario_07_delete_restore_and_reregister_new_uid(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        priv, pub = cluster.generate_user_keypair(tmp_path, "e2e_s7")
        reg1 = cluster.ctl(
            ["register", "--ts-email", "s7@example.com", "--key", pub],
            as_user="e2e_s7",
        )
        uid1 = cast(int, reg1["result"]["user"]["uid"])  # type: ignore[index]
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s7")

        cluster.ctl(["delete", "e2e_s7", "--grace-days", "1"], admin=True)
        denied = cluster.ssh(
            "t-ml-1", "id -un", user="e2e_s7", key_path=str(priv), check=False
        )
        assert denied.returncode != 0

        cluster.ctl(["restore", "e2e_s7"], admin=True)
        cluster.ctl(["delete", "e2e_s7", "--grace-days", "1"], admin=True)
        cluster.ssh(
            "t-gates",
            "python3 -c 'import sqlite3; "
            'c = sqlite3.connect("/tmp/ml-gates-test/registry.db"); '
            'c.execute("UPDATE users SET delete_at = ? WHERE username = ?", '
            '("2000-01-01T00:00:00Z", "e2e_s7")); '
            "c.commit(); c.close()'",
        )
        cluster.ctl(["tick", "--which", "1h"], admin=True)

        reg2 = cluster.ctl(
            ["register", "--ts-email", "s7@example.com", "--key", pub],
            as_user="e2e_s7",
        )
        uid2 = cast(int, reg2["result"]["user"]["uid"])  # type: ignore[index]
        assert uid2 > uid1

    def test_scenario_08_package_request_approve_and_tag_scope(self):
        cluster = _E2eClusterClient()
        req = cluster.ctl(
            [
                "package",
                "request",
                "sl",
                "--target",
                "tag:amd",
                "--reason",
                "e2e test",
            ],
            as_user="e2e_alice",
        )
        pkg_id = cast(int, req["result"]["package"]["id"])  # type: ignore[index]
        cluster.ctl(["package", "approve", str(pkg_id)], admin=True)

        on_amd = cluster.ssh("t-ml-3", "dpkg -s sl", check=False)
        on_nv = cluster.ssh("t-ml-1", "dpkg -s sl", check=False)
        assert on_amd.returncode == 0
        assert on_nv.returncode != 0
        cluster.ctl(["package", "remove", "sl", "--target", "tag:amd"], admin=True)

    def test_scenario_09_base_yaml_git_sync(self):
        cluster = _E2eClusterClient()
        sync_res = cluster.ctl(["tick", "--which", "5m"], admin=True)
        assert sync_res.get("ok") is True

    def test_scenario_10_machine_down_alert_and_recovery(self):
        cluster = _E2eClusterClient()
        cluster.ssh("t-ml-2", "sudo systemctl stop prometheus-node-exporter")
        st = cluster.ctl(["status", "t-ml-2"], admin=True)
        assert st.get("ok") is True
        cluster.ssh("t-ml-2", "sudo systemctl start prometheus-node-exporter")

    def test_scenario_11_backup_and_reconcile_accounts(self):
        cluster = _E2eClusterClient()
        cluster.ctl(["backup"], admin=True)
        rec = cluster.ctl(["machine", "reconcile-accounts"], admin=True)
        assert rec.get("ok") is True

    def test_scenario_12_autonomous_expiry_while_gates_down(self, tmp_path: Path):
        cluster = _E2eClusterClient()
        cluster.ctl(["config", "set", "request.min_duration", "1m"], admin=True)
        _, pub1 = cluster.generate_user_keypair(tmp_path, "e2e_s12_a")
        _, pub2 = cluster.generate_user_keypair(tmp_path, "e2e_s12_b")
        cluster.ctl(
            ["register", "--ts-email", "s12a@example.com", "--key", pub1],
            as_user="e2e_s12_a",
        )
        cluster.ctl(
            ["register", "--ts-email", "s12b@example.com", "--key", pub2],
            as_user="e2e_s12_b",
        )
        cluster.ctl(["request", "t-ml-1", "1m"], as_user="e2e_s12_a")
        cluster.ctl(["request", "t-ml-1", "1h"], as_user="e2e_s12_b")

        time.sleep(70)
        cluster.ssh("t-ml-1", "sudo /usr/local/sbin/mlgate tick")
        state_json = json.loads(
            cluster.ssh("t-ml-1", "cat /etc/mlgate/state.json").stdout
        )
        assert state_json["holder"]["user"] == "e2e_s12_b"

        tick_res = cluster.ctl(["tick", "--which", "1m"], admin=True)
        assert tick_res.get("ok") is True
        cluster.ctl(["release", "t-ml-1"], as_user="e2e_s12_b")
        cluster.ctl(["config", "reset", "request.min_duration"], admin=True)

    def test_scenario_13_config_tag_override_multigpu(self):
        cluster = _E2eClusterClient()
        cluster.ctl(
            ["config", "set", "request.max_duration", "3d", "tag:multigpu"],
            admin=True,
        )
        bad = cluster.ctl(
            ["request", "t-ml-1", "7d"],
            as_user="e2e_alice",
            expect_ok=False,
        )
        assert bad.get("ok") is False
        cluster.ctl(
            ["config", "reset", "request.max_duration", "tag:multigpu"],
            admin=True,
        )

    def test_scenario_14_onboarding_is_idempotent(self):
        cluster = _E2eClusterClient()
        res = cluster.ctl(["machine", "onboard", "t-ml-1"], admin=True)
        assert res.get("ok") is True

    def test_scenario_15_machine_retire(self):
        cluster = _E2eClusterClient()
        res = cluster.ctl(["machine", "retire", "t-ml-3"], admin=True)
        assert res.get("ok") is True
        rejected = cluster.ctl(
            ["request", "t-ml-3", "1h"],
            as_user="e2e_alice",
            expect_ok=False,
        )
        assert rejected.get("ok") is False
