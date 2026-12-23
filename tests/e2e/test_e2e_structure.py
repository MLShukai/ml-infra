"""Unit-level structural and contract checks for the v2 E2E test environment."""

import ast
import ipaddress
import re
import subprocess
import tomllib
from pathlib import Path
from typing import cast

import yaml

from mlgate_core.machines import parse_machines_data

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "e2e"
COMPOSE_E2E = REPO_ROOT / "compose.e2e.yaml"
TEST_TOML = REPO_ROOT / "config" / "test.toml"
SCENARIOS_PY = REPO_ROOT / "tests" / "e2e" / "test_scenarios.py"

LEGACY_STRINGS = (
    "ml-gates",
    "ML_GATES_",
    "MLGATES_",
    "agent/",
    "t-gates",
    "t-nas",
    "t-ml-",
)

EXPECTED_SCENARIO_TESTS = (
    "test_01_register_request_ssh_uid_sudo_and_home_mounts",
    "test_02_lateral_isolation_and_mgmt_firewall",
    "test_03_shared_datasets_sticky_bit_and_owner_protection",
    "test_04_shutdown_and_start_preserve_ip_and_all_disks",
    "test_05_queue_dispatch_and_expired_auto_shutdown",
    "test_06_extend_conflict_check",
    "test_07_clone_system_disk_only_with_fresh_extra_pools",
    "test_08_multi_gpu_flavor_change_on_start_and_allow_flavors",
    "test_09_pve_install_http_endpoint",
    "test_10_destroy_and_user_delete_restore_purge",
)


class TestE2eStructure:
    def test_machines_test_yaml_parses_v2_and_is_isolated(self):
        machines_path = E2E_DIR / "machines.test.yaml"
        raw = yaml.safe_load(machines_path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        cfg = parse_machines_data(cast(dict[str, object], raw))

        assert "pve-e2e-a" in cfg.nodes
        node = cfg.nodes["pve-e2e-a"]
        assert node.ip.startswith("192.168.250.")
        assert not node.ip.startswith("192.168.200.")
        assert set(node.extra_pools) == {"fast", "hdd"}
        assert node.extra_pools["fast"].kind == "zfs"
        assert node.extra_pools["hdd"].kind == "lvmthin"
        assert len(cfg.gpu_types) >= 1
        assert len(cfg.flavors) >= 2

        test_toml = tomllib.loads(TEST_TOML.read_text(encoding="utf-8"))
        paths_tbl = cast(dict[str, object], test_toml["paths"])
        assert paths_tbl["machines_yaml"] == "e2e/machines.test.yaml"

        net_tbl = cast(dict[str, object], test_toml["network"])
        subnet = ipaddress.IPv4Network(str(net_tbl["vm_subnet_cidr"]), strict=False)
        assert str(subnet) == "192.168.248.0/22"
        assert ipaddress.IPv4Address(node.ip) in subnet

    def test_bash_syntax_on_e2e_scripts_and_fake_bin(self):
        targets = sorted(E2E_DIR.glob("*.sh")) + sorted(
            (E2E_DIR / "fake-bin").glob("*")
        )
        assert len(targets) >= 7
        for script in targets:
            assert script.is_file()
            proc = subprocess.run(
                ["bash", "-n", str(script)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"bash -n failed for {script}: {proc.stderr}"

    def test_tofu_defines_only_t_gate_and_t_smb(self):
        main_tf = (E2E_DIR / "tofu" / "main.tf").read_text(encoding="utf-8")
        assert "t-gate" in main_tf
        assert "t-smb" in main_tf
        assert "192.168.250.10/22" in main_tf
        assert "192.168.250.11/22" in main_tf
        assert "local-zfs" in main_tf
        for forbidden in ("t-gates", "t-nas", "t-ml-"):
            assert forbidden not in main_tf

        vars_tf = (E2E_DIR / "tofu" / "variables.tf").read_text(encoding="utf-8")
        assert 'default     = "pve-e2e-a"' in vars_tf
        assert 'default     = "192.168.248.1"' in vars_tf

    def test_answer_toml_uses_zfs_root_and_pve_e2e_a(self):
        answer = tomllib.loads((E2E_DIR / "answer.toml").read_text(encoding="utf-8"))
        global_tbl = cast(dict[str, object], answer["global"])
        disk_tbl = cast(dict[str, object], answer["disk-setup"])
        assert global_tbl["fqdn"] == "pve-e2e-a.test.local"
        assert disk_tbl["filesystem"] == "zfs"
        assert disk_tbl["disk-list"] == ["vda"]

    def test_compose_e2e_env_consistency(self):
        parsed = yaml.safe_load(COMPOSE_E2E.read_text(encoding="utf-8"))
        svc = parsed["services"]["e2e"]
        env = svc["environment"]
        assert env["ML_GATE_ENV"] == "test"
        assert "ML_GATE_E2E" in env
        assert env["E2E_IN_CONTAINER"] == "1"

    def test_zero_legacy_strings_or_prod_ips_in_e2e(self):
        files = [
            COMPOSE_E2E,
            *(
                p
                for p in E2E_DIR.rglob("*")
                if p.is_file()
                and ".tofu" not in p.parts
                and ".terraform" not in p.parts
                and "terraform" not in p.name
            ),
        ]
        for path in files:
            content = path.read_text(encoding="utf-8")
            for legacy in LEGACY_STRINGS:
                assert legacy not in content, (
                    f"Legacy string {legacy!r} found in {path}"
                )
            # 192.168.200.* is only allowed in explicit iptables DROP isolation rules
            for line_no, line in enumerate(content.splitlines(), start=1):
                if "192.168.200." in line:
                    assert "DROP" in line, (
                        f"Production subnet reference at {path}:{line_no}: {line}"
                    )

    def test_provision_builds_all_three_templates(self):
        first_boot = (E2E_DIR / "first-boot.sh").read_text(encoding="utf-8")
        prov = (E2E_DIR / "provision-cluster.sh").read_text(encoding="utf-8")
        assert "debian-13-generic-amd64.qcow2" in first_boot
        assert "e2e-infra-debian-13" in first_boot
        assert "noble-server-cloudimg" not in first_boot
        assert "debian-13-generic-amd64.qcow2" in prov
        assert "virt-resize --expand /dev/sda1" in prov
        assert "noble-server-cloudimg" not in prov
        assert "tpl-debian-raw" not in prov
        assert "tpl-ubuntu-raw" not in prov
        for tpl_id, tpl_name in (
            ("9001", "tpl-debian-default-nvidia"),
            ("9011", "tpl-debian-default-amd"),
            ("9002", "tpl-debian-desktop-nvidia"),
        ):
            assert re.search(rf"\b{tpl_id}\b.*\b{re.escape(tpl_name)}\b", prov), (
                f"Missing template build for {tpl_id} {tpl_name}"
            )
        for helper in (
            "mlgate-guest-init",
            "mlgate-desktop-init",
            "mlgate-gpu-metrics",
            "mlgate-gpu-power-limit",
            "nvidia-smi",
            "rocm-smi",
        ):
            assert helper in prov

    def test_provision_configures_prometheus_tailscale_stub_and_docker_image(self):
        prov = (E2E_DIR / "provision-cluster.sh").read_text(encoding="utf-8")
        assert "honor_labels: true" in prov
        assert "tailscale-e2e-stub" in prov
        assert "127.0.0.1:8890" in prov
        assert "TS_OAUTH_CLIENT_ID=e2e-client" in prov
        assert "TS_OAUTH_CLIENT_SECRET=e2e-secret" in prov
        assert "MLGATE_TAILSCALE__API_BASE_URL=http://127.0.0.1:8890" in prov
        assert "e2e-busybox:latest" in prov

        scenarios = SCENARIOS_PY.read_text(encoding="utf-8")
        assert "|| sudo sh" not in scenarios

    def test_scenarios_file_defines_all_ten_e2e_tests(self):
        tree = ast.parse(SCENARIOS_PY.read_text(encoding="utf-8"), str(SCENARIOS_PY))
        found_tests: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                found_tests.append(node.name)

        assert tuple(found_tests) == EXPECTED_SCENARIO_TESTS
