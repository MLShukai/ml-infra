"""Challenger regression tests for ``agent/`` concurrency, compatibility, and packages."""

import concurrent.futures
import io
import json
import subprocess
import sys
import syslog
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent.cli import main as cli_main
from agent.keys import main as keys_main
from agent.packages import (
    PackagesState,
    load_packages_state,
    pkg_apply,
    save_packages_state,
)
from agent.state import StateStore
from agent.system import CommandResult, flock_exclusive
from tests.agent.conftest import FakeCommandRunner


def _run_cli(
    root: Path,
    var_dir: Path,
    prom_path: Path,
    runner: FakeCommandRunner,
    argv: list[str],
    *,
    now: datetime,
    stdin_text: str = "",
    tmp_base: Path,
) -> tuple[int, dict[str, object]]:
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
        proc_root=tmp_base / "proc",
        boot_id_path=tmp_base / "boot_id",
        reboot_required_path=tmp_base / "reboot-required",
        nas_path=tmp_base / "nas",
        gdm_conf_path=tmp_base / "gdm3" / "custom.conf",
        apt_lists_dir=tmp_base / "apt-lists",
    )
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1, f"Expected single-line JSON output, got: {out.getvalue()!r}"
    return code, cast(dict[str, object], json.loads(lines[0]))


class TestConcurrentFlockStress:
    def test_parallel_subprocesses_request_and_tick_preserve_consistency(
        self, tmp_path: Path
    ):
        root = tmp_path / "etc"
        var_dir = tmp_path / "var"
        prom_path = tmp_path / "prom" / "mlgate.prom"
        root.mkdir()
        var_dir.mkdir()
        proc_root = tmp_path / "proc"
        boot_id_path = tmp_path / "boot_id"
        reboot_req_path = tmp_path / "reboot-required"
        nas_path = tmp_path / "nas"
        gdm_conf_path = tmp_path / "gdm3" / "custom.conf"
        apt_lists_dir = tmp_path / "apt-lists"

        users = [f"user{i:02d}" for i in range(8)]

        def invoke_subproc(sub_argv: list[str]) -> tuple[int, str, str]:
            script = "\n".join(
                [
                    "import sys",
                    "from pathlib import Path",
                    "from datetime import UTC, datetime",
                    "from agent.cli import main",
                    "from agent.system import CommandResult",
                    "class StubRunner:",
                    "    def run(self, args, *, input_text=None, env=None, check=False):",
                    "        return CommandResult(0)",
                    "    def lookup_uid(self, user):",
                    "        return 20001",
                    "    def list_mlusers(self, group_name='mlusers'):",
                    "        return []",
                    f"argv = {sub_argv!r}",
                    "rc = main(",
                    "    argv,",
                    "    runner=StubRunner(),",
                    "    now=datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC),",
                    f"    proc_root=Path({str(proc_root)!r}),",
                    f"    boot_id_path=Path({str(boot_id_path)!r}),",
                    f"    reboot_required_path=Path({str(reboot_req_path)!r}),",
                    f"    nas_path=Path({str(nas_path)!r}),",
                    f"    gdm_conf_path=Path({str(gdm_conf_path)!r}),",
                    f"    apt_lists_dir=Path({str(apt_lists_dir)!r}),",
                    ")",
                    "sys.exit(rc)",
                ]
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

        req_argvs = [
            [
                "--root",
                str(root),
                "--var-dir",
                str(var_dir),
                "--prom-path",
                str(prom_path),
                "request",
                user,
                "3600",
            ]
            for user in users
        ]
        tick_argvs = [
            [
                "--root",
                str(root),
                "--var-dir",
                str(var_dir),
                "--prom-path",
                str(prom_path),
                "tick",
            ]
            for _ in range(3)
        ]

        with concurrent.futures.ThreadPoolExecutor(max_workers=11) as pool:
            req_futs = [
                (u, pool.submit(invoke_subproc, a))
                for u, a in zip(users, req_argvs, strict=True)
            ]
            tick_futs = [pool.submit(invoke_subproc, a) for a in tick_argvs]

            req_results = [(u, f.result()) for u, f in req_futs]
            tick_results = [f.result() for f in tick_futs]

        acquired_users: list[str] = []
        queued_entries: list[tuple[str, int]] = []
        for user, (rc, stdout_text, stderr_text) in req_results:
            assert rc == 0, f"request for {user} failed: {stderr_text}"
            payload = cast(dict[str, object], json.loads(stdout_text))
            assert payload["ok"] is True
            if payload["status"] == "acquired":
                acquired_users.append(user)
            elif payload["status"] == "queued":
                queued_entries.append((user, cast(int, payload["position"])))
            else:
                pytest.fail(f"Unexpected request status for {user}: {payload}")

        for rc, stdout_text, stderr_text in tick_results:
            assert rc == 0, f"tick failed: {stderr_text}"
            tick_payload = cast(dict[str, object], json.loads(stdout_text))
            assert tick_payload["ok"] is True

        assert len(acquired_users) == 1
        assert sorted(pos for _, pos in queued_entries) == list(range(1, len(users)))

        state_raw = json.loads((root / "state.json").read_text(encoding="utf-8"))
        assert state_raw["holder"]["user"] == acquired_users[0]
        queue_by_pos = [
            user for user, _ in sorted(queued_entries, key=lambda item: item[1])
        ]
        assert [entry["user"] for entry in state_raw["queue"]] == queue_by_pos

        events = [
            json.loads(line)
            for line in (var_dir / "events.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        assert [ev["seq"] for ev in events] == list(range(1, len(events) + 1))
        booked_requesters = [ev["user"] for ev in events if ev["kind"] == "booked"]
        assert booked_requesters == queue_by_pos
        assert all(
            ev["payload"]["holder"] == acquired_users[0]
            for ev in events
            if ev["kind"] == "booked"
        )

    def test_lockless_keys_reads_during_concurrent_state_mutations_and_pkg_lock_isolation(
        self, tmp_path: Path, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        var_dir = tmp_path / "var"
        prom_path = tmp_path / "prom" / "mlgate.prom"
        store = StateStore(root=root, var_dir=var_dir)
        store.save_admins(["gop"])
        store.save_keys("gop", "ssh-ed25519 AAAA gop@admin\n")
        store.save_keys("alice", "ssh-ed25519 BBBB alice@host\n")

        runner = FakeCommandRunner()
        runner.add_user("alice", 20001)

        # pkg.lock is independent of state.lock so state-mutating CLI calls do not block.
        with flock_exclusive(root / "pkg.lock", mode=0o600):
            rc, req = _run_cli(
                root,
                var_dir,
                prom_path,
                runner,
                ["request", "alice", "3600"],
                now=fixed_now,
                tmp_base=tmp_path,
            )
            assert rc == 0
            assert req["status"] == "acquired"

        # Rapid lockless mlgate-keys reads while state.json is toggled concurrently.
        read_errors: list[tuple[str, int, str]] = []
        stop = False

        def mutator() -> None:
            for idx in range(40):
                cmd = (
                    ["release", "alice"]
                    if idx % 2 == 0
                    else ["request", "alice", "3600"]
                )
                rc_m, res_m = _run_cli(
                    root,
                    var_dir,
                    prom_path,
                    runner,
                    cmd,
                    now=fixed_now,
                    tmp_base=tmp_path,
                )
                assert rc_m == 0 and res_m["ok"] is True

        def key_reader() -> None:
            while not stop:
                out_admin = io.StringIO()
                rc_a = keys_main(
                    ["--root", str(root), "gop"],
                    now=fixed_now,
                    log_fn=lambda _lvl, _msg: None,
                    stdout=out_admin,
                )
                if rc_a != 0 or out_admin.getvalue() != "ssh-ed25519 AAAA gop@admin\n":
                    read_errors.append(("gop", rc_a, out_admin.getvalue()))

                out_user = io.StringIO()
                rc_u = keys_main(
                    ["--root", str(root), "alice"],
                    now=fixed_now,
                    log_fn=lambda _lvl, _msg: None,
                    stdout=out_user,
                )
                if rc_u != 0 or out_user.getvalue() not in (
                    "",
                    "ssh-ed25519 BBBB alice@host\n",
                ):
                    read_errors.append(("alice", rc_u, out_user.getvalue()))

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            r1 = pool.submit(key_reader)
            r2 = pool.submit(key_reader)
            w = pool.submit(mutator)
            w.result()
            stop = True
            r1.result()
            r2.result()

        assert read_errors == []


class TestBackwardCompatAndCorruption:
    def _seed_keys_and_admins(self, root: Path) -> None:
        store = StateStore(root=root)
        store.save_admins(["gop"])
        store.save_keys("gop", "ssh-ed25519 AAAA gop@admin\n")
        store.save_keys("alice", "ssh-ed25519 BBBB alice@user\n")
        store.save_keys("bob", "ssh-ed25519 CCCC bob@user\n")

    def test_empty_json_object_state_allows_admin_denies_user_and_ticks_cleanly(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        var_dir = tmp_path / "var"
        prom_path = tmp_path / "prom" / "mlgate.prom"
        self._seed_keys_and_admins(root)
        (root / "state.json").write_text("{}", encoding="utf-8")

        logs: list[tuple[int, str]] = []
        out_admin = io.StringIO()
        assert (
            keys_main(
                ["--root", str(root), "gop"],
                now=fixed_now,
                log_fn=lambda lvl, msg: logs.append((lvl, msg)),
                stdout=out_admin,
            )
            == 0
        )
        assert out_admin.getvalue() == "ssh-ed25519 AAAA gop@admin\n"

        out_alice = io.StringIO()
        assert (
            keys_main(
                ["--root", str(root), "alice"],
                now=fixed_now,
                log_fn=lambda lvl, msg: logs.append((lvl, msg)),
                stdout=out_alice,
            )
            == 0
        )
        assert out_alice.getvalue() == ""

        rc, tick_res = _run_cli(
            root,
            var_dir,
            prom_path,
            fake_runner,
            ["tick"],
            now=fixed_now,
            tmp_base=tmp_path,
        )
        assert rc == 0
        assert tick_res["events_emitted"] == 0

    def test_v0_partial_state_with_unknown_fields_preserves_holder_and_handover(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        var_dir = tmp_path / "var"
        prom_path = tmp_path / "prom" / "mlgate.prom"
        self._seed_keys_and_admins(root)
        fake_runner.add_user("alice", 20001)
        fake_runner.add_user("bob", 20002)

        expires_iso = (fixed_now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        since_iso = (fixed_now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        v0_payload = {
            "holder": {
                "user": "alice",
                "since": since_iso,
                "expires": expires_iso,
                "legacy_note": "from-v0",
            },
            "queue": [
                {
                    "user": "bob",
                    "duration_s": 7200,
                    "requested_at": since_iso,
                    "unknown_queue_field": 123,
                }
            ],
            "unknown_top_level": {"nested": True},
        }
        (root / "state.json").write_text(json.dumps(v0_payload), encoding="utf-8")

        out_alice = io.StringIO()
        assert (
            keys_main(
                ["--root", str(root), "alice"],
                now=fixed_now,
                log_fn=lambda _l, _m: None,
                stdout=out_alice,
            )
            == 0
        )
        assert out_alice.getvalue() == "ssh-ed25519 BBBB alice@user\n"

        out_bob = io.StringIO()
        assert (
            keys_main(
                ["--root", str(root), "bob"],
                now=fixed_now,
                log_fn=lambda _l, _m: None,
                stdout=out_bob,
            )
            == 0
        )
        assert out_bob.getvalue() == ""

        out_admin = io.StringIO()
        assert (
            keys_main(
                ["--root", str(root), "gop"],
                now=fixed_now,
                log_fn=lambda _l, _m: None,
                stdout=out_admin,
            )
            == 0
        )
        assert out_admin.getvalue() == "ssh-ed25519 AAAA gop@admin\n"

        # Before expiry: tick preserves alice without state_corrupted.
        rc1, tick1 = _run_cli(
            root,
            var_dir,
            prom_path,
            fake_runner,
            ["tick"],
            now=fixed_now,
            tmp_base=tmp_path,
        )
        assert rc1 == 0 and tick1["events_emitted"] == 0

        # After expiry: tick hands over to bob cleanly with default desktop=False.
        after_expiry = fixed_now + timedelta(hours=3)
        rc2, tick2 = _run_cli(
            root,
            var_dir,
            prom_path,
            fake_runner,
            ["tick"],
            now=after_expiry,
            tmp_base=tmp_path,
        )
        assert rc2 == 0 and tick2["events_emitted"] == 1
        healed = StateStore(root=root, var_dir=var_dir).load_state()
        assert healed.corrupted is False
        assert healed.holder is not None
        assert healed.holder.user == "bob"
        assert healed.holder.desktop is False

    @pytest.mark.parametrize(
        "corrupt_text",
        [
            "{",
            '{"version": 1, "holder": {"user": "alice"',
            "",
            "[]",
            '"just a string"',
            json.dumps({"holder": "alice"}),
            json.dumps({"version": True}),
            json.dumps({"maintenance": "on"}),
        ],
    )
    def test_corrupt_or_truncated_state_denies_non_admin_allows_admin_and_emits_event(
        self,
        tmp_path: Path,
        fake_runner: FakeCommandRunner,
        fixed_now: datetime,
        corrupt_text: str,
    ):
        root = tmp_path / "etc"
        var_dir = tmp_path / "var"
        prom_path = tmp_path / "prom" / "mlgate.prom"
        self._seed_keys_and_admins(root)
        (root / "state.json").write_text(corrupt_text, encoding="utf-8")

        admin_logs: list[tuple[int, str]] = []
        out_admin = io.StringIO()
        rc_admin = keys_main(
            ["--root", str(root), "gop"],
            now=fixed_now,
            log_fn=lambda lvl, msg: admin_logs.append((lvl, msg)),
            stdout=out_admin,
        )
        assert rc_admin == 0
        assert out_admin.getvalue() == "ssh-ed25519 AAAA gop@admin\n"
        assert admin_logs and admin_logs[0][0] == syslog.LOG_WARNING

        user_logs: list[tuple[int, str]] = []
        out_alice = io.StringIO()
        rc_user = keys_main(
            ["--root", str(root), "alice"],
            now=fixed_now,
            log_fn=lambda lvl, msg: user_logs.append((lvl, msg)),
            stdout=out_alice,
        )
        assert rc_user == 0
        assert out_alice.getvalue() == ""
        assert user_logs and user_logs[0][0] == syslog.LOG_WARNING

        rc_tick, tick_res = _run_cli(
            root,
            var_dir,
            prom_path,
            fake_runner,
            ["tick"],
            now=fixed_now,
            tmp_base=tmp_path,
        )
        assert rc_tick == 0
        assert cast(int, tick_res["events_emitted"]) >= 1

        rc_ev, ev_res = _run_cli(
            root,
            var_dir,
            prom_path,
            fake_runner,
            ["events", "--since", "0"],
            now=fixed_now,
            tmp_base=tmp_path,
        )
        assert rc_ev == 0
        kinds = [e["kind"] for e in cast(list[dict[str, object]], ev_res["events"])]
        assert "state_corrupted" in kinds
        assert StateStore(root=root, var_dir=var_dir).load_state().corrupted is False


class TestPkgApplyMixedConflict:
    def test_mixed_install_safe_removal_and_conflicting_removal_isolation(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        root.mkdir()
        save_packages_state(
            root / "packages.json",
            PackagesState(
                base=("curl", "git"),
                extra=("keep-extra", "safe-old", "conflict-old"),
            ),
        )
        apt_lists = tmp_path / "apt-lists"
        apt_lists.mkdir()
        fresh_list = apt_lists / "Packages"
        fresh_list.write_text("", encoding="utf-8")

        fake_runner.when(
            ["apt-get", "install"],
            lambda args, _in: (
                CommandResult(1, stderr="E: Unable to locate package bad-add")
                if "bad-add" in args
                else CommandResult(0)
            ),
        )
        fake_runner.when(
            ["apt-cache", "policy", "good-add"],
            CommandResult(0, stdout="  Installed: 2.0-1\n  Candidate: 2.0-1\n"),
        )
        fake_runner.when(
            ["apt-get", "-s", "remove", "conflict-old"],
            CommandResult(0, stdout="Remv conflict-old [1.0]\nRemv curl [8.5.0]\n"),
        )
        fake_runner.when(
            ["apt-get", "-s", "remove", "safe-old"],
            CommandResult(0, stdout="Remv safe-old [1.0]\n"),
        )

        res = pkg_apply(
            fake_runner,
            desired_base=["curl", "git"],
            desired_extra=["keep-extra", "good-add", "bad-add"],
            root=root,
            now=fixed_now,
            apt_lists_dir=apt_lists,
        )

        assert res["ok"] is True
        by_name = {
            cast(str, item["name"]): item
            for item in cast(list[dict[str, object]], res["results"])
        }
        assert by_name["good-add"]["state"] == "installed"
        assert by_name["good-add"]["version"] == "2.0-1"
        assert by_name["bad-add"]["state"] == "failed"
        assert by_name["safe-old"]["state"] == "removed"
        assert by_name["conflict-old"]["state"] == "failed"
        assert "curl" in str(by_name["conflict-old"]["message"])

        # Conflicting removal was never actually passed to apt-get remove -y.
        assert not any(
            call.args[:2] == ("apt-get", "remove") and "conflict-old" in call.args
            for call in fake_runner.calls
        )
        assert not any("autoremove" in call.args for call in fake_runner.calls)

        persisted = load_packages_state(root / "packages.json")
        assert persisted.base == ("curl", "git")
        assert set(persisted.extra) == {"keep-extra", "good-add", "conflict-old"}

    def test_invalid_package_name_fails_without_modifying_packages_json(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        root.mkdir()
        initial = PackagesState(base=("curl",), extra=("jq",))
        save_packages_state(root / "packages.json", initial)

        with pytest.raises(ValueError, match="Invalid package name"):
            pkg_apply(
                fake_runner,
                desired_base=["curl"],
                desired_extra=["jq;rm"],
                root=root,
                now=fixed_now,
            )

        assert load_packages_state(root / "packages.json") == initial
        assert fake_runner.calls == []
