"""APT package validation, safety checks, and locked application."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from agent.system import CommandRunner, atomic_write_text, flock_exclusive

PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
_REMV_LINE_RE = re.compile(r"^Remv\s+([^\s\[]+)")
_APT_CACHE_MAX_AGE_S = 3600


def validate_package_name(name: str) -> str:
    """Validate an APT package name against ``^[a-z0-9][a-z0-9+.-]+$``."""
    if not PACKAGE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid package name: {name!r}")
    return name


def _dedupe_validate(names: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in names:
        name = validate_package_name(raw)
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    return tuple(cleaned)


@dataclass(frozen=True, slots=True)
class PackagesState:
    """Persisted record of mlgate-managed base and extra packages."""

    base: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "base": list(self.base),
            "extra": list(self.extra),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"


def load_packages_state(path: Path) -> PackagesState:
    """Load ``/etc/mlgate/packages.json``, returning empty sets if missing/invalid."""
    if not path.is_file():
        return PackagesState()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return PackagesState()
    if not isinstance(loaded, dict):
        return PackagesState()
    data = cast(dict[str, object], loaded)
    base_raw = data.get("base", [])
    extra_raw = data.get("extra", [])
    base = (
        tuple(x for x in cast(list[object], base_raw) if isinstance(x, str))
        if isinstance(base_raw, list)
        else ()
    )
    extra = (
        tuple(x for x in cast(list[object], extra_raw) if isinstance(x, str))
        if isinstance(extra_raw, list)
        else ()
    )
    return PackagesState(base=base, extra=extra)


def save_packages_state(path: Path, state: PackagesState) -> None:
    """Atomically write ``/etc/mlgate/packages.json``."""
    atomic_write_text(path, state.to_json(), mode=0o644)


def parse_apt_cache_policy(output: str) -> tuple[bool, str | None]:
    """Parse ``apt-cache policy <pkg>`` output for candidate availability and version."""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Candidate:"):
            candidate = stripped.split(":", 1)[1].strip()
            if not candidate or candidate == "(none)":
                return False, None
            return True, candidate
    return False, None


def parse_apt_cache_installed(output: str) -> str | None:
    """Parse ``apt-cache policy <pkg>`` output for currently installed version."""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Installed:"):
            installed = stripped.split(":", 1)[1].strip()
            if not installed or installed == "(none)":
                return None
            return installed
    return None


def parse_apt_cache_show(output: str) -> str | None:
    """Parse ``apt-cache show <pkg>`` output for the summary description."""
    for line in output.splitlines():
        if line.startswith("Description-en:") or line.startswith("Description:"):
            summary = line.split(":", 1)[1].strip()
            return summary or None
    return None


def parse_apt_simulate_removals(output: str) -> list[str]:
    """Parse ``apt-get -s remove <pkg>`` output for packages marked ``Remv``."""
    removed: list[str] = []
    seen: set[str] = set()
    for line in output.splitlines():
        match = _REMV_LINE_RE.match(line.strip())
        if match:
            pkg = match.group(1)
            if pkg not in seen:
                seen.add(pkg)
                removed.append(pkg)
    return removed


def pkg_check(
    runner: CommandRunner,
    name: str,
    *,
    packages_path: Path,
) -> dict[str, object]:
    """Check APT availability, candidate version, summary, and base membership."""
    validate_package_name(name)
    state = load_packages_state(packages_path)
    is_base = name in set(state.base)

    policy_res = runner.run(["apt-cache", "policy", name])
    found = False
    version: str | None = None
    if policy_res.returncode == 0:
        found, version = parse_apt_cache_policy(policy_res.stdout)

    description: str | None = None
    if found:
        show_res = runner.run(["apt-cache", "show", name])
        if show_res.returncode == 0:
            description = parse_apt_cache_show(show_res.stdout)

    return {
        "ok": True,
        "name": name,
        "found": found,
        "version": version,
        "description": description,
        "is_base": is_base,
    }


def pkg_check_remove(
    runner: CommandRunner,
    name: str,
    *,
    packages_path: Path,
) -> dict[str, object]:
    """Simulate package removal and detect any base packages that would be removed."""
    validate_package_name(name)
    state = load_packages_state(packages_path)
    base_set = set(state.base)

    sim_res = runner.run(["apt-get", "-s", "remove", name])
    removed = parse_apt_simulate_removals(sim_res.stdout)
    blocked = sorted(pkg for pkg in removed if pkg in base_set)
    return {
        "ok": True,
        "name": name,
        "safe": len(blocked) == 0,
        "blocked_by_base": blocked,
    }


def _is_apt_cache_stale(apt_lists_dir: Path, now: datetime) -> bool:
    if not apt_lists_dir.is_dir():
        return True
    newest_mtime: float | None = None
    try:
        for entry in apt_lists_dir.iterdir():
            if entry.name in {"lock", "partial"}:
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if newest_mtime is None or mtime > newest_mtime:
                newest_mtime = mtime
    except OSError:
        return True
    if newest_mtime is None:
        return True
    return (now.timestamp() - newest_mtime) > _APT_CACHE_MAX_AGE_S


def _lookup_installed_version(runner: CommandRunner, name: str) -> str | None:
    res = runner.run(["apt-cache", "policy", name])
    if res.returncode != 0:
        return None
    installed = parse_apt_cache_installed(res.stdout)
    if installed is not None:
        return installed
    _, candidate = parse_apt_cache_policy(res.stdout)
    return candidate


def _install_packages(
    runner: CommandRunner,
    to_install: Sequence[str],
) -> tuple[list[dict[str, object]], set[str]]:
    if not to_install:
        return [], set()

    results: list[dict[str, object]] = []
    failed: set[str] = set()
    apt_env = {"DEBIAN_FRONTEND": "noninteractive"}

    if len(to_install) > 1:
        batch_res = runner.run(
            [
                "apt-get",
                "install",
                "-y",
                "-o",
                "DPkg::Lock::Timeout=600",
                *to_install,
            ],
            env=apt_env,
        )
        if batch_res.returncode == 0:
            for pkg in to_install:
                results.append(
                    {
                        "name": pkg,
                        "state": "installed",
                        "version": _lookup_installed_version(runner, pkg),
                        "message": "installed",
                    }
                )
            return results, failed

    for pkg in to_install:
        res = runner.run(
            [
                "apt-get",
                "install",
                "-y",
                "-o",
                "DPkg::Lock::Timeout=600",
                pkg,
            ],
            env=apt_env,
        )
        if res.returncode == 0:
            results.append(
                {
                    "name": pkg,
                    "state": "installed",
                    "version": _lookup_installed_version(runner, pkg),
                    "message": "installed",
                }
            )
        else:
            failed.add(pkg)
            msg = res.stderr.strip() or res.stdout.strip() or "apt-get install failed"
            results.append(
                {
                    "name": pkg,
                    "state": "failed",
                    "version": None,
                    "message": msg,
                }
            )
    return results, failed


def pkg_apply(
    runner: CommandRunner,
    desired_base: Sequence[str],
    desired_extra: Sequence[str],
    *,
    root: Path,
    now: datetime,
    apt_lists_dir: Path = Path("/var/lib/apt/lists"),
) -> dict[str, object]:
    """Synchronize installed APT packages with desired base/extra sets under ``pkg.lock``."""
    clean_base = _dedupe_validate(desired_base)
    clean_extra = _dedupe_validate(desired_extra)
    packages_path = root / "packages.json"
    pkg_lock_path = root / "pkg.lock"

    with flock_exclusive(pkg_lock_path, mode=0o600):
        current = load_packages_state(packages_path)
        current_all = set(current.base) | set(current.extra)
        desired_base_set = set(clean_base)
        desired_all = desired_base_set | set(clean_extra)

        to_install = sorted(desired_all - current_all)
        to_remove = sorted(current_all - desired_all)

        if to_install and _is_apt_cache_stale(apt_lists_dir, now):
            runner.run(["apt-get", "update"], env={"DEBIAN_FRONTEND": "noninteractive"})

        install_results, failed_installs = _install_packages(runner, to_install)

        remove_results: list[dict[str, object]] = []
        failed_removals: set[str] = set()
        apt_env = {"DEBIAN_FRONTEND": "noninteractive"}

        for pkg in to_remove:
            sim_res = runner.run(["apt-get", "-s", "remove", pkg])
            simulated = parse_apt_simulate_removals(sim_res.stdout)
            conflicts = sorted(p for p in simulated if p in desired_base_set)
            if conflicts:
                failed_removals.add(pkg)
                remove_results.append(
                    {
                        "name": pkg,
                        "state": "failed",
                        "version": None,
                        "message": (
                            "removal would remove base packages: "
                            + ", ".join(conflicts)
                        ),
                    }
                )
                continue

            rem_res = runner.run(
                [
                    "apt-get",
                    "remove",
                    "-y",
                    "-o",
                    "DPkg::Lock::Timeout=600",
                    pkg,
                ],
                env=apt_env,
            )
            if rem_res.returncode == 0:
                remove_results.append(
                    {
                        "name": pkg,
                        "state": "removed",
                        "version": None,
                        "message": "removed",
                    }
                )
            else:
                failed_removals.add(pkg)
                msg = (
                    rem_res.stderr.strip()
                    or rem_res.stdout.strip()
                    or "apt-get remove failed"
                )
                remove_results.append(
                    {
                        "name": pkg,
                        "state": "failed",
                        "version": None,
                        "message": msg,
                    }
                )

        next_base_list = [p for p in clean_base if p not in failed_installs]
        for pkg in current.base:
            if pkg in failed_removals and pkg not in next_base_list:
                next_base_list.append(pkg)
        next_base_set = set(next_base_list)

        next_extra_list = [
            p
            for p in clean_extra
            if p not in failed_installs and p not in next_base_set
        ]
        for pkg in current.extra:
            if (
                pkg in failed_removals
                and pkg not in next_base_set
                and pkg not in next_extra_list
            ):
                next_extra_list.append(pkg)

        save_packages_state(
            packages_path,
            PackagesState(
                base=tuple(next_base_list),
                extra=tuple(next_extra_list),
            ),
        )

        return {
            "ok": True,
            "results": [*install_results, *remove_results],
        }
