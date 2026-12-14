"""End-to-end CLI contract and idempotency tests for ``agent/cli.py``."""

import io
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent.cli import main as cli_main
from agent.state import Holder, State, StateStore
from agent.system import CommandResult
from tests.agent.conftest import FakeCommandRunner


def _run_cli(
    tmp_path: Path,
    runner: FakeCommandRunner,
    argv: list[str],
    *,
    now: datetime,
    stdin_text: str = "",
    proc_root: Path | None = None,
    boot_id_path: Path | None = None,
    reboot_required_path: Path | None = None,
    nas_path: Path | None = None,
    gdm_conf_path: Path | None = None,
    apt_lists_dir: Path | None = None,
    home_root: Path | None = None,
) -> tuple[int, dict[str, object]]:
    root = tmp_path / "etc"
    var_dir = tmp_path / "var"
    prom_path = tmp_path / "prom" / "mlgate.prom"
    out = io.StringIO()
    code = cli_main(
        [
            "--root",
            str(root),
            "--var-dir",
            str(var_dir),
            "--prom-path",
            str(prom_path),
            *argv,
        ],
        runner=runner,
        now=now,
        stdin=io.StringIO(stdin_text),
        stdout=out,
        proc_root=proc_root or (tmp_path / "proc"),
        boot_id_path=boot_id_path or (tmp_path / "boot_id"),
        reboot_required_path=reboot_required_path or (tmp_path / "reboot-required"),
        nas_path=nas_path or (tmp_path / "nas"),
        gdm_conf_path=gdm_conf_path or (tmp_path / "gdm3" / "custom.conf"),
        apt_lists_dir=apt_lists_dir or (tmp_path / "apt-lists"),
        home_root=home_root or (tmp_path / "home"),
    )
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1, f"Expected single-line JSON output, got: {out.getvalue()!r}"
    return code, cast(dict[str, object], json.loads(lines[0]))


class TestCliAccountsAndConfig:
    def test_account_create_is_idempotent_and_respects_amd_flag(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        def on_useradd(
            args: tuple[str, ...] | list[str], _in: str | None
        ) -> CommandResult:
            # Record created user for subsequent idempotent invocation.
            fake_runner.add_user("alice", 20001)
            return CommandResult(returncode=0)

        fake_runner.when(["useradd"], lambda a, i: on_useradd(list(a), i))

        code1, res1 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "alice", "20001", "--amd"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice@laptop\n",
        )
        assert code1 == 0
        assert res1 == {"ok": True, "user": "alice", "uid": 20001, "created": True}
        useradd_call = next(c for c in fake_runner.calls if c.args[0] == "useradd")
        assert "mlusers,docker,systemd-journal,render,video" in useradd_call.args

        # Second invocation is idempotent.
        code2, res2 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "alice", "20001", "--amd"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice@laptop\n",
        )
        assert code2 == 0
        assert res2 == {"ok": True, "user": "alice", "uid": 20001, "created": False}

        # accounts lists mlusers.
        code3, res3 = _run_cli(tmp_path, fake_runner, ["accounts"], now=fixed_now)
        assert code3 == 0
        assert res3 == {"ok": True, "accounts": [{"user": "alice", "uid": 20001}]}

    def test_keys_admins_enable_disable_purge_and_config_set(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        fake_runner.add_user("alice", 20001)

        code, cfg_res = _run_cli(
            tmp_path,
            fake_runner,
            ["config-set"],
            now=fixed_now,
            stdin_text=json.dumps(
                {
                    "notify_expiring_before_s": 1800,
                    "kill_term_grace_s": 5,
                    "gpu": "nvidia",
                    "remote_desktop": True,
                }
            ),
        )
        assert code == 0 and cfg_res == {"ok": True}

        code, adm_res = _run_cli(
            tmp_path,
            fake_runner,
            ["admins-set"],
            now=fixed_now,
            stdin_text="gop\n",
        )
        assert code == 0 and adm_res == {"ok": True, "count": 1}

        code, key_res = _run_cli(
            tmp_path,
            fake_runner,
            ["keys-set", "alice"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice1\nssh-ed25519 BBBB alice2\n",
        )
        assert code == 0 and key_res == {"ok": True, "user": "alice", "count": 2}

        # Acquire as alice, then disable -> stops slice + non-keep containers, removes keys.
        code, req_res = _run_cli(
            tmp_path, fake_runner, ["request", "alice", "3600"], now=fixed_now
        )
        assert code == 0 and req_res["status"] == "acquired"

        code, dis_res = _run_cli(
            tmp_path, fake_runner, ["account-disable", "alice"], now=fixed_now
        )
        assert code == 0
        assert dis_res["ok"] is True
        assert dis_res["released"] is True
        assert not (tmp_path / "etc" / "keys" / "alice.pub").exists()
        assert any(
            c.args == ("systemctl", "stop", "user-20001.slice")
            for c in fake_runner.calls
        )

        # account-enable restores keys.
        code, en_res = _run_cli(
            tmp_path,
            fake_runner,
            ["account-enable", "alice"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice1\n",
        )
        assert code == 0 and en_res == {"ok": True, "user": "alice", "count": 1}

        # account-purge removes OS user and is idempotent when called twice.
        fake_runner.when(
            ["userdel"],
            lambda _a, _i: (fake_runner.remove_user("alice"), CommandResult(0))[1],
        )
        code, p1 = _run_cli(
            tmp_path, fake_runner, ["account-purge", "alice"], now=fixed_now
        )
        assert code == 0 and p1["purged"] is True
        code, p2 = _run_cli(
            tmp_path, fake_runner, ["account-purge", "alice"], now=fixed_now
        )
        assert code == 0 and p2["purged"] is False

    def test_account_create_provisions_storage_volumes_and_unmanaged_links_idempotently(
        self,
        tmp_path: Path,
        fake_runner: FakeCommandRunner,
        fixed_now: datetime,
        monkeypatch: pytest.MonkeyPatch,
    ):
        chown_calls: list[tuple[Path, int, int]] = []
        lchown_calls: list[tuple[Path, int, int]] = []
        chmod_calls: list[tuple[Path, int]] = []
        real_chmod = os.chmod
        monkeypatch.setattr(
            os, "chown", lambda p, u, g: chown_calls.append((Path(p), u, g))
        )
        monkeypatch.setattr(
            os, "lchown", lambda p, u, g: lchown_calls.append((Path(p), u, g))
        )
        monkeypatch.setattr(
            os,
            "chmod",
            lambda p, m: (chmod_calls.append((Path(p), m)), real_chmod(p, m))[1],
        )

        base_archive = tmp_path / "mnt" / "archive" / "users"
        nas_root = tmp_path / "nonexistent-nas"
        nas_user_target = nas_root / "users" / "alice"
        nas_datasets_target = nas_root / "datasets"
        home_root = tmp_path / "home"
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.storage_path.parent.mkdir(parents=True, exist_ok=True)
        store.storage_path.write_text(
            json.dumps(
                {
                    "volumes": [
                        {
                            "name": "nas",
                            "target": f"{nas_root}/users/{{user}}",
                            "managed_local": False,
                        },
                        {
                            "name": "datasets",
                            "target": str(nas_datasets_target),
                            "managed_local": False,
                        },
                        {
                            "name": "archive",
                            "target": f"{base_archive}/{{user}}",
                            "managed_local": True,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        fake_runner.when(
            ["useradd"],
            lambda _a, _i: (fake_runner.add_user("alice", 20001), CommandResult(0))[1],
        )

        code1, res1 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "alice", "20001"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice@laptop\n",
            home_root=home_root,
        )
        assert code1 == 0
        assert res1["created"] is True

        # managed_local=True creates 0700 dir + chown + symlink.
        vol_dir = base_archive / "alice"
        link_archive = home_root / "alice" / "archive"
        assert vol_dir.is_dir()
        assert (vol_dir.stat().st_mode & 0o777) == 0o700
        assert link_archive.is_symlink()
        assert os.readlink(link_archive) == str(vol_dir)
        assert (vol_dir, 20001, 20001) in chown_calls
        assert (link_archive, 20001, 20001) in lchown_calls

        # managed_local=False creates symlink-only; target & target.parent are never created or touched.
        link_nas = home_root / "alice" / "nas"
        link_datasets = home_root / "alice" / "datasets"
        assert link_nas.is_symlink()
        assert os.readlink(link_nas) == str(nas_user_target)
        assert link_datasets.is_symlink()
        assert os.readlink(link_datasets) == str(nas_datasets_target)
        assert (link_nas, 20001, 20001) in lchown_calls
        assert (link_datasets, 20001, 20001) in lchown_calls
        assert not nas_root.exists()
        assert not nas_user_target.exists()
        assert not nas_datasets_target.exists()
        assert all(
            p not in {nas_user_target, nas_datasets_target} for p, _, _ in chown_calls
        )
        assert all(
            p not in {nas_user_target, nas_datasets_target} for p, _ in chmod_calls
        )

        # Write data and point symlinks elsewhere; repeat account-create preserves data & repairs links.
        probe = vol_dir / "keep.txt"
        probe.write_text("data\n", encoding="utf-8")
        link_archive.unlink()
        link_archive.symlink_to(tmp_path / "wrong-target")
        link_nas.unlink()
        link_nas.symlink_to(tmp_path / "wrong-nas")

        code2, res2 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "alice", "20001"],
            now=fixed_now,
            stdin_text="ssh-ed25519 AAAA alice@laptop\n",
            home_root=home_root,
        )
        assert code2 == 0
        assert res2["created"] is False
        assert probe.read_text(encoding="utf-8") == "data\n"
        assert os.readlink(link_archive) == str(vol_dir)
        assert os.readlink(link_nas) == str(nas_user_target)
        assert not nas_root.exists()

    def test_account_create_refuses_non_symlink_or_volume_symlink(
        self,
        tmp_path: Path,
        fake_runner: FakeCommandRunner,
        fixed_now: datetime,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(os, "chown", lambda _p, _u, _g: None)
        monkeypatch.setattr(os, "lchown", lambda _p, _u, _g: None)

        base_archive = tmp_path / "mnt" / "archive" / "users"
        nas_root = tmp_path / "nas"
        home_root = tmp_path / "home"
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.storage_path.parent.mkdir(parents=True, exist_ok=True)
        store.storage_path.write_text(
            json.dumps(
                {
                    "volumes": [
                        {
                            "name": "nas",
                            "target": f"{nas_root}/users/{{user}}",
                            "managed_local": False,
                        },
                        {"name": "archive", "base_dir": str(base_archive)},
                    ]
                }
            ),
            encoding="utf-8",
        )
        fake_runner.add_user("alice", 20001)

        # Case 1: existing non-symlink directory at ~/archive must not be clobbered.
        real_dir = home_root / "alice" / "archive"
        real_dir.mkdir(parents=True)
        sentinel = real_dir / "important.txt"
        sentinel.write_text("keep", encoding="utf-8")

        code_err1, res_err1 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "alice", "20001"],
            now=fixed_now,
            home_root=home_root,
        )
        assert code_err1 == 1
        assert res_err1["ok"] is False
        assert sentinel.read_text(encoding="utf-8") == "keep"

        # Case 2: existing non-symlink at ~/nas must not be clobbered either.
        fake_runner.add_user("carol", 20003)
        real_nas_dir = home_root / "carol" / "nas"
        real_nas_dir.mkdir(parents=True)
        (real_nas_dir / "keep.txt").write_text("keep-nas", encoding="utf-8")
        code_err3, res_err3 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "carol", "20003"],
            now=fixed_now,
            home_root=home_root,
        )
        assert code_err3 == 1
        assert res_err3["ok"] is False
        assert (real_nas_dir / "keep.txt").read_text(encoding="utf-8") == "keep-nas"

        # Case 3: symlink at managed_local target (<base_dir>/<user>) must be rejected.
        fake_runner.add_user("bob", 20002)
        base_archive.mkdir(parents=True, exist_ok=True)
        (base_archive / "bob").symlink_to(tmp_path / "elsewhere")

        code_err2, res_err2 = _run_cli(
            tmp_path,
            fake_runner,
            ["account-create", "bob", "20002"],
            now=fixed_now,
            home_root=home_root,
        )
        assert code_err2 == 1
        assert res_err2["ok"] is False

    @pytest.mark.parametrize("subcommand", ["wipe", "account-purge"])
    def test_wipe_and_purge_remove_managed_local_only_and_leave_unmanaged_untouched(
        self,
        tmp_path: Path,
        fake_runner: FakeCommandRunner,
        fixed_now: datetime,
        subcommand: str,
    ):
        base_archive = tmp_path / "mnt" / "archive" / "users"
        base_scratch = tmp_path / "mnt" / "scratch" / "users"
        nas_users = tmp_path / "nas" / "users"
        nas_datasets = tmp_path / "nas" / "datasets"
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.storage_path.parent.mkdir(parents=True, exist_ok=True)
        store.storage_path.write_text(
            json.dumps(
                {
                    "volumes": [
                        {
                            "name": "nas",
                            "target": f"{nas_users}/{{user}}",
                            "managed_local": False,
                        },
                        {
                            "name": "datasets",
                            "target": str(nas_datasets),
                            "managed_local": False,
                        },
                        {
                            "name": "archive",
                            "target": f"{base_archive}/{{user}}",
                            "managed_local": True,
                        },
                        {"name": "scratch", "base_dir": str(base_scratch)},
                    ]
                }
            ),
            encoding="utf-8",
        )

        # Populate unmanaged NAS targets that MUST survive wipe / account-purge.
        nas_user_dir = nas_users / "alice"
        nas_user_dir.mkdir(parents=True)
        (nas_user_dir / "keep_nas.txt").write_text("persist", encoding="utf-8")
        nas_datasets.mkdir(parents=True)
        (nas_datasets / "imagenet.tar").write_text("shared", encoding="utf-8")

        # First test with an existing OS user.
        fake_runner.add_user("alice", 20001)
        fake_runner.when(
            ["userdel"],
            lambda _a, _i: (fake_runner.remove_user("alice"), CommandResult(0))[1],
        )
        vol_dir = base_archive / "alice"
        vol_dir.mkdir(parents=True)
        (vol_dir / "model.pt").write_text("weights", encoding="utf-8")
        # Also verify symlink target at managed volume dir is unlinked cleanly.
        base_scratch.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe", encoding="utf-8")
        (base_scratch / "alice").symlink_to(outside)

        code1, res1 = _run_cli(
            tmp_path, fake_runner, [subcommand, "alice"], now=fixed_now
        )
        assert code1 == 0 and res1["ok"] is True
        assert not vol_dir.exists()
        assert not (base_scratch / "alice").is_symlink()
        assert (outside / "keep.txt").read_text(encoding="utf-8") == "safe"
        assert (nas_user_dir / "keep_nas.txt").read_text(encoding="utf-8") == "persist"
        assert (nas_datasets / "imagenet.tar").read_text(encoding="utf-8") == "shared"

        # Second test with orphaned directory when uid is None.
        vol_dir.mkdir(parents=True)
        (vol_dir / "orphan.bin").write_text("leftover", encoding="utf-8")
        code2, res2 = _run_cli(
            tmp_path, fake_runner, [subcommand, "alice"], now=fixed_now
        )
        assert code2 == 0 and res2["ok"] is True
        assert not vol_dir.exists()
        assert (nas_user_dir / "keep_nas.txt").read_text(encoding="utf-8") == "persist"
        assert (nas_datasets / "imagenet.tar").read_text(encoding="utf-8") == "shared"


class TestCliOccupancyDesktopAndEvents:
    def test_request_kills_leftovers_and_enables_desktop_and_release_handover(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        fake_runner.add_user("alice", 20001)
        fake_runner.add_user("bob", 20002)
        _run_cli(
            tmp_path,
            fake_runner,
            ["config-set"],
            now=fixed_now,
            stdin_text=json.dumps({"remote_desktop": True}),
        )

        # Simulate idle machine with leftover process owned by bob.
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.save_state(State(last_holder="bob"))
        proc_dir = tmp_path / "proc" / "555"
        proc_dir.mkdir(parents=True)
        (proc_dir / "cgroup").write_text(
            "0::/user.slice/user-20002.slice/session-1.scope\n", encoding="utf-8"
        )

        code, req_alice = _run_cli(
            tmp_path,
            fake_runner,
            ["request", "alice", "3600", "--desktop"],
            now=fixed_now,
        )
        assert code == 0
        assert req_alice["status"] == "acquired"
        assert req_alice["leftover_killed"] == ["bob"]
        assert req_alice["desktop"] is True
        assert req_alice["desktop_credentials"] is not None
        assert len(cast(list[int], req_alice["emitted_seqs"])) == 1

        # Bob queues with --desktop, emitting booked event.
        code, req_bob = _run_cli(
            tmp_path,
            fake_runner,
            ["request", "bob", "1800", "--desktop"],
            now=fixed_now,
        )
        assert code == 0
        assert req_bob["status"] == "queued"
        assert req_bob["position"] == 1

        # Alice toggles desktop off/on.
        code, d_off = _run_cli(
            tmp_path, fake_runner, ["desktop", "off", "alice"], now=fixed_now
        )
        assert code == 0 and d_off == {"ok": True, "state": "off", "user": "alice"}

        code, d_on = _run_cli(
            tmp_path, fake_runner, ["desktop", "on", "alice"], now=fixed_now
        )
        assert code == 0 and d_on["state"] == "on" and d_on["rdp_port"] == 3389

        # Admin releases alice -> hands over to bob with full JSON contract.
        code, rel = _run_cli(
            tmp_path, fake_runner, ["release", "gop", "--admin"], now=fixed_now
        )
        assert code == 0
        assert rel["status"] == "handover"
        assert rel["previous_holder"] == "alice"
        assert rel["new_holder"] == "bob"
        assert rel["new_expires"] == "2026-12-14T12:30:00Z"
        assert isinstance(rel["desktop_credentials"], dict)
        assert rel["desktop_credentials"]["user"] == "bob"  # type: ignore[index]
        assert rel["desktop_error"] is None

        # Maintenance mode blocks new requests.
        code, m_on = _run_cli(
            tmp_path, fake_runner, ["maintenance", "on"], now=fixed_now
        )
        assert code == 0 and m_on == {"ok": True, "maintenance": True}
        code, rej = _run_cli(
            tmp_path, fake_runner, ["request", "alice", "3600"], now=fixed_now
        )
        assert code == 0 and rej["ok"] is False and rej["error_code"] == "maintenance"

        # Status & events --since work.
        code, status_res = _run_cli(tmp_path, fake_runner, ["status"], now=fixed_now)
        assert code == 0 and status_res["ok"] is True

        code, ev_res = _run_cli(
            tmp_path, fake_runner, ["events", "--since", "0"], now=fixed_now
        )
        assert code == 0
        events = cast(list[dict[str, object]], ev_res["events"])
        assert [e["kind"] for e in events] == ["leftover_killed", "booked", "handover"]
        assert events[0]["user"] == "bob"
        assert cast(dict[str, object], events[0]["payload"])["by_user"] == "alice"
        assert events[1]["user"] == "bob"
        assert cast(dict[str, object], events[1]["payload"])["holder"] == "alice"
        assert events[2]["user"] == "bob"
        handover_payload = cast(dict[str, object], events[2]["payload"])
        assert handover_payload["old_user"] == "alice"
        assert handover_payload["new_user"] == "bob"
        assert handover_payload["expires"] == "2026-12-14T12:30:00Z"
        assert isinstance(handover_payload["desktop_credentials"], dict)

        # Wipe bob removes bob OS user and clears occupancy.
        fake_runner.when(
            ["userdel"],
            lambda _a, _i: (fake_runner.remove_user("bob"), CommandResult(0))[1],
        )
        code, wipe_res = _run_cli(tmp_path, fake_runner, ["wipe", "bob"], now=fixed_now)
        assert code == 0 and wipe_res["ok"] is True
        assert store.load_state().holder is None

        # Release when idle returns full noop JSON contract.
        code, rel_noop = _run_cli(
            tmp_path, fake_runner, ["release", "alice"], now=fixed_now
        )
        assert code == 0
        assert rel_noop == {
            "ok": True,
            "status": "noop",
            "previous_holder": None,
            "new_holder": None,
            "new_expires": None,
            "desktop_credentials": None,
            "desktop_error": None,
            "emitted_seqs": [],
        }


class TestCliTickBootRecoverAndPackages:
    def test_tick_handles_corrupt_state_sudo_reboot_nas_and_unattended_reboot(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.state_path.parent.mkdir(parents=True, exist_ok=True)
        store.state_path.write_text("{broken", encoding="utf-8")

        boot_id = tmp_path / "boot_id"
        boot_id.write_text("boot-uuid-1\n", encoding="utf-8")
        fake_runner.when(
            ["journalctl"],
            CommandResult(
                returncode=0,
                stdout="alice : TTY=pts/0 ; PWD=/home/alice ; USER=root ; COMMAND=/usr/sbin/reboot\n",
            ),
        )

        nas_dir = tmp_path / "nas"
        nas_dir.mkdir()
        fake_runner.when(["mountpoint"], CommandResult(returncode=1))
        fake_runner.when(["timeout"], CommandResult(returncode=0))

        reboot_req = tmp_path / "reboot-required"
        reboot_req.write_text("*** System restart required ***\n", encoding="utf-8")
        old_ts = (fixed_now - timedelta(days=3)).timestamp()
        os.utime(reboot_req, (old_ts, old_ts))

        code, tick_res = _run_cli(
            tmp_path,
            fake_runner,
            ["tick"],
            now=fixed_now,
            boot_id_path=boot_id,
            reboot_required_path=reboot_req,
            nas_path=nas_dir,
        )
        assert code == 0
        # Emitted: state_corrupted + user_sudo reboot + unattended_upgrade reboot = 3
        assert tick_res["events_emitted"] == 3
        assert any(c.args == ("systemctl", "reboot") for c in fake_runner.calls)
        assert any(c.args == ("umount", "-l", str(nas_dir)) for c in fake_runner.calls)

        prom_text = (tmp_path / "prom" / "mlgate.prom").read_text(encoding="utf-8")
        assert "mlgate_reboot_required_days 3" in prom_text

        _, ev_res = _run_cli(
            tmp_path, fake_runner, ["events", "--since", "0"], now=fixed_now
        )
        events = cast(list[dict[str, object]], ev_res["events"])
        assert [e["kind"] for e in events] == ["state_corrupted", "reboot", "reboot"]
        assert events[1]["user"] == "alice"
        assert (
            cast(dict[str, object], events[2]["payload"])["reason"]
            == "unattended_upgrade"
        )

    def test_boot_recover_restarts_desktop_or_emits_failure(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        fake_runner.add_user("alice", 20001)
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.save_state(
            State(
                holder=Holder(
                    user="alice",
                    since=fixed_now,
                    expires=fixed_now + timedelta(hours=1),
                    desktop=True,
                )
            )
        )

        code, res = _run_cli(tmp_path, fake_runner, ["boot-recover"], now=fixed_now)
        assert code == 0 and res == {"ok": True}

        # Simulate grdctl failure on next boot-recover -> emits desktop_recover_failed.
        fake_runner.when(
            ["runuser", "-u", "alice", "--", "grdctl"],
            CommandResult(returncode=1, stderr="dbus unavailable"),
        )
        code, res2 = _run_cli(tmp_path, fake_runner, ["boot-recover"], now=fixed_now)
        assert code == 0 and res2 == {"ok": True}

        _, ev = _run_cli(
            tmp_path, fake_runner, ["events", "--since", "0"], now=fixed_now
        )
        kinds = [e["kind"] for e in cast(list[dict[str, object]], ev["events"])]
        assert kinds == ["desktop_recovered", "desktop_recover_failed"]

    def test_pkg_cli_subcommands(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        fake_runner.when(
            ["apt-cache", "policy", "jq"],
            CommandResult(
                returncode=0, stdout="  Installed: 1.7-1\n  Candidate: 1.7-1\n"
            ),
        )
        fake_runner.when(
            ["apt-cache", "show", "jq"],
            CommandResult(returncode=0, stdout="Description-en: JSON processor\n"),
        )
        code, chk = _run_cli(tmp_path, fake_runner, ["pkg-check", "jq"], now=fixed_now)
        assert code == 0 and chk["found"] is True

        code, app = _run_cli(
            tmp_path,
            fake_runner,
            ["pkg-apply"],
            now=fixed_now,
            stdin_text=json.dumps({"base": ["curl"], "extra": ["jq"]}),
        )
        assert code == 0 and app["ok"] is True

        fake_runner.when(
            ["apt-get", "-s", "remove", "jq"],
            CommandResult(returncode=0, stdout="Remv jq [1.7-1]\n"),
        )
        code, rem = _run_cli(
            tmp_path, fake_runner, ["pkg-check-remove", "jq"], now=fixed_now
        )
        assert code == 0 and rem["safe"] is True

    def test_bin_wrappers_are_executable_with_valid_shebang(self):
        repo_root = Path(__file__).resolve().parents[2]
        for script_name in ("mlgate", "mlgate-keys"):
            path = repo_root / "agent" / "bin" / script_name
            assert path.is_file()
            assert os.access(path, os.X_OK)
            first_line = path.read_text(encoding="utf-8").splitlines()[0]
            assert first_line == "#!/usr/bin/env python3"
