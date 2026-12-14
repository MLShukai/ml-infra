"""``mlgate`` machine-side CLI entrypoint emitting single-line JSON."""

import argparse
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast

from agent.cgroup import (
    collect_process_attributions,
    inspect_docker_containers,
    resolve_container_owner,
    scan_proc_cgroups,
    stop_non_keep_containers,
    stop_user_slice,
)
from agent.desktop import GDM_CONF_PATH, disable_desktop, enable_desktop
from agent.metrics import (
    collect_gpu_metrics,
    format_metrics,
    parse_logged_in_users,
    write_metrics_file,
)
from agent.packages import pkg_apply, pkg_check, pkg_check_remove
from agent.state import (
    AgentConfig,
    Holder,
    PendingEvent,
    StateStore,
    StorageVolumeSpec,
    apply_disable,
    apply_maintenance,
    apply_release,
    apply_request,
    apply_tick,
    apply_wipe,
    format_iso,
    validate_uid,
    validate_username,
)
from agent.system import (
    CommandError,
    CommandRunner,
    SubprocessRunner,
    atomic_write_text,
)

_DEFAULT_ROOT = Path("/etc/mlgate")
_DEFAULT_VAR_DIR = Path("/var/lib/mlgate")
_DEFAULT_PROM_PATH = Path("/var/lib/prometheus/node-exporter/mlgate.prom")
_DEFAULT_PROC_ROOT = Path("/proc")
_DEFAULT_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_DEFAULT_REBOOT_REQUIRED_PATH = Path("/run/reboot-required")
_DEFAULT_NAS_PATH = Path("/nas")
_DEFAULT_APT_LISTS_DIR = Path("/var/lib/apt/lists")
_DEFAULT_HOME_ROOT = Path("/home")

_SUDO_REBOOT_RE = re.compile(
    r"^\s*([a-z][a-z0-9_-]{1,31})\s*:\s*.*COMMAND=/(?:usr/)?sbin/reboot(?:\s|$)"
)


def _extract_global_flags(
    argv: Sequence[str],
) -> tuple[Path, Path, Path, list[str]]:
    """Extract ``--root``, ``--var-dir``, and ``--prom-path`` from any position."""
    root = _DEFAULT_ROOT
    var_dir = _DEFAULT_VAR_DIR
    prom_path = _DEFAULT_PROM_PATH
    remaining: list[str] = []

    idx = 0
    items = list(argv)
    while idx < len(items):
        arg = items[idx]
        if arg == "--root" and idx + 1 < len(items):
            root = Path(items[idx + 1])
            idx += 2
        elif arg.startswith("--root="):
            root = Path(arg.split("=", 1)[1])
            idx += 1
        elif arg == "--var-dir" and idx + 1 < len(items):
            var_dir = Path(items[idx + 1])
            idx += 2
        elif arg.startswith("--var-dir="):
            var_dir = Path(arg.split("=", 1)[1])
            idx += 1
        elif arg == "--prom-path" and idx + 1 < len(items):
            prom_path = Path(items[idx + 1])
            idx += 2
        elif arg.startswith("--prom-path="):
            prom_path = Path(arg.split("=", 1)[1])
            idx += 1
        else:
            remaining.append(arg)
            idx += 1

    return root, var_dir, prom_path, remaining


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mlgate", add_help=True)
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("account-create")
    p_create.add_argument("user")
    p_create.add_argument("uid", type=int)
    p_create.add_argument("--amd", action="store_true")

    p_keys = sub.add_parser("keys-set")
    p_keys.add_argument("user")

    sub.add_parser("admins-set")

    p_disable = sub.add_parser("account-disable")
    p_disable.add_argument("user")

    p_enable = sub.add_parser("account-enable")
    p_enable.add_argument("user")

    p_purge = sub.add_parser("account-purge")
    p_purge.add_argument("user")

    sub.add_parser("accounts")
    sub.add_parser("config-set")

    p_req = sub.add_parser("request")
    p_req.add_argument("user")
    p_req.add_argument("seconds", type=int)
    p_req.add_argument("--desktop", action="store_true")

    p_rel = sub.add_parser("release")
    p_rel.add_argument("user")
    p_rel.add_argument("--admin", action="store_true")

    p_wipe = sub.add_parser("wipe")
    p_wipe.add_argument("user")

    sub.add_parser("tick")
    sub.add_parser("boot-recover")

    p_events = sub.add_parser("events")
    p_events.add_argument("--since", type=int, default=0)

    p_maint = sub.add_parser("maintenance")
    p_maint.add_argument("mode", choices=["on", "off"])

    p_desk = sub.add_parser("desktop")
    p_desk.add_argument("mode", choices=["on", "off"])
    p_desk.add_argument("user")
    p_desk.add_argument("--admin", action="store_true")

    sub.add_parser("status")

    p_pkg_check = sub.add_parser("pkg-check")
    p_pkg_check.add_argument("name")

    p_pkg_rem = sub.add_parser("pkg-check-remove")
    p_pkg_rem.add_argument("name")

    sub.add_parser("pkg-apply")

    return parser


def _emit_events_with_handover_desktop(
    store: StateStore,
    runner: CommandRunner,
    events: Sequence[PendingEvent],
    *,
    new_holder: Holder | None,
    setup_new_desktop: bool,
    gdm_conf_path: Path,
    now: datetime,
) -> tuple[list[int], dict[str, object] | None, str | None]:
    emitted_seqs: list[int] = []
    desktop_credentials: dict[str, object] | None = None
    desktop_error: str | None = None
    for event in events:
        payload = dict(event.payload)
        if event.kind == "handover" and setup_new_desktop and new_holder is not None:
            try:
                creds = enable_desktop(
                    runner, new_holder.user, gdm_conf_path=gdm_conf_path
                )
                desktop_credentials = creds.to_dict()
                payload["desktop_credentials"] = desktop_credentials
            except (CommandError, RuntimeError) as exc:
                desktop_error = str(exc)
                payload["desktop_error"] = desktop_error
        record = store.append_event(event.kind, event.user, payload, now=now)
        emitted_seqs.append(record.seq)
    return emitted_seqs, desktop_credentials, desktop_error


def _record_sudo_reboot_if_new_boot(
    store: StateStore,
    runner: CommandRunner,
    *,
    boot_id_path: Path,
    now: datetime,
) -> int:
    if not boot_id_path.is_file():
        return 0
    try:
        current_boot_id = boot_id_path.read_text(encoding="utf-8").strip()
    except OSError:
        return 0
    if not current_boot_id:
        return 0

    prev_boot_id = ""
    if store.last_boot_id_path.is_file():
        try:
            prev_boot_id = store.last_boot_id_path.read_text(encoding="utf-8").strip()
        except OSError:
            prev_boot_id = ""

    if current_boot_id == prev_boot_id:
        return 0

    emitted = 0
    journal_res = runner.run(["journalctl", "-b", "-1", "_COMM=sudo", "-o", "cat"])
    if journal_res.returncode == 0:
        reboot_user: str | None = None
        for line in journal_res.stdout.splitlines():
            match = _SUDO_REBOOT_RE.match(line)
            if match:
                reboot_user = match.group(1)
        if reboot_user is not None:
            store.append_event(
                "reboot",
                reboot_user,
                {"reason": "user_sudo", "user": reboot_user},
                now=now,
            )
            emitted = 1

    atomic_write_text(store.last_boot_id_path, current_boot_id + "\n", mode=0o644)
    return emitted


def _is_nas_healthy(runner: CommandRunner, nas_path: Path) -> bool:
    if not nas_path.exists():
        return False
    mp_res = runner.run(["mountpoint", "-q", str(nas_path)])
    if mp_res.returncode != 0:
        return False
    stat_res = runner.run(["timeout", "5", "stat", "-f", str(nas_path)])
    return stat_res.returncode == 0


def _check_and_heal_nas(runner: CommandRunner, nas_path: Path) -> bool:
    if not nas_path.exists():
        return False
    if _is_nas_healthy(runner, nas_path):
        return True
    runner.run(["umount", "-l", str(nas_path)])
    runner.run(["mount", str(nas_path)])
    return _is_nas_healthy(runner, nas_path)


def _check_reboot_required(
    reboot_required_path: Path, now: datetime
) -> tuple[int, bool]:
    if not reboot_required_path.exists():
        return 0, False
    try:
        mtime = reboot_required_path.stat().st_mtime
    except OSError:
        return 0, True
    days = max(0, int((now.timestamp() - mtime) // 86400))
    return days, True


def _ensure_user_storage_volumes(
    user: str,
    uid: int,
    volumes: Sequence[StorageVolumeSpec],
    *,
    home_root: Path = _DEFAULT_HOME_ROOT,
) -> None:
    if not volumes:
        return
    user_home = home_root / user
    user_home.mkdir(parents=True, exist_ok=True)
    for vol in volumes:
        target = vol.resolve_target(user)
        if vol.managed_local:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise ValueError(f"Refusing non-directory volume path {target}")
            target.mkdir(exist_ok=True)
            os.chown(target, uid, uid)
            os.chmod(target, 0o700)

        link_path = user_home / vol.name
        if link_path.is_symlink():
            if os.readlink(link_path) != str(target):
                link_path.unlink()
                link_path.symlink_to(target)
            os.lchown(link_path, uid, uid)
        elif link_path.exists():
            raise ValueError(f"Refusing to overwrite non-symlink path {link_path}")
        else:
            link_path.symlink_to(target)
            os.lchown(link_path, uid, uid)


def _remove_user_storage_volumes(
    user: str,
    volumes: Sequence[StorageVolumeSpec],
) -> None:
    for vol in volumes:
        if not vol.managed_local:
            continue
        target = vol.resolve_target(user)
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            if target.resolve().parent != target.parent.resolve():
                raise ValueError(
                    f"Refusing to remove path outside volume base directory: {target}"
                )
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()


def _handle_account_create(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    stdin_text: str,
    *,
    home_root: Path = _DEFAULT_HOME_ROOT,
) -> dict[str, object]:
    user = validate_username(args.user)
    uid = validate_uid(args.uid)
    config = store.load_config()
    existing_uid = runner.lookup_uid(user)

    if existing_uid is None:
        runner.run(["groupadd", "-g", str(uid), user], check=True)
        groups = (
            "mlusers,docker,systemd-journal,render,video"
            if (args.amd or config.gpu == "amd")
            else "mlusers,docker,systemd-journal"
        )
        runner.run(
            [
                "useradd",
                "-u",
                str(uid),
                "-g",
                str(uid),
                "-G",
                groups,
                "-m",
                "-s",
                "/bin/bash",
                user,
            ],
            check=True,
        )
        runner.run(["passwd", "-l", user], check=True)
        created = True
    else:
        if existing_uid != uid:
            raise ValueError(
                f"User {user!r} already exists with UID {existing_uid}, expected {uid}"
            )
        created = False

    store.save_keys(user, stdin_text)
    _ensure_user_storage_volumes(
        user, uid, store.load_storage_volumes(), home_root=home_root
    )
    return {"ok": True, "user": user, "uid": uid, "created": created}


def _handle_account_disable(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    with store.lock():
        store.remove_keys(user)
        state = store.load_state()
        config = store.load_config()
        transition = apply_disable(state, user, now=now)

        uid = runner.lookup_uid(user)
        if uid is not None:
            stop_user_slice(runner, uid)
        if transition.was_holder or transition.was_last_holder:
            stop_non_keep_containers(runner, config.kill_term_grace_s)
        if transition.teardown_old_desktop:
            disable_desktop(
                runner, user, terminate_session=False, gdm_conf_path=gdm_conf_path
            )

        emitted_seqs, _, _ = _emit_events_with_handover_desktop(
            store,
            runner,
            transition.events,
            new_holder=transition.new_holder,
            setup_new_desktop=transition.setup_new_desktop,
            gdm_conf_path=gdm_conf_path,
            now=now,
        )
        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)

    return {
        "ok": True,
        "user": user,
        "released": transition.released,
        "emitted_seqs": emitted_seqs,
    }


def _handle_account_purge(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    with store.lock():
        state = store.load_state()
        config = store.load_config()
        transition = apply_wipe(state, user, now=now, reason="purged")

        uid = runner.lookup_uid(user)
        if uid is not None:
            stop_user_slice(runner, uid)
        if transition.was_holder or transition.was_last_holder:
            stop_non_keep_containers(runner, config.kill_term_grace_s)
        if transition.teardown_old_desktop:
            disable_desktop(
                runner, user, terminate_session=False, gdm_conf_path=gdm_conf_path
            )

        emitted_seqs, _, _ = _emit_events_with_handover_desktop(
            store,
            runner,
            transition.events,
            new_holder=transition.new_holder,
            setup_new_desktop=transition.setup_new_desktop,
            gdm_conf_path=gdm_conf_path,
            now=now,
        )

        store.remove_keys(user)
        purged = False
        if uid is not None:
            runner.run(["userdel", "-r", user], check=True)
            purged = True
        _remove_user_storage_volumes(user, store.load_storage_volumes())

        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)

    return {
        "ok": True,
        "user": user,
        "purged": purged,
        "emitted_seqs": emitted_seqs,
    }


def _handle_request(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    proc_root: Path,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    seconds: int = args.seconds
    desktop: bool = args.desktop

    with store.lock():
        state = store.load_state()
        config = store.load_config()
        admins = store.load_admins()

        if desktop and not config.remote_desktop:
            return {
                "ok": False,
                "error_code": "desktop_disabled",
                "message": "remote_desktop is not enabled on this machine",
            }

        transition = apply_request(state, user, seconds, desktop=desktop, now=now)
        if not transition.ok:
            resp: dict[str, object] = {
                "ok": False,
                "error_code": transition.error_code,
                "message": transition.error_message,
            }
            if transition.position is not None:
                resp["position"] = transition.position
            return resp

        emitted_seqs: list[int] = []
        if transition.status == "acquired":
            mlusers = runner.list_mlusers("mlusers")
            uid_to_user = {uid: uname for uname, uid in mlusers}
            proc_cgroups = scan_proc_cgroups(proc_root)
            containers = inspect_docker_containers(runner)
            snap = collect_process_attributions(
                proc_cgroups, uid_to_user, admins, state, containers
            )

            killed_kinds: dict[str, set[str]] = defaultdict(set)
            for leftover_user, uid in snap.leftover_user_uids:
                stop_user_slice(runner, uid)
                killed_kinds[leftover_user].add("process")

            if snap.non_keep_containers:
                stop_non_keep_containers(
                    runner, config.kill_term_grace_s, snap.non_keep_containers
                )
                container_owner = resolve_container_owner(state)
                if container_owner is not None and container_owner not in admins:
                    killed_kinds[container_owner].add("container")

            for killed_user in sorted(killed_kinds):
                rec = store.append_event(
                    "leftover_killed",
                    killed_user,
                    {"by_user": user, "kinds": sorted(killed_kinds[killed_user])},
                    now=now,
                )
                emitted_seqs.append(rec.seq)

            desktop_credentials: dict[str, object] | None = None
            desktop_error: str | None = None
            if desktop:
                try:
                    creds = enable_desktop(runner, user, gdm_conf_path=gdm_conf_path)
                    desktop_credentials = creds.to_dict()
                except (CommandError, RuntimeError) as exc:
                    desktop_error = str(exc)

            store.save_state(transition.state)
            store.save_banner(transition.state, now=now)
            assert transition.expires is not None
            return {
                "ok": True,
                "status": "acquired",
                "expires": format_iso(transition.expires),
                "leftover_killed": sorted(killed_kinds),
                "desktop": desktop,
                "desktop_credentials": desktop_credentials,
                "desktop_error": desktop_error,
                "emitted_seqs": emitted_seqs,
            }

        for pending in transition.events:
            rec = store.append_event(
                pending.kind, pending.user, pending.payload, now=now
            )
            emitted_seqs.append(rec.seq)

        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)
        return {
            "ok": True,
            "status": "queued",
            "position": transition.position,
            "emitted_seqs": emitted_seqs,
        }


def _handle_release(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    admin: bool = args.admin

    with store.lock():
        state = store.load_state()
        config = store.load_config()
        transition = apply_release(state, user, admin=admin, now=now)

        if (
            transition.status == "handover"
            and transition.old_holder is not None
            and transition.new_holder is not None
        ):
            old_uid = runner.lookup_uid(transition.old_holder.user)
            if old_uid is not None:
                stop_user_slice(runner, old_uid)
            stop_non_keep_containers(runner, config.kill_term_grace_s)
            if transition.teardown_old_desktop:
                disable_desktop(
                    runner,
                    transition.old_holder.user,
                    terminate_session=False,
                    gdm_conf_path=gdm_conf_path,
                )
        elif (
            transition.status == "released"
            and transition.old_holder is not None
            and transition.teardown_old_desktop
        ):
            disable_desktop(
                runner,
                transition.old_holder.user,
                terminate_session=False,
                gdm_conf_path=gdm_conf_path,
            )

        emitted_seqs, desktop_credentials, desktop_error = (
            _emit_events_with_handover_desktop(
                store,
                runner,
                transition.events,
                new_holder=transition.new_holder,
                setup_new_desktop=transition.setup_new_desktop,
                gdm_conf_path=gdm_conf_path,
                now=now,
            )
        )
        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)

    return {
        "ok": True,
        "status": transition.status,
        "previous_holder": (
            transition.old_holder.user if transition.old_holder is not None else None
        ),
        "new_holder": (
            transition.new_holder.user if transition.new_holder is not None else None
        ),
        "new_expires": (
            format_iso(transition.new_holder.expires)
            if transition.new_holder is not None
            else None
        ),
        "desktop_credentials": desktop_credentials,
        "desktop_error": desktop_error,
        "emitted_seqs": emitted_seqs,
    }


def _handle_wipe(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    with store.lock():
        state = store.load_state()
        config = store.load_config()
        transition = apply_wipe(state, user, now=now, reason="wiped")

        uid = runner.lookup_uid(user)
        if uid is not None:
            stop_user_slice(runner, uid)
        if transition.was_holder or transition.was_last_holder:
            stop_non_keep_containers(runner, config.kill_term_grace_s)
        if transition.teardown_old_desktop:
            disable_desktop(
                runner, user, terminate_session=False, gdm_conf_path=gdm_conf_path
            )

        emitted_seqs, _, _ = _emit_events_with_handover_desktop(
            store,
            runner,
            transition.events,
            new_holder=transition.new_holder,
            setup_new_desktop=transition.setup_new_desktop,
            gdm_conf_path=gdm_conf_path,
            now=now,
        )

        store.remove_keys(user)
        if uid is not None:
            runner.run(["userdel", "-r", user], check=True)
        _remove_user_storage_volumes(user, store.load_storage_volumes())

        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)

    return {
        "ok": True,
        "user": user,
        "emitted_seqs": emitted_seqs,
    }


def _handle_tick(
    store: StateStore,
    runner: CommandRunner,
    *,
    prom_path: Path,
    now: datetime,
    proc_root: Path,
    boot_id_path: Path,
    reboot_required_path: Path,
    nas_path: Path,
    gdm_conf_path: Path,
) -> dict[str, object]:
    with store.lock():
        state, state_problem = store.load_state_status()
        config = store.load_config()
        admins = store.load_admins()
        events_emitted = 0

        if state.corrupted:
            store.append_event(
                "state_corrupted",
                None,
                {"reason": state_problem or "corrupt"},
                now=now,
            )
            events_emitted += 1

        transition = apply_tick(
            state,
            now=now,
            notify_expiring_before_s=config.notify_expiring_before_s,
        )

        if transition.expired_holder is not None:
            if transition.new_holder is not None:
                old_uid = runner.lookup_uid(transition.expired_holder.user)
                if old_uid is not None:
                    stop_user_slice(runner, old_uid)
                stop_non_keep_containers(runner, config.kill_term_grace_s)
                if transition.teardown_old_desktop:
                    disable_desktop(
                        runner,
                        transition.expired_holder.user,
                        terminate_session=False,
                        gdm_conf_path=gdm_conf_path,
                    )
            elif transition.teardown_old_desktop:
                disable_desktop(
                    runner,
                    transition.expired_holder.user,
                    terminate_session=False,
                    gdm_conf_path=gdm_conf_path,
                )

        emitted_seqs, _, _ = _emit_events_with_handover_desktop(
            store,
            runner,
            transition.events,
            new_holder=transition.new_holder,
            setup_new_desktop=transition.setup_new_desktop,
            gdm_conf_path=gdm_conf_path,
            now=now,
        )
        events_emitted += len(emitted_seqs)

        events_emitted += _record_sudo_reboot_if_new_boot(
            store, runner, boot_id_path=boot_id_path, now=now
        )

        nas_mounted = _check_and_heal_nas(runner, nas_path)
        mlusers = runner.list_mlusers("mlusers")
        uid_to_user = {uid: uname for uname, uid in mlusers}
        proc_cgroups = scan_proc_cgroups(proc_root)
        containers = inspect_docker_containers(runner)
        snap = collect_process_attributions(
            proc_cgroups, uid_to_user, admins, transition.state, containers
        )

        login_res = runner.run(["loginctl", "list-users", "--no-legend"])
        logged_in = (
            parse_logged_in_users(login_res.stdout) if login_res.returncode == 0 else ()
        )
        gpus, gpu_usages = collect_gpu_metrics(runner, config.gpu)
        reboot_days, reboot_needed = _check_reboot_required(reboot_required_path, now)

        should_reboot = (
            reboot_needed
            and transition.state.holder is None
            and not transition.state.queue
            and not transition.state.maintenance
            and not snap.leftovers
        )
        if should_reboot:
            store.append_event(
                "reboot",
                None,
                {"reason": "unattended_upgrade"},
                now=now,
            )
            events_emitted += 1

        store.save_state(transition.state)
        store.save_banner(transition.state, now=now)

        prom_text = format_metrics(
            state=transition.state,
            snapshot=snap,
            logged_in_users=logged_in,
            nas_mounted=nas_mounted,
            gpus=gpus,
            gpu_usages=gpu_usages,
            now=now,
            reboot_required_days=reboot_days,
        )
        write_metrics_file(prom_path, prom_text)

        if should_reboot:
            runner.run(["systemctl", "reboot"])

    return {"ok": True, "events_emitted": events_emitted}


def _handle_boot_recover(
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    boot_id_path: Path,
    gdm_conf_path: Path,
) -> dict[str, object]:
    with store.lock():
        state = store.load_state()
        _record_sudo_reboot_if_new_boot(
            store, runner, boot_id_path=boot_id_path, now=now
        )

        if state.holder is not None and state.holder.desktop:
            try:
                creds = enable_desktop(
                    runner, state.holder.user, gdm_conf_path=gdm_conf_path
                )
                store.append_event(
                    "desktop_recovered",
                    state.holder.user,
                    creds.to_dict(),
                    now=now,
                )
            except (CommandError, RuntimeError) as exc:
                store.append_event(
                    "desktop_recover_failed",
                    state.holder.user,
                    {"user": state.holder.user, "error": str(exc)},
                    now=now,
                )
        else:
            disable_desktop(
                runner, terminate_session=False, gdm_conf_path=gdm_conf_path
            )

        store.save_banner(state, now=now)

    return {"ok": True}


def _handle_desktop(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    now: datetime,
    gdm_conf_path: Path,
) -> dict[str, object]:
    user = validate_username(args.user)
    mode: str = args.mode
    admin: bool = args.admin

    with store.lock():
        state = store.load_state()
        config = store.load_config()
        if not config.remote_desktop:
            return {
                "ok": False,
                "error_code": "desktop_disabled",
                "message": "remote_desktop is not enabled on this machine",
            }
        if state.holder is None or (state.holder.user != user and not admin):
            return {
                "ok": False,
                "error_code": "not_holder",
                "message": f"{user} is not the active holder",
            }

        target_user = state.holder.user
        if mode == "on":
            creds = enable_desktop(runner, target_user, gdm_conf_path=gdm_conf_path)
            new_state = replace(
                state,
                holder=replace(state.holder, desktop=True),
                corrupted=False,
            )
            store.save_state(new_state)
            store.save_banner(new_state, now=now)
            return {
                "ok": True,
                "state": "on",
                "user": target_user,
                "rdp_port": creds.rdp_port,
                "sunshine_port": creds.sunshine_port,
                "password": creds.password,
            }

        disable_desktop(
            runner, target_user, terminate_session=True, gdm_conf_path=gdm_conf_path
        )
        new_state = replace(
            state,
            holder=replace(state.holder, desktop=False),
            corrupted=False,
        )
        store.save_state(new_state)
        store.save_banner(new_state, now=now)
        return {
            "ok": True,
            "state": "off",
            "user": target_user,
        }


def _handle_pkg_apply(
    store: StateStore,
    runner: CommandRunner,
    stdin_text: str,
    *,
    now: datetime,
    apt_lists_dir: Path,
) -> dict[str, object]:
    loaded = json.loads(stdin_text)
    if not isinstance(loaded, dict):
        raise ValueError("pkg-apply stdin must be a JSON object")
    data = cast(dict[str, object], loaded)
    base_raw = data.get("base", [])
    extra_raw = data.get("extra", [])
    if not isinstance(base_raw, list) or not isinstance(extra_raw, list):
        raise ValueError("pkg-apply JSON requires 'base' and 'extra' string lists")
    base_list = cast(list[object], base_raw)
    extra_list = cast(list[object], extra_raw)
    if not all(isinstance(x, str) for x in base_list) or not all(
        isinstance(x, str) for x in extra_list
    ):
        raise ValueError("pkg-apply package names must be strings")

    return pkg_apply(
        runner,
        cast(list[str], base_list),
        cast(list[str], extra_list),
        root=store.root,
        now=now,
        apt_lists_dir=apt_lists_dir,
    )


def _dispatch(
    args: argparse.Namespace,
    store: StateStore,
    runner: CommandRunner,
    *,
    prom_path: Path,
    now: datetime,
    stdin_text: str,
    proc_root: Path,
    boot_id_path: Path,
    reboot_required_path: Path,
    nas_path: Path,
    gdm_conf_path: Path,
    apt_lists_dir: Path,
    home_root: Path = _DEFAULT_HOME_ROOT,
) -> dict[str, object]:
    cmd: str = args.command

    if cmd == "account-create":
        return _handle_account_create(
            args, store, runner, stdin_text, home_root=home_root
        )
    if cmd == "keys-set":
        user = validate_username(args.user)
        count = store.save_keys(user, stdin_text)
        return {"ok": True, "user": user, "count": count}
    if cmd == "admins-set":
        count = store.save_admins(stdin_text.splitlines())
        return {"ok": True, "count": count}
    if cmd == "account-disable":
        return _handle_account_disable(
            args, store, runner, now=now, gdm_conf_path=gdm_conf_path
        )
    if cmd == "account-enable":
        user = validate_username(args.user)
        count = store.save_keys(user, stdin_text)
        return {"ok": True, "user": user, "count": count}
    if cmd == "account-purge":
        return _handle_account_purge(
            args, store, runner, now=now, gdm_conf_path=gdm_conf_path
        )
    if cmd == "accounts":
        entries = runner.list_mlusers("mlusers")
        return {
            "ok": True,
            "accounts": [{"user": uname, "uid": uid} for uname, uid in entries],
        }
    if cmd == "config-set":
        cfg = AgentConfig.validate_payload(stdin_text)
        store.save_config(cfg)
        return {"ok": True}
    if cmd == "request":
        return _handle_request(
            args,
            store,
            runner,
            now=now,
            proc_root=proc_root,
            gdm_conf_path=gdm_conf_path,
        )
    if cmd == "release":
        return _handle_release(
            args, store, runner, now=now, gdm_conf_path=gdm_conf_path
        )
    if cmd == "wipe":
        return _handle_wipe(args, store, runner, now=now, gdm_conf_path=gdm_conf_path)
    if cmd == "tick":
        return _handle_tick(
            store,
            runner,
            prom_path=prom_path,
            now=now,
            proc_root=proc_root,
            boot_id_path=boot_id_path,
            reboot_required_path=reboot_required_path,
            nas_path=nas_path,
            gdm_conf_path=gdm_conf_path,
        )
    if cmd == "boot-recover":
        return _handle_boot_recover(
            store,
            runner,
            now=now,
            boot_id_path=boot_id_path,
            gdm_conf_path=gdm_conf_path,
        )
    if cmd == "events":
        records, last_seq = store.read_events(since=args.since)
        return {
            "ok": True,
            "events": [rec.to_dict() for rec in records],
            "last_seq": last_seq,
        }
    if cmd == "maintenance":
        enabled = args.mode == "on"
        with store.lock():
            state = store.load_state()
            new_state = apply_maintenance(state, enabled)
            store.save_state(new_state)
            store.save_banner(new_state, now=now)
        return {"ok": True, "maintenance": enabled}
    if cmd == "desktop":
        return _handle_desktop(
            args, store, runner, now=now, gdm_conf_path=gdm_conf_path
        )
    if cmd == "status":
        state = store.load_state()
        admins = store.load_admins()
        mlusers = runner.list_mlusers("mlusers")
        uid_to_user = {uid: uname for uname, uid in mlusers}
        snap = collect_process_attributions(
            scan_proc_cgroups(proc_root),
            uid_to_user,
            admins,
            state,
            inspect_docker_containers(runner),
        )
        return {
            "ok": True,
            "state": state.to_dict(),
            "corrupted": state.corrupted,
            "leftovers": [{"user": u, "kind": k} for u, k in snap.leftovers],
        }
    if cmd == "pkg-check":
        return pkg_check(runner, args.name, packages_path=store.packages_path)
    if cmd == "pkg-check-remove":
        return pkg_check_remove(runner, args.name, packages_path=store.packages_path)
    if cmd == "pkg-apply":
        return _handle_pkg_apply(
            store, runner, stdin_text, now=now, apt_lists_dir=apt_lists_dir
        )

    raise ValueError(f"Unknown command: {cmd!r}")


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    now: datetime | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    proc_root: Path = _DEFAULT_PROC_ROOT,
    boot_id_path: Path = _DEFAULT_BOOT_ID_PATH,
    reboot_required_path: Path = _DEFAULT_REBOOT_REQUIRED_PATH,
    nas_path: Path = _DEFAULT_NAS_PATH,
    gdm_conf_path: Path = GDM_CONF_PATH,
    apt_lists_dir: Path = _DEFAULT_APT_LISTS_DIR,
    home_root: Path = _DEFAULT_HOME_ROOT,
) -> int:
    """Entrypoint for the ``mlgate`` machine-side CLI."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    root, var_dir, prom_path, sub_argv = _extract_global_flags(raw_argv)
    out = stdout if stdout is not None else sys.stdout
    in_stream = stdin if stdin is not None else sys.stdin

    parser = _build_parser()
    try:
        args = parser.parse_args(sub_argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return code

    effective_runner = runner if runner is not None else SubprocessRunner()
    effective_now = now if now is not None else datetime.now(UTC)
    store = StateStore(root=root, var_dir=var_dir)

    stdin_commands = {
        "account-create",
        "keys-set",
        "admins-set",
        "account-enable",
        "config-set",
        "pkg-apply",
    }
    stdin_text = in_stream.read() if args.command in stdin_commands else ""

    try:
        result = _dispatch(
            args,
            store,
            effective_runner,
            prom_path=prom_path,
            now=effective_now,
            stdin_text=stdin_text,
            proc_root=proc_root,
            boot_id_path=boot_id_path,
            reboot_required_path=reboot_required_path,
            nas_path=nas_path,
            gdm_conf_path=gdm_conf_path,
            apt_lists_dir=apt_lists_dir,
            home_root=home_root,
        )
    except (ValueError, json.JSONDecodeError, CommandError, RuntimeError) as exc:
        out.write(
            json.dumps(
                {
                    "ok": False,
                    "error_code": "command_error",
                    "message": str(exc),
                }
            )
            + "\n"
        )
        return 1

    out.write(json.dumps(result) + "\n")
    return 0
