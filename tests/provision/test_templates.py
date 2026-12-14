"""Unit tests validating provision templates and E2E definition files."""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "provision" / "templates"
E2E_DIR = REPO_ROOT / "e2e"


def _jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)), keep_trailing_newline=True
    )


class TestProvisionTemplates:
    def test_required_template_files_exist(self):
        expected = {
            "mlgate-tick.service",
            "mlgate-tick.timer",
            "mlgate-boot.service",
            "ml-gates.service",
            "nas.automount",
            "nas.mount",
            "50-mlgate.conf",
            "sudoers-mlgate",
            "sudoers-mlusers",
            "nvidia-mlgate.conf",
            "mlgate-nftables.conf",
            "audit-docker.rules",
            "prometheus.yml.j2",
            "alertmanager.yml.j2",
        }
        present = {p.name for p in TEMPLATES_DIR.iterdir() if p.is_file()}
        assert expected <= present

    def test_systemd_units_render_required_sections(self):
        env = _jinja_env()
        tick_svc = env.get_template("mlgate-tick.service").render()
        assert "[Service]" in tick_svc
        assert "ExecStart=/usr/local/sbin/mlgate tick" in tick_svc

        tick_timer = env.get_template("mlgate-tick.timer").render()
        assert "[Timer]" in tick_timer
        assert "OnUnitActiveSec=1min" in tick_timer

        boot_svc = env.get_template("mlgate-boot.service").render()
        assert "ExecStart=/usr/local/sbin/mlgate boot-recover" in boot_svc

        gates_svc = env.get_template("ml-gates.service").render()
        assert "EnvironmentFile=/etc/ml-gates/env" in gates_svc
        assert "ExecStart=/opt/ml-gates/.venv/bin/ml-gates" in gates_svc

        nas_mount = env.get_template("nas.mount").render(
            nas_export="192.168.250.11:/srv/nfs/ml",
            nas_mount_point="/nas",
        )
        assert "What=192.168.250.11:/srv/nfs/ml" in nas_mount
        assert "Where=/nas" in nas_mount
        assert "Options=vers=3,nconnect=8,hard,_netdev,nofail" in nas_mount

        nas_automount = env.get_template("nas.automount").render(nas_mount_point="/nas")
        assert "[Automount]" in nas_automount
        assert "Where=/nas" in nas_automount
        assert "WantedBy=remote-fs.target" in nas_automount

    def test_sshd_sudoers_modprobe_audit_and_nftables_templates(self):
        sshd_conf = (TEMPLATES_DIR / "50-mlgate.conf").read_text(encoding="utf-8")
        assert "Banner /etc/mlgate/banner" in sshd_conf
        assert "AuthorizedKeysCommand /usr/local/sbin/mlgate-keys %u" in sshd_conf
        assert "AuthorizedKeysCommandUser nobody" in sshd_conf

        sudo_mlgate = (TEMPLATES_DIR / "sudoers-mlgate").read_text(encoding="utf-8")
        assert "mlgate ALL=(root) NOPASSWD: /usr/local/sbin/mlgate" in sudo_mlgate

        sudo_mlusers = (TEMPLATES_DIR / "sudoers-mlusers").read_text(encoding="utf-8")
        assert '%mlusers ALL=(root) NOPASSWD: /usr/sbin/reboot ""' in sudo_mlusers
        assert (
            "%mlusers ALL=(root) NOPASSWD: /usr/bin/systemctl restart docker"
            in sudo_mlusers
        )
        assert "%mlusers ALL=(root) NOPASSWD: /usr/bin/chown" in sudo_mlusers

        modprobe = (TEMPLATES_DIR / "nvidia-mlgate.conf").read_text(encoding="utf-8")
        assert "NVreg_RestrictProfilingToAdminUsers=0" in modprobe

        audit = (TEMPLATES_DIR / "audit-docker.rules").read_text(encoding="utf-8")
        assert "/var/run/docker.sock" in audit

        nft = (TEMPLATES_DIR / "mlgate-nftables.conf").read_text(encoding="utf-8")
        assert "3389" in nft
        assert "47990" in nft
        assert "47998-48000" in nft

    def test_prometheus_and_alertmanager_templates_render_valid_yaml(self):
        env = _jinja_env()
        prom_rendered = env.get_template("prometheus.yml.j2").render()
        prom_cfg = yaml.safe_load(prom_rendered)
        assert prom_cfg["global"]["scrape_interval"] == "30s"
        assert prom_cfg["scrape_configs"][0]["job_name"] == "node"
        assert prom_cfg["scrape_configs"][0]["file_sd_configs"][0]["files"] == [
            "/etc/prometheus/targets/mlgate.json"
        ]

        am_rendered = env.get_template("alertmanager.yml.j2").render(
            discord_webhook_url="https://discord.example.invalid/webhook"
        )
        am_cfg = yaml.safe_load(am_rendered)
        assert am_cfg["route"]["repeat_interval"] == "24h"
        admin_routes = [
            r
            for r in am_cfg["route"]["routes"]
            if 'alertname="MachineDown"' in r["matchers"]
        ]
        assert len(admin_routes) == 1
        admin_receiver = next(
            rec
            for rec in am_cfg["receivers"]
            if rec["name"] == admin_routes[0]["receiver"]
        )
        discord_cfg = admin_receiver["discord_configs"][0]
        assert discord_cfg["send_resolved"] is True
        assert "<@&${DISCORD_ROLE_ADMIN_ID}>" in discord_cfg["message"]


class TestE2eDefinitions:
    def test_e2e_machines_test_yaml_schema(self):
        data = yaml.safe_load(
            (E2E_DIR / "machines.test.yaml").read_text(encoding="utf-8")
        )
        machines = data["machines"]
        assert set(machines.keys()) == {"t-ml-1", "t-ml-2", "t-ml-3"}
        assert machines["t-ml-1"]["gpu"] == "nvidia"
        assert machines["t-ml-1"]["gpus"] == 2
        assert machines["t-ml-2"]["display"] == "nvidia"
        assert "remote-desktop" in machines["t-ml-2"]["tags"]
        assert machines["t-ml-3"]["gpu"] == "amd"
        for cfg in machines.values():
            assert cfg["shared"] is True
            assert cfg["ip"].startswith("192.168.250.")

    def test_e2e_answer_toml_parses_cleanly(self):
        data = tomllib.loads((E2E_DIR / "answer.toml").read_text(encoding="utf-8"))
        assert data["global"]["timezone"] == "Asia/Tokyo"
        assert data["first-boot"]["source"] == "from-iso"

    def test_no_production_ips_in_e2e_or_provision_tests(self):
        prod_prefix = "192.168." + "200."
        checked_paths = [
            *list((REPO_ROOT / "tests" / "provision").rglob("*.py")),
            E2E_DIR / "answer.toml",
            E2E_DIR / "machines.test.yaml",
            *(E2E_DIR / "tofu").glob("*.tf"),
        ]
        for path in checked_paths:
            text = path.read_text(encoding="utf-8")
            assert prod_prefix not in text, f"Production IP prefix leaked in {path}"
