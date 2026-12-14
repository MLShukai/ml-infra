"""Tests for ``agent/keys.py`` SSH authorization and ``mlgate-keys`` entrypoint."""

import io
import syslog
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent.keys import authorize_keys, main as keys_main
from agent.state import Holder, State, StateStore


class TestAuthorizeKeysPure:
    def test_allows_active_holder_before_expiry(self, fixed_now: datetime):
        state = State(
            holder=Holder(
                user="alice",
                since=fixed_now - timedelta(hours=1),
                expires=fixed_now + timedelta(hours=1),
            )
        )
        decision = authorize_keys(
            "alice",
            key_lines=["ssh-ed25519 AAAA alice@laptop", "# comment", ""],
            admins=set(),
            state=state,
            now=fixed_now,
        )

        assert decision.allowed is True
        assert decision.keys == ("ssh-ed25519 AAAA alice@laptop",)
        assert decision.log_level == "none"

    def test_denies_expired_holder(self, fixed_now: datetime):
        state = State(
            holder=Holder(
                user="alice",
                since=fixed_now - timedelta(hours=2),
                expires=fixed_now,
            )
        )
        decision = authorize_keys(
            "alice",
            key_lines=["ssh-ed25519 AAAA alice@laptop"],
            admins=set(),
            state=state,
            now=fixed_now,
        )

        assert decision.allowed is False
        assert decision.keys == ()
        assert decision.log_level == "info"

    def test_allows_admin_even_in_maintenance_or_corrupt_state(
        self, fixed_now: datetime
    ):
        corrupt = State(corrupted=True, maintenance=True)
        decision = authorize_keys(
            "gop",
            key_lines=["ssh-ed25519 AAAA gop@admin"],
            admins={"gop"},
            state=corrupt,
            now=fixed_now,
            state_problem="corrupt",
        )

        assert decision.allowed is True
        assert decision.keys == ("ssh-ed25519 AAAA gop@admin",)
        assert decision.log_level == "warning"

    def test_denies_non_admin_when_maintenance_or_corrupt_state(
        self, fixed_now: datetime
    ):
        maint = State(
            holder=Holder(
                user="alice",
                since=fixed_now,
                expires=fixed_now + timedelta(hours=1),
            ),
            maintenance=True,
        )
        assert (
            authorize_keys(
                "alice",
                key_lines=["ssh-ed25519 AAAA"],
                admins=set(),
                state=maint,
                now=fixed_now,
            ).allowed
            is False
        )

        corrupt = State(corrupted=True)
        dec = authorize_keys(
            "alice",
            key_lines=["ssh-ed25519 AAAA"],
            admins=set(),
            state=corrupt,
            now=fixed_now,
            state_problem="corrupt",
        )
        assert dec.allowed is False
        assert dec.log_level == "warning"

    @pytest.mark.parametrize("bad_user", ["", "Alice", "../etc", "a", "root;id"])
    def test_rejects_invalid_usernames_silently(
        self, bad_user: str, fixed_now: datetime
    ):
        decision = authorize_keys(
            bad_user,
            key_lines=["ssh-ed25519 AAAA"],
            admins={bad_user},
            state=State(),
            now=fixed_now,
        )
        assert decision.allowed is False
        assert decision.keys == ()


class TestMlgateKeysCli:
    def test_outputs_keys_for_holder_and_logs_on_denial(
        self, tmp_path: Path, fixed_now: datetime
    ):
        store = StateStore(root=tmp_path)
        store.save_keys("alice", "ssh-ed25519 AAAA alice@host\n")
        store.save_keys("bob", "ssh-ed25519 BBBB bob@host\n")
        store.save_admins(["gop"])
        store.save_keys("gop", "ssh-ed25519 CCCC gop@host\n")
        store.save_state(
            State(
                holder=Holder(
                    user="alice",
                    since=fixed_now,
                    expires=fixed_now + timedelta(hours=1),
                )
            )
        )

        logs: list[tuple[int, str]] = []

        # Holder allowed, no stdout pollution, no denial log.
        out_alice = io.StringIO()
        rc = keys_main(
            ["--root", str(tmp_path), "alice"],
            now=fixed_now,
            log_fn=lambda lvl, msg: logs.append((lvl, msg)),
            stdout=out_alice,
        )
        assert rc == 0
        assert out_alice.getvalue() == "ssh-ed25519 AAAA alice@host\n"
        assert logs == []

        # Non-holder denied with empty stdout + syslog entry, exit 0.
        out_bob = io.StringIO()
        rc = keys_main(
            ["--root", str(tmp_path), "bob"],
            now=fixed_now,
            log_fn=lambda lvl, msg: logs.append((lvl, msg)),
            stdout=out_bob,
        )
        assert rc == 0
        assert out_bob.getvalue() == ""
        assert len(logs) == 1
        assert logs[0][0] == syslog.LOG_INFO
        assert "bob" in logs[0][1]

        # Corrupt state -> admin still allowed with warning, non-admin denied.
        store.state_path.write_text("not json", encoding="utf-8")
        logs.clear()
        out_gop = io.StringIO()
        rc = keys_main(
            ["--root", str(tmp_path), "gop"],
            now=fixed_now,
            log_fn=lambda lvl, msg: logs.append((lvl, msg)),
            stdout=out_gop,
        )
        assert rc == 0
        assert out_gop.getvalue() == "ssh-ed25519 CCCC gop@host\n"
        assert logs[0][0] == syslog.LOG_WARNING

        # Corrupt non-UTF-8 bytes in state.json -> admin still allowed, non-admin denied exit 0.
        store.state_path.write_bytes(b"\xff\xfe\x00\x80")
        logs.clear()
        out_gop_bin = io.StringIO()
        assert (
            keys_main(
                ["--root", str(tmp_path), "gop"],
                now=fixed_now,
                log_fn=lambda lvl, msg: logs.append((lvl, msg)),
                stdout=out_gop_bin,
            )
            == 0
        )
        assert out_gop_bin.getvalue() == "ssh-ed25519 CCCC gop@host\n"
        assert logs and logs[0][0] == syslog.LOG_WARNING

        out_alice_bin = io.StringIO()
        assert (
            keys_main(
                ["--root", str(tmp_path), "alice"],
                now=fixed_now,
                log_fn=lambda lvl, msg: logs.append((lvl, msg)),
                stdout=out_alice_bin,
            )
            == 0
        )
        assert out_alice_bin.getvalue() == ""

        # Invalid username -> exit 0, no output.
        out_bad = io.StringIO()
        rc = keys_main(
            ["--root", str(tmp_path), "INVALID!"],
            now=fixed_now,
            log_fn=lambda lvl, msg: logs.append((lvl, msg)),
            stdout=out_bad,
        )
        assert rc == 0
        assert out_bad.getvalue() == ""
