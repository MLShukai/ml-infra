"""End-to-end Proxmox scenarios (1-16) and deterministic E2E contract checks."""

from __future__ import annotations

import json
import os
import shlex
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
        timeout: int = 300,
    ) -> subprocess.CompletedProcess[str]:
        target_ip = _TEST_IPS.get(host_or_ip, host_or_ip)
        ssh_user = user or self._admin_user
        identity = key_path or self._ssh_key
        proxy_cmd = (
            f"ssh -i {shlex.quote(self._ssh_key)} "
            "-o BatchMode=yes -o StrictHostKeyChecking=no "
            "-o UserKnownHostsFile=/dev/null "
            f"-p {shlex.quote(self._jump_port)} -W %h:%p {shlex.quote(self._jump_host)}"
        )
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
            "-o",
            f"ProxyCommand={proxy_cmd}",
            f"{ssh_user}@{target_ip}",
            command,
        ]
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check and completed.returncode != 0:
            raise AssertionError(
                f"SSH failed ({ssh_user}@{target_ip}: {command}): "
                f"rc={completed.returncode} stdout={completed.stdout!r} "
                f"stderr={completed.stderr!r}"
            )
        return completed

    @staticmethod
    def _parse_ctl_json(stdout: str, stderr: str) -> dict[str, object]:
        for stream in (stdout, stderr):
            text = stream.strip()
            if not text:
                continue
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    return cast(dict[str, object], loaded)
            except ValueError:
                pass
            for line in reversed(text.splitlines()):
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    loaded = json.loads(stripped)
                    if isinstance(loaded, dict):
                        return cast(dict[str, object], loaded)
                except ValueError:
                    continue
        return {}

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
                timeout=600,
                check=False,
            )
        else:
            remote_exec = shlex.join(["/opt/ml-gates/.venv/bin/mlgatectl", *cmd[1:]])
            inner_script = (
                "set -a; [ -f /etc/ml-gates/test.env ] && source /etc/ml-gates/test.env; "
                f"set +a; cd /opt/ml-gates && exec {remote_exec}"
            )
            proc = self.ssh(
                "t-gates",
                f"sudo -n bash -ceu {shlex.quote(inner_script)}",
                check=False,
                timeout=600,
            )

        payload = self._parse_ctl_json(proc.stdout, proc.stderr)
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

    def test_justfile_and_e2e_assets_present(self):
        assert not (REPO_ROOT / "Makefile").exists()
        justfile_path = REPO_ROOT / "justfile"
        assert justfile_path.is_file()
        justfile_text = justfile_path.read_text(encoding="utf-8")
        for target in ("pve-base:", "e2e-up:", "e2e-test:", "e2e-down:"):
            assert target in justfile_text
        assert (REPO_ROOT / "compose.e2e.yaml").is_file()
        assert (E2E_DIR / "Dockerfile").is_file()
        assert (E2E_DIR / "answer.toml").is_file()
        assert (E2E_DIR / "first-boot.sh").is_file()
        assert (E2E_DIR / "pve-base.sh").is_file()
        assert (E2E_DIR / "e2e-up.sh").is_file()
        assert (E2E_DIR / "e2e-down.sh").is_file()
        assert (E2E_DIR / "provision-cluster.sh").is_file()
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
        assert by_name["t-ml-1"].storage is None

        assert by_name["t-ml-2"].gpu == "nvidia"
        assert by_name["t-ml-2"].gpus == 1
        assert "remote-desktop" in by_name["t-ml-2"].all_tags
        ml2_storage = by_name["t-ml-2"].storage
        assert ml2_storage is not None
        assert ml2_storage.home is None
        assert len(ml2_storage.volumes) == 1
        assert ml2_storage.volumes[0].name == "archive"
        assert (
            ml2_storage.volumes[0].device
            == "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1"
        )
        assert ml2_storage.volumes[0].mountpoint == "/mnt/archive"
        assert ml2_storage.volumes[0].fstype == "ext4"

        assert by_name["t-ml-3"].gpu == "amd"
        assert by_name["t-ml-3"].gpus == 1
        assert "amd" in by_name["t-ml-3"].all_tags
        assert by_name["t-ml-3"].storage is None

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
    """Live Proxmox E2E suite covering specs/07_test_environment.md §5 (1-16)."""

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
        ps_out = cluster.ssh("t-ml-1", "sudo -n docker ps --format '{{.Names}}'").stdout
        assert "e2e-temp" not in ps_out
        assert "e2e-keep" in ps_out

        cluster.ssh("t-ml-1", "sudo -n docker rm -f e2e-keep", check=False)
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
            "sudo -n python3 -c 'import sqlite3; "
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
        committed = False
        try:
            add_cowsay_py = (
                "from pathlib import Path; "
                'p = Path("/opt/ml-gates/packages/base.yaml"); '
                'text = p.read_text(encoding="utf-8"); '
                'assert "  - cowsay\\n" not in text; '
                'updated = text.replace("all:\\n", "all:\\n  - cowsay\\n", 1); '
                "assert updated != text; "
                'p.write_text(updated, encoding="utf-8")'
            )
            cluster.ssh(
                "t-gates",
                f"sudo -n python3 -c {shlex.quote(add_cowsay_py)} && "
                "sudo -n git -C /opt/ml-gates add packages/base.yaml && "
                "sudo -n git -C /opt/ml-gates commit -m 'e2e: add cowsay to base.yaml'",
            )
            committed = True

            sync_res = cluster.ctl(["tick", "--which", "5m"], admin=True)
            assert sync_res.get("ok") is True

            for host in ("t-ml-1", "t-ml-2", "t-ml-3"):
                pkg_check = cluster.ssh(host, "dpkg -s cowsay", check=False)
                assert pkg_check.returncode == 0, (
                    f"cowsay missing on {host}: {pkg_check.stdout} {pkg_check.stderr}"
                )
        finally:
            if committed:
                cluster.ssh(
                    "t-gates",
                    "sudo -n git -C /opt/ml-gates reset --hard HEAD~1",
                )
                cluster.ctl(["tick", "--which", "5m"], admin=True)

    def test_scenario_10_machine_down_alert_and_recovery(self):
        cluster = _E2eClusterClient()
        committed = False
        try:
            # Scenario 10b: modify MachineDown threshold in alerts/ and sync via 5m tick
            update_rule_py = (
                "from pathlib import Path; "
                'p = Path("/opt/ml-gates/alerts/mlgate.rules.yml"); '
                'text = p.read_text(encoding="utf-8"); '
                "old = 'expr: up{job=\"node\"} == 0\\n        for: 5m'; "
                "new = 'expr: up{job=\"node\"} == 0\\n        for: 5s'; "
                "assert old in text; "
                'p.write_text(text.replace(old, new, 1), encoding="utf-8")'
            )
            cluster.ssh(
                "t-gates",
                f"sudo -n python3 -c {shlex.quote(update_rule_py)} && "
                "sudo -n git -C /opt/ml-gates add alerts/mlgate.rules.yml && "
                "sudo -n git -C /opt/ml-gates commit -m 'e2e: lower MachineDown for to 5s'",
            )
            committed = True

            sync_res = cluster.ctl(["tick", "--which", "5m"], admin=True)
            assert sync_res.get("ok") is True

            synced_rules = cluster.ssh(
                "t-gates", "cat /etc/prometheus/rules/mlgate.rules.yml"
            ).stdout
            assert "for: 5s" in synced_rules

            rule_loaded = False
            for _ in range(15):
                rules_json = json.loads(
                    cluster.ssh(
                        "t-gates", "curl -fsS http://127.0.0.1:9090/api/v1/rules"
                    ).stdout
                )
                groups = cast(
                    list[dict[str, object]],
                    cast(dict[str, object], rules_json.get("data", {})).get(
                        "groups", []
                    ),
                )
                for group in groups:
                    for rule in cast(list[dict[str, object]], group.get("rules", [])):
                        if (
                            rule.get("name") == "MachineDown"
                            and rule.get("duration") == 5
                        ):
                            rule_loaded = True
                            break
                    if rule_loaded:
                        break
                if rule_loaded:
                    break
                time.sleep(1)
            assert rule_loaded, "Prometheus did not load MachineDown for: 5s rule"

            # Scenario 10: stop t-ml-2 exporter -> status down & firing alert -> recover
            baseline_lines = int(
                cluster.ssh(
                    "t-gates",
                    "wc -l < /var/log/mlgate-alert-webhook.jsonl 2>/dev/null || echo 0",
                ).stdout.strip()
                or "0"
            )
            cluster.ssh("t-ml-2", "sudo systemctl stop prometheus-node-exporter")

            status_down = False
            for _ in range(30):
                st = cluster.ctl(["status", "t-ml-2"], admin=True)
                result_map = cast(dict[str, object], st["result"])
                if result_map.get("visual_status") == "down":
                    status_down = True
                    break
                time.sleep(2)
            assert status_down, "t-ml-2 visual_status did not become 'down'"

            firing_seen = False
            for _ in range(45):
                raw_log = cluster.ssh(
                    "t-gates",
                    f"tail -n +{baseline_lines + 1} /var/log/mlgate-alert-webhook.jsonl 2>/dev/null || true",
                ).stdout
                for line in raw_log.splitlines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    for alert in cast(list[dict[str, object]], event.get("alerts", [])):
                        labels = cast(dict[str, object], alert.get("labels", {}))
                        if (
                            alert.get("status") == "firing"
                            and labels.get("alertname") == "MachineDown"
                            and (
                                labels.get("instance") == "t-ml-2"
                                or labels.get("machine") == "t-ml-2"
                            )
                        ):
                            firing_seen = True
                            break
                    if firing_seen:
                        break
                if firing_seen:
                    break
                time.sleep(2)
            assert firing_seen, "MachineDown firing webhook was not received"

            cluster.ssh("t-ml-2", "sudo systemctl start prometheus-node-exporter")

            status_recovered = False
            for _ in range(30):
                st = cluster.ctl(["status", "t-ml-2"], admin=True)
                result_map = cast(dict[str, object], st["result"])
                if result_map.get("visual_status") != "down":
                    status_recovered = True
                    break
                time.sleep(2)
            assert status_recovered, "t-ml-2 visual_status did not recover from 'down'"

            resolved_seen = False
            for _ in range(45):
                raw_log = cluster.ssh(
                    "t-gates",
                    f"tail -n +{baseline_lines + 1} /var/log/mlgate-alert-webhook.jsonl 2>/dev/null || true",
                ).stdout
                for line in raw_log.splitlines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    for alert in cast(list[dict[str, object]], event.get("alerts", [])):
                        labels = cast(dict[str, object], alert.get("labels", {}))
                        if (
                            alert.get("status") == "resolved"
                            and labels.get("alertname") == "MachineDown"
                            and (
                                labels.get("instance") == "t-ml-2"
                                or labels.get("machine") == "t-ml-2"
                            )
                        ):
                            resolved_seen = True
                            break
                    if resolved_seen:
                        break
                if resolved_seen:
                    break
                time.sleep(2)
            assert resolved_seen, "MachineDown resolved webhook was not received"
        finally:
            cluster.ssh(
                "t-ml-2",
                "sudo systemctl start prometheus-node-exporter",
                check=False,
            )
            if committed:
                cluster.ssh(
                    "t-gates",
                    "sudo -n git -C /opt/ml-gates reset --hard HEAD~1",
                )
                cluster.ctl(["tick", "--which", "5m"], admin=True)

    def test_scenario_11_backup_and_reconcile_accounts(self):
        cluster = _E2eClusterClient()
        backup_res = cluster.ctl(["backup"], admin=True)
        backup_result = cast(dict[str, object], backup_res["result"])
        assert backup_result["local_ok"] is True
        assert backup_result["remote_ok"] is True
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

        cluster.ssh("t-gates", "sudo -n systemctl stop ml-gates.service")
        try:
            time.sleep(70)
            cluster.ssh("t-ml-1", "sudo /usr/local/sbin/mlgate tick")
            state_json = json.loads(
                cluster.ssh("t-ml-1", "cat /etc/mlgate/state.json").stdout
            )
            assert state_json["holder"]["user"] == "e2e_s12_b"
        finally:
            cluster.ssh("t-gates", "sudo -n systemctl start ml-gates.service")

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
        try:
            bad = cluster.ctl(
                ["request", "t-ml-1", "7d"],
                as_user="e2e_alice",
                expect_ok=False,
            )
            if bad.get("ok") is True:
                outcomes = cast(
                    list[dict[str, object]],
                    cast(dict[str, object], bad["result"])["outcomes"],
                )
                assert outcomes[0]["ok"] is False
                assert outcomes[0]["status"] == "error"
            else:
                assert bad.get("ok") is False

            ok_other = cluster.ctl(["request", "t-ml-2", "7d"], as_user="e2e_alice")
            other_outcomes = cast(
                list[dict[str, object]],
                cast(dict[str, object], ok_other["result"])["outcomes"],
            )
            assert other_outcomes[0]["ok"] is True
            assert other_outcomes[0]["status"] == "acquired"
            cluster.ctl(["release", "t-ml-2"], as_user="e2e_alice")
        finally:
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
        machine_info = cast(
            dict[str, object],
            cast(dict[str, object], res["result"])["machine"],
        )
        assert machine_info["state"] == "retired"
        rejected = cluster.ctl(
            ["request", "t-ml-3", "1h"],
            as_user="e2e_alice",
            expect_ok=False,
        )
        assert rejected.get("ok") is False

    def test_scenario_16_per_machine_storage_volume(self, tmp_path: Path):
        cluster = _E2eClusterClient()

        # 1. Verify t-ml-2 has /mnt/archive mounted by UUID and unified storage.json
        # (nas + datasets with managed_local=false, archive with managed_local=true),
        # while t-ml-1 (without storage:) has nas + datasets in storage.json and no /mnt/archive mount.
        cluster.ssh("t-ml-2", "mountpoint -q /mnt/archive")
        fstab = cluster.ssh("t-ml-2", "cat /etc/fstab").stdout
        assert any(
            "UUID=" in line
            and "/mnt/archive" in line
            and not line.lstrip().startswith("#")
            for line in fstab.splitlines()
        ), f"Expected UUID= /mnt/archive entry in t-ml-2 /etc/fstab: {fstab!r}"

        expected_nas_entries = [
            {
                "name": "nas",
                "target": "/nas/users/{user}",
                "managed_local": False,
            },
            {
                "name": "datasets",
                "target": "/nas/datasets",
                "managed_local": False,
            },
        ]

        ml2_storage = json.loads(
            cluster.ssh("t-ml-2", "cat /etc/mlgate/storage.json").stdout
        )
        assert ml2_storage == {
            "volumes": [
                *expected_nas_entries,
                {
                    "name": "archive",
                    "target": "/mnt/archive/users/{user}",
                    "managed_local": True,
                },
            ]
        }

        ml1_storage = json.loads(
            cluster.ssh("t-ml-1", "cat /etc/mlgate/storage.json").stdout
        )
        assert ml1_storage == {"volumes": expected_nas_entries}
        assert (
            cluster.ssh("t-ml-1", "mountpoint -q /mnt/archive", check=False).returncode
            != 0
        )

        # 2. Register e2e_s16, request t-ml-2, and verify ~/nas, ~/datasets, and ~/archive links.
        priv, pub = cluster.generate_user_keypair(tmp_path, "e2e_s16")
        reg = cluster.ctl(
            ["register", "--ts-email", "s16@example.com", "--key", pub],
            as_user="e2e_s16",
        )
        if cast(dict[str, object], reg["result"]).get("is_update") is True:
            cluster.ctl(["key", "add", "--key", pub], as_user="e2e_s16")
            cluster.ctl(["wipe", "t-ml-2"], as_user="e2e_s16", expect_ok=False)

        wiped = False
        try:
            req = cluster.ctl(["request", "t-ml-2", "1h"], as_user="e2e_s16")
            outcomes = cast(
                list[dict[str, object]],
                cast(dict[str, object], req["result"])["outcomes"],
            )
            assert outcomes[0]["status"] == "acquired"

            stat_out = cluster.ssh(
                "t-ml-2", "stat -c '%a:%U:%G' /mnt/archive/users/e2e_s16"
            ).stdout.strip()
            assert stat_out == "700:e2e_s16:e2e_s16"

            nas_target = cluster.ssh(
                "t-ml-2",
                "sudo -n test -L /home/e2e_s16/nas && sudo -n readlink /home/e2e_s16/nas",
            ).stdout.strip()
            assert nas_target == "/nas/users/e2e_s16"

            datasets_target = cluster.ssh(
                "t-ml-2",
                "sudo -n test -L /home/e2e_s16/datasets && sudo -n readlink /home/e2e_s16/datasets",
            ).stdout.strip()
            assert datasets_target == "/nas/datasets"
            cluster.ssh("t-ml-2", "sudo -n -u e2e_s16 test -d /home/e2e_s16/datasets")

            archive_target = cluster.ssh(
                "t-ml-2",
                "sudo -n test -L /home/e2e_s16/archive && sudo -n readlink /home/e2e_s16/archive",
            ).stdout.strip()
            assert archive_target == "/mnt/archive/users/e2e_s16"

            # 3. Write probe files through ~/nas/keep.txt (via sudo -n -u e2e_s16) and ~/archive/probe.txt.
            cluster.ssh(
                "t-gates",
                "sudo -n rm -f /nas-admin/users/e2e_s16/keep.txt",
            )
            cluster.ssh(
                "t-ml-2",
                "sudo -n -u e2e_s16 sh -c 'printf \"nas-keep-ok\\n\" > /home/e2e_s16/nas/keep.txt'",
            )
            cluster.ssh(
                "t-ml-2",
                "printf 'storage-probe-ok\\n' > ~/archive/probe.txt",
                user="e2e_s16",
                key_path=str(priv),
            )
            probe_out = cluster.ssh(
                "t-ml-2", "sudo -n cat /mnt/archive/users/e2e_s16/probe.txt"
            ).stdout.strip()
            assert probe_out == "storage-probe-ok"
            nas_keep_before = cluster.ssh(
                "t-gates", "sudo -n cat /nas-admin/users/e2e_s16/keep.txt"
            ).stdout.strip()
            assert nas_keep_before == "nas-keep-ok"

            # 4. Wipe e2e_s16 on t-ml-2 and verify /mnt/archive/users/e2e_s16 and /home/e2e_s16 are deleted
            # while /nas-admin/users/e2e_s16/keep.txt and /nas-admin/datasets survive /wipe intact.
            cluster.ctl(["wipe", "t-ml-2"], as_user="e2e_s16")
            wiped = True
            cleanup_check = cluster.ssh(
                "t-ml-2",
                "sudo -n test ! -e /mnt/archive/users/e2e_s16 && sudo -n test ! -e /home/e2e_s16 && ! id e2e_s16 >/dev/null 2>&1",
                check=False,
            )
            assert cleanup_check.returncode == 0

            nas_keep_after = cluster.ssh(
                "t-gates", "sudo -n cat /nas-admin/users/e2e_s16/keep.txt"
            ).stdout.strip()
            assert nas_keep_after == "nas-keep-ok"
            cluster.ssh("t-gates", "sudo -n test -d /nas-admin/datasets")
        finally:
            if not wiped:
                cluster.ctl(["wipe", "t-ml-2"], as_user="e2e_s16", expect_ok=False)
