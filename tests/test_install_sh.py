"""Deterministic unit tests for ./install.sh and provision/templates/**."""

import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"
TEMPLATES_DIR = REPO_ROOT / "provision" / "templates"

ALL_STAGES = (
    "bootstrap",
    "preflight",
    "packages",
    "python",
    "keys",
    "env",
    "nas",
    "backup-init",
    "monitoring",
    "check",
    "services",
    "discord",
    "render",
)

LEGACY_PATTERNS = (
    "ml-gates",
    "MLGATES_",
    "ML_GATES_",
    "MachineDown",
    "DISCORD_ROLE_ADMIN_ID",
    "mlusers",
)


def _base_env(tmp_path: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    os_release = tmp_path / "os-release"
    os_release.write_text("VERSION_CODENAME=trixie\nID=debian\n", encoding="utf-8")

    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(tmp_path / "home"),
        "ALLOW_ROOT": "1",
        "SUDO": "",
        "MLGATE_ETC_DIR": str(tmp_path / "etc" / "ml-gate"),
        "MLGATE_OPT_DIR": str(tmp_path / "opt" / "ml-gate"),
        "MLGATE_VAR_DIR": str(tmp_path / "var" / "lib" / "ml-gate"),
        "NAS_ADMIN_DIR": str(tmp_path / "nas-admin"),
        "FSTAB_PATH": str(tmp_path / "etc" / "fstab"),
        "PROMETHEUS_ETC_DIR": str(tmp_path / "etc" / "prometheus"),
        "DEFAULT_ETC_DIR": str(tmp_path / "etc" / "default"),
        "NODE_EXPORTER_TEXTFILE_DIR": str(tmp_path / "var" / "node-exporter"),
        "SYSTEMD_UNIT_DIR": str(tmp_path / "etc" / "systemd" / "system"),
        "OS_RELEASE_PATH": str(os_release),
        "UV_INSTALL_DIR": str(tmp_path / "usr" / "local" / "bin"),
    }
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if extra:
        env.update(extra)
    return env


def _run_install(
    args: list[str],
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(INSTALL_SH), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def _write_fake_bin(fake_bin: Path, name: str, script: str) -> Path:
    fake_bin.mkdir(parents=True, exist_ok=True)
    target = fake_bin / name
    target.write_text(script, encoding="utf-8")
    target.chmod(0o755)
    return target


def _write_sudo_shim(tmp_path: Path) -> Path:
    """Create a SUDO shim that clears ambient secrets like sudo env_reset."""
    shim = tmp_path / "fake-sudo"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        "unset RESTIC_PASSWORD DISCORD_TOKEN TS_OAUTH_CLIENT_ID "
        "TS_OAUTH_CLIENT_SECRET PVE_ADMIN_PASSWORD\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _setup_fake_venv_python(opt_dir: Path) -> Path:
    """Create a wrapper invoking the active venv Python from opt_dir/.venv/bin/python."""
    venv_bin = opt_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    py_wrapper = venv_bin / "python"
    py_wrapper.write_text(
        f'#!/usr/bin/env bash\nexec {sys.executable!r} "$@"\n',
        encoding="utf-8",
    )
    py_wrapper.chmod(0o755)
    return py_wrapper


class TestInstallScript:
    def test_bash_syntax_executable_and_help(self, tmp_path: Path):
        syntax = subprocess.run(
            ["bash", "-n", str(INSTALL_SH)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        mode = stat.S_IMODE(INSTALL_SH.stat().st_mode)
        assert mode & stat.S_IXUSR

        res = _run_install(["--help"], env=_base_env(tmp_path))
        assert res.returncode == 0
        for stage in ALL_STAGES:
            assert stage in res.stdout

    def test_unknown_stage_fails(self, tmp_path: Path):
        res = _run_install(["no-such-stage"], env=_base_env(tmp_path))
        assert res.returncode != 0
        assert "Unknown stage" in res.stderr

    def test_render_env(self, tmp_path: Path):
        res = _run_install(["render", "env"], env=_base_env(tmp_path))
        assert res.returncode == 0
        out = res.stdout
        assert "ML_GATE_ENV=prod" in out
        assert "DISCORD_TOKEN=pending-discord-setup" in out
        assert "TS_OAUTH_CLIENT_ID=" in out
        assert "TS_OAUTH_CLIENT_SECRET=" in out
        assert "RESTIC_PASSWORD=" in out
        assert "PVE_ADMIN_PASSWORD=" in out
        assert "# MLGATE_DISCORD__GUILD_ID=" in out
        assert "# MLGATE_DISCORD__ROLE_USER=" in out
        assert "# MLGATE_DISCORD__ROLE_ADMIN=" in out
        assert "# MLGATE_DISCORD__CHANNEL_STATUS=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ACTIVITY=" in out
        assert "# MLGATE_DISCORD__CHANNEL_GENERAL=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ADMIN=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ALERTS=" in out
        assert "# MLGATE_DOCS__USER_GUIDE_URL=" in out
        assert "# DISCORD_ALERT_WEBHOOK_URL=" in out
        assert "CHANNEL_COMMANDS" not in out

    def test_render_unit_uses_seams(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = _run_install(["render", "unit"], env=env)
        assert res.returncode == 0
        out = res.stdout
        assert f"WorkingDirectory={env['MLGATE_ETC_DIR']}/ml-infra" in out
        assert "Environment=ML_GATE_ENV=prod" in out
        assert (
            f"Environment=UV_PROJECT_ENVIRONMENT={env['MLGATE_OPT_DIR']}/.venv" in out
        )
        assert (
            f"Environment=UV_PYTHON_INSTALL_DIR={env['MLGATE_OPT_DIR']}/python" in out
        )
        assert f"Environment=PATH={env['UV_INSTALL_DIR']}:" in out
        assert f"EnvironmentFile={env['MLGATE_ETC_DIR']}/env" in out
        assert f"EnvironmentFile=-{env['MLGATE_ETC_DIR']}/discord.env" in out
        assert f"ExecStart={env['MLGATE_OPT_DIR']}/.venv/bin/ml-gate\n" in out

    def test_render_discord_env(self, tmp_path: Path):
        res = _run_install(["render", "discord-env"], env=_base_env(tmp_path))
        assert res.returncode == 0
        out = res.stdout
        assert "DISCORD_TOKEN=pending-discord-setup" in out
        assert "# MLGATE_DISCORD__GUILD_ID=" in out
        assert "# MLGATE_DISCORD__ROLE_USER=" in out
        assert "# MLGATE_DISCORD__ROLE_ADMIN=" in out
        assert "# MLGATE_DISCORD__CHANNEL_STATUS=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ACTIVITY=" in out
        assert "# MLGATE_DISCORD__CHANNEL_GENERAL=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ADMIN=" in out
        assert "# MLGATE_DISCORD__CHANNEL_ALERTS=" in out
        assert "# MLGATE_DOCS__USER_GUIDE_URL=" in out
        assert "# DISCORD_ALERT_WEBHOOK_URL=" in out

    def test_render_prometheus_valid_yaml(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = _run_install(["render", "prometheus"], env=env)
        assert res.returncode == 0
        parsed = yaml.safe_load(res.stdout)
        assert parsed["rule_files"] == [f"{env['PROMETHEUS_ETC_DIR']}/rules/*.yml"]
        scrape_jobs = {j["job_name"]: j for j in parsed["scrape_configs"]}
        assert set(scrape_jobs) == {"pve_node", "ml_vm", "ml-gate"}
        assert scrape_jobs["pve_node"]["file_sd_configs"][0]["files"] == [
            f"{env['PROMETHEUS_ETC_DIR']}/targets/pve_nodes.json"
        ]
        assert scrape_jobs["ml_vm"]["file_sd_configs"][0]["files"] == [
            f"{env['PROMETHEUS_ETC_DIR']}/targets/ml_vms.json"
        ]
        assert scrape_jobs["ml-gate"]["static_configs"][0]["targets"] == [
            "127.0.0.1:9100"
        ]
        assert scrape_jobs["ml-gate"]["static_configs"][0]["labels"] == {
            "node": "ml-gate"
        }

    def test_render_alertmanager_without_webhook(self, tmp_path: Path):
        res = _run_install(["render", "alertmanager"], env=_base_env(tmp_path))
        assert res.returncode == 0
        assert "discord_configs" not in res.stdout
        parsed = yaml.safe_load(res.stdout)
        assert parsed["route"]["routes"] == [
            {
                "matchers": ['alertname="NodeDown"'],
                "receiver": "discord-alerts-admin",
            }
        ]
        names = [r["name"] for r in parsed["receivers"]]
        assert names == ["discord-alerts", "discord-alerts-admin"]
        assert all("discord_configs" not in r for r in parsed["receivers"])

    def test_render_alertmanager_with_webhook_and_admin_role(self, tmp_path: Path):
        webhook = "https://discord.invalid/api/webhooks/123/abc"
        role_id = "987654321098765432"
        env = _base_env(
            tmp_path,
            extra={
                "DISCORD_ALERT_WEBHOOK_URL": webhook,
                "MLGATE_DISCORD__ROLE_ADMIN": role_id,
            },
        )
        res = _run_install(["render", "alertmanager"], env=env)
        assert res.returncode == 0
        parsed = yaml.safe_load(res.stdout)
        assert parsed["route"]["routes"] == [
            {
                "matchers": ['alertname="NodeDown"'],
                "receiver": "discord-alerts-admin",
            }
        ]
        receivers = {r["name"]: r for r in parsed["receivers"]}
        assert (
            receivers["discord-alerts"]["discord_configs"][0]["webhook_url"] == webhook
        )
        admin_cfg = receivers["discord-alerts-admin"]["discord_configs"][0]
        assert admin_cfg["webhook_url"] == webhook
        assert "NodeDown" in admin_cfg["title"]
        assert f"<@&{role_id}>" in admin_cfg["message"]

    def test_render_alertmanager_reads_unreadable_env_via_sudo(self, tmp_path: Path):
        webhook = "https://discord.invalid/api/webhooks/999/xyz"
        role_id = "112233445566778899"
        etc_dir = tmp_path / "etc" / "ml-gate"
        etc_dir.mkdir(parents=True, exist_ok=True)
        env_file = etc_dir / "env"
        env_file.write_text("placeholder\n", encoding="utf-8")
        env_file.chmod(0o000)

        shadow_env = tmp_path / "shadow.env"
        shadow_env.write_text(
            f"DISCORD_ALERT_WEBHOOK_URL={webhook}\n"
            f"MLGATE_DISCORD__ROLE_ADMIN={role_id}\n",
            encoding="utf-8",
        )
        sudo_shim = tmp_path / "fake-sudo-read"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            f'if [[ "$1" == "test" && "$2" == "-f" && "$3" == {str(env_file)!r} ]]; then exit 0; fi\n'
            f'if [[ "$1" == "cat" && "$2" == {str(env_file)!r} ]]; then cat {str(shadow_env)!r}; exit 0; fi\n'
            'exec "$@"\n',
            encoding="utf-8",
        )
        sudo_shim.chmod(0o755)

        try:
            env = _base_env(tmp_path, extra={"SUDO": str(sudo_shim)})
            res = _run_install(["render", "alertmanager"], env=env)
            assert res.returncode == 0
            parsed = yaml.safe_load(res.stdout)
            receivers = {r["name"]: r for r in parsed["receivers"]}
            admin_cfg = receivers["discord-alerts-admin"]["discord_configs"][0]
            assert admin_cfg["webhook_url"] == webhook
            assert f"<@&{role_id}>" in admin_cfg["message"]
        finally:
            env_file.chmod(0o600)

    def test_preflight_os_and_tailscale_subnet_router_checks(self, tmp_path: Path):
        env = _base_env(tmp_path)
        Path(env["OS_RELEASE_PATH"]).write_text(
            "VERSION_CODENAME=bookworm\n", encoding="utf-8"
        )
        bad_os = _run_install(["preflight"], env=env)
        assert bad_os.returncode != 0
        assert "trixie" in bad_os.stderr

        Path(env["OS_RELEASE_PATH"]).write_text(
            "VERSION_CODENAME=trixie\nID=debian\n", encoding="utf-8"
        )
        fake_bin = tmp_path / "fake-bin"
        _write_fake_bin(
            fake_bin,
            "tailscale",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "status" && "${2:-}" == "--json" ]]; then\n'
            '    echo \'{"Self": {"PrimaryRoutes": ["192.168.201.0/24"]}}\'\n'
            "    exit 0\n"
            "fi\n"
            'if [[ "$1" == "status" ]]; then exit 0; fi\n'
            "exit 0\n",
        )
        warn_res = _run_install(["preflight"], env=env)
        assert warn_res.returncode == 0
        assert "Subnet Router" in warn_res.stderr
        assert "192.168.202.0/24" in warn_res.stderr
        assert "192.168.203.0/24" in warn_res.stderr

        _write_fake_bin(
            fake_bin,
            "tailscale",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "status" && "${2:-}" == "--json" ]]; then\n'
            '    echo \'{"Self": {"PrimaryRoutes": ["192.168.201.0/24", "192.168.202.0/24", "192.168.203.0/24"]}}\'\n'
            "    exit 0\n"
            "fi\n"
            'if [[ "$1" == "status" ]]; then exit 0; fi\n'
            "exit 0\n",
        )
        ok_res = _run_install(["preflight"], env=env)
        assert ok_res.returncode == 0
        assert "WARNING" not in ok_res.stderr
        assert "Subnet Router routes OK" in ok_res.stdout

    def test_bootstrap_runs_all_initial_stages(self, tmp_path: Path):
        env = _base_env(tmp_path)
        fake_bin = tmp_path / "fake-bin"
        apt_log = tmp_path / "apt.log"
        _write_fake_bin(
            fake_bin,
            "apt-get",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(apt_log)!r}\nexit 0\n",
        )
        _write_fake_bin(
            fake_bin,
            "tailscale",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "status" && "${2:-}" == "--json" ]]; then\n'
            '    echo \'{"Self": {"PrimaryRoutes": ["192.168.201.0/24", "192.168.202.0/24", "192.168.203.0/24"]}}\'\n'
            "fi\n"
            "exit 0\n",
        )
        uv_dir = Path(env["UV_INSTALL_DIR"])
        _write_fake_bin(
            uv_dir,
            "uv",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "venv" ]]; then\n'
            '    mkdir -p "$2/bin"\n'
            '    printf "#!/usr/bin/env bash\\nexit 0\\n" > "$2/bin/python"\n'
            '    chmod 0755 "$2/bin/python"\n'
            "fi\n"
            "exit 0\n",
        )

        res = _run_install(["bootstrap"], env=env)
        assert res.returncode == 0
        assert "just gate-nas" in res.stdout
        assert "just gate-backup-init" in res.stdout
        assert "just gate-monitoring" in res.stdout
        assert "just gate-check" in res.stdout
        assert "just ctl node sync" in res.stdout
        assert "just ctl node onboard" in res.stdout
        assert "just gate-enable" in res.stdout
        assert "gates-" not in res.stdout

        apt_calls = apt_log.read_text(encoding="utf-8").splitlines()
        assert any(c == "update" for c in apt_calls)
        assert any("prometheus" in c and "restic" in c for c in apt_calls)
        assert (Path(env["MLGATE_ETC_DIR"]) / "env").is_file()
        assert (Path(env["MLGATE_ETC_DIR"]) / "ssh" / "id_ed25519").is_file()
        assert (Path(env["MLGATE_OPT_DIR"]) / ".venv" / "bin" / "python").is_file()

    def test_python_stage_creates_symlink_and_is_idempotent(self, tmp_path: Path):
        env = _base_env(tmp_path)
        uv_dir = Path(env["UV_INSTALL_DIR"])
        uv_log = tmp_path / "uv.log"
        _write_fake_bin(
            uv_dir,
            "uv",
            "#!/usr/bin/env bash\n"
            f'printf "PY=%s|ENV=%s|ARGS=%s\\n" "${{UV_PYTHON_INSTALL_DIR:-}}" "${{UV_PROJECT_ENVIRONMENT:-}}" "$*" >> {str(uv_log)!r}\n'
            'if [[ "$1" == "venv" ]]; then\n'
            '    mkdir -p "$2/bin"\n'
            '    printf "#!/usr/bin/env bash\\nexit 0\\n" > "$2/bin/python"\n'
            '    chmod 0755 "$2/bin/python"\n'
            "fi\n",
        )

        first = _run_install(["python"], env=env)
        assert first.returncode == 0
        repo_link = Path(env["MLGATE_ETC_DIR"]) / "ml-infra"
        assert repo_link.is_symlink()
        assert repo_link.resolve() == REPO_ROOT.resolve()
        assert (Path(env["MLGATE_OPT_DIR"]) / "python").is_dir()

        uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
        assert any(f"PY={env['MLGATE_OPT_DIR']}/python" in c for c in uv_calls)
        assert any(f"ENV={env['MLGATE_OPT_DIR']}/.venv" in c for c in uv_calls)

        second = _run_install(["python"], env=env)
        assert second.returncode == 0

        safe_dirs = subprocess.run(
            ["git", "config", "--global", "--get-all", "safe.directory"],
            env={"HOME": env["HOME"], "PATH": env["PATH"]},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert safe_dirs.count(str(REPO_ROOT)) == 1
        assert safe_dirs.count(str(repo_link)) == 1

    def test_keys_and_env_stages_are_idempotent(self, tmp_path: Path):
        env = _base_env(tmp_path)
        ssh_dir = Path(env["MLGATE_ETC_DIR"]) / "ssh"

        first_keys = _run_install(["keys"], env=env)
        assert first_keys.returncode == 0
        assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
        control_key = ssh_dir / "id_ed25519"
        backup_key = ssh_dir / "backup_sftp_ed25519"
        assert control_key.is_file()
        assert backup_key.is_file()
        assert stat.S_IMODE(control_key.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup_key.stat().st_mode) == 0o600
        assert "ml-gate-control" in (ssh_dir / "id_ed25519.pub").read_text("utf-8")
        assert "ml-gate-backup" in (ssh_dir / "backup_sftp_ed25519.pub").read_text(
            "utf-8"
        )

        orig_control = control_key.read_bytes()
        orig_backup = backup_key.read_bytes()
        second_keys = _run_install(["keys"], env=env)
        assert second_keys.returncode == 0
        assert control_key.read_bytes() == orig_control
        assert backup_key.read_bytes() == orig_backup

        env_file = Path(env["MLGATE_ETC_DIR"]) / "env"
        dev_profile = Path(env["MLGATE_ETC_DIR"]) / "discord.dev.env"
        prod_profile = Path(env["MLGATE_ETC_DIR"]) / "discord.prod.env"
        assert _run_install(["env"], env=env).returncode == 0
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(dev_profile.stat().st_mode) == 0o600
        assert stat.S_IMODE(prod_profile.stat().st_mode) == 0o600
        assert "DISCORD_TOKEN=pending-discord-setup" in env_file.read_text("utf-8")
        assert "DISCORD_TOKEN=pending-discord-setup" in dev_profile.read_text("utf-8")
        assert "DISCORD_TOKEN=pending-discord-setup" in prod_profile.read_text("utf-8")

        custom = "ML_GATE_ENV=prod\nDISCORD_TOKEN=custom-token\n"
        custom_dev = "DISCORD_TOKEN=dev-custom-token\n"
        env_file.write_text(custom, encoding="utf-8")
        dev_profile.write_text(custom_dev, encoding="utf-8")
        assert _run_install(["env"], env=env).returncode == 0
        assert env_file.read_text("utf-8") == custom
        assert dev_profile.read_text("utf-8") == custom_dev

    def test_nas_stage_v2_cleanup_idempotent_fstab_and_squash_check(
        self, tmp_path: Path
    ):
        nas_export = "192.0.2.11:/volume1/public"
        env = _base_env(tmp_path, extra={"MLGATE_NAS_EXPORT": nas_export})
        fake_bin = tmp_path / "fake-bin"
        fstab = Path(env["FSTAB_PATH"])
        fstab.parent.mkdir(parents=True, exist_ok=True)
        fstab.write_text(
            "# comment\n"
            f"192.0.2.99:/old {env['NAS_ADMIN_DIR']} nfs defaults 0 0\n"
            "UUID=1111 / ext4 defaults 0 1\n",
            encoding="utf-8",
        )

        groupadd_log = tmp_path / "groupadd.log"
        _write_fake_bin(
            fake_bin,
            "groupadd",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(groupadd_log)!r}\nexit 0\n",
        )
        _write_fake_bin(fake_bin, "showmount", "#!/usr/bin/env bash\nexit 0\n")
        _write_fake_bin(fake_bin, "systemctl", "#!/usr/bin/env bash\nexit 0\n")
        _write_fake_bin(fake_bin, "mountpoint", "#!/usr/bin/env bash\nexit 0\n")
        _write_fake_bin(
            fake_bin,
            "stat",
            "#!/usr/bin/env bash\necho 0\n",
        )

        res = _run_install(["nas"], env=env)
        assert res.returncode == 0

        fstab_lines = fstab.read_text(encoding="utf-8").splitlines()
        nas_entries = [ln for ln in fstab_lines if env["NAS_ADMIN_DIR"] in ln]
        assert len(nas_entries) == 1
        assert nas_entries[0].startswith(f"{nas_export} {env['NAS_ADMIN_DIR']} nfs ")
        assert "UUID=1111 / ext4 defaults 0 1" in fstab_lines

        # Re-run remains idempotent
        assert _run_install(["nas"], env=env).returncode == 0
        fstab_lines_2 = fstab.read_text(encoding="utf-8").splitlines()
        assert len([ln for ln in fstab_lines_2 if env["NAS_ADMIN_DIR"] in ln]) == 1

        # v2 creates ONLY backup/ml-gate (0700), never users/, datasets/, or mlusers
        nas_dir = Path(env["NAS_ADMIN_DIR"])
        backup_dir = nas_dir / "backup" / "ml-gate"
        assert backup_dir.is_dir()
        assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
        assert not (nas_dir / "users").exists()
        assert not (nas_dir / "datasets").exists()
        assert not groupadd_log.exists()

        # Root-squashed NFS fails loudly
        _write_fake_bin(fake_bin, "stat", "#!/usr/bin/env bash\necho 65534\n")
        squashed = _run_install(["nas"], env=env)
        assert squashed.returncode != 0
        assert "root-squashed" in squashed.stderr

    def test_backup_init_with_sftp_and_special_chars(self, tmp_path: Path):
        sudo_shim = _write_sudo_shim(tmp_path)
        special_pw = "p@ss$word&semi;cmd$(id)`tick` (a b)"
        local_repo = tmp_path / "nas-admin" / "backup" / "ml-gate"
        remote_repo = "sftp://backup@192.0.2.50:2222/srv/restic-remote"
        env = _base_env(
            tmp_path,
            extra={
                "SUDO": str(sudo_shim),
                "MLGATE_BACKUP__LOCAL_REPO": str(local_repo),
                "MLGATE_BACKUP__REMOTE_REPO": remote_repo,
            },
        )
        etc_dir = Path(env["MLGATE_ETC_DIR"])
        ssh_dir = etc_dir / "ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        backup_key = ssh_dir / "backup_sftp_ed25519"
        backup_key.write_text("fake-key\n", encoding="utf-8")
        (ssh_dir / "backup_sftp_ed25519.pub").write_text(
            "ssh-ed25519 AAAA fake\n", encoding="utf-8"
        )
        (etc_dir / "env").write_text(
            "ML_GATE_ENV=prod\n"
            "DISCORD_TOKEN=pending-discord-setup\n"
            f"RESTIC_PASSWORD={special_pw}\n"
            f"MLGATE_BACKUP__LOCAL_REPO={local_repo}\n"
            f"MLGATE_BACKUP__REMOTE_REPO={remote_repo}\n"
            f"MLGATE_SSH__BACKUP_SFTP_KEY_PATH={backup_key}\n",
            encoding="utf-8",
        )

        opt_dir = Path(env["MLGATE_OPT_DIR"])
        _setup_fake_venv_python(opt_dir)
        fake_bin = tmp_path / "fake-bin"

        _write_fake_bin(
            fake_bin,
            "ssh",
            '#!/usr/bin/env bash\necho "This service allows sftp connections only." >&2\nexit 1\n',
        )
        sftp_log = tmp_path / "sftp.log"
        _write_fake_bin(
            fake_bin,
            "sftp",
            f"#!/usr/bin/env bash\n"
            f"stdin_data=$(cat)\n"
            f'printf \'%s|STDIN=%s\\n\' "$*" "${{stdin_data}}" >> {str(sftp_log)!r}\n'
            "exit 0\n",
        )
        restic_log = tmp_path / "restic.log"
        remote_marker = tmp_path / "remote_initialized"
        _write_fake_bin(
            fake_bin,
            "restic",
            f"#!/usr/bin/env bash\n"
            f'printf \'PW=%s|ARGS=%s\\n\' "${{RESTIC_PASSWORD:-}}" "$*" >> {str(restic_log)!r}\n'
            'if [[ "$*" == *" init"* ]]; then\n'
            f'    if [[ "$*" == *"-r {local_repo}"* ]]; then\n'
            f'        mkdir -p "{local_repo}" && touch "{local_repo}/config"\n'
            "    else\n"
            f'        touch "{remote_marker}"\n'
            "    fi\n"
            "    exit 0\n"
            "fi\n"
            'if [[ "$*" == *" cat config"* ]]; then\n'
            f'    [[ -f "{remote_marker}" ]]\n'
            "    exit $?\n"
            "fi\n"
            "exit 0\n",
        )
        ctl_log = tmp_path / "ctl.log"
        fake_ctl = opt_dir / ".venv" / "bin" / "mlgatectl"
        fake_ctl.write_text(
            f"#!/usr/bin/env bash\n"
            f'printf \'PW=%s|ARGS=%s\\n\' "${{RESTIC_PASSWORD:-}}" "$*" >> {str(ctl_log)!r}\n'
            'echo \'{"ok": true, "result": {"local_ok": true, "remote_ok": true}}\'\n',
            encoding="utf-8",
        )
        fake_ctl.chmod(0o755)

        first = _run_install(["backup-init"], env=env)
        assert first.returncode == 0

        sftp_calls = sftp_log.read_text(encoding="utf-8").splitlines()
        assert len(sftp_calls) == 1
        assert "-P 2222" in sftp_calls[0]
        assert "backup@192.0.2.50" in sftp_calls[0]
        assert "STDIN=pwd" in sftp_calls[0]

        restic_calls = restic_log.read_text(encoding="utf-8").splitlines()
        assert all(f"PW={special_pw}|" in c for c in restic_calls)
        assert any(f"-r {local_repo} init" in c for c in restic_calls)
        assert any(f"-r {remote_repo} init" in c for c in restic_calls)

        ctl_calls = ctl_log.read_text(encoding="utf-8").splitlines()
        assert ctl_calls == [f"PW={special_pw}|ARGS=--env prod backup --json"]

        restic_log.write_text("", encoding="utf-8")
        second = _run_install(["backup-init"], env=env)
        assert second.returncode == 0
        assert " init" not in restic_log.read_text(encoding="utf-8")

        # Portless sftp:user@host:/path syntax (empty sftp_port) must not fail on read EOF.
        (etc_dir / "env").write_text(
            "ML_GATE_ENV=prod\n"
            "DISCORD_TOKEN=pending-discord-setup\n"
            f"RESTIC_PASSWORD={special_pw}\n"
            f"MLGATE_BACKUP__LOCAL_REPO={local_repo}\n"
            "MLGATE_BACKUP__REMOTE_REPO=sftp:backup@192.0.2.50:/srv/mlgate-backup\n"
            f"MLGATE_SSH__BACKUP_SFTP_KEY_PATH={backup_key}\n",
            encoding="utf-8",
        )
        sftp_log.write_text("", encoding="utf-8")
        third = _run_install(["backup-init"], env=env)
        assert third.returncode == 0, third.stderr
        portless_sftp = sftp_log.read_text(encoding="utf-8")
        assert "backup@192.0.2.50" in portless_sftp
        assert "-P " not in portless_sftp

    def test_monitoring_stage_separated_targets_and_tsdb_path(self, tmp_path: Path):
        tsdb_dir = tmp_path / "mnt" / "ssd" / "prometheus-tsdb"
        env = _base_env(
            tmp_path,
            extra={"PROMETHEUS_TSDB_PATH": str(tsdb_dir)},
        )
        etc_dir = Path(env["MLGATE_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATE_ENV=prod\nDISCORD_TOKEN=pending-discord-setup\n",
            encoding="utf-8",
        )
        systemctl_log = tmp_path / "systemctl.log"
        _write_fake_bin(
            tmp_path / "fake-bin",
            "systemctl",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(systemctl_log)!r}\nexit 0\n",
        )

        res = _run_install(["monitoring"], env=env)
        assert res.returncode == 0

        prom_dir = Path(env["PROMETHEUS_ETC_DIR"])
        default_dir = Path(env["DEFAULT_ETC_DIR"])
        assert (prom_dir / "targets" / "pve_nodes.json").read_text(
            encoding="utf-8"
        ).strip() == "[]"
        assert (prom_dir / "targets" / "ml_vms.json").read_text(
            encoding="utf-8"
        ).strip() == "[]"
        assert (prom_dir / "rules" / "mlgate.rules.yml").is_file()
        assert (prom_dir / "prometheus.yml").is_file()

        am_cfg = yaml.safe_load((prom_dir / "alertmanager.yml").read_text("utf-8"))
        assert am_cfg["route"]["routes"][0]["matchers"] == ['alertname="NodeDown"']
        assert "discord_configs" not in str(am_cfg)

        prom_default = (default_dir / "prometheus").read_text(encoding="utf-8")
        assert f"--storage.tsdb.path={tsdb_dir}" in prom_default
        assert "--storage.tsdb.retention.time=2d" in prom_default
        assert "--web.enable-lifecycle" in prom_default
        assert tsdb_dir.is_dir()

        assert (
            f"--collector.textfile.directory={env['NODE_EXPORTER_TEXTFILE_DIR']}"
            in (default_dir / "prometheus-node-exporter").read_text(encoding="utf-8")
        )
        calls = systemctl_log.read_text(encoding="utf-8").splitlines()
        assert (
            "enable prometheus-node-exporter prometheus prometheus-alertmanager"
            in calls
        )
        assert (
            "restart prometheus-node-exporter prometheus prometheus-alertmanager"
            in calls
        )

        # Existing non-empty target files must NOT be clobbered on re-run.
        (prom_dir / "targets" / "pve_nodes.json").write_text(
            '[{"targets": ["192.0.2.21:9100"]}]\n', encoding="utf-8"
        )
        assert _run_install(["monitoring"], env=env).returncode == 0
        assert "192.0.2.21:9100" in (prom_dir / "targets" / "pve_nodes.json").read_text(
            encoding="utf-8"
        )

    def test_check_stage_verifies_backup_dir_only_and_discord_state(
        self, tmp_path: Path
    ):
        sudo_shim = _write_sudo_shim(tmp_path)
        env = _base_env(tmp_path, extra={"SUDO": str(sudo_shim)})
        etc_dir = Path(env["MLGATE_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATE_ENV=prod\nDISCORD_TOKEN=pending-discord-setup\n",
            encoding="utf-8",
        )

        nas_dir = Path(env["NAS_ADMIN_DIR"])
        (nas_dir / "backup" / "ml-gate").mkdir(parents=True, exist_ok=True)
        _write_fake_bin(
            tmp_path / "fake-bin", "mountpoint", "#!/usr/bin/env bash\nexit 0\n"
        )

        opt_dir = Path(env["MLGATE_OPT_DIR"])
        _setup_fake_venv_python(opt_dir)
        ctl_log = tmp_path / "check-ctl.log"
        fake_ctl = opt_dir / ".venv" / "bin" / "mlgatectl"
        fake_ctl.write_text(
            "#!/usr/bin/env bash\n"
            f'printf \'TOK=%s|ARGS=%s\\n\' "${{DISCORD_TOKEN:-}}" "$*" >> {str(ctl_log)!r}\n'
            'if [[ "$*" == *"backup --json"* ]]; then\n'
            '    echo \'{"ok": true, "result": {"local_ok": true, "remote_ok": true}}\'\n'
            "fi\n",
            encoding="utf-8",
        )
        fake_ctl.chmod(0o755)

        res = _run_install(["check"], env=env)
        assert res.returncode == 0
        assert "Discord status: PENDING" in res.stdout
        assert "just gate-monitoring" in res.stdout
        assert "just gate-enable" in res.stdout
        calls = ctl_log.read_text(encoding="utf-8").splitlines()
        assert calls == [
            "TOK=pending-discord-setup|ARGS=--env prod check-config",
            "TOK=pending-discord-setup|ARGS=--env prod check-tailscale",
            "TOK=pending-discord-setup|ARGS=--env prod backup --json",
        ]

    def test_services_refuses_pending_and_enables_with_real_token(self, tmp_path: Path):
        env = _base_env(tmp_path)
        assert _run_install(["env"], env=env).returncode == 0

        refused = _run_install(["services"], env=env)
        assert refused.returncode != 0
        assert "pending-discord-setup" in refused.stderr
        unit_file = Path(env["SYSTEMD_UNIT_DIR"]) / "ml-gate.service"
        assert not unit_file.exists()

        etc_dir = Path(env["MLGATE_ETC_DIR"])
        (etc_dir / "env").write_text(
            "ML_GATE_ENV=prod\nDISCORD_TOKEN=real-test-token-value\n",
            encoding="utf-8",
        )
        systemctl_log = tmp_path / "systemctl.log"
        _write_fake_bin(
            tmp_path / "fake-bin",
            "systemctl",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(systemctl_log)!r}\nexit 0\n",
        )

        res = _run_install(["services"], env=env)
        assert res.returncode == 0
        assert unit_file.is_file()
        unit_text = unit_file.read_text(encoding="utf-8")
        assert f"ExecStart={env['MLGATE_OPT_DIR']}/.venv/bin/ml-gate" in unit_text
        assert "Environment=ML_GATE_ENV=prod" in unit_text

        calls = systemctl_log.read_text(encoding="utf-8").splitlines()
        assert "daemon-reload" in calls
        assert "enable --now ml-gate.service" in calls
        assert "restart ml-gate.service" in calls
        assert "is-active --quiet ml-gate.service" in calls

    def test_discord_profile_switch_updates_symlink_alertmanager_db_and_services(
        self, tmp_path: Path
    ):
        env = _base_env(tmp_path)
        etc_dir = Path(env["MLGATE_ETC_DIR"])
        var_dir = Path(env["MLGATE_VAR_DIR"])
        prom_dir = Path(env["PROMETHEUS_ETC_DIR"])
        unit_dir = Path(env["SYSTEMD_UNIT_DIR"])
        opt_dir = Path(env["MLGATE_OPT_DIR"])

        assert _run_install(["env"], env=env).returncode == 0
        systemctl_log = tmp_path / "systemctl.log"
        _write_fake_bin(
            tmp_path / "fake-bin",
            "systemctl",
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(systemctl_log)!r}\nexit 0\n",
        )

        # Initial status before selecting any profile
        st_none = _run_install(["discord", "status"], env=env)
        assert st_none.returncode == 0
        assert "none" in st_none.stdout.lower()

        # Unknown profile rejected
        bad_prof = _run_install(["discord", "staging"], env=env)
        assert bad_prof.returncode != 0

        # Pending token in discord.dev.env rejected without creating symlink
        refused = _run_install(["discord", "dev"], env=env)
        assert refused.returncode != 0
        assert "pending-discord-setup" in refused.stderr
        assert not (etc_dir / "discord.env").exists()

        # Populate dev and prod profiles with distinct tokens, roles, and webhooks
        (etc_dir / "discord.dev.env").write_text(
            "DISCORD_TOKEN=dev-bot-token\n"
            "MLGATE_DISCORD__GUILD_ID=111111\n"
            "MLGATE_DISCORD__ROLE_ADMIN=111999\n"
            "DISCORD_ALERT_WEBHOOK_URL=https://discord.invalid/api/webhooks/111/dev\n",
            encoding="utf-8",
        )
        (etc_dir / "discord.prod.env").write_text(
            "DISCORD_TOKEN=prod-bot-token\n"
            "MLGATE_DISCORD__GUILD_ID=222222\n"
            "MLGATE_DISCORD__ROLE_ADMIN=222999\n"
            "DISCORD_ALERT_WEBHOOK_URL=https://discord.invalid/api/webhooks/222/prod\n",
            encoding="utf-8",
        )

        # Select dev before monitoring/services are installed -> succeeds cleanly
        sw_dev_pre = _run_install(["discord", "dev"], env=env)
        assert sw_dev_pre.returncode == 0
        active_link = etc_dir / "discord.env"
        assert active_link.is_symlink()
        assert os.readlink(active_link) == "discord.dev.env"

        # Install monitoring & services; verify dev profile is picked up via discord.env
        assert _run_install(["monitoring"], env=env).returncode == 0
        assert _run_install(["services"], env=env).returncode == 0
        assert (unit_dir / "ml-gate.service").is_file()
        am_dev = yaml.safe_load((prom_dir / "alertmanager.yml").read_text("utf-8"))
        dev_receivers = {r["name"]: r for r in am_dev["receivers"]}
        assert (
            dev_receivers["discord-alerts"]["discord_configs"][0]["webhook_url"]
            == "https://discord.invalid/api/webhooks/111/dev"
        )
        assert (
            "<@&111999>"
            in dev_receivers["discord-alerts-admin"]["discord_configs"][0]["message"]
        )

        # Seed SQLite registry.db with a status_messages row and a users row
        var_dir.mkdir(parents=True, exist_ok=True)
        db_path = var_dir / "registry.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "CREATE TABLE status_messages (channel_id TEXT, page_index INTEGER, message_id TEXT)"
            )
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
            conn.execute(
                "INSERT INTO status_messages VALUES ('channel:status', 0, 'dev-msg-1')"
            )
            conn.execute("INSERT INTO users VALUES (1, 'alice')")
            conn.commit()

        systemctl_log.write_text("", encoding="utf-8")

        # Hot-switch from dev -> prod
        sw_prod = _run_install(["discord", "prod"], env=env)
        assert sw_prod.returncode == 0
        assert os.readlink(active_link) == "discord.prod.env"

        st_prod = _run_install(["discord"], env=env)
        assert st_prod.returncode == 0
        assert "prod" in st_prod.stdout

        # status_messages cleared for immediate repost, users table preserved
        with sqlite3.connect(db_path) as conn:
            rem_msgs = conn.execute("SELECT COUNT(*) FROM status_messages").fetchone()
            rem_users = conn.execute("SELECT username FROM users").fetchall()
        assert rem_msgs == (0,)
        assert rem_users == [("alice",)]

        # Alertmanager webhook & admin role updated to prod and both services restarted
        am_prod = yaml.safe_load((prom_dir / "alertmanager.yml").read_text("utf-8"))
        prod_receivers = {r["name"]: r for r in am_prod["receivers"]}
        assert (
            prod_receivers["discord-alerts"]["discord_configs"][0]["webhook_url"]
            == "https://discord.invalid/api/webhooks/222/prod"
        )
        assert (
            "<@&222999>"
            in prod_receivers["discord-alerts-admin"]["discord_configs"][0]["message"]
        )
        prod_calls = systemctl_log.read_text(encoding="utf-8").splitlines()
        assert "restart prometheus-alertmanager" in prod_calls
        assert "restart ml-gate.service" in prod_calls

        # Verify `check` stage under SUDO env-reset receives prod-bot-token from discord.env
        nas_dir = Path(env["NAS_ADMIN_DIR"])
        (nas_dir / "backup" / "ml-gate").mkdir(parents=True, exist_ok=True)
        _write_fake_bin(
            tmp_path / "fake-bin", "mountpoint", "#!/usr/bin/env bash\nexit 0\n"
        )
        _setup_fake_venv_python(opt_dir)
        ctl_log = tmp_path / "check-ctl.log"
        fake_ctl = opt_dir / ".venv" / "bin" / "mlgatectl"
        fake_ctl.write_text(
            "#!/usr/bin/env bash\n"
            f'printf \'TOK=%s|GUILD=%s\\n\' "${{DISCORD_TOKEN:-}}" "${{MLGATE_DISCORD__GUILD_ID:-}}" >> {str(ctl_log)!r}\n'
            'if [[ "$*" == *"backup --json"* ]]; then\n'
            '    echo \'{"ok": true, "result": {"local_ok": true, "remote_ok": true}}\'\n'
            "fi\n",
            encoding="utf-8",
        )
        fake_ctl.chmod(0o755)

        sudo_shim = _write_sudo_shim(tmp_path)
        sudo_env = _base_env(tmp_path, extra={"SUDO": str(sudo_shim)})
        chk = _run_install(["check"], env=sudo_env)
        assert chk.returncode == 0
        assert "Discord status: READY" in chk.stdout
        assert "TOK=prod-bot-token|GUILD=222222" in ctl_log.read_text("utf-8")


class TestProvisionTemplates:
    def test_prometheus_template_matches_v2_jobs_and_targets(self):
        raw = (TEMPLATES_DIR / "prometheus.yml.j2").read_text(encoding="utf-8")
        rendered = re.sub(
            r"\{\{\s*[a-zA-Z0-9_]+\s*\|\s*default\('([^']*)'\)\s*\}\}",
            r"\1",
            raw,
        )
        rendered = re.sub(r"\{%.*?%\}", "", rendered)
        parsed = yaml.safe_load(rendered)

        jobs = {j["job_name"]: j for j in parsed["scrape_configs"]}
        assert set(jobs) == {"pve_node", "ml_vm", "ml-gate"}
        assert jobs["pve_node"]["file_sd_configs"][0]["files"] == [
            "/etc/prometheus/targets/pve_nodes.json"
        ]
        assert jobs["ml_vm"]["file_sd_configs"][0]["files"] == [
            "/etc/prometheus/targets/ml_vms.json"
        ]
        assert jobs["ml-gate"]["static_configs"][0]["targets"] == ["127.0.0.1:9100"]
        assert jobs["ml-gate"]["static_configs"][0]["labels"] == {"node": "ml-gate"}

    def test_alertmanager_template_routes_nodedown_with_v2_role_var(self):
        raw = (TEMPLATES_DIR / "alertmanager.yml.j2").read_text(encoding="utf-8")
        assert 'alertname="NodeDown"' in raw
        assert "[CRITICAL]" in raw
        assert "[RESOLVED]" in raw
        assert "NodeDown" in raw
        assert "MLGATE_DISCORD__ROLE_ADMIN" in raw

    def test_zero_legacy_v1_strings_in_install_sh_and_templates(self):
        files = [INSTALL_SH, *sorted(TEMPLATES_DIR.rglob("*"))]
        for path in files:
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8")
            for legacy in LEGACY_PATTERNS:
                assert legacy not in content, (
                    f"Legacy v1 string {legacy!r} found in {path}"
                )

    def test_prometheus_ml_gate_job_honors_textfile_node_labels(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = _run_install(["render", "prometheus"], env=env)
        assert res.returncode == 0
        rendered_cfg = yaml.safe_load(res.stdout)
        rendered_jobs = {j["job_name"]: j for j in rendered_cfg["scrape_configs"]}
        assert rendered_jobs["ml-gate"].get("honor_labels") is True

        raw_tpl = (TEMPLATES_DIR / "prometheus.yml.j2").read_text(encoding="utf-8")
        tpl_yaml = re.sub(
            r"\{\{\s*[a-zA-Z0-9_]+\s*\|\s*default\('([^']*)'\)\s*\}\}",
            r"\1",
            raw_tpl,
        )
        tpl_yaml = re.sub(r"\{%.*?%\}", "", tpl_yaml)
        tpl_cfg = yaml.safe_load(tpl_yaml)
        tpl_jobs = {j["job_name"]: j for j in tpl_cfg["scrape_configs"]}
        assert tpl_jobs["ml-gate"].get("honor_labels") is True
