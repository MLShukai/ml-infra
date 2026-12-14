"""Tests for ``agent/packages.py`` APT validation, safety checks, and ``pkg-apply``."""

import os
from datetime import datetime
from pathlib import Path

import pytest

from agent.packages import (
    PackagesState,
    load_packages_state,
    parse_apt_cache_policy,
    parse_apt_cache_show,
    parse_apt_simulate_removals,
    pkg_apply,
    pkg_check,
    pkg_check_remove,
    save_packages_state,
    validate_package_name,
)
from agent.system import CommandResult
from tests.agent.conftest import FakeCommandRunner


class TestPackageValidationAndParsers:
    @pytest.mark.parametrize("name", ["jq", "build-essential", "g++", "python3.12"])
    def test_accepts_valid_package_names(self, name: str):
        assert validate_package_name(name) == name

    @pytest.mark.parametrize("name", ["", "Jq", "-bad", "foo bar", "pkg;rm", "a"])
    def test_rejects_invalid_package_names(self, name: str):
        with pytest.raises(ValueError, match="Invalid package name"):
            validate_package_name(name)

    def test_parses_apt_cache_and_simulate_output(self):
        policy = "jq:\n  Installed: (none)\n  Candidate: 1.7.1-3\n"
        assert parse_apt_cache_policy(policy) == (True, "1.7.1-3")
        assert parse_apt_cache_policy("Candidate: (none)\n") == (False, None)

        show = "Package: jq\nDescription-en: lightweight and flexible command-line JSON processor\n"
        assert (
            parse_apt_cache_show(show)
            == "lightweight and flexible command-line JSON processor"
        )

        sim = "Inst foo\nRemv extra-pkg [1.0]\nRemv curl [8.5.0-2]\n"
        assert parse_apt_simulate_removals(sim) == ["extra-pkg", "curl"]


class TestPkgCheckAndApply:
    def test_pkg_check_and_pkg_check_remove(
        self, tmp_path: Path, fake_runner: FakeCommandRunner
    ):
        pkg_path = tmp_path / "packages.json"
        save_packages_state(
            pkg_path, PackagesState(base=("curl", "git"), extra=("ripgrep",))
        )

        fake_runner.when(
            ["apt-cache", "policy", "jq"],
            CommandResult(
                returncode=0, stdout="jq:\n  Installed: (none)\n  Candidate: 1.7-1\n"
            ),
        )
        fake_runner.when(
            ["apt-cache", "show", "jq"],
            CommandResult(returncode=0, stdout="Description-en: JSON processor\n"),
        )

        res = pkg_check(fake_runner, "jq", packages_path=pkg_path)
        assert res == {
            "ok": True,
            "name": "jq",
            "found": True,
            "version": "1.7-1",
            "description": "JSON processor",
            "is_base": False,
        }

        fake_runner.when(
            ["apt-get", "-s", "remove", "libssl3"],
            CommandResult(returncode=0, stdout="Remv libssl3 [3.0]\nRemv curl [8.5]\n"),
        )
        rem_res = pkg_check_remove(fake_runner, "libssl3", packages_path=pkg_path)
        assert rem_res == {
            "ok": True,
            "name": "libssl3",
            "safe": False,
            "blocked_by_base": ["curl"],
        }

    def test_pkg_apply_isolates_conflicting_removal_and_is_idempotent(
        self, tmp_path: Path, fake_runner: FakeCommandRunner, fixed_now: datetime
    ):
        root = tmp_path / "etc"
        root.mkdir()
        save_packages_state(
            root / "packages.json",
            PackagesState(base=("curl",), extra=("safe-old", "conflict-old")),
        )

        # Stale apt lists (>1h old) triggers apt-get update once.
        apt_lists = tmp_path / "apt-lists"
        apt_lists.mkdir()
        stale_file = apt_lists / "deb.debian.org_Packages"
        stale_file.write_text("", encoding="utf-8")
        stale_ts = fixed_now.timestamp() - 7200
        os.utime(stale_file, (stale_ts, stale_ts))

        fake_runner.when(
            ["apt-cache", "policy", "jq"],
            CommandResult(
                returncode=0, stdout="  Installed: 1.7.1-3\n  Candidate: 1.7.1-3\n"
            ),
        )
        fake_runner.when(
            ["apt-get", "-s", "remove", "conflict-old"],
            CommandResult(
                returncode=0, stdout="Remv conflict-old [1.0]\nRemv curl [8.5]\n"
            ),
        )
        fake_runner.when(
            ["apt-get", "-s", "remove", "safe-old"],
            CommandResult(returncode=0, stdout="Remv safe-old [1.0]\n"),
        )

        res = pkg_apply(
            fake_runner,
            desired_base=["curl"],
            desired_extra=["jq"],
            root=root,
            now=fixed_now,
            apt_lists_dir=apt_lists,
        )

        assert res["ok"] is True
        by_name = {item["name"]: item for item in res["results"]}  # type: ignore[index]
        assert by_name["jq"]["state"] == "installed"
        assert by_name["jq"]["version"] == "1.7.1-3"
        assert by_name["safe-old"]["state"] == "removed"
        assert by_name["conflict-old"]["state"] == "failed"
        assert "curl" in str(by_name["conflict-old"]["message"])

        # Never invokes autoremove.
        assert not any("autoremove" in call.args for call in fake_runner.calls)
        assert any(call.args == ("apt-get", "update") for call in fake_runner.calls)

        persisted = load_packages_state(root / "packages.json")
        assert persisted.base == ("curl",)
        assert "jq" in persisted.extra
        assert "safe-old" not in persisted.extra
        # Conflicting removal stays tracked in extra so it isn't forgotten.
        assert "conflict-old" in persisted.extra

        # Re-applying with same desired set minus conflict-old is idempotent no-op.
        fake_runner.calls.clear()
        os.utime(stale_file, (fixed_now.timestamp(), fixed_now.timestamp()))
        res2 = pkg_apply(
            fake_runner,
            desired_base=["curl"],
            desired_extra=["jq", "conflict-old"],
            root=root,
            now=fixed_now,
            apt_lists_dir=apt_lists,
        )
        assert res2 == {"ok": True, "results": []}
        assert fake_runner.calls == []
