"""Deterministic unit tests for ./install.sh control-plane setup script."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"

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
    "render",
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
        "MLGATES_ETC_DIR": str(tmp_path / "etc" / "ml-gates"),
        "MLGATES_OPT_DIR": str(tmp_path / "opt" / "ml-gates"),
        "MLGATES_VAR_DIR": str(tmp_path / "var" / "lib" / "ml-gates"),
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
        "unset RESTIC_PASSWORD DISCORD_TOKEN TS_OAUTH_CLIENT_ID TS_OAUTH_CLIENT_SECRET\n"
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
    def test_executable_and_help_lists_all_stages(self, tmp_path: Path):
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
        assert "ML_GATES_ENV=prod" in out
        assert "DISCORD_TOKEN=pending-discord-setup" in out
        assert "TS_OAUTH_CLIENT_ID=" in out
        assert "TS_OAUTH_CLIENT_SECRET=" in out
        assert "RESTIC_PASSWORD=" in out
        assert "# MLGATES_DISCORD__GUILD_ID=" in out
        assert "# MLGATES_DISCORD__ROLE_USER=" in out
        assert "# MLGATES_DISCORD__ROLE_ADMIN=" in out
        assert "# MLGATES_DISCORD__CHANNEL_STATUS=" in out
        assert "# MLGATES_DISCORD__CHANNEL_ACTIVITY=" in out
        assert "# MLGATES_DISCORD__CHANNEL_GENERAL=" in out
        assert "# MLGATES_DISCORD__CHANNEL_ADMIN=" in out
        assert "# MLGATES_DISCORD__CHANNEL_ALERTS=" in out
        assert "CHANNEL_COMMANDS" not in out
        assert "# MLGATES_DOCS__USER_GUIDE_URL=" in out
        assert "# DISCORD_ALERT_WEBHOOK_URL=" in out

    def test_render_unit_uses_seams(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = _run_install(["render", "unit"], env=env)
        assert res.returncode == 0
        out = res.stdout
        assert f"WorkingDirectory={env['MLGATES_ETC_DIR']}/ml-infra" in out
        assert (
            f"Environment=UV_PROJECT_ENVIRONMENT={env['MLGATES_OPT_DIR']}/.venv" in out
        )
        assert (
            f"Environment=UV_PYTHON_INSTALL_DIR={env['MLGATES_OPT_DIR']}/python" in out
        )
        assert f"Environment=PATH={env['UV_INSTALL_DIR']}:" in out
        assert f"EnvironmentFile={env['MLGATES_ETC_DIR']}/env" in out
        assert f"ExecStart={env['MLGATES_OPT_DIR']}/.venv/bin/ml-gates\n" in out

    def test_render_prometheus_valid_yaml(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = _run_install(["render", "prometheus"], env=env)
        assert res.returncode == 0
        parsed = yaml.safe_load(res.stdout)
        assert parsed["rule_files"] == [f"{env['PROMETHEUS_ETC_DIR']}/rules/*.yml"]
        scrape_jobs = {j["job_name"]: j for j in parsed["scrape_configs"]}
        assert scrape_jobs["node"]["file_sd_configs"][0]["files"] == [
            f"{env['PROMETHEUS_ETC_DIR']}/targets/mlgate.json"
        ]
        assert scrape_jobs["ml-gates"]["static_configs"][0]["targets"] == [
            "127.0.0.1:9100"
        ]

    def test_render_alertmanager_without_webhook_has_no_discord_configs(
        self, tmp_path: Path
    ):
        res = _run_install(["render", "alertmanager"], env=_base_env(tmp_path))
        assert res.returncode == 0
        assert "discord_configs" not in res.stdout
        parsed = yaml.safe_load(res.stdout)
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
                "MLGATES_DISCORD__ROLE_ADMIN": role_id,
            },
        )
        res = _run_install(["render", "alertmanager"], env=env)
        assert res.returncode == 0
        parsed = yaml.safe_load(res.stdout)
        receivers = {r["name"]: r for r in parsed["receivers"]}
        assert (
            receivers["discord-alerts"]["discord_configs"][0]["webhook_url"] == webhook
        )
        admin_cfg = receivers["discord-alerts-admin"]["discord_configs"][0]
        assert admin_cfg["webhook_url"] == webhook
        assert f"<@&{role_id}>" in admin_cfg["message"]

    def test_render_alertmanager_reads_unreadable_env_via_sudo(self, tmp_path: Path):
        webhook = "https://discord.invalid/api/webhooks/999/xyz"
        role_id = "112233445566778899"
        etc_dir = tmp_path / "etc" / "ml-gates"
        etc_dir.mkdir(parents=True, exist_ok=True)
        env_file = etc_dir / "env"
        env_file.write_text("placeholder\n", encoding="utf-8")
        env_file.chmod(0o000)

        shadow_env = tmp_path / "shadow.env"
        shadow_env.write_text(
            f"DISCORD_ALERT_WEBHOOK_URL={webhook}\n"
            f"MLGATES_DISCORD__ROLE_ADMIN={role_id}\n",
            encoding="utf-8",
        )
        sudo_shim = tmp_path / "fake-sudo-read"
        sudo_shim.write_text(
            "#!/usr/bin/env bash\n"
            f'if [[ "$1" == "cat" && "$2" == {str(env_file)!r} ]]; then\n'
            f"    cat {str(shadow_env)!r}\n"
            "    exit 0\n"
            "fi\n"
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
            assert (
                receivers["discord-alerts"]["discord_configs"][0]["webhook_url"]
                == webhook
            )
            assert (
                f"<@&{role_id}>"
                in receivers["discord-alerts-admin"]["discord_configs"][0]["message"]
            )
        finally:
            env_file.chmod(0o600)

    def test_python_stage_creates_symlink_and_safe_directory_idempotently(
        self, tmp_path: Path
    ):
        env = _base_env(tmp_path)
        uv_dir = Path(env["UV_INSTALL_DIR"])
        uv_log = tmp_path / "uv.log"
        _write_fake_bin(
            uv_dir,
            "uv",
            f"#!/usr/bin/env bash\n"
            f'printf \'CMD=%s|PY=%s|ENV=%s\\n\' "$*" "${{UV_PYTHON_INSTALL_DIR:-}}" "${{UV_PROJECT_ENVIRONMENT:-}}" >> {str(uv_log)!r}\n'
            'if [[ "$1" == "venv" ]]; then\n'
            '    mkdir -p "$2/bin"\n'
            '    printf "#!/usr/bin/env bash\\nexit 0\\n" > "$2/bin/python"\n'
            '    chmod 0755 "$2/bin/python"\n'
            "fi\n",
        )

        first = _run_install(["python"], env=env)
        assert first.returncode == 0
        repo_link = Path(env["MLGATES_ETC_DIR"]) / "ml-infra"
        assert repo_link.is_symlink()
        assert repo_link.resolve() == REPO_ROOT.resolve()
        assert (Path(env["MLGATES_OPT_DIR"]) / "python").is_dir()

        uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
        assert any(f"PY={env['MLGATES_OPT_DIR']}/python" in c for c in uv_calls)
        assert any(f"ENV={env['MLGATES_OPT_DIR']}/.venv" in c for c in uv_calls)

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

    def test_python_stage_preserves_existing_real_directory(self, tmp_path: Path):
        env = _base_env(tmp_path)
        uv_dir = Path(env["UV_INSTALL_DIR"])
        _write_fake_bin(
            uv_dir,
            "uv",
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "venv" ]]; then\n'
            '    mkdir -p "$2/bin"\n'
            '    printf "#!/usr/bin/env bash\\nexit 0\\n" > "$2/bin/python"\n'
            '    chmod 0755 "$2/bin/python"\n'
            "fi\n",
        )
        real_repo = Path(env["MLGATES_ETC_DIR"]) / "ml-infra"
        real_repo.mkdir(parents=True, exist_ok=True)
        marker = real_repo / "keep.txt"
        marker.write_text("keep", encoding="utf-8")

        res = _run_install(["python"], env=env)
        assert res.returncode == 0
        assert real_repo.is_dir() and not real_repo.is_symlink()
        assert marker.read_text(encoding="utf-8") == "keep"
        assert "existing directory" in res.stderr

    def test_keys_stage_is_idempotent(self, tmp_path: Path):
        env = _base_env(tmp_path)
        ssh_dir = Path(env["MLGATES_ETC_DIR"]) / "ssh"

        first = _run_install(["keys"], env=env)
        assert first.returncode == 0
        assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700

        control_key = ssh_dir / "id_ed25519"
        backup_key = ssh_dir / "backup_sftp_ed25519"
        assert control_key.is_file()
        assert (ssh_dir / "id_ed25519.pub").is_file()
        assert backup_key.is_file()
        assert (ssh_dir / "backup_sftp_ed25519.pub").is_file()
        assert stat.S_IMODE(control_key.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup_key.stat().st_mode) == 0o600
        assert "RESTIC_PASSWORD" in first.stdout

        original_control = control_key.read_bytes()
        original_backup = backup_key.read_bytes()

        second = _run_install(["keys"], env=env)
        assert second.returncode == 0
        assert control_key.read_bytes() == original_control
        assert backup_key.read_bytes() == original_backup

    def test_env_stage_is_idempotent_and_preserves_edits(self, tmp_path: Path):
        env = _base_env(tmp_path)
        env_file = Path(env["MLGATES_ETC_DIR"]) / "env"

        first = _run_install(["env"], env=env)
        assert first.returncode == 0
        assert env_file.is_file()
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        assert "DISCORD_TOKEN=pending-discord-setup" in env_file.read_text(
            encoding="utf-8"
        )

        custom_content = "ML_GATES_ENV=prod\nDISCORD_TOKEN=custom-edited-token\n"
        env_file.write_text(custom_content, encoding="utf-8")

        second = _run_install(["env"], env=env)
        assert second.returncode == 0
        assert env_file.read_text(encoding="utf-8") == custom_content

    def test_backup_init_with_sftp_only_and_special_chars(self, tmp_path: Path):
        sudo_shim = _write_sudo_shim(tmp_path)
        special_pw = "p@ss$word&semi;cmd$(id)`tick` (a b)"
        local_repo = tmp_path / "nas-admin" / "backup" / "ml-gates"
        remote_repo = "sftp://backup@192.0.2.50:2222/srv/restic-remote"
        env = _base_env(
            tmp_path,
            extra={
                "SUDO": str(sudo_shim),
                "MLGATES_BACKUP__LOCAL_REPO": str(local_repo),
                "MLGATES_BACKUP__REMOTE_REPO": remote_repo,
            },
        )
        etc_dir = Path(env["MLGATES_ETC_DIR"])
        ssh_dir = etc_dir / "ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        backup_key = ssh_dir / "backup_sftp_ed25519"
        backup_key.write_text("fake-key\n", encoding="utf-8")
        (ssh_dir / "backup_sftp_ed25519.pub").write_text(
            "ssh-ed25519 AAAA fake\n", encoding="utf-8"
        )
        (etc_dir / "env").write_text(
            "ML_GATES_ENV=prod\n"
            "DISCORD_TOKEN=pending-discord-setup\n"
            f"RESTIC_PASSWORD={special_pw}\n"
            f"MLGATES_BACKUP__LOCAL_REPO={local_repo}\n"
            f"MLGATES_BACKUP__REMOTE_REPO={remote_repo}\n"
            f"MLGATES_SSH__BACKUP_SFTP_KEY_PATH={backup_key}\n",
            encoding="utf-8",
        )

        opt_dir = Path(env["MLGATES_OPT_DIR"])
        _setup_fake_venv_python(opt_dir)
        fake_bin = tmp_path / "fake-bin"

        # Fail loudly if shell ssh is invoked instead of sftp batch mode.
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

        # Re-run must be idempotent and not call restic init again.
        restic_log.write_text("", encoding="utf-8")
        second = _run_install(["backup-init"], env=env)
        assert second.returncode == 0
        assert " init" not in restic_log.read_text(encoding="utf-8")

    def test_check_stage_runs_all_checks_with_env(self, tmp_path: Path):
        sudo_shim = _write_sudo_shim(tmp_path)
        env = _base_env(tmp_path, extra={"SUDO": str(sudo_shim)})
        etc_dir = Path(env["MLGATES_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATES_ENV=prod\nDISCORD_TOKEN=pending-discord-setup\n",
            encoding="utf-8",
        )

        nas_dir = Path(env["NAS_ADMIN_DIR"])
        for sub in ("users", "datasets", "backup/ml-gates"):
            (nas_dir / sub).mkdir(parents=True, exist_ok=True)
        _write_fake_bin(
            tmp_path / "fake-bin", "mountpoint", "#!/usr/bin/env bash\nexit 0\n"
        )

        opt_dir = Path(env["MLGATES_OPT_DIR"])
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
        calls = ctl_log.read_text(encoding="utf-8").splitlines()
        assert calls == [
            "TOK=pending-discord-setup|ARGS=--env prod check-config",
            "TOK=pending-discord-setup|ARGS=--env prod check-tailscale",
            "TOK=pending-discord-setup|ARGS=--env prod backup --json",
        ]

    def test_services_refuses_pending_discord_token(self, tmp_path: Path):
        env = _base_env(tmp_path)
        assert _run_install(["env"], env=env).returncode == 0

        res = _run_install(["services"], env=env)
        assert res.returncode != 0
        assert "pending-discord-setup" in res.stderr
        unit_file = Path(env["SYSTEMD_UNIT_DIR"]) / "ml-gates.service"
        assert not unit_file.exists()

    def test_services_writes_unit_and_enables_when_token_set(self, tmp_path: Path):
        env = _base_env(tmp_path)
        etc_dir = Path(env["MLGATES_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATES_ENV=prod\nDISCORD_TOKEN=real-test-token-value\n",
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
        unit_file = Path(env["SYSTEMD_UNIT_DIR"]) / "ml-gates.service"
        assert unit_file.is_file()
        calls = systemctl_log.read_text(encoding="utf-8").splitlines()
        assert "daemon-reload" in calls
        assert "enable --now ml-gates.service" in calls
        assert "is-active --quiet ml-gates.service" in calls

    def test_monitoring_stage_writes_configs_and_restarts_services(
        self, tmp_path: Path
    ):
        env = _base_env(tmp_path)
        etc_dir = Path(env["MLGATES_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATES_ENV=prod\nDISCORD_TOKEN=pending-discord-setup\n",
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
        assert (prom_dir / "targets" / "mlgate.json").read_text(
            encoding="utf-8"
        ).strip() == "[]"
        assert (prom_dir / "rules" / "mlgate.rules.yml").is_file()
        assert (prom_dir / "prometheus.yml").is_file()
        am_cfg = yaml.safe_load((prom_dir / "alertmanager.yml").read_text("utf-8"))
        assert "discord_configs" not in str(am_cfg)
        assert "--web.enable-lifecycle" in (default_dir / "prometheus").read_text(
            encoding="utf-8"
        )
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

    def test_preflight_rejects_non_trixie(self, tmp_path: Path):
        env = _base_env(tmp_path)
        Path(env["OS_RELEASE_PATH"]).write_text(
            "VERSION_CODENAME=bookworm\n", encoding="utf-8"
        )
        res = _run_install(["preflight"], env=env)
        assert res.returncode != 0
        assert "trixie" in res.stderr

    def test_nas_updates_fstab_idempotently_and_verifies_no_root_squash(
        self, tmp_path: Path
    ):
        env = _base_env(
            tmp_path,
            extra={"MLGATES_PATHS__NAS_EXPORT": "192.0.2.10:/exports/nas"},
        )
        fstab = Path(env["FSTAB_PATH"])
        fstab.parent.mkdir(parents=True, exist_ok=True)
        fstab.write_text(
            f"10.0.0.1:/old {env['NAS_ADMIN_DIR']} nfs vers=3 0 0\n"
            "UUID=1111 / ext4 defaults 0 1\n",
            encoding="utf-8",
        )
        fake_bin = tmp_path / "fake-bin"
        for tool in ("showmount", "systemctl", "mountpoint", "mount", "groupadd"):
            _write_fake_bin(fake_bin, tool, "#!/usr/bin/env bash\nexit 0\n")
        _write_fake_bin(fake_bin, "stat", "#!/usr/bin/env bash\necho 0\n")

        first = _run_install(["nas"], env=env)
        assert first.returncode == 0
        lines = fstab.read_text(encoding="utf-8").splitlines()
        nas_lines = [line for line in lines if env["NAS_ADMIN_DIR"] in line]
        assert len(nas_lines) == 1
        assert (
            nas_lines[0]
            == f"192.0.2.10:/exports/nas {env['NAS_ADMIN_DIR']} nfs vers=3,hard,_netdev,nofail,x-systemd.automount 0 0"
        )
        assert "UUID=1111 / ext4 defaults 0 1" in lines
        assert (Path(env["NAS_ADMIN_DIR"]) / "users").is_dir()
        assert (Path(env["NAS_ADMIN_DIR"]) / "datasets").is_dir()
        assert (Path(env["NAS_ADMIN_DIR"]) / "backup" / "ml-gates").is_dir()

        second = _run_install(["nas"], env=env)
        assert second.returncode == 0
        assert fstab.read_text(encoding="utf-8").splitlines() == lines

    def test_nas_fails_when_root_squashed(self, tmp_path: Path):
        env = _base_env(tmp_path)
        fake_bin = tmp_path / "fake-bin"
        for tool in ("showmount", "systemctl", "mountpoint", "mount"):
            _write_fake_bin(fake_bin, tool, "#!/usr/bin/env bash\nexit 0\n")
        _write_fake_bin(fake_bin, "stat", "#!/usr/bin/env bash\necho 65534\n")

        res = _run_install(["nas"], env=env)
        assert res.returncode != 0
        assert "no_root_squash" in res.stderr
        assert not (Path(env["NAS_ADMIN_DIR"]) / ".root_squash_check").exists()

    def test_just_ctl_loads_env_literally_and_preserves_quoting(self, tmp_path: Path):
        sudo_shim = _write_sudo_shim(tmp_path)
        special_pw = "p@ss$word&semi;cmd$(id)`tick` (a b)"
        env = _base_env(tmp_path, extra={"SUDO": str(sudo_shim)})
        etc_dir = Path(env["MLGATES_ETC_DIR"])
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "ML_GATES_ENV=prod\n"
            "DISCORD_TOKEN=secret-from-env\n"
            f"RESTIC_PASSWORD={special_pw}\n",
            encoding="utf-8",
        )
        venv_bin = Path(env["MLGATES_OPT_DIR"]) / ".venv" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        out_file = tmp_path / "ctl-args.json"
        fake_ctl = venv_bin / "mlgatectl"
        fake_ctl.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(out_file)!r}, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'token': os.environ.get('DISCORD_TOKEN'), 'env': os.environ.get('ML_GATES_ENV'), 'pw': os.environ.get('RESTIC_PASSWORD'), 'args': sys.argv[1:]}, fh)\n",
            encoding="utf-8",
        )
        fake_ctl.chmod(0o755)

        res = subprocess.run(
            [
                "just",
                "--dotenv-path",
                "/dev/null",
                "ctl",
                "machine",
                "onboard",
                "ml 1",
                "--note",
                "a b",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert res.returncode == 0
        recorded = json.loads(out_file.read_text(encoding="utf-8"))
        assert recorded == {
            "token": "secret-from-env",
            "env": "prod",
            "pw": special_pw,
            "args": ["machine", "onboard", "ml 1", "--note", "a b"],
        }

    def test_just_ctl_errors_cleanly_when_venv_missing(self, tmp_path: Path):
        env = _base_env(tmp_path)
        res = subprocess.run(
            ["just", "--dotenv-path", "/dev/null", "ctl", "check-config"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert res.returncode != 0
        assert "./install.sh python" in res.stderr
