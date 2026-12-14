"""Tests for ``agent/state.py`` backward-compatible parsing, transitions, and StateStore."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent.state import (
    AgentConfig,
    Holder,
    QueueEntry,
    State,
    StateStore,
    StorageVolumeSpec,
    apply_disable,
    apply_maintenance,
    apply_release,
    apply_request,
    apply_tick,
    apply_wipe,
    build_banner,
)


class TestStateParsing:
    def test_empty_json_object_parses_as_idle_state(self):
        state = State.from_json("{}")

        assert state.corrupted is False
        assert state.version == 1
        assert state.holder is None
        assert state.queue == ()
        assert state.last_holder is None
        assert state.maintenance is False

    def test_missing_optional_fields_fill_defaults_and_ignore_unknown_keys(self):
        legacy_json = json.dumps(
            {
                "holder": {
                    "user": "alice",
                    "since": "2026-12-12T03:00:00Z",
                    "expires": "2026-12-13T03:00:00Z",
                    "extra_holder_key": 42,
                },
                "queue": [
                    {
                        "user": "bob",
                        "duration_s": 3600,
                        "requested_at": "2026-12-12T05:00:00Z",
                        "extra_q_key": "ignored",
                    }
                ],
                "unknown_root": True,
            }
        )

        state = State.from_json(legacy_json)

        assert state.corrupted is False
        assert state.version == 1
        assert state.last_holder is None
        assert state.maintenance is False
        assert state.holder is not None
        assert state.holder.user == "alice"
        assert state.holder.desktop is False
        assert state.holder.expiring_notified is False
        assert len(state.queue) == 1
        assert state.queue[0].user == "bob"
        assert state.queue[0].desktop is False

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "",
            "{broken json",
            "[]",
            '"string"',
            "123",
            json.dumps({"holder": "alice"}),
            json.dumps(
                {
                    "holder": {
                        "user": "INVALID USER",
                        "since": "2026-01-01T00:00:00Z",
                        "expires": "2026-01-02T00:00:00Z",
                    }
                }
            ),
            json.dumps(
                {
                    "holder": {
                        "user": "alice",
                        "since": "not-a-date",
                        "expires": "2026-01-02T00:00:00Z",
                    }
                }
            ),
            json.dumps(
                {
                    "queue": [
                        {
                            "user": "bob",
                            "duration_s": -5,
                            "requested_at": "2026-01-01T00:00:00Z",
                        }
                    ]
                }
            ),
            json.dumps({"maintenance": "yes"}),
        ],
    )
    def test_corrupt_or_malformed_json_falls_back_to_idle_with_corrupted_flag(
        self, bad_payload: str
    ):
        state = State.from_json(bad_payload)

        assert state.corrupted is True
        assert state.holder is None
        assert state.queue == ()
        assert state.maintenance is False


class TestAgentConfig:
    def test_lenient_loader_falls_back_to_defaults_on_missing_or_invalid_fields(self):
        cfg = AgentConfig.from_json_lenient(
            json.dumps({"notify_expiring_before_s": "bad", "gpu": "amd"})
        )

        assert cfg.notify_expiring_before_s == 3600
        assert cfg.kill_term_grace_s == 10
        assert cfg.gpu == "amd"
        assert cfg.remote_desktop is False

    def test_lenient_loader_handles_corrupt_json(self):
        cfg = AgentConfig.from_json_lenient("{not json")

        assert cfg == AgentConfig()

    def test_validate_payload_rejects_invalid_values(self):
        with pytest.raises(ValueError, match="gpu"):
            AgentConfig.validate_payload(json.dumps({"gpu": "intel"}))

        with pytest.raises(ValueError, match="kill_term_grace_s"):
            AgentConfig.validate_payload(json.dumps({"kill_term_grace_s": 0}))


class TestStateTransitions:
    def test_request_acquire_queue_reject_lifecycle(self, fixed_now: datetime):
        idle = State()

        r1 = apply_request(idle, "alice", 3600, desktop=True, now=fixed_now)
        assert r1.ok is True
        assert r1.status == "acquired"
        assert r1.expires == fixed_now + timedelta(seconds=3600)
        assert r1.state.holder is not None
        assert r1.state.holder.desktop is True

        # Same user cannot re-request or extend.
        r_dup = apply_request(r1.state, "alice", 3600, now=fixed_now)
        assert r_dup.ok is False
        assert r_dup.error_code == "already_holder"

        # Another user queues.
        r2 = apply_request(r1.state, "bob", 7200, desktop=True, now=fixed_now)
        assert r2.ok is True
        assert r2.status == "queued"
        assert r2.position == 1
        assert len(r2.events) == 1
        assert r2.events[0].kind == "booked"
        assert r2.events[0].user == "bob"
        assert r2.events[0].payload["holder"] == "alice"

        # Queued user cannot queue twice.
        r2_dup = apply_request(r2.state, "bob", 1800, now=fixed_now)
        assert r2_dup.ok is False
        assert r2_dup.error_code == "already_queued"
        assert r2_dup.position == 1

    def test_request_rejected_in_maintenance(self, fixed_now: datetime):
        maint = apply_maintenance(State(), True)
        res = apply_request(maint, "alice", 3600, now=fixed_now)

        assert res.ok is False
        assert res.error_code == "maintenance"

    def test_release_handover_and_unbook_and_noop(self, fixed_now: datetime):
        state = State(
            holder=Holder(
                user="alice",
                since=fixed_now,
                expires=fixed_now + timedelta(hours=2),
                desktop=True,
            ),
            queue=(
                QueueEntry(
                    user="bob",
                    duration_s=3600,
                    requested_at=fixed_now,
                    desktop=True,
                ),
                QueueEntry(
                    user="carol",
                    duration_s=1800,
                    requested_at=fixed_now,
                    desktop=False,
                ),
            ),
        )

        # Carol cancels her booking.
        unbook = apply_release(state, "carol", now=fixed_now)
        assert unbook.status == "unbooked"
        assert [e.user for e in unbook.state.queue] == ["bob"]

        # Non-holder non-queued user is an idempotent noop.
        noop = apply_release(unbook.state, "dave", now=fixed_now)
        assert noop.status == "noop"

        # Alice releases -> hands over to Bob.
        later = fixed_now + timedelta(minutes=30)
        handover = apply_release(noop.state, "alice", now=later)
        assert handover.status == "handover"
        assert handover.stop_holder_processes is True
        assert handover.teardown_old_desktop is True
        assert handover.setup_new_desktop is True
        assert handover.state.holder is not None
        assert handover.state.holder.user == "bob"
        assert handover.state.holder.expires == later + timedelta(seconds=3600)
        assert handover.state.last_holder == "alice"
        assert handover.events[0].kind == "handover"
        assert handover.events[0].user == "bob"
        assert handover.events[0].payload["old_user"] == "alice"
        assert handover.events[0].payload["new_user"] == "bob"

        # Admin releases Bob with empty queue -> processes NOT stopped.
        released = apply_release(handover.state, "gop", admin=True, now=later)
        assert released.status == "released"
        assert released.stop_holder_processes is False
        assert released.teardown_old_desktop is True
        assert released.state.holder is None
        assert released.state.last_holder == "bob"
        assert released.events[0].kind == "released"

    def test_tick_expiring_once_then_expired_and_handover(self, fixed_now: datetime):
        state = State(
            holder=Holder(
                user="alice",
                since=fixed_now,
                expires=fixed_now + timedelta(hours=2),
                desktop=True,
            ),
            queue=(
                QueueEntry(
                    user="bob",
                    duration_s=3600,
                    requested_at=fixed_now,
                    desktop=False,
                ),
            ),
        )

        # 30 minutes remaining (< 1h) -> emits expiring once.
        t1 = apply_tick(
            state,
            now=fixed_now + timedelta(minutes=90),
            notify_expiring_before_s=3600,
        )
        assert len(t1.events) == 1
        assert t1.events[0].kind == "expiring"
        assert t1.events[0].payload["has_queue"] is True
        assert t1.state.holder is not None
        assert t1.state.holder.expiring_notified is True

        # Next tick 10 minutes later -> no duplicate expiring event.
        t2 = apply_tick(
            t1.state,
            now=fixed_now + timedelta(minutes=100),
            notify_expiring_before_s=3600,
        )
        assert t2.events == ()

        # At expiry -> hands over to Bob.
        t3 = apply_tick(
            t2.state,
            now=fixed_now + timedelta(hours=2),
            notify_expiring_before_s=3600,
        )
        assert t3.stop_holder_processes is True
        assert t3.teardown_old_desktop is True
        assert t3.state.holder is not None
        assert t3.state.holder.user == "bob"
        assert t3.events[0].kind == "handover"

        # When Bob expires with empty queue -> expired event, processes stay alive.
        t4 = apply_tick(
            t3.state,
            now=fixed_now + timedelta(hours=3),
            notify_expiring_before_s=3600,
        )
        assert t4.stop_holder_processes is False
        assert t4.state.holder is None
        assert t4.state.last_holder == "bob"
        assert t4.events[0].kind == "expired"

    def test_disable_and_wipe_clear_last_holder_and_handover(self, fixed_now: datetime):
        state = State(
            holder=Holder(
                user="alice", since=fixed_now, expires=fixed_now + timedelta(hours=1)
            ),
            queue=(QueueEntry(user="bob", duration_s=1800, requested_at=fixed_now),),
            last_holder="alice",
        )
        res = apply_disable(state, "alice", now=fixed_now)
        assert res.released is True
        assert res.was_holder is True
        assert res.was_last_holder is True
        assert res.state.holder is not None
        assert res.state.holder.user == "bob"
        assert res.state.last_holder is None

        wipe_bob = apply_wipe(res.state, "bob", now=fixed_now)
        assert wipe_bob.released is True
        assert wipe_bob.state.holder is None
        assert wipe_bob.state.last_holder is None

    def test_build_banner_reflects_state(self, fixed_now: datetime):
        assert "IDLE" in build_banner(State())
        assert "MAINTENANCE" in build_banner(State(maintenance=True))
        occupied = State(
            holder=Holder(
                user="alice",
                since=fixed_now,
                expires=fixed_now + timedelta(hours=1),
            ),
            queue=(QueueEntry(user="bob", duration_s=1800, requested_at=fixed_now),),
        )
        banner = build_banner(occupied, now=fixed_now)
        assert "alice" in banner
        assert "queue: 1" in banner


class TestStateStore:
    def test_lock_save_load_keys_admins_events(
        self, tmp_path: Path, fixed_now: datetime
    ):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")

        with store.lock():
            assert store.lock_path.exists()
            state = State(
                holder=Holder(
                    user="alice",
                    since=fixed_now,
                    expires=fixed_now + timedelta(hours=1),
                )
            )
            store.save_state(state)
            store.save_banner(state, now=fixed_now)
            rec1 = store.append_event("booked", "alice", {"position": 1}, now=fixed_now)
            rec2 = store.append_event("expired", "alice", {}, now=fixed_now)

        assert (store.lock_path.stat().st_mode & 0o777) == 0o600
        assert (store.state_path.stat().st_mode & 0o777) == 0o644
        assert store.load_state().holder is not None
        assert store.load_state().holder.user == "alice"  # type: ignore[union-attr]

        assert store.save_admins(["gop", "# comment", "alice", "gop"]) == 2
        assert store.load_admins() == {"gop", "alice"}

        assert (
            store.save_keys("alice", "ssh-ed25519 AAAA test@host\n\n# comment\n") == 1
        )
        assert store.load_keys("alice") == ["ssh-ed25519 AAAA test@host"]
        assert store.remove_keys("alice") is True
        assert store.remove_keys("alice") is False
        assert store.load_keys("alice") is None

        events, last_seq = store.read_events(since=rec1.seq)
        assert last_seq == rec2.seq
        assert [e.seq for e in events] == [rec2.seq]

    def test_corrupt_state_file_detected_on_load(self, tmp_path: Path):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.state_path.parent.mkdir(parents=True, exist_ok=True)
        store.state_path.write_text("{corrupt", encoding="utf-8")

        loaded, problem = store.load_state_status()
        assert problem == "corrupt"
        assert loaded.corrupted is True
        assert loaded.holder is None

    def test_invalid_utf8_bytes_in_state_file_treated_as_corrupted(
        self, tmp_path: Path
    ):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.state_path.parent.mkdir(parents=True, exist_ok=True)
        store.state_path.write_bytes(b"\xff\xfe\x00\x80")

        loaded, problem = store.load_state_status()
        assert problem is not None
        assert problem.startswith("unreadable:")
        assert loaded.corrupted is True
        assert loaded.holder is None

    def test_load_storage_volumes_missing_and_malformed_return_empty(
        self, tmp_path: Path
    ):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        assert store.load_storage_volumes() == ()

        store.storage_path.parent.mkdir(parents=True, exist_ok=True)
        store.storage_path.write_text("{corrupt", encoding="utf-8")
        assert store.load_storage_volumes() == ()

        store.storage_path.write_bytes(b"\xff\xfe\x00\x80")
        assert store.load_storage_volumes() == ()

        store.storage_path.write_text(json.dumps(["not", "dict"]), encoding="utf-8")
        assert store.load_storage_volumes() == ()

        store.storage_path.write_text(
            json.dumps({"volumes": "not-a-list"}), encoding="utf-8"
        )
        assert store.load_storage_volumes() == ()

    def test_load_storage_volumes_valid_unified_and_legacy_and_rejects_invalid(
        self, tmp_path: Path
    ):
        store = StateStore(root=tmp_path / "etc", var_dir=tmp_path / "var")
        store.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "volumes": [
                # Unified schema entries (managed_local default True, explicit True/False).
                {"name": "nas", "target": "/nas/users/{user}", "managed_local": False},
                {
                    "name": "datasets",
                    "target": "/nas/datasets",
                    "managed_local": False,
                },
                {
                    "name": "archive",
                    "target": "/mnt/archive/users/{user}",
                    "managed_local": True,
                },
                {
                    "name": "scratch_01",
                    "target": "/mnt/scratch/users/{user}",
                },
                # Legacy base_dir backward compatibility (trailing slash stripped).
                {"name": "legacy_vol", "base_dir": "/mnt/legacy/users/"},
                # Duplicate name ignored.
                {
                    "name": "archive",
                    "target": "/mnt/other/users/{user}",
                    "managed_local": True,
                },
                # Reserved names: "all" and "lost+found" always rejected;
                # "nas" and "datasets" rejected when managed_local=True or legacy.
                {"name": "all", "target": "/nas/all", "managed_local": False},
                {"name": "lost+found", "target": "/nas/lf", "managed_local": False},
                {
                    "name": "nas",
                    "target": "/mnt/nas/users/{user}",
                    "managed_local": True,
                },
                {
                    "name": "datasets",
                    "target": "/mnt/datasets/users/{user}",
                    "managed_local": True,
                },
                {"name": "nas", "base_dir": "/mnt/nas/users"},
                {"name": "datasets", "base_dir": "/mnt/datasets/users"},
                # Invalid / traversal volume names ignored.
                {"name": ".ssh", "target": "/mnt/ssh/users/{user}"},
                {"name": "../evil", "target": "/mnt/evil/users/{user}"},
                {"name": "UPPER", "target": "/mnt/upper/users/{user}"},
                # Non-bool managed_local strictly rejected (including int 1/0).
                {
                    "name": "int_true",
                    "target": "/mnt/x/users/{user}",
                    "managed_local": 1,
                },
                {"name": "int_false", "target": "/nas/x", "managed_local": 0},
                {
                    "name": "str_bool",
                    "target": "/mnt/x/users/{user}",
                    "managed_local": "false",
                },
                # Invalid target paths: empty, NUL, relative, leading //, trailing /, . / .., bad braces.
                {"name": "empty_t", "target": "", "managed_local": False},
                {"name": "nul_t", "target": "/nas/a\x00b", "managed_local": False},
                {"name": "rel_t", "target": "nas/datasets", "managed_local": False},
                {
                    "name": "dbl_slash",
                    "target": "//nas/datasets",
                    "managed_local": False,
                },
                {
                    "name": "trail_slash",
                    "target": "/nas/datasets/",
                    "managed_local": False,
                },
                {
                    "name": "dot_seg",
                    "target": "/nas/./datasets",
                    "managed_local": False,
                },
                {
                    "name": "dotdot_seg",
                    "target": "/nas/../etc/passwd",
                    "managed_local": False,
                },
                {
                    "name": "bad_brace1",
                    "target": "/nas/{other}",
                    "managed_local": False,
                },
                {"name": "bad_brace2", "target": "/nas/{user", "managed_local": False},
                {"name": "bad_brace3", "target": "/nas/user}", "managed_local": False},
                # managed_local=True per-user safety checks.
                {
                    "name": "no_placeholder",
                    "target": "/mnt/shared",
                    "managed_local": True,
                },
                {
                    "name": "two_placeholders",
                    "target": "/mnt/{user}/{user}",
                    "managed_local": True,
                },
                {
                    "name": "user_in_parent",
                    "target": "/mnt/{user}/sub",
                    "managed_local": True,
                },
                {
                    "name": "root_parent",
                    "target": "/{user}",
                    "managed_local": True,
                },
                {
                    "name": "partial_seg",
                    "target": "/mnt/archive/prefix_{user}",
                    "managed_local": True,
                },
                # Legacy base_dir rejections.
                {"name": "leg_rel", "base_dir": "relative/users"},
                {"name": "leg_trav", "base_dir": "/mnt/../etc"},
                {"name": "leg_dbl", "base_dir": "//mnt/archive/users"},
                {"name": "leg_brace", "base_dir": "/mnt/{user}/users"},
                {"name": "leg_root", "base_dir": "/"},
                # Wrong shapes ignored.
                "not-a-dict",
                {"name": "missing_target"},
            ]
        }
        store.storage_path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = store.load_storage_volumes()
        assert loaded == (
            StorageVolumeSpec(
                name="nas",
                target_template="/nas/users/{user}",
                managed_local=False,
            ),
            StorageVolumeSpec(
                name="datasets",
                target_template="/nas/datasets",
                managed_local=False,
            ),
            StorageVolumeSpec(
                name="archive",
                target_template="/mnt/archive/users/{user}",
                managed_local=True,
            ),
            StorageVolumeSpec(
                name="scratch_01",
                target_template="/mnt/scratch/users/{user}",
                managed_local=True,
            ),
            StorageVolumeSpec(
                name="legacy_vol",
                target_template="/mnt/legacy/users/{user}",
                managed_local=True,
            ),
        )
        assert loaded[0].resolve_target("alice") == Path("/nas/users/alice")
        assert loaded[1].resolve_target("alice") == Path("/nas/datasets")
        assert loaded[2].resolve_target("alice") == Path("/mnt/archive/users/alice")
        with pytest.raises(ValueError, match="Invalid username"):
            loaded[0].resolve_target("../evil")
