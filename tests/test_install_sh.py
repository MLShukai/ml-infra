"""Substantive unit tests for local logic in ``./install.sh`` (no fake OS binaries)."""

import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"


def _base_env(tmp_path: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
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
        "UV_INSTALL_DIR": str(tmp_path / "usr" / "local" / "bin"),
    }
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    if extra:
        env.update(extra)
    return env


def _run_install(
    args: list[str], *, env: dict[str, str]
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


class TestInstallScript:
    def test_bash_syntax_executable_and_unknown_stage_rejected(self, tmp_path: Path):
        syntax = subprocess.run(
            ["bash", "-n", str(INSTALL_SH)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr
        assert stat.S_IMODE(INSTALL_SH.stat().st_mode) & stat.S_IXUSR

        res = _run_install(["no-such-stage"], env=_base_env(tmp_path))
        assert res.returncode != 0
        assert "Unknown stage" in res.stderr

    def test_render_alertmanager_produces_valid_yaml_with_and_without_webhook(
        self, tmp_path: Path
    ):
        # Without webhook: valid YAML with no discord_configs
        no_wh = _run_install(["render", "alertmanager"], env=_base_env(tmp_path))
        assert no_wh.returncode == 0
        parsed_none = yaml.safe_load(no_wh.stdout)
        assert all("discord_configs" not in r for r in parsed_none["receivers"])

        # With webhook + admin role loaded from env file containing shell metacharacters
        # (verifies literal KEY=VALUE parsing without shell expansion / command injection)
        etc_dir = tmp_path / "etc" / "ml-gate"
        etc_dir.mkdir(parents=True, exist_ok=True)
        marker = tmp_path / "should-not-exist"
        webhook = "https://discord.invalid/api/webhooks/123/abc"
        role_id = "987654321098765432"
        (etc_dir / "env").write_text(
            f"RESTIC_PASSWORD=p@ss$word&semi;$(touch {marker})\n"
            f"DISCORD_ALERT_WEBHOOK_URL={webhook}\n"
            f"MLGATE_DISCORD__ROLE_ADMIN={role_id}\n",
            encoding="utf-8",
        )

        with_wh = _run_install(["render", "alertmanager"], env=_base_env(tmp_path))
        assert with_wh.returncode == 0
        assert not marker.exists()

        parsed_wh = yaml.safe_load(with_wh.stdout)
        receivers = {r["name"]: r for r in parsed_wh["receivers"]}
        assert (
            receivers["discord-alerts"]["discord_configs"][0]["webhook_url"] == webhook
        )
        admin_cfg = receivers["discord-alerts-admin"]["discord_configs"][0]
        assert admin_cfg["webhook_url"] == webhook
        assert f"<@&{role_id}>" in admin_cfg["message"]

    def test_keys_and_env_stages_enforce_0600_and_never_overwrite_existing(
        self, tmp_path: Path
    ):
        env = _base_env(tmp_path)
        ssh_dir = Path(env["MLGATE_ETC_DIR"]) / "ssh"

        assert _run_install(["keys"], env=env).returncode == 0
        assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
        control_key = ssh_dir / "id_ed25519"
        backup_key = ssh_dir / "backup_sftp_ed25519"
        assert stat.S_IMODE(control_key.stat().st_mode) == 0o600
        assert stat.S_IMODE(backup_key.stat().st_mode) == 0o600

        orig_control = control_key.read_bytes()
        orig_backup = backup_key.read_bytes()
        assert _run_install(["keys"], env=env).returncode == 0
        assert control_key.read_bytes() == orig_control
        assert backup_key.read_bytes() == orig_backup

        env_file = Path(env["MLGATE_ETC_DIR"]) / "env"
        dev_profile = Path(env["MLGATE_ETC_DIR"]) / "discord.dev.env"
        prod_profile = Path(env["MLGATE_ETC_DIR"]) / "discord.prod.env"
        assert _run_install(["env"], env=env).returncode == 0
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(dev_profile.stat().st_mode) == 0o600
        assert stat.S_IMODE(prod_profile.stat().st_mode) == 0o600

        custom = "ML_GATE_ENV=prod\nDISCORD_TOKEN=custom-token\n"
        env_file.write_text(custom, encoding="utf-8")
        assert _run_install(["env"], env=env).returncode == 0
        assert env_file.read_text(encoding="utf-8") == custom

    def test_discord_profile_switch_validates_token_updates_symlink_and_clears_status_cache(
        self, tmp_path: Path
    ):
        env = _base_env(tmp_path)
        etc_dir = Path(env["MLGATE_ETC_DIR"])
        var_dir = Path(env["MLGATE_VAR_DIR"])

        assert _run_install(["env"], env=env).returncode == 0

        # Unknown profile and pending-discord-setup token must be refused
        assert _run_install(["discord", "staging"], env=env).returncode != 0
        refused = _run_install(["discord", "dev"], env=env)
        assert refused.returncode != 0
        assert "pending-discord-setup" in refused.stderr
        assert not (etc_dir / "discord.env").exists()

        (etc_dir / "discord.dev.env").write_text(
            "DISCORD_TOKEN=dev-bot-token\n", encoding="utf-8"
        )
        (etc_dir / "discord.prod.env").write_text(
            "DISCORD_TOKEN=prod-bot-token\n", encoding="utf-8"
        )

        # Seed real SQLite registry.db with both status_messages and users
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

        assert _run_install(["discord", "dev"], env=env).returncode == 0
        active_link = etc_dir / "discord.env"
        assert active_link.is_symlink()
        assert os.readlink(active_link) == "discord.dev.env"

        # Switching to prod updates symlink atomically, clears only status_messages, keeps users
        assert _run_install(["discord", "prod"], env=env).returncode == 0
        assert os.readlink(active_link) == "discord.prod.env"
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM status_messages").fetchone() == (
                0,
            )
            assert conn.execute("SELECT username FROM users").fetchall() == [("alice",)]

        st = _run_install(["discord", "status"], env=env)
        assert st.returncode == 0
        assert "prod" in st.stdout
        assert "READY" in st.stdout

    def test_render_prometheus_dropin_and_alertmanager_default(self, tmp_path: Path):
        # /run/<subpath> produces RuntimeDirectory drop-in with preservation enabled
        res_run = _run_install(
            ["render", "prometheus-dropin"],
            env=_base_env(
                tmp_path, extra={"PROMETHEUS_TSDB_PATH": "/run/prometheus-tsdb"}
            ),
        )
        assert res_run.returncode == 0
        assert "[Service]" in res_run.stdout
        assert "RuntimeDirectory=prometheus-tsdb" in res_run.stdout
        assert "RuntimeDirectoryPreserve=yes" in res_run.stdout

        # Trailing slashes and nested /run paths are normalized
        res_nested = _run_install(
            ["render", "prometheus-dropin"],
            env=_base_env(
                tmp_path, extra={"PROMETHEUS_TSDB_PATH": "/run/prometheus/tsdb/"}
            ),
        )
        assert res_nested.returncode == 0
        assert "RuntimeDirectory=prometheus/tsdb" in res_nested.stdout

        # Non-/run paths, bare /run, unset, or traversal paths produce no drop-in
        for path_val in ("", "/var/lib/prometheus/metrics2", "/run", "/run/../tmp"):
            res_empty = _run_install(
                ["render", "prometheus-dropin"],
                env=_base_env(tmp_path, extra={"PROMETHEUS_TSDB_PATH": path_val}),
            )
            assert res_empty.returncode == 0
            assert res_empty.stdout.strip() == ""

        # Alertmanager default disables gossip cluster mesh for single-node boot reliability
        am_def = _run_install(
            ["render", "alertmanager-default"], env=_base_env(tmp_path)
        )
        assert am_def.returncode == 0
        assert am_def.stdout.strip() == 'ARGS="--cluster.listen-address="'

    def test_render_prometheus_default_sets_retention_size_and_optional_path(
        self, tmp_path: Path
    ):
        # Default (no PROMETHEUS_TSDB_PATH): uses Prometheus default path with 2d & 1GB retention
        res_default = _run_install(
            ["render", "prometheus-default"], env=_base_env(tmp_path)
        )
        assert res_default.returncode == 0
        assert (
            res_default.stdout.strip()
            == 'ARGS="--storage.tsdb.retention.time=2d --storage.tsdb.retention.size=1GB --web.enable-lifecycle"'
        )

        # Env file values are loaded when caller variables are unset
        etc_dir = tmp_path / "etc" / "ml-gate"
        etc_dir.mkdir(parents=True, exist_ok=True)
        (etc_dir / "env").write_text(
            "PROMETHEUS_TSDB_PATH=/mnt/ssd/prometheus\n"
            "PROMETHEUS_TSDB_RETENTION_SIZE=2GB\n",
            encoding="utf-8",
        )
        res_from_env_file = _run_install(
            ["render", "prometheus-default"], env=_base_env(tmp_path)
        )
        assert res_from_env_file.returncode == 0
        assert (
            res_from_env_file.stdout.strip()
            == 'ARGS="--storage.tsdb.path=/mnt/ssd/prometheus --storage.tsdb.retention.time=2d --storage.tsdb.retention.size=2GB --web.enable-lifecycle"'
        )

        # Explicit caller environment variables override /etc/ml-gate/env (including empty path)
        res_override = _run_install(
            ["render", "prometheus-default"],
            env=_base_env(
                tmp_path,
                extra={
                    "PROMETHEUS_TSDB_PATH": "",
                    "PROMETHEUS_TSDB_RETENTION_SIZE": "512MB",
                },
            ),
        )
        assert res_override.returncode == 0
        assert (
            res_override.stdout.strip()
            == 'ARGS="--storage.tsdb.retention.time=2d --storage.tsdb.retention.size=512MB --web.enable-lifecycle"'
        )
