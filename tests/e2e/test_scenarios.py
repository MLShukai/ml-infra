"""End-to-end Proxmox VE + Samba integration scenarios (specs/07_test_environment.md §3).

Executed via ``just e2e-test`` (``ML_GATE_E2E=1 ML_GATE_ENV=test``) against the
disposable Proxmox VE environment provisioned by ``just pve-base`` and ``just e2e-up``.
"""

import json
import os
import re
import shlex
import subprocess
import time
import tomllib
from pathlib import Path
from typing import cast

import pytest
import yaml

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("ML_GATE_E2E") != "1",
        reason="Requires ML_GATE_E2E=1 and provisioned E2E Proxmox cluster",
    ),
]

ARTIFACTS_DIR = Path(os.environ.get("ARTIFACTS_DIR", "artifacts"))
E2E_SSH_KEY = Path(os.environ.get("E2E_SSH_KEY", str(ARTIFACTS_DIR / "e2e_id_ed25519")))
PVE_SSH_PORT = os.environ.get("PVE_SSH_PORT", "2222")
PVE_JUMP_HOST = os.environ.get("E2E_JUMP_HOST", "root@127.0.0.1")
ADMIN_USER = os.environ.get("E2E_ADMIN_USER", "gop")

IP_GATE = "192.168.250.10"
IP_SMB = "192.168.250.11"
IP_PVE = "192.168.250.20"
GATEWAY_IP = "192.168.248.1"

_STATE: dict[str, object] = {}


def _proxy_cmd() -> str:
    return (
        f"ssh -i {E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null -p {PVE_SSH_PORT} -W %h:%p {PVE_JUMP_HOST}"
    )


def _guest_proxy_cmd() -> str:
    # Escape %h/%p as %%h/%%p for the outer ssh so the middle ssh expands them to t-gate.
    inner_proxy = shlex.quote(_proxy_cmd().replace("%", "%%"))
    return (
        f"ssh -i {E2E_SSH_KEY} -o BatchMode=yes -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null -o ProxyCommand={inner_proxy} "
        f"-W %h:%p {ADMIN_USER}@{IP_GATE}"
    )


def _ssh_run(
    target: str,
    command: str,
    *,
    via_pve_jump: bool = True,
    proxy_command: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        "ssh",
        "-i",
        str(E2E_SSH_KEY),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=10",
    ]
    if proxy_command is not None:
        cmd.extend(["-o", f"ProxyCommand={proxy_command}"])
    elif via_pve_jump:
        cmd.extend(["-o", f"ProxyCommand={_proxy_cmd()}"])
    else:
        cmd.extend(["-p", PVE_SSH_PORT])
    cmd.extend([target, command])
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _ssh_pve(command: str, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return _ssh_run(PVE_JUMP_HOST, command, via_pve_jump=False, timeout=timeout)


def _ssh_gate(command: str, *, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return _ssh_run(f"{ADMIN_USER}@{IP_GATE}", command, timeout=timeout)


def _ssh_smb(command: str, *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return _ssh_run(f"{ADMIN_USER}@{IP_SMB}", command, timeout=timeout)


def _ssh_guest(
    username: str,
    vm_ip: str,
    command: str,
    *,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    return _ssh_run(
        f"{username}@{vm_ip}",
        command,
        proxy_command=_guest_proxy_cmd(),
        timeout=timeout,
    )


def _ctl(
    args: list[str], *, expect_ok: bool = True, timeout: int = 240
) -> dict[str, object]:
    joined = shlex.join(args)
    script = "sudo bash -eu -c " + shlex.quote(
        "set -a; source /etc/ml-gate/test.env; set +a; "
        "cd /opt/ml-gate; "
        f"/opt/ml-gate/.venv/bin/mlgatectl --env test --json {joined}"
    )
    proc = _ssh_gate(script, timeout=timeout)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    assert lines, (
        f"Expected JSON output from mlgatectl {joined}; rc={proc.returncode}, stderr={proc.stderr}"
    )
    payload = cast(dict[str, object], json.loads(lines[-1]))
    if expect_ok:
        assert proc.returncode == 0 and payload.get("ok") is True, (
            f"mlgatectl {joined} failed: rc={proc.returncode}, payload={payload}, stderr={proc.stderr}"
        )
    else:
        assert proc.returncode != 0 or payload.get("ok") is False, (
            f"Expected mlgatectl {joined} to fail, got: {payload}"
        )
    return payload


def _wait_for_guest_ssh(username: str, vm_ip: str, *, timeout_s: int = 120) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            res = _ssh_guest(username, vm_ip, "true", timeout=15)
        except subprocess.TimeoutExpired:
            time.sleep(2)
            continue
        if res.returncode == 0:
            return
        time.sleep(3)
    raise AssertionError(f"Timed out waiting for SSH on {username}@{vm_ip}")


def _http_post_on_gate(
    path: str,
    body: dict[str, object],
) -> tuple[int, str, str]:
    encoded = json.dumps(body)
    py_script = (
        "import json, urllib.error, urllib.request\n"
        f"req = urllib.request.Request('http://127.0.0.1:8880{path}', "
        f"data={encoded!r}.encode('utf-8'), "
        "headers={'Content-Type': 'application/json'}, method='POST')\n"
        "try:\n"
        "    with urllib.request.urlopen(req, timeout=15) as r:\n"
        "        print(json.dumps({'status': r.status, 'ct': r.headers.get('Content-Type', ''), 'body': r.read().decode('utf-8')}))\n"
        "except urllib.error.HTTPError as e:\n"
        "    print(json.dumps({'status': e.code, 'ct': e.headers.get('Content-Type', ''), 'body': e.read().decode('utf-8')}))\n"
    )
    res = _ssh_gate(f"python3 -c {shlex.quote(py_script)}", timeout=30)
    assert res.returncode == 0, res.stderr
    parsed = cast(dict[str, object], json.loads(res.stdout.strip()))
    return (
        int(cast(int, parsed["status"])),
        str(parsed["ct"]),
        str(parsed["body"]),
    )


def _pub_key_text() -> str:
    return Path(f"{E2E_SSH_KEY}.pub").read_text(encoding="utf-8").strip()


def _sql_exec_on_gate(sql: str) -> str:
    res = _ssh_gate(
        f"sudo sqlite3 /var/lib/ml-gate/registry.db {shlex.quote(sql)}",
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


class TestE2eScenarios:
    def test_01_register_request_ssh_uid_sudo_and_home_mounts(self):
        pub_key = _pub_key_text()
        reg = _ctl(
            [
                "--as",
                "e2e-alice",
                "register",
                "--username",
                "alice",
                "--email",
                "alice@example.invalid",
                "--key",
                pub_key,
            ]
        )
        reg_user = cast(
            dict[str, object], cast(dict[str, object], reg["result"])["user"]
        )
        alice_uid = cast(int, reg_user["uid"])
        assert 20000 <= alice_uid <= 59999

        smb_uid = _ssh_smb("id -u alice")
        assert smb_uid.returncode == 0
        assert int(smb_uid.stdout.strip()) == alice_uid

        req = _ctl(["--as", "e2e-alice", "request", "4090-1", "--name", "exp1"])
        vm = cast(dict[str, object], cast(dict[str, object], req["result"])["vm"])
        assert vm["state"] == "running"
        alice_ip = str(vm["ip"])
        alice_vmid = int(cast(int, vm["vmid"]))
        assert alice_ip.startswith("192.168.249.")
        _STATE["alice_vm"] = vm["name"]
        _STATE["alice_ip"] = alice_ip
        _STATE["alice_vmid"] = alice_vmid
        _STATE["alice_uid"] = alice_uid

        _wait_for_guest_ssh("alice", alice_ip)

        guest_uid = _ssh_guest("alice", alice_ip, "id -u")
        assert guest_uid.returncode == 0
        assert int(guest_uid.stdout.strip()) == alice_uid

        sudo_res = _ssh_guest(
            "alice",
            alice_ip,
            (
                "sudo -n true && "
                "for _ in $(seq 1 60); do "
                "sudo fuser /var/lib/apt/lists/lock /var/lib/dpkg/lock-frontend >/dev/null 2>&1 || break; "
                "sleep 1; "
                "done && "
                "sudo DEBIAN_FRONTEND=noninteractive apt-get update >/dev/null"
            ),
            timeout=120,
        )
        assert sudo_res.returncode == 0, sudo_res.stderr

        mount_check = _ssh_guest(
            "alice",
            alice_ip,
            (
                "set -euo pipefail; "
                "for d in fast hdd nas datasets; do "
                'test -d "$HOME/$d" && test ! -L "$HOME/$d" && mountpoint -q "$HOME/$d"; '
                'echo ok > "$HOME/$d/probe-alice.txt"; '
                "done; "
                "nvidia-smi -L >/dev/null; "
                "for _ in $(seq 1 30); do "
                "sudo docker image inspect e2e-busybox:latest >/dev/null 2>&1 && break; "
                "sleep 1; "
                "done; "
                "sudo docker run --rm "
                '-v "$HOME/fast:/m/fast" -v "$HOME/hdd:/m/hdd" '
                '-v "$HOME/nas:/m/nas" -v "$HOME/datasets:/m/datasets" '
                "e2e-busybox:latest /bin/sh -c "
                "'for p in fast hdd nas datasets; do echo docker > /m/$p/docker-alice.txt; done'"
            ),
            timeout=120,
        )
        assert mount_check.returncode == 0, mount_check.stderr

        # Unprivileged gop user on t-smb must be denied (0700 private user dir)
        assert (
            _ssh_smb("stat -c '%u' /srv/ml/users/alice/probe-alice.txt").returncode != 0
        )
        smb_owner = _ssh_smb(
            "sudo stat -c '%u' /srv/ml/users/alice/probe-alice.txt /srv/ml/users/alice/docker-alice.txt"
        )
        assert smb_owner.returncode == 0
        assert all(int(u) == alice_uid for u in smb_owner.stdout.strip().splitlines())

    def test_02_lateral_isolation_and_mgmt_firewall(self):
        pub_key = _pub_key_text()
        _ctl(
            [
                "--as",
                "e2e-bob",
                "register",
                "--username",
                "bob",
                "--email",
                "bob@example.invalid",
                "--key",
                pub_key,
            ]
        )
        req_bob = _ctl(["--as", "e2e-bob", "request", "4090-1", "--name", "one"])
        bob_vm = cast(
            dict[str, object], cast(dict[str, object], req_bob["result"])["vm"]
        )
        assert bob_vm["state"] == "running"
        bob_ip = str(bob_vm["ip"])
        _STATE["bob_vm"] = bob_vm["name"]
        _STATE["bob_ip"] = bob_ip
        _STATE["bob_vmid"] = int(cast(int, bob_vm["vmid"]))
        _wait_for_guest_ssh("bob", bob_ip)

        alice_ip = str(_STATE["alice_ip"])
        fw_probe = _ssh_guest(
            "alice",
            alice_ip,
            f"""python3 - <<'PY'
import socket

def can_connect(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(2.5)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()

assert not can_connect({bob_ip!r}, 22), 'Lateral SSH to bob VM must be blocked'
assert not can_connect({IP_PVE!r}, 8006), 'PVE API :8006 must be blocked'
assert not can_connect({IP_GATE!r}, 8880), 't-gate :8880 must be blocked'
assert not can_connect({IP_SMB!r}, 22), 't-smb SSH :22 must be blocked'
assert can_connect({IP_SMB!r}, 445), 't-smb SMB :445 must be allowed'
assert can_connect({GATEWAY_IP!r}, 53), 'Gateway DNS :53 must be allowed'
print('FIREWALL_OK')
PY""",
            timeout=60,
        )
        assert fw_probe.returncode == 0 and "FIREWALL_OK" in fw_probe.stdout, (
            f"stdout={fw_probe.stdout} stderr={fw_probe.stderr}"
        )

    def test_03_shared_datasets_sticky_bit_and_owner_protection(self):
        alice_ip = str(_STATE["alice_ip"])
        bob_ip = str(_STATE["bob_ip"])

        mk = _ssh_guest(
            "alice",
            alice_ip,
            "mkdir -p ~/datasets/ds1 && echo shared-data > ~/datasets/ds1/data.txt",
        )
        assert mk.returncode == 0, mk.stderr

        rd = _ssh_guest("bob", bob_ip, "cat ~/datasets/ds1/data.txt")
        assert rd.returncode == 0 and rd.stdout.strip() == "shared-data", rd.stderr

        rm_bob = _ssh_guest(
            "bob",
            bob_ip,
            "sudo rm -rf ~/datasets/ds1/data.txt ~/datasets/ds1",
        )
        assert rm_bob.returncode != 0, "bob must not be able to delete alice's dataset"

        still_there = _ssh_guest("alice", alice_ip, "cat ~/datasets/ds1/data.txt")
        assert still_there.returncode == 0 and "shared-data" in still_there.stdout

        rm_alice = _ssh_guest("alice", alice_ip, "rm -rf ~/datasets/ds1")
        assert rm_alice.returncode == 0, rm_alice.stderr

    def test_04_shutdown_and_start_preserve_ip_and_all_disks(self):
        alice_vm = str(_STATE["alice_vm"])
        alice_ip = str(_STATE["alice_ip"])

        write_res = _ssh_guest(
            "alice",
            alice_ip,
            (
                "echo persist-root > ~/root-sentinel.txt && "
                "echo persist-fast > ~/fast/fast-sentinel.txt && "
                "echo persist-hdd > ~/hdd/hdd-sentinel.txt && sync"
            ),
        )
        assert write_res.returncode == 0, write_res.stderr

        shut = _ctl(["--as", "e2e-alice", "shutdown", alice_vm])
        shut_vm = cast(dict[str, object], cast(dict[str, object], shut["result"])["vm"])
        assert shut_vm["state"] == "stopped"
        assert shut_vm["ip"] == alice_ip
        assert not shut_vm["assigned_gpus"]

        start = _ctl(["--as", "e2e-alice", "start", alice_vm])
        start_vm = cast(
            dict[str, object], cast(dict[str, object], start["result"])["vm"]
        )
        assert start_vm["state"] == "running"
        assert start_vm["ip"] == alice_ip
        _wait_for_guest_ssh("alice", alice_ip)

        verify_res = _ssh_guest(
            "alice",
            alice_ip,
            (
                "test \"$(cat ~/root-sentinel.txt)\" = 'persist-root' && "
                "test \"$(cat ~/fast/fast-sentinel.txt)\" = 'persist-fast' && "
                "test \"$(cat ~/hdd/hdd-sentinel.txt)\" = 'persist-hdd'"
            ),
        )
        assert verify_res.returncode == 0, verify_res.stderr

    def test_05_queue_dispatch_and_expired_auto_shutdown(self):
        pub_key = _pub_key_text()
        _ctl(
            [
                "--as",
                "e2e-charlie",
                "register",
                "--username",
                "charlie",
                "--email",
                "charlie@example.invalid",
                "--key",
                pub_key,
            ]
        )
        # Both GPUs on pve-e2e-a are occupied by alice-exp1 and bob-one.
        queued = _ctl(["--as", "e2e-charlie", "request", "4090-1", "--name", "queued"])
        q_res = cast(dict[str, object], queued["result"])
        assert q_res["status"] == "create_queued"
        q_vm = cast(dict[str, object], q_res["vm"])
        charlie_ip = str(q_vm["ip"])
        assert charlie_ip.startswith("192.168.249.")
        _STATE["charlie_vm"] = q_vm["name"]
        _STATE["charlie_ip"] = charlie_ip

        bob_vm = str(_STATE["bob_vm"])
        sql_bob_vm = bob_vm.replace("'", "''")
        _sql_exec_on_gate(
            f"UPDATE vms SET expires_at = '2020-01-01T00:00:00+00:00' WHERE name = '{sql_bob_vm}';"
        )
        tick = _ctl(["tick", "1m"])
        tick_res = cast(dict[str, object], tick["result"])
        # Either this explicit `tick 1m` or the live `ml-gate.service` 1m loop
        # (serialized via CrossProcessMutationLock) processed the expiry & dispatch.
        exp_cnt = int(cast(int, tick_res["expired_shutdown"]))
        disp_cnt = int(cast(int, tick_res["dispatched"]))
        if exp_cnt < 1 or disp_cnt < 1:
            ev_counts = _sql_exec_on_gate(
                "SELECT COUNT(*) FROM events WHERE kind = 'vm_expired_shutdown';"
            )
            qd_counts = _sql_exec_on_gate(
                "SELECT COUNT(*) FROM events WHERE kind = 'vm_queued_started';"
            )
            assert int(ev_counts) >= 1 and int(qd_counts) >= 1, tick_res

        bob_status = _ctl(["--as", "e2e-bob", "status", "mine"])
        bob_entries = cast(
            list[dict[str, object]],
            cast(dict[str, object], bob_status["result"])["my_vms"],
        )
        bob_vms = [cast(dict[str, object], entry["vm"]) for entry in bob_entries]
        assert any(v["name"] == bob_vm and v["state"] == "stopped" for v in bob_vms)

        charlie_status = _ctl(["--as", "e2e-charlie", "status", "mine"])
        c_entries = cast(
            list[dict[str, object]],
            cast(dict[str, object], charlie_status["result"])["my_vms"],
        )
        c_vms = [cast(dict[str, object], entry["vm"]) for entry in c_entries]
        c_entry = next(v for v in c_vms if v["name"] == _STATE["charlie_vm"])
        assert c_entry["state"] == "running"
        assert c_entry["ip"] == charlie_ip
        _wait_for_guest_ssh("charlie", charlie_ip)

    def test_06_extend_conflict_check(self):
        alice_vm = str(_STATE["alice_vm"])
        bob_vm = str(_STATE["bob_vm"])

        # Start bob-one while both GPUs are busy -> enters start_queued and blocks GPU.
        queued_start = _ctl(["--as", "e2e-bob", "start", bob_vm])
        assert (
            cast(dict[str, object], queued_start["result"])["status"] == "start_queued"
        )

        conflict = _ctl(
            ["--as", "e2e-alice", "extend", alice_vm, "1h"],
            expect_ok=False,
        )
        assert conflict["ok"] is False

        # Cancel bob-one's start_queued reservation; now 0 conflicting queue items exist.
        _ctl(["--as", "e2e-bob", "shutdown", bob_vm])
        extended = _ctl(["--as", "e2e-alice", "extend", alice_vm, "1h"])
        assert extended["ok"] is True

    def test_07_clone_system_disk_only_with_fresh_extra_pools(self):
        alice_vm = str(_STATE["alice_vm"])
        alice_ip = str(_STATE["alice_ip"])

        _ctl(["--as", "e2e-alice", "shutdown", alice_vm])
        cloned = _ctl(["--as", "e2e-alice", "clone", alice_vm, "cloned"])
        cloned_vm = cast(
            dict[str, object], cast(dict[str, object], cloned["result"])["cloned_vm"]
        )
        assert cloned_vm["state"] == "stopped"
        cloned_ip = str(cloned_vm["ip"])
        assert cloned_ip != alice_ip
        assert cloned_vm["needs_identity_regen"] is True
        _STATE["alice_cloned"] = cloned_vm["name"]
        _STATE["alice_cloned_ip"] = cloned_ip

        _ctl(["--as", "e2e-alice", "start", str(cloned_vm["name"])])
        _wait_for_guest_ssh("alice", cloned_ip)

        check_clone = _ssh_guest(
            "alice",
            cloned_ip,
            (
                "test \"$(cat ~/root-sentinel.txt)\" = 'persist-root' && "
                "test ! -e ~/fast/fast-sentinel.txt && "
                "test ! -e ~/hdd/hdd-sentinel.txt"
            ),
        )
        assert check_clone.returncode == 0, check_clone.stderr

        # Destroy source VM and confirm clone keeps working independently.
        _ctl(["--as", "e2e-alice", "destroy", alice_vm, "--yes"])
        after_destroy = _ssh_guest(
            "alice", cloned_ip, "test \"$(cat ~/root-sentinel.txt)\" = 'persist-root'"
        )
        assert after_destroy.returncode == 0, after_destroy.stderr

    def test_08_multi_gpu_flavor_change_on_start_and_allow_flavors(self):
        alice_cloned = str(_STATE["alice_cloned"])
        charlie_vm = str(_STATE["charlie_vm"])
        bob_vm = str(_STATE["bob_vm"])

        # Free both GPUs on pve-e2e-a so 4090-2 (2 GPUs) can start.
        _ctl(["--as", "e2e-alice", "shutdown", alice_cloned])
        _ctl(["--as", "e2e-charlie", "shutdown", charlie_vm])

        up2 = _ctl(["--as", "e2e-alice", "start", alice_cloned, "--flavor", "4090-2"])
        up2_res = cast(dict[str, object], up2["result"])
        up2_vm = cast(dict[str, object], up2_res["vm"])
        assert up2_vm["flavor"] == "4090-2"
        assert len(cast(list[object], up2_vm["assigned_gpus"])) == 2
        assert up2_res["flavor_changed"] is True
        _ctl(["--as", "e2e-alice", "shutdown", alice_cloned])

        # Enforce allow_flavors: [4090-2] on pve-e2e-a and verify 4090-1 is rejected.
        orig_yaml = Path("e2e/machines.test.yaml").read_text(encoding="utf-8")
        parsed = cast(dict[str, object], yaml.safe_load(orig_yaml))
        nodes = cast(dict[str, dict[str, object]], parsed["nodes"])
        nodes["pve-e2e-a"]["allow_flavors"] = ["4090-2"]
        restricted_yaml = yaml.safe_dump(parsed, sort_keys=False)

        try:
            _ssh_gate(
                "sudo tee /opt/ml-gate/e2e/machines.test.yaml >/dev/null <<'YAML'\n"
                + restricted_yaml
                + "\nYAML"
            )
            _ctl(["node", "sync"])
            _ctl(
                ["--as", "e2e-bob", "request", "4090-1", "--name", "denied"],
                expect_ok=False,
            )
            _ctl(["--as", "e2e-bob", "start", bob_vm], expect_ok=False)
        finally:
            _ssh_gate("sudo git -C /opt/ml-gate checkout -- e2e/machines.test.yaml")
            _ctl(["node", "sync"])

    def test_09_pve_install_http_endpoint(self):
        orig_yaml = Path("e2e/machines.test.yaml").read_text(encoding="utf-8")
        parsed = cast(dict[str, object], yaml.safe_load(orig_yaml))
        nodes = cast(dict[str, dict[str, object]], parsed["nodes"])
        test_mac = "52:54:00:e2:e0:99"
        nodes["pve-e2e-install-test"] = {
            "ip": "192.168.250.29",
            "mac": test_mac,
            "install_disk": "/dev/nvme0n1",
            "gpus": {"rtx-4090": 1},
        }
        added_yaml = yaml.safe_dump(parsed, sort_keys=False)

        try:
            _ssh_gate(
                "sudo tee /opt/ml-gate/e2e/machines.test.yaml >/dev/null <<'YAML'\n"
                + added_yaml
                + "\nYAML"
            )
            _ctl(["node", "sync"])

            # 1) First POST for unlocked registered MAC -> 200 answer.toml
            status1, ct1, body1 = _http_post_on_gate(
                "/pve-install",
                {
                    "macs": [test_mac],
                    "disks": [{"devpath": "/dev/nvme0n1", "size_bytes": 1000000000000}],
                },
            )
            assert status1 == 200
            assert "toml" in ct1
            answer_doc = tomllib.loads(body1)
            disk_setup = cast(dict[str, object], answer_doc["disk-setup"])
            assert disk_setup["disk-list"] == ["/dev/nvme0n1"]
            assert disk_setup["filesystem"] == "zfs"

            # 2) Second POST for now-locked MAC -> 403
            status2, _, body2 = _http_post_on_gate("/pve-install", {"macs": [test_mac]})
            assert status2 == 403
            assert json.loads(body2)["error"] == "install_locked"

            # 3) Unknown MAC -> 404 + admin notification logged
            unknown_mac = "52:54:00:ff:ff:ff"
            status3, _, body3 = _http_post_on_gate(
                "/pve-install", {"macs": [unknown_mac]}
            )
            assert status3 == 404
            assert json.loads(body3)["error"] == "unknown_mac"
            journal = _ssh_gate("sudo journalctl -u ml-gate -n 50 --no-pager")
            assert unknown_mac in journal.stdout
        finally:
            _ssh_gate("sudo git -C /opt/ml-gate checkout -- e2e/machines.test.yaml")
            _ctl(["node", "sync"])

    def test_10_destroy_and_user_delete_restore_purge(self):
        alice_cloned = str(_STATE["alice_cloned"])
        bob_vm = str(_STATE["bob_vm"])
        charlie_vm = str(_STATE["charlie_vm"])

        # Clean up bob & charlie VMs first so GPU slot is free for alice's final test.
        _ctl(["--as", "e2e-bob", "destroy", bob_vm, "--yes"])
        _ctl(["--as", "e2e-charlie", "destroy", charlie_vm, "--yes"])

        # Destroy alice-cloned and verify ~/nas persists while VM & IP are freed.
        dest = _ctl(["--as", "e2e-alice", "destroy", alice_cloned, "--yes"])
        assert (
            cast(dict[str, object], dest["result"])["ip_released"]
            == _STATE["alice_cloned_ip"]
        )
        assert _ssh_smb("sudo test -d /srv/ml/users/alice").returncode == 0

        # Request a fresh VM for alice, write to ~/nas & ~/datasets, then schedule deletion.
        req_final = _ctl(["--as", "e2e-alice", "request", "4090-1", "--name", "final"])
        final_vm = cast(
            dict[str, object], cast(dict[str, object], req_final["result"])["vm"]
        )
        final_ip = str(final_vm["ip"])
        final_vmid = int(cast(int, final_vm["vmid"]))
        _wait_for_guest_ssh("alice", final_ip)

        _ssh_guest(
            "alice",
            final_ip,
            "echo keep-ds > ~/datasets/alice-purge-keep.txt && echo drop-nas > ~/nas/alice-purge-drop.txt",
        )

        del_res = _ctl(["delete", "alice", "--days", "30", "--yes"])
        assert cast(dict[str, object], del_res["result"])["stopped_vms"] == [
            "alice-final"
        ]
        smb_disabled = _ssh_smb("sudo pdbedit -L -v alice")
        assert smb_disabled.returncode == 0
        assert re.search(r"Account Flags:.*\[[^\]]*D", smb_disabled.stdout), (
            smb_disabled.stdout
        )

        # Restore alice, re-enable SMB, and confirm VM can be started again.
        _ctl(["restore", "alice"])
        started = _ctl(["--as", "e2e-alice", "start", "alice-final"])
        assert cast(dict[str, object], started["result"])["status"] == "running"

        # Now delete with past due date and execute 1h purge tick.
        _ctl(["delete", "alice", "--days", "1", "--yes"])
        _sql_exec_on_gate(
            "UPDATE users SET delete_at = '2020-01-01T00:00:00+00:00' WHERE username = 'alice';"
        )
        tick_1h = _ctl(["tick", "1h"])
        due = cast(
            dict[str, object],
            cast(dict[str, object], tick_1h["result"])["due_deletions"],
        )
        processed = cast(list[dict[str, object]], due["processed"])
        assert any(
            cast(dict[str, object], entry["user"])["username"] == "alice"
            for entry in processed
        )

        assert _ssh_pve(f"qm status {final_vmid}").returncode != 0
        assert _ssh_smb("sudo test ! -e /srv/ml/users/alice").returncode == 0
        assert (
            _ssh_smb("sudo test -f /srv/ml/datasets/alice-purge-keep.txt").returncode
            == 0
        )
        _ssh_smb("sudo rm -f /srv/ml/datasets/alice-purge-keep.txt")
        assert (
            _sql_exec_on_gate("SELECT deleted FROM users WHERE username = 'alice';")
            == "1"
        )
