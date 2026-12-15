"""Command-line interface adapter (``mlgatectl``) for ml-gates control-plane operations."""

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, TextIO, cast, runtime_checkable

from mlgate_adapters.config import AppSettings, EnvironmentName, load_settings
from mlgate_adapters.runtime import RuntimeContainer
from mlgate_adapters.tailscale import HttpxTailscaleClient, TailscaleCheckResult
from mlgate_core.errors import MlgateError, ValidationError
from mlgate_core.render import (
    render_add_keys_reply,
    render_config_list_reply,
    render_config_reset_reply,
    render_config_set_reply,
    render_delete_user_reply,
    render_desktop_reply,
    render_list_keys_reply,
    render_machine_sync_admin,
    render_maintenance_reply,
    render_onboard_progress,
    render_package_add_reply,
    render_package_decision_dm,
    render_package_list_reply,
    render_package_remove_reply,
    render_package_request_reply,
    render_register_reply,
    render_release_reply,
    render_remove_key_reply,
    render_request_reply,
    render_restore_user_reply,
    render_retire_completed,
    render_status_detail,
    render_status_list,
    render_wipe_reply,
)
from mlgate_core.types import Actor, ButtonSpec, DiscordMessage, Machine
from mlgate_core.usecases import (
    add_keys,
    add_package,
    approve_package,
    delete_user,
    desktop_control,
    get_status_detail,
    get_status_list,
    list_config,
    list_keys,
    list_packages,
    maintenance_control,
    onboard_machine,
    reconcile_accounts,
    register,
    reject_package,
    release_machines,
    remove_key,
    remove_package,
    request_machines,
    request_package,
    reset_config,
    restore_user,
    retire_machine,
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_7d_reminders,
    set_config,
    sync_machines_from_yaml,
    wipe_machines,
)
from mlgate_core.validation import USERNAME_RE, expand_target_selector

type ContainerFactory = Callable[[AppSettings], RuntimeContainer]


@runtime_checkable
class _TailscaleConnectivityClient(Protocol):
    async def check_connectivity(self) -> TailscaleCheckResult: ...


def _to_jsonable(value: object) -> object:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        return {str(k): _to_jsonable(v) for k, v in mapping.items()}
    if isinstance(value, list | tuple | set | frozenset):
        seq = cast(Sequence[object] | set[object] | frozenset[object], value)
        return [_to_jsonable(item) for item in seq]
    return str(value)


def _format_discord_message(message: DiscordMessage) -> str:
    lines: list[str] = []
    if message.content:
        lines.append(message.content)
    for embed in message.embeds:
        if embed.title:
            lines.append(f"[{embed.title}]")
        if embed.description:
            lines.append(embed.description)
        for field in embed.fields:
            lines.append(f"  {field.name}: {field.value}")
        if embed.footer:
            lines.append(f"  -- {embed.footer}")
    for row in message.components:
        labels: list[str] = []
        for comp in row.components:
            if isinstance(comp, ButtonSpec):
                labels.append(f"[{comp.label}]")
            else:
                labels.append(f"<select:{comp.placeholder}>")
        if labels:
            lines.append("  Components: " + " ".join(labels))
    return "\n".join(lines)


def _read_keys_input(args: argparse.Namespace) -> str:
    raw_keys_list = cast(list[str] | None, getattr(args, "key", None))
    key_file = cast(Path | None, getattr(args, "key_file", None))
    keys_stdin = bool(getattr(args, "keys_stdin", False))

    chunks: list[str] = []
    if raw_keys_list:
        chunks.extend(raw_keys_list)
    if key_file is not None:
        chunks.append(key_file.read_text(encoding="utf-8"))
    if keys_stdin:
        chunks.append(sys.stdin.read())
    return "\n".join(chunks)


def _validate_actor_flags(args: argparse.Namespace, settings: AppSettings) -> None:
    as_user = cast(str | None, args.as_user)
    sim_admin = bool(args.sim_admin)
    no_role = bool(args.no_role)

    if settings.env == "prod":
        if as_user is not None or sim_admin or no_role:
            raise ValidationError(
                "--as, --admin, and --no-role cannot be used when ML_GATES_ENV='prod'"
            )
    if as_user is not None and not USERNAME_RE.match(as_user.strip()):
        raise ValidationError(f"Invalid --as username format: {as_user!r}")


def _build_actor(args: argparse.Namespace, container: RuntimeContainer) -> Actor:
    _validate_actor_flags(args, container.settings)
    as_user = cast(str | None, args.as_user)
    sim_admin = bool(args.sim_admin)
    no_role = bool(args.no_role)

    if container.settings.env == "prod":
        return Actor(
            discord_id="cli:system",
            has_user_role=True,
            has_admin_role=True,
            username=container.settings.ssh.admin_user,
        )

    if as_user is not None:
        cleaned = as_user.strip()
        existing = container.registry.get_user_by_username(cleaned)
        discord_id = existing.discord_id if existing is not None else f"cli:{cleaned}"
        if no_role:
            return Actor(
                discord_id=discord_id,
                has_user_role=False,
                has_admin_role=False,
                username=cleaned,
            )
        has_admin = sim_admin or (existing.is_admin if existing is not None else False)
        return Actor(
            discord_id=discord_id,
            has_user_role=True,
            has_admin_role=has_admin,
            username=cleaned,
        )

    if no_role:
        return Actor(
            discord_id="cli:system",
            has_user_role=False,
            has_admin_role=False,
            username=container.settings.ssh.admin_user,
        )
    return Actor(
        discord_id="cli:system",
        has_user_role=True,
        has_admin_role=True,
        username=container.settings.ssh.admin_user,
    )


def _build_global_parent(*, include_admin: bool = True) -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=argparse.SUPPRESS,
        help="Target environment name (defaults to ML_GATES_ENV or 'dev').",
    )
    parent.add_argument(
        "--config-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Directory containing <env>.toml files.",
    )
    parent.add_argument(
        "--as",
        dest="as_user",
        default=argparse.SUPPRESS,
        help="Act as username (dev/test only; rejected in prod).",
    )
    if include_admin:
        parent.add_argument(
            "--admin",
            dest="sim_admin",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Simulate ml-admin role (dev/test only; rejected in prod).",
        )
    parent.add_argument(
        "--no-role",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Simulate user with no Discord roles (dev/test only; rejected in prod).",
    )
    parent.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit structured JSON output on stdout.",
    )
    return parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mlgatectl",
        description="Command-line adapter for ml-gates control-plane operations.",
    )
    parser.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=None,
        help="Target environment name (defaults to ML_GATES_ENV or 'dev').",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Directory containing <env>.toml files.",
    )
    parser.add_argument(
        "--as",
        dest="as_user",
        default=None,
        help="Act as username (dev/test only; rejected in prod).",
    )
    parser.add_argument(
        "--admin",
        dest="sim_admin",
        action="store_true",
        default=False,
        help="Simulate ml-admin role (dev/test only; rejected in prod).",
    )
    parser.add_argument(
        "--no-role",
        action="store_true",
        default=False,
        help="Simulate user with no Discord roles (dev/test only; rejected in prod).",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=False,
        help="Emit structured JSON output on stdout.",
    )

    gp = _build_global_parent(include_admin=True)
    gp_no_admin = _build_global_parent(include_admin=False)
    subparsers = parser.add_subparsers(dest="command", required=True)

    # check-config
    subparsers.add_parser(
        "check-config",
        parents=[gp],
        help="Validate environment configuration and print non-secret summary.",
    )

    # check-tailscale
    subparsers.add_parser(
        "check-tailscale",
        parents=[gp],
        help="Verify Tailscale OAuth credentials, tailnet devices, and invite access.",
    )

    # register
    reg_p = subparsers.add_parser(
        "register",
        parents=[gp],
        help="Register user or update Tailscale email.",
    )
    reg_p.add_argument("username", nargs="?", default=None)
    reg_p.add_argument("--ts-email", required=True)
    reg_p.add_argument("--key", action="append", default=None)
    reg_p.add_argument("--key-file", type=Path, default=None)
    reg_p.add_argument("--keys-stdin", action="store_true", default=False)

    # key
    key_p = subparsers.add_parser("key", parents=[gp], help="Manage SSH public keys.")
    key_sub = key_p.add_subparsers(dest="key_command", required=True)
    key_add_p = key_sub.add_parser("add", parents=[gp], help="Add SSH public keys.")
    key_add_p.add_argument("--key", action="append", default=None)
    key_add_p.add_argument("--key-file", type=Path, default=None)
    key_add_p.add_argument("--keys-stdin", action="store_true", default=False)

    key_rm_p = key_sub.add_parser("remove", parents=[gp], help="Remove an SSH key.")
    key_rm_p.add_argument("selector")

    key_sub.add_parser("list", parents=[gp], help="List registered SSH public keys.")

    # request
    req_p = subparsers.add_parser(
        "request", parents=[gp], help="Acquire or book machine(s)."
    )
    req_p.add_argument("target")
    req_p.add_argument("duration", nargs="?", default=None)
    req_p.add_argument("--desktop", action="store_true", default=False)

    # release
    rel_p = subparsers.add_parser(
        "release", parents=[gp_no_admin], help="Release occupancy or cancel booking."
    )
    rel_p.add_argument("target")
    rel_p.add_argument(
        "--admin", dest="as_admin_op", action="store_true", default=False
    )

    # wipe
    wipe_p = subparsers.add_parser(
        "wipe", parents=[gp], help="Wipe user account/home on machine(s)."
    )
    wipe_p.add_argument("target")

    # desktop
    desk_p = subparsers.add_parser(
        "desktop", parents=[gp_no_admin], help="Enable or disable remote desktop."
    )
    desk_p.add_argument("action", choices=("on", "off"))
    desk_p.add_argument("target")
    desk_p.add_argument(
        "--admin", dest="as_admin_op", action="store_true", default=False
    )

    # status
    stat_p = subparsers.add_parser(
        "status", parents=[gp], help="Show cluster or machine status."
    )
    stat_p.add_argument("target", nargs="?", default="all")
    stat_p.add_argument("--page", type=int, default=0)

    # package
    pkg_p = subparsers.add_parser("package", parents=[gp], help="Manage OS packages.")
    pkg_sub = pkg_p.add_subparsers(dest="package_command", required=True)

    pkg_req_p = pkg_sub.add_parser("request", parents=[gp], help="Request a package.")
    pkg_req_p.add_argument("name")
    pkg_req_p.add_argument("--target", default="all")
    pkg_req_p.add_argument("--reason", default=None)

    pkg_list_p = pkg_sub.add_parser("list", parents=[gp], help="List extra packages.")
    pkg_list_p.add_argument("--target", default=None)

    pkg_add_p = pkg_sub.add_parser(
        "add", parents=[gp], help="Directly approve and install a package."
    )
    pkg_add_p.add_argument("name")
    pkg_add_p.add_argument("--target", default="all")

    pkg_rm_p = pkg_sub.add_parser(
        "remove", parents=[gp], help="Remove an approved extra package."
    )
    pkg_rm_p.add_argument("name")
    pkg_rm_p.add_argument("--target", default=None)

    pkg_app_p = pkg_sub.add_parser(
        "approve", parents=[gp], help="Approve a pending package request."
    )
    pkg_app_p.add_argument("package_id", type=int)

    pkg_rej_p = pkg_sub.add_parser(
        "reject", parents=[gp], help="Reject a pending package request."
    )
    pkg_rej_p.add_argument("package_id", type=int)
    pkg_rej_p.add_argument("--reason", required=True)

    # config
    cfg_p = subparsers.add_parser("config", parents=[gp], help="Manage settings.")
    cfg_sub = cfg_p.add_subparsers(dest="config_command", required=True)

    cfg_list_p = cfg_sub.add_parser("list", parents=[gp], help="List settings.")
    cfg_list_p.add_argument("scope", nargs="?", default=None)

    cfg_set_p = cfg_sub.add_parser("set", parents=[gp], help="Set a config value.")
    cfg_set_p.add_argument("key")
    cfg_set_p.add_argument("value")
    cfg_set_p.add_argument("scope", nargs="?", default=None)

    cfg_reset_p = cfg_sub.add_parser(
        "reset", parents=[gp], help="Reset a config override."
    )
    cfg_reset_p.add_argument("key")
    cfg_reset_p.add_argument("scope", nargs="?", default=None)

    # delete
    del_p = subparsers.add_parser(
        "delete", parents=[gp], help="Schedule user deletion (admin)."
    )
    del_p.add_argument("username")
    del_p.add_argument("--grace-days", type=int, default=None)

    # restore
    res_p = subparsers.add_parser(
        "restore", parents=[gp], help="Restore scheduled-deletion user (admin)."
    )
    res_p.add_argument("username")

    # maintenance
    mnt_p = subparsers.add_parser(
        "maintenance", parents=[gp], help="Toggle maintenance mode on machine(s)."
    )
    mnt_p.add_argument("target")
    mnt_p.add_argument("mode", choices=("on", "off"))

    # machine
    mach_p = subparsers.add_parser(
        "machine", parents=[gp], help="Machine lifecycle commands."
    )
    mach_sub = mach_p.add_subparsers(dest="machine_command", required=True)

    mach_onb_p = mach_sub.add_parser(
        "onboard", parents=[gp], help="Onboard a machine defined in machines.yaml."
    )
    mach_onb_p.add_argument("name")
    mach_onb_p.add_argument("--ts-device-id", default=None)

    mach_ret_p = mach_sub.add_parser(
        "retire", parents=[gp], help="Retire a managed machine."
    )
    mach_ret_p.add_argument("name")

    mach_sub.add_parser(
        "sync", parents=[gp], help="Sync machines, base packages, and alerts from git."
    )

    mach_drv_p = mach_sub.add_parser(
        "driver-upgrade", parents=[gp], help="Upgrade NVIDIA driver and reboot."
    )
    mach_drv_p.add_argument("target")
    mach_drv_p.add_argument("--branch", default=None)

    mach_sub.add_parser(
        "reconcile-accounts",
        parents=[gp],
        help="Reconcile machine accounts against registry after DB recovery.",
    )

    # tick
    tick_p = subparsers.add_parser(
        "tick", parents=[gp], help="Run periodic control-plane tasks once."
    )
    tick_p.add_argument(
        "--which",
        choices=("1m", "5m", "1h", "7d", "all"),
        default="all",
    )

    # backup
    subparsers.add_parser("backup", parents=[gp], help="Run restic backup now.")

    return parser


async def _dispatch_async(
    args: argparse.Namespace,
    container: RuntimeContainer,
) -> tuple[object, str]:
    actor = _build_actor(args, container)
    cfg = container.core_config
    cmd = cast(str, args.command)

    if cmd == "register":
        username = cast(str | None, args.username) or cast(str | None, args.as_user)
        if not username:
            raise ValidationError("登録するユーザー名を指定してください")
        raw_keys = _read_keys_input(args)
        reg_res = await register(
            actor,
            username,
            raw_keys,
            cast(str, args.ts_email),
            registry=container.registry,
            key_inspector=container.key_inspector,
            nas=container.nas,
            tailscale=container.tailscale,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return reg_res, _format_discord_message(
            render_register_reply(reg_res, env_tag=cfg.env_tag)
        )

    if cmd == "key":
        sub = cast(str, args.key_command)
        if sub == "add":
            raw_keys = _read_keys_input(args)
            add_res = await add_keys(
                actor,
                raw_keys,
                registry=container.registry,
                key_inspector=container.key_inspector,
                machine_agent=container.machine_agent,
                clock=container.clock,
            )
            return add_res, _format_discord_message(
                render_add_keys_reply(add_res, env_tag=cfg.env_tag)
            )
        if sub == "remove":
            rm_res = await remove_key(
                actor,
                cast(str, args.selector),
                registry=container.registry,
                machine_agent=container.machine_agent,
                clock=container.clock,
            )
            return rm_res, _format_discord_message(
                render_remove_key_reply(rm_res, env_tag=cfg.env_tag)
            )
        list_res = await list_keys(
            actor,
            registry=container.registry,
            machine_agent=container.machine_agent,
        )
        return list_res, _format_discord_message(
            render_list_keys_reply(list_res, env_tag=cfg.env_tag)
        )

    if cmd == "request":
        req_res = await request_machines(
            actor,
            cast(str, args.target),
            cast(str | None, args.duration),
            desktop=bool(args.desktop),
            registry=container.registry,
            machine_agent=container.machine_agent,
            tailscale=container.tailscale,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return req_res, _format_discord_message(
            render_request_reply(req_res, env_tag=cfg.env_tag)
        )

    if cmd == "release":
        rel_res = await release_machines(
            actor,
            cast(str, args.target),
            admin=bool(args.as_admin_op),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return rel_res, _format_discord_message(
            render_release_reply(rel_res, env_tag=cfg.env_tag)
        )

    if cmd == "wipe":
        wipe_res = await wipe_machines(
            actor,
            cast(str, args.target),
            registry=container.registry,
            machine_agent=container.machine_agent,
            tailscale=container.tailscale,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return wipe_res, _format_discord_message(
            render_wipe_reply(wipe_res, env_tag=cfg.env_tag)
        )

    if cmd == "desktop":
        action = cast(str, args.action)
        desk_res = await desktop_control(
            actor,
            cast(str, args.target),
            "on" if action == "on" else "off",
            admin=bool(args.as_admin_op),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            config=cfg,
        )
        return desk_res, _format_discord_message(
            render_desktop_reply(desk_res, env_tag=cfg.env_tag)
        )

    if cmd == "status":
        target = cast(str, args.target).strip()
        is_list = (
            target in {"all", "mine"}
            or target.startswith("tag:")
            or "," in target
            or container.registry.get_machine(target) is None
        )
        if not is_list:
            det_res = await get_status_detail(
                actor,
                target,
                registry=container.registry,
                machine_agent=container.machine_agent,
                metrics=container.metrics,
                clock=container.clock,
                config=cfg,
            )
            return det_res, _format_discord_message(
                render_status_detail(det_res, env_tag=cfg.env_tag)
            )
        st_res = await get_status_list(
            actor,
            target,
            page=int(args.page),
            registry=container.registry,
            machine_agent=container.machine_agent,
            metrics=container.metrics,
            clock=container.clock,
            config=cfg,
        )
        return st_res, _format_discord_message(
            render_status_list(st_res, env_tag=cfg.env_tag)
        )

    if cmd == "package":
        sub = cast(str, args.package_command)
        if sub == "request":
            pr_res = await request_package(
                actor,
                cast(str, args.name),
                cast(str, args.target),
                cast(str | None, args.reason),
                registry=container.registry,
                machine_agent=container.machine_agent,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return pr_res, _format_discord_message(
                render_package_request_reply(pr_res, env_tag=cfg.env_tag)
            )
        if sub == "list":
            pl_res = await list_packages(
                actor,
                cast(str | None, args.target),
                registry=container.registry,
                machine_agent=container.machine_agent,
            )
            return pl_res, _format_discord_message(
                render_package_list_reply(pl_res, env_tag=cfg.env_tag)
            )
        if sub == "add":
            pa_res = await add_package(
                actor,
                cast(str, args.name),
                cast(str, args.target),
                base_packages=container.load_base_packages(),
                registry=container.registry,
                machine_agent=container.machine_agent,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return pa_res, _format_discord_message(
                render_package_add_reply(pa_res, env_tag=cfg.env_tag)
            )
        if sub == "remove":
            prm_res = await remove_package(
                actor,
                cast(str, args.name),
                cast(str | None, args.target),
                base_packages=container.load_base_packages(),
                registry=container.registry,
                machine_agent=container.machine_agent,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return prm_res, _format_discord_message(
                render_package_remove_reply(prm_res, env_tag=cfg.env_tag)
            )
        if sub == "approve":
            papp_res = await approve_package(
                actor,
                int(args.package_id),
                base_packages=container.load_base_packages(),
                registry=container.registry,
                machine_agent=container.machine_agent,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return papp_res, _format_discord_message(
                render_package_decision_dm(papp_res, env_tag=cfg.env_tag)
            )
        prej_res = await reject_package(
            actor,
            int(args.package_id),
            cast(str, args.reason),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return prej_res, _format_discord_message(
            render_package_decision_dm(prej_res, env_tag=cfg.env_tag)
        )

    if cmd == "config":
        sub = cast(str, args.config_command)
        if sub == "list":
            cl_res = await list_config(
                actor,
                cast(str | None, args.scope),
                registry=container.registry,
                machine_agent=container.machine_agent,
            )
            return cl_res, _format_discord_message(
                render_config_list_reply(cl_res, env_tag=cfg.env_tag)
            )
        if sub == "set":
            cs_res = await set_config(
                actor,
                cast(str, args.key),
                cast(str, args.value),
                cast(str | None, args.scope),
                registry=container.registry,
                machine_agent=container.machine_agent,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return cs_res, _format_discord_message(
                render_config_set_reply(cs_res, env_tag=cfg.env_tag)
            )
        cr_res = await reset_config(
            actor,
            cast(str, args.key),
            cast(str | None, args.scope),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return cr_res, _format_discord_message(
            render_config_reset_reply(cr_res, env_tag=cfg.env_tag)
        )

    if cmd == "delete":
        del_res = await delete_user(
            actor,
            cast(str, args.username),
            cast(int | None, args.grace_days),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return del_res, _format_discord_message(
            render_delete_user_reply(del_res, env_tag=cfg.env_tag)
        )

    if cmd == "restore":
        rst_res = await restore_user(
            actor,
            cast(str, args.username),
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return rst_res, _format_discord_message(
            render_restore_user_reply(rst_res, env_tag=cfg.env_tag)
        )

    if cmd == "maintenance":
        enabled = cast(str, args.mode) == "on"
        mnt_res = await maintenance_control(
            actor,
            cast(str, args.target),
            enabled,
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            clock=container.clock,
            config=cfg,
        )
        return mnt_res, _format_discord_message(
            render_maintenance_reply(mnt_res, env_tag=cfg.env_tag)
        )

    if cmd == "machine":
        if not actor.has_admin_role:
            raise ValidationError("machine サブコマンドは管理者（ml-admin）専用です")
        sub = cast(str, args.machine_command)
        if sub == "onboard":
            target_name = cast(str, args.name)
            mdefs = container.load_machine_defs()
            mdef = next((m for m in mdefs if m.name == target_name), None)
            if mdef is None:
                raise ValidationError(
                    f"マシン '{target_name}' は machines.yaml に定義されていません"
                )
            onb_res = await onboard_machine(
                mdef,
                container.load_base_packages(),
                ts_device_id=cast(str | None, args.ts_device_id),
                registry=container.registry,
                machine_agent=container.machine_agent,
                provision=container.provision,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return onb_res, _format_discord_message(
                render_onboard_progress(onb_res, env_tag=cfg.env_tag)
            )
        if sub == "retire":
            ret_res = await retire_machine(
                cast(str, args.name),
                registry=container.registry,
                machine_agent=container.machine_agent,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            if ret_res.waiting_for_release:
                text = f"⏳ マシン `{ret_res.machine.name}` は利用終了待ち（retiring）に移行しました。"
            else:
                text = _format_discord_message(
                    render_retire_completed(ret_res.machine.name, env_tag=cfg.env_tag)
                )
            return ret_res, text
        if sub == "sync":
            git_state = container.git_source.fetch_and_check()
            sync_res = await sync_machines_from_yaml(
                git_state,
                registry=container.registry,
                machine_agent=container.machine_agent,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
            return sync_res, _format_discord_message(
                render_machine_sync_admin(sync_res, env_tag=cfg.env_tag)
            )
        if sub == "driver-upgrade":
            machines: list[Machine] = expand_target_selector(
                cast(str, args.target),
                container.registry.list_machines(),
                require_shared=False,
                shared_only_for_all=False,
                allowed_states=frozenset({"active", "retiring"}),
            )
            branch = cast(str | None, args.branch) or cfg.nvidia_driver_branch
            outcomes: dict[str, bool] = {}
            for m in machines:
                outcomes[m.name] = await container.provision.upgrade_driver(
                    m,
                    admin_user=cfg.admin_user,
                    nvidia_driver_branch=branch,
                )
            summary = "\n".join(
                f"- `{name}`: {'✅ 再起動実行' if ok else '❌ 失敗'}"
                for name, ok in outcomes.items()
            )
            return {"driver_upgrade": outcomes, "branch": branch}, summary

        rec_res = await reconcile_accounts(
            registry=container.registry,
            machine_agent=container.machine_agent,
            notifier=container.notifier,
            config=cfg,
        )
        return rec_res, (
            f"reconcile-accounts: max_uid={rec_res.max_uid_found}, "
            f"uid_floor_updated={rec_res.uid_floor_updated}, "
            f"unmanaged={len(rec_res.unmanaged_accounts)}"
        )

    if cmd == "tick":
        if not actor.has_admin_role:
            raise ValidationError("tick は管理者（ml-admin）専用です")
        which = cast(str, args.which)
        results: dict[str, object] = {}
        if which in {"1m", "all"}:
            results["1m"] = await run_1m_tasks(
                registry=container.registry,
                machine_agent=container.machine_agent,
                metrics=container.metrics,
                notifier=container.notifier,
                backup=container.backup,
                clock=container.clock,
                config=cfg,
            )
        if which in {"5m", "all"}:
            results["5m"] = await run_5m_tasks(
                git_source=container.git_source,
                registry=container.registry,
                machine_agent=container.machine_agent,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                self_updater=container.self_updater,
                config=cfg,
            )
        if which in {"1h", "all"}:
            results["1h"] = await run_1h_tasks(
                base_packages=container.load_base_packages(),
                registry=container.registry,
                machine_agent=container.machine_agent,
                nas=container.nas,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                backup=container.backup,
                clock=container.clock,
                config=cfg,
            )
        if which in {"7d", "all"}:
            results["7d"] = await run_7d_reminders(
                registry=container.registry,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return results, f"tick ({which}) completed"

    if cmd == "backup":
        if not actor.has_admin_role:
            raise ValidationError("backup は管理者（ml-admin）専用です")
        bk_res = await container.backup.run_backup()
        return bk_res, (
            f"backup: local_ok={bk_res.local_ok}, remote_ok={bk_res.remote_ok}"
        )

    raise ValidationError(f"Unknown command: {cmd}")


async def _run_check_tailscale(
    settings: AppSettings,
    *,
    container_factory: ContainerFactory | None = None,
) -> tuple[TailscaleCheckResult, str]:
    client_id = (
        settings.ts_oauth_client_id.get_secret_value()
        if settings.ts_oauth_client_id is not None
        else ""
    )
    client_secret = (
        settings.ts_oauth_client_secret.get_secret_value()
        if settings.ts_oauth_client_secret is not None
        else ""
    )
    if not client_id or not client_secret:
        raise ValidationError(
            "TS_OAUTH_CLIENT_ID and TS_OAUTH_CLIENT_SECRET must be set"
        )

    if container_factory is not None:
        container = container_factory(settings)
        try:
            if not isinstance(container.tailscale, _TailscaleConnectivityClient):
                raise ValidationError(
                    "Tailscale client does not support connectivity checks"
                )
            res = await container.tailscale.check_connectivity()
        finally:
            await container.aclose()
    else:
        client = HttpxTailscaleClient(
            tailnet=settings.tailscale.tailnet,
            api_base_url=settings.tailscale.api_base_url,
            client_id=client_id,
            client_secret=client_secret,
        )
        try:
            res = await client.check_connectivity()
        finally:
            await client.aclose()

    if not res.oauth_ok:
        raise ValidationError(
            f"Tailscale OAuth check failed for tailnet={res.tailnet!r}"
        )
    if not res.device_invites_ok:
        scopes_display = (
            ", ".join(res.granted_scopes) if res.granted_scopes else "(none)"
        )
        raise ValidationError(
            "Tailscale device_invites write check failed "
            f"(granted_scopes={scopes_display}; requires one of "
            "'device_invites', 'device_invites:write', 'all', 'all:write')"
        )

    scopes_text = ",".join(res.granted_scopes) if res.granted_scopes else "(none)"
    human_text = (
        f"tailscale ok: tailnet={res.tailnet}, "
        f"devices={res.total_devices} (untagged={res.untagged_devices}), "
        f"scopes={scopes_text}, device_invites_ok={res.device_invites_ok}"
    )
    return res, human_text


async def _run_with_container(
    args: argparse.Namespace,
    container: RuntimeContainer,
) -> tuple[object, str]:
    try:
        return await _dispatch_async(args, container)
    finally:
        await container.aclose()


def main(
    argv: Sequence[str] | None = None,
    *,
    container_factory: ContainerFactory | None = None,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run ``mlgatectl`` with ``argv`` and return an exit status code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = _build_parser()
    args = parser.parse_args(argv)
    json_mode = bool(args.json_output)

    try:
        env_arg = cast(EnvironmentName | None, args.env)
        settings = load_settings(
            env=env_arg,
            config_dir=cast(Path | None, args.config_dir),
            environ=environ,
        )
    except Exception as exc:
        if json_mode:
            out.write(
                json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
            )
        else:
            err.write(f"error: {exc}\n")
        return 2

    if args.command == "check-config":
        summary = {
            "env": settings.env,
            "env_tag": settings.env_tag,
            "notifier": settings.notifier,
            "registry_db": str(settings.paths.registry_db),
            "prometheus_url": settings.prometheus.url,
            "tailnet": settings.tailscale.tailnet,
        }
        out.write(json.dumps(summary, ensure_ascii=False) + "\n")
        out.flush()
        return 0

    try:
        _validate_actor_flags(args, settings)
        if args.command == "check-tailscale":
            result, human_text = asyncio.run(
                _run_check_tailscale(settings, container_factory=container_factory)
            )
        else:
            factory: ContainerFactory = (
                RuntimeContainer.build
                if container_factory is None
                else container_factory
            )
            container = factory(settings)
            result, human_text = asyncio.run(_run_with_container(args, container))
    except MlgateError as exc:
        if json_mode:
            out.write(
                json.dumps(
                    {"ok": False, "error": str(exc), "error_type": type(exc).__name__},
                    ensure_ascii=False,
                )
                + "\n"
            )
            out.flush()
        else:
            err.write(f"error: {exc}\n")
            err.flush()
        return 1
    except Exception as exc:
        if json_mode:
            out.write(
                json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n"
            )
            out.flush()
        else:
            err.write(f"error: {exc}\n")
            err.flush()
        return 1

    if json_mode:
        out.write(
            json.dumps(
                {"ok": True, "result": _to_jsonable(result)},
                ensure_ascii=False,
            )
            + "\n"
        )
    else:
        out.write(human_text + "\n")
    out.flush()
    return 0
