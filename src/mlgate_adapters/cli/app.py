"""Command-line interface adapter (``mlgatectl``) for ``ml-gate`` control-plane operations."""

import argparse
import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO, cast
from urllib.parse import quote

import httpx

from mlgate_adapters.config import AppSettings, EnvironmentName, load_settings
from mlgate_adapters.runtime import RuntimeContainer, build_runtime
from mlgate_adapters.tailscale import HttpxTailscaleClient
from mlgate_core.errors import (
    ExternalServiceError,
    MlgateError,
    PermissionDeniedError,
    ValidationError,
)
from mlgate_core.machines import ExtraPoolName
from mlgate_core.render import (
    render_add_keys_reply,
    render_admin_extra_pool_wiped,
    render_backup_failed_alert,
    render_change_vm_reply,
    render_clone_vm_reply,
    render_config_list_reply,
    render_config_reset_reply,
    render_config_set_reply,
    render_delete_user_reply,
    render_desktop_reply,
    render_destroy_vm_reply,
    render_extend_vm_reply,
    render_list_keys_reply,
    render_maintenance_reply,
    render_node_sync_admin,
    render_onboard_result,
    render_reboot_node_reply,
    render_register_reply,
    render_remove_key_reply,
    render_rename_vm_reply,
    render_request_vm_reply,
    render_restart_vm_reply,
    render_restore_user_reply,
    render_retire_completed,
    render_shutdown_vm_reply,
    render_start_vm_reply,
    render_status_detail,
    render_status_list,
    render_template_rebuild_result,
)
from mlgate_core.types import Actor, ButtonSpec, DiscordMessage, VmImage
from mlgate_core.usecases import (
    add_keys,
    change_vm,
    clone_vm,
    delete_user,
    desktop_control,
    destroy_vm,
    extend_vm,
    get_status_detail,
    get_status_list,
    list_config,
    list_keys,
    maintenance_control,
    onboard_node,
    reboot_node,
    rebuild_node_templates,
    register,
    remove_key,
    rename_vm,
    request_vm,
    reset_config,
    restart_vm,
    restore_user,
    retire_node,
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_template_rebuild_tasks,
    set_config,
    shutdown_vm,
    start_vm,
    sync_machines_from_yaml,
    unlock_node_install,
    wipe_node_extra_pool,
)

type RuntimeFactory = Callable[[AppSettings], RuntimeContainer]

_DEFAULT_OPERATOR_DISCORD_ID = "cli-operator"


class _CliFailureWithResult(MlgateError):
    """Domain failure carrying a structured result for ``--json`` callers."""

    def __init__(self, message: str, *, result: object, human_text: str) -> None:
        super().__init__(message)
        self.result = result
        self.human_text = human_text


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


def _read_keys_input(args: argparse.Namespace, inp: TextIO) -> str:
    raw_keys_list = cast(list[str] | None, getattr(args, "key", None))
    key_file = cast(Path | None, getattr(args, "key_file", None))
    keys_stdin = bool(getattr(args, "keys_stdin", False))

    chunks: list[str] = []
    if raw_keys_list:
        chunks.extend(raw_keys_list)
    if key_file is not None:
        try:
            chunks.append(key_file.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValidationError(
                f"SSH 公開鍵ファイルを読み込めません ({key_file}): {exc}"
            ) from exc
    if keys_stdin:
        chunks.append(inp.read())
    return "\n".join(chunks)


def _validate_actor_flags(args: argparse.Namespace, settings: AppSettings) -> None:
    as_discord_id = cast(str | None, args.as_discord_id)
    sim_admin = bool(args.sim_admin)
    no_role = bool(args.no_role)

    if settings.env == "prod" and (as_discord_id is not None or sim_admin or no_role):
        raise ValidationError(
            "--as, --admin, and --no-role cannot be used when ML_GATE_ENV='prod'"
        )
    if as_discord_id is not None and not as_discord_id.strip():
        raise ValidationError("--as requires a non-empty Discord ID")
    if sim_admin and no_role:
        raise ValidationError("--admin and --no-role cannot be used together")


def _build_actor(args: argparse.Namespace, settings: AppSettings) -> Actor:
    _validate_actor_flags(args, settings)
    as_discord_id = cast(str | None, args.as_discord_id)
    sim_admin = bool(args.sim_admin)
    no_role = bool(args.no_role)

    if as_discord_id is None and not sim_admin and not no_role:
        return Actor(
            discord_id=_DEFAULT_OPERATOR_DISCORD_ID,
            has_user_role=True,
            has_admin_role=True,
            username=None,
        )

    discord_id = (
        as_discord_id.strip()
        if as_discord_id is not None
        else _DEFAULT_OPERATOR_DISCORD_ID
    )
    if no_role:
        return Actor(
            discord_id=discord_id,
            has_user_role=False,
            has_admin_role=False,
            username=None,
        )
    return Actor(
        discord_id=discord_id,
        has_user_role=True,
        has_admin_role=sim_admin,
        username=None,
    )


def _require_cli_admin(actor: Actor) -> None:
    if not actor.has_admin_role:
        raise PermissionDeniedError("このコマンドは管理者（ml-admin）のみ実行できます")


def _confirm_destructive(
    prompt_text: str,
    *,
    yes: bool,
    json_mode: bool,
    out: TextIO,
    inp: TextIO,
) -> None:
    if yes:
        return
    if json_mode:
        raise ValidationError("破壊的操作のため --yes を指定してください")
    out.write(f"{prompt_text} [y/N]: ")
    out.flush()
    answer = inp.readline().strip().lower()
    if answer not in {"y", "yes"}:
        raise ValidationError("操作をキャンセルしました")


def _build_global_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=argparse.SUPPRESS,
        help="Target environment name (defaults to ML_GATE_ENV or 'dev').",
    )
    parent.add_argument(
        "--config-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Directory containing <env>.toml files.",
    )
    parent.add_argument(
        "--as",
        dest="as_discord_id",
        default=argparse.SUPPRESS,
        help="Act as Discord ID (dev/test only; rejected in prod).",
    )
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
        description="Command-line interface adapter for ml-gate control-plane operations.",
    )
    parser.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=None,
        help="Target environment name (defaults to ML_GATE_ENV or 'dev').",
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Directory containing <env>.toml files.",
    )
    parser.add_argument(
        "--as",
        dest="as_discord_id",
        default=None,
        help="Act as Discord ID (dev/test only; rejected in prod).",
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

    gp = _build_global_parent()
    subparsers = parser.add_subparsers(dest="command", required=True)

    # check-config / check-tailscale
    subparsers.add_parser(
        "check-config",
        parents=[gp],
        help="Validate environment configuration and print non-secret summary.",
    )
    subparsers.add_parser(
        "check-tailscale",
        parents=[gp],
        help="Verify Tailscale OAuth credentials and tailnet ACL API connectivity.",
    )

    # register
    reg_p = subparsers.add_parser(
        "register",
        parents=[gp],
        help="Register a user or update Tailscale email.",
    )
    reg_p.add_argument("--username", required=True)
    reg_p.add_argument("--email", required=True)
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

    # VM lifecycle
    req_p = subparsers.add_parser(
        "request", parents=[gp], help="Provision or queue a VM."
    )
    req_p.add_argument("flavor")
    req_p.add_argument("--duration", default=None)
    req_p.add_argument(
        "--image",
        choices=("default", "desktop"),
        default="default",
    )
    req_p.add_argument("--name", default=None)
    req_p.add_argument("--vcpus", type=int, default=None)
    req_p.add_argument("--ram-gb", dest="ram_gb", type=int, default=None)
    req_p.add_argument("--node", default=None)

    shut_p = subparsers.add_parser("shutdown", parents=[gp], help="Stop a running VM.")
    shut_p.add_argument("vm")

    start_p = subparsers.add_parser("start", parents=[gp], help="Start a stopped VM.")
    start_p.add_argument("vm")
    start_p.add_argument("--duration", default=None)
    start_p.add_argument("--flavor", default=None)
    start_p.add_argument("--vcpus", type=int, default=None)
    start_p.add_argument("--ram-gb", dest="ram_gb", type=int, default=None)

    chg_p = subparsers.add_parser(
        "change",
        parents=[gp],
        help="Change a VM's flavor and/or custom vCPU/RAM allocation.",
    )
    chg_p.add_argument("vm")
    chg_p.add_argument("--flavor", default=None)
    chg_p.add_argument("--vcpus", type=int, default=None)
    chg_p.add_argument("--ram-gb", dest="ram_gb", type=int, default=None)

    restart_p = subparsers.add_parser(
        "restart",
        parents=[gp],
        help="Cold-restart a running VM while preserving GPUs and lease.",
    )
    restart_p.add_argument("vm")

    ext_p = subparsers.add_parser("extend", parents=[gp], help="Extend VM lease.")
    ext_p.add_argument("vm")
    ext_p.add_argument("duration")

    clone_p = subparsers.add_parser("clone", parents=[gp], help="Clone a stopped VM.")
    clone_p.add_argument("source_vm")
    clone_p.add_argument("new_name", nargs="?", default=None)

    ren_p = subparsers.add_parser("rename", parents=[gp], help="Rename a live VM.")
    ren_p.add_argument("vm")
    ren_p.add_argument("new_name")

    dest_p = subparsers.add_parser(
        "destroy", parents=[gp], help="Destroy a VM and local disks."
    )
    dest_p.add_argument("vm")
    dest_p.add_argument("-y", "--yes", action="store_true", default=False)

    desk_p = subparsers.add_parser(
        "desktop", parents=[gp], help="Re-issue RDP/Sunshine desktop credentials."
    )
    desk_p.add_argument("vm")

    stat_p = subparsers.add_parser(
        "status",
        parents=[gp],
        help="Show cluster, own VM ('mine'), cluster settings ('config'), all users ('users', admin), or node status.",
    )
    stat_p.add_argument("target", nargs="?", default="all")
    stat_p.add_argument("--page", type=int, default=0)

    # Admin user/node/config/periodic/backup commands
    del_p = subparsers.add_parser(
        "delete", parents=[gp], help="Schedule user deletion (admin)."
    )
    del_p.add_argument("user")
    del_p.add_argument("--days", type=int, default=None)
    del_p.add_argument("-y", "--yes", action="store_true", default=False)

    rst_p = subparsers.add_parser(
        "restore", parents=[gp], help="Restore scheduled-deletion user (admin)."
    )
    rst_p.add_argument("user")

    mnt_p = subparsers.add_parser(
        "maintenance", parents=[gp], help="Toggle node maintenance mode (admin)."
    )
    mnt_p.add_argument("node")
    mnt_p.add_argument("mode", choices=("on", "off"))

    cfg_p = subparsers.add_parser(
        "config", parents=[gp], help="Manage settings (admin)."
    )
    cfg_sub = cfg_p.add_subparsers(dest="config_command", required=True)
    cfg_list_p = cfg_sub.add_parser("list", parents=[gp], help="List settings.")
    cfg_list_p.add_argument("--scope", default=None)
    cfg_set_p = cfg_sub.add_parser("set", parents=[gp], help="Set a config value.")
    cfg_set_p.add_argument("key")
    cfg_set_p.add_argument("value")
    cfg_set_p.add_argument("--scope", default=None)
    cfg_reset_p = cfg_sub.add_parser(
        "reset", parents=[gp], help="Reset a config override."
    )
    cfg_reset_p.add_argument("key")
    cfg_reset_p.add_argument("--scope", default=None)

    node_p = subparsers.add_parser(
        "node", parents=[gp], help="Manage Proxmox nodes (admin)."
    )
    node_sub = node_p.add_subparsers(dest="node_command", required=True)
    node_sub.add_parser(
        "sync", parents=[gp], help="Sync machines.yaml and alerts from git."
    )
    node_onb_p = node_sub.add_parser(
        "onboard", parents=[gp], help="Onboard a pending Proxmox node."
    )
    node_onb_p.add_argument("node")
    node_unl_p = node_sub.add_parser(
        "unlock-install", parents=[gp], help="Unlock a node for PXE/USB reinstall."
    )
    node_unl_p.add_argument("node")
    node_ret_p = node_sub.add_parser(
        "retire", parents=[gp], help="Retire a Proxmox node."
    )
    node_ret_p.add_argument("node")
    node_tpl_p = node_sub.add_parser(
        "rebuild-templates",
        parents=[gp],
        help="Rebuild Debian 13 VM base templates on an active node (or --all).",
    )
    node_tpl_p.add_argument("node", nargs="?", default=None)
    node_tpl_p.add_argument(
        "--all",
        dest="all_nodes",
        action="store_true",
        default=False,
        help="Rebuild VM templates on all active nodes sequentially.",
    )
    node_wipe_p = node_sub.add_parser(
        "wipe-extra",
        parents=[gp],
        help="Safely wipe an unmounted extra-pool disk ('fast' or 'hdd') before onboarding.",
    )
    node_wipe_p.add_argument("node")
    node_wipe_p.add_argument("pool", choices=("fast", "hdd"))
    node_wipe_p.add_argument("-y", "--yes", action="store_true", default=False)
    node_reboot_p = node_sub.add_parser(
        "reboot",
        parents=[gp],
        help="Request a physical Proxmox VE node reboot (admin).",
    )
    node_reboot_p.add_argument("node")
    node_reboot_p.add_argument("-y", "--yes", action="store_true", default=False)

    tick_p = subparsers.add_parser(
        "tick", parents=[gp], help="Run periodic tasks once (admin)."
    )
    tick_p.add_argument("which", choices=("1m", "5m", "1h", "templates"))
    tick_p.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Ignore interval/hour/cooldown when running 'tick templates'.",
    )

    subparsers.add_parser("backup", parents=[gp], help="Run restic backup now (admin).")

    return parser


def _build_check_config_summary(settings: AppSettings) -> tuple[dict[str, object], str]:
    summary: dict[str, object] = {
        "env": settings.env,
        "env_tag": settings.env_tag,
        "notifier": settings.notifier,
        "registry_db": str(settings.paths.registry_db),
        "machines_yaml": str(settings.paths.machines_yaml),
        "prometheus_url": settings.prometheus.url,
        "tailnet": settings.tailscale.tailnet,
        "http_install": f"{settings.http_install.host}:{settings.http_install.port}",
    }
    human = "\n".join(f"{k}={v}" for k, v in summary.items())
    return summary, human


async def _run_check_tailscale(
    settings: AppSettings,
    *,
    runtime_override: RuntimeContainer | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict[str, object], str]:
    if runtime_override is not None and not isinstance(
        runtime_override.tailscale, HttpxTailscaleClient
    ):
        result: dict[str, object] = {
            "tailnet": settings.tailscale.tailnet,
            "oauth_ok": True,
            "acl_ok": True,
            "client": type(runtime_override.tailscale).__name__,
        }
        human = (
            f"tailscale ok: tailnet={settings.tailscale.tailnet}, "
            f"client={result['client']}"
        )
        return result, human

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

    encoded_tailnet = quote(settings.tailscale.tailnet, safe="")
    async with httpx.AsyncClient(
        base_url=settings.tailscale.api_base_url.rstrip("/"),
        transport=transport,
        timeout=15.0,
    ) as client:
        try:
            tok_resp = await client.post(
                "/api/v2/oauth/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                },
            )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Tailscale OAuth token request failed: {exc}"
            ) from exc

        if not (200 <= tok_resp.status_code < 300):
            raise ExternalServiceError(
                f"Tailscale OAuth token request failed ({tok_resp.status_code})"
            )

        try:
            tok_payload = cast(object, tok_resp.json())
        except ValueError as exc:
            raise ExternalServiceError(
                f"Tailscale OAuth token response is not valid JSON: {exc}"
            ) from exc

        if not isinstance(tok_payload, dict):
            raise ExternalServiceError(
                "Tailscale OAuth token response must be a JSON object"
            )
        tok_map = cast(dict[object, object], tok_payload)
        token = tok_map.get("access_token")
        if not isinstance(token, str) or not token:
            raise ExternalServiceError(
                "Tailscale OAuth token response missing access_token"
            )
        raw_scope = tok_map.get("scope")
        scopes = (
            sorted(s for s in raw_scope.split() if s)
            if isinstance(raw_scope, str)
            else []
        )

        try:
            acl_resp = await client.get(
                f"/api/v2/tailnet/{encoded_tailnet}/acl",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(f"Tailscale ACL check failed: {exc}") from exc

        if not (200 <= acl_resp.status_code < 300):
            raise ExternalServiceError(
                f"Tailscale ACL check failed ({acl_resp.status_code})"
            )

    live_result: dict[str, object] = {
        "tailnet": settings.tailscale.tailnet,
        "oauth_ok": True,
        "acl_ok": True,
        "granted_scopes": scopes,
    }
    scopes_text = ",".join(scopes) if scopes else "(unspecified)"
    human = (
        f"tailscale ok: tailnet={settings.tailscale.tailnet}, "
        f"oauth_ok=True, acl_ok=True, scopes={scopes_text}"
    )
    return live_result, human


async def _dispatch_async(
    args: argparse.Namespace,
    container: RuntimeContainer,
    *,
    out: TextIO,
    inp: TextIO,
) -> tuple[object, str]:
    actor = _build_actor(args, container.settings)
    cfg = container.core_config
    cmd = cast(str, args.command)
    json_mode = bool(args.json_output)

    if cmd == "register":
        raw_keys = _read_keys_input(args, inp)
        async with container.mutation_lock:
            reg_res = await register(
                actor,
                cast(str, args.username),
                raw_keys,
                cast(str, args.email),
                registry=container.registry,
                key_inspector=container.key_inspector,
                smb=container.smb,
                tailscale=container.tailscale,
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
            raw_keys = _read_keys_input(args, inp)
            async with container.mutation_lock:
                add_res = await add_keys(
                    actor,
                    raw_keys,
                    registry=container.registry,
                    key_inspector=container.key_inspector,
                    hypervisor=container.hypervisor,
                    clock=container.clock,
                    tailscale=container.tailscale,
                    notifier=container.notifier,
                    config=cfg,
                )
            return add_res, _format_discord_message(
                render_add_keys_reply(add_res, env_tag=cfg.env_tag)
            )
        if sub == "remove":
            async with container.mutation_lock:
                rm_res = await remove_key(
                    actor,
                    cast(str, args.selector),
                    registry=container.registry,
                    hypervisor=container.hypervisor,
                    clock=container.clock,
                    tailscale=container.tailscale,
                    notifier=container.notifier,
                    config=cfg,
                )
            return rm_res, _format_discord_message(
                render_remove_key_reply(rm_res, env_tag=cfg.env_tag)
            )
        list_res = await list_keys(
            actor,
            registry=container.registry,
            tailscale=container.tailscale,
            notifier=container.notifier,
            config=cfg,
        )
        return list_res, _format_discord_message(
            render_list_keys_reply(list_res, env_tag=cfg.env_tag)
        )

    if cmd == "request":
        async with container.mutation_lock:
            req_res = await request_vm(
                actor,
                cast(str, args.flavor),
                cast(str | None, args.duration),
                cast(VmImage, args.image),
                cast(str | None, args.name),
                vcpus=cast(int | None, args.vcpus),
                ram_gb=cast(int | None, args.ram_gb),
                node_name=cast(str | None, args.node),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return req_res, _format_discord_message(
            render_request_vm_reply(req_res, env_tag=cfg.env_tag)
        )

    if cmd == "shutdown":
        async with container.mutation_lock:
            shut_res = await shutdown_vm(
                actor,
                cast(str, args.vm),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return shut_res, _format_discord_message(
            render_shutdown_vm_reply(shut_res, env_tag=cfg.env_tag)
        )

    if cmd == "start":
        async with container.mutation_lock:
            start_res = await start_vm(
                actor,
                cast(str, args.vm),
                cast(str | None, args.duration),
                cast(str | None, args.flavor),
                vcpus=cast(int | None, args.vcpus),
                ram_gb=cast(int | None, args.ram_gb),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return start_res, _format_discord_message(
            render_start_vm_reply(start_res, env_tag=cfg.env_tag)
        )

    if cmd == "change":
        async with container.mutation_lock:
            chg_res = await change_vm(
                actor,
                cast(str, args.vm),
                flavor_name=cast(str | None, args.flavor),
                vcpus=cast(int | None, args.vcpus),
                ram_gb=cast(int | None, args.ram_gb),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return chg_res, _format_discord_message(
            render_change_vm_reply(chg_res, env_tag=cfg.env_tag)
        )

    if cmd == "restart":
        async with container.mutation_lock:
            restart_res = await restart_vm(
                actor,
                cast(str, args.vm),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return restart_res, _format_discord_message(
            render_restart_vm_reply(restart_res, env_tag=cfg.env_tag)
        )

    if cmd == "extend":
        async with container.mutation_lock:
            ext_res = await extend_vm(
                actor,
                cast(str, args.vm),
                cast(str, args.duration),
                registry=container.registry,
                notifier=container.notifier,
                clock=container.clock,
                tailscale=container.tailscale,
                config=cfg,
            )
        return ext_res, _format_discord_message(
            render_extend_vm_reply(ext_res, env_tag=cfg.env_tag)
        )

    if cmd == "clone":
        async with container.mutation_lock:
            clone_res = await clone_vm(
                actor,
                cast(str, args.source_vm),
                cast(str | None, args.new_name),
                registry=container.registry,
                hypervisor=container.hypervisor,
                clock=container.clock,
                tailscale=container.tailscale,
                notifier=container.notifier,
                config=cfg,
            )
        return clone_res, _format_discord_message(
            render_clone_vm_reply(clone_res, env_tag=cfg.env_tag)
        )

    if cmd == "rename":
        async with container.mutation_lock:
            ren_res = await rename_vm(
                actor,
                cast(str, args.vm),
                cast(str, args.new_name),
                registry=container.registry,
                hypervisor=container.hypervisor,
                metrics=container.metrics,
                clock=container.clock,
                tailscale=container.tailscale,
                notifier=container.notifier,
                config=cfg,
            )
        return ren_res, _format_discord_message(
            render_rename_vm_reply(ren_res, env_tag=cfg.env_tag)
        )

    if cmd == "destroy":
        vm_name = cast(str, args.vm)
        _confirm_destructive(
            f"VM '{vm_name}' と全ローカルディスクを破棄しますか？",
            yes=bool(args.yes),
            json_mode=json_mode,
            out=out,
            inp=inp,
        )
        async with container.mutation_lock:
            dest_res = await destroy_vm(
                actor,
                vm_name,
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return dest_res, _format_discord_message(
            render_destroy_vm_reply(dest_res, env_tag=cfg.env_tag)
        )

    if cmd == "desktop":
        async with container.mutation_lock:
            desk_res = await desktop_control(
                actor,
                cast(str, args.vm),
                registry=container.registry,
                hypervisor=container.hypervisor,
                notifier=container.notifier,
                tailscale=container.tailscale,
                config=cfg,
            )
        return desk_res, _format_discord_message(
            render_desktop_reply(desk_res, env_tag=cfg.env_tag)
        )

    if cmd == "status":
        target = cast(str, args.target).strip() or "all"
        if target.lower() in {"all", "mine", "users", "config"}:
            list_st = await get_status_list(
                actor,
                target,
                page=int(args.page),
                registry=container.registry,
                metrics=container.metrics,
                clock=container.clock,
                hypervisor=container.hypervisor,
                tailscale=container.tailscale,
                notifier=container.notifier,
                config=cfg,
            )
            return list_st, _format_discord_message(
                render_status_list(list_st, env_tag=cfg.env_tag)
            )
        detail_st = await get_status_detail(
            actor,
            target,
            registry=container.registry,
            metrics=container.metrics,
            clock=container.clock,
            tailscale=container.tailscale,
            notifier=container.notifier,
            config=cfg,
        )
        return detail_st, _format_discord_message(
            render_status_detail(detail_st, env_tag=cfg.env_tag)
        )

    if cmd == "delete":
        target_user = cast(str, args.user)
        _require_cli_admin(actor)
        _confirm_destructive(
            f"利用者 '{target_user}' の削除予定を登録しますか？",
            yes=bool(args.yes),
            json_mode=json_mode,
            out=out,
            inp=inp,
        )
        async with container.mutation_lock:
            del_res = await delete_user(
                actor,
                target_user,
                cast(int | None, args.days),
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return del_res, _format_discord_message(
            render_delete_user_reply(del_res, env_tag=cfg.env_tag)
        )

    if cmd == "restore":
        async with container.mutation_lock:
            rst_res = await restore_user(
                actor,
                cast(str, args.user),
                registry=container.registry,
                smb=container.smb,
                tailscale=container.tailscale,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return rst_res, _format_discord_message(
            render_restore_user_reply(rst_res, env_tag=cfg.env_tag)
        )

    if cmd == "maintenance":
        enabled = cast(str, args.mode) == "on"
        async with container.mutation_lock:
            mnt_res = await maintenance_control(
                actor,
                cast(str, args.node),
                enabled,
                registry=container.registry,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return mnt_res, _format_discord_message(
            render_maintenance_reply(mnt_res, env_tag=cfg.env_tag)
        )

    if cmd == "config":
        sub = cast(str, args.config_command)
        if sub == "list":
            cl_res = await list_config(
                actor,
                cast(str | None, args.scope),
                registry=container.registry,
            )
            return cl_res, _format_discord_message(
                render_config_list_reply(cl_res, env_tag=cfg.env_tag)
            )
        if sub == "set":
            async with container.mutation_lock:
                cs_res = await set_config(
                    actor,
                    cast(str, args.key),
                    cast(str, args.value),
                    cast(str | None, args.scope),
                    registry=container.registry,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
            return cs_res, _format_discord_message(
                render_config_set_reply(cs_res, env_tag=cfg.env_tag)
            )
        async with container.mutation_lock:
            cr_res = await reset_config(
                actor,
                cast(str, args.key),
                cast(str | None, args.scope),
                registry=container.registry,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        return cr_res, _format_discord_message(
            render_config_reset_reply(cr_res, env_tag=cfg.env_tag)
        )

    if cmd == "node":
        _require_cli_admin(actor)
        sub = cast(str, args.node_command)
        if sub == "sync":
            git_state = container.git_source.fetch_and_check()
            if git_state.error or git_state.machines_config is None:
                raise ValidationError(
                    git_state.error or "machines.yaml の同期に失敗しました"
                )
            async with container.mutation_lock:
                sync_res = await sync_machines_from_yaml(
                    git_state.machines_config,
                    git_state.alerts,
                    registry=container.registry,
                    metrics=container.metrics,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
            return sync_res, _format_discord_message(
                render_node_sync_admin(sync_res, env_tag=cfg.env_tag)
            )
        if sub == "onboard":
            async with container.mutation_lock:
                onb_res = await onboard_node(
                    cast(str, args.node),
                    registry=container.registry,
                    provisioner=container.provisioner,
                    metrics=container.metrics,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
            human_onb = _format_discord_message(
                render_onboard_result(onb_res, env_tag=cfg.env_tag)
            )
            if onb_res.error is not None:
                raise _CliFailureWithResult(
                    onb_res.error, result=onb_res, human_text=human_onb
                )
            return onb_res, human_onb
        if sub == "unlock-install":
            async with container.mutation_lock:
                unlocked = await unlock_node_install(
                    actor,
                    cast(str, args.node),
                    registry=container.registry,
                    clock=container.clock,
                )
            msg = f"🔓 ノード `{unlocked.name}` のインストールロックを解除し、`{unlocked.state}` に戻しました。"
            if cfg.env_tag:
                msg = f"{msg} {cfg.env_tag}"
            return unlocked, msg
        if sub == "rebuild-templates":
            target_node = cast(str | None, args.node)
            all_nodes = bool(args.all_nodes)
            if all_nodes and target_node is not None:
                raise ValidationError("ノード名と --all は同時に指定できません")
            if not all_nodes and not target_node:
                raise ValidationError("対象ノード名または --all を指定してください")
            if all_nodes:
                tpl_all = await run_template_rebuild_tasks(
                    registry=container.registry,
                    provisioner=container.provisioner,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                    force=True,
                    state_lock=container.mutation_lock,
                )
                human_all = (
                    f"rebuild-templates --all: checked={tpl_all.checked_nodes}, "
                    f"rebuilt={len(tpl_all.rebuilt)}, failed={len(tpl_all.failed)}"
                )
                if tpl_all.failed:
                    err_summary = "; ".join(
                        f"{r.node.name}: {r.error}" for r in tpl_all.failed
                    )
                    raise _CliFailureWithResult(
                        err_summary, result=tpl_all, human_text=human_all
                    )
                return tpl_all, human_all

            assert target_node is not None
            tpl_res = await rebuild_node_templates(
                target_node,
                registry=container.registry,
                provisioner=container.provisioner,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
                state_lock=container.mutation_lock,
            )
            human_tpl = _format_discord_message(
                render_template_rebuild_result(tpl_res, env_tag=cfg.env_tag)
            )
            if tpl_res.error is not None:
                raise _CliFailureWithResult(
                    tpl_res.error, result=tpl_res, human_text=human_tpl
                )
            return tpl_res, human_tpl
        if sub == "wipe-extra":
            target_node_name = cast(str, args.node)
            pool_name = cast(ExtraPoolName, args.pool)
            _confirm_destructive(
                f"ノード '{target_node_name}' の追加プール '{pool_name}' 用ディスクを初期化（データ消去）しますか？",
                yes=bool(args.yes),
                json_mode=json_mode,
                out=out,
                inp=inp,
            )
            async with container.mutation_lock:
                wipe_res = await wipe_node_extra_pool(
                    actor,
                    target_node_name,
                    pool_name,
                    registry=container.registry,
                    provisioner=container.provisioner,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
            return wipe_res, _format_discord_message(
                render_admin_extra_pool_wiped(wipe_res, env_tag=cfg.env_tag)
            )
        if sub == "reboot":
            target_node_name = cast(str, args.node)
            _confirm_destructive(
                f"物理ノード '{target_node_name}' を再起動しますか？",
                yes=bool(args.yes),
                json_mode=json_mode,
                out=out,
                inp=inp,
            )
            async with container.mutation_lock:
                reboot_res = await reboot_node(
                    actor,
                    target_node_name,
                    registry=container.registry,
                    hypervisor=container.hypervisor,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
            return reboot_res, _format_discord_message(
                render_reboot_node_reply(reboot_res, env_tag=cfg.env_tag)
            )
        async with container.mutation_lock:
            ret_res = await retire_node(
                cast(str, args.node),
                registry=container.registry,
                metrics=container.metrics,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
            )
        if ret_res.completed:
            return ret_res, _format_discord_message(
                render_retire_completed(ret_res, env_tag=cfg.env_tag)
            )
        ret_msg = (
            f"⏳ ノード `{ret_res.node.name}` を `retiring` に移行しました"
            f"（残存 VM: {ret_res.remaining_vms} 台）。"
        )
        if cfg.env_tag:
            ret_msg = f"{ret_msg} {cfg.env_tag}"
        return ret_res, ret_msg

    if cmd == "tick":
        _require_cli_admin(actor)
        which = cast(str, args.which)
        if which == "templates":
            res_tpl = await run_template_rebuild_tasks(
                registry=container.registry,
                provisioner=container.provisioner,
                notifier=container.notifier,
                clock=container.clock,
                config=cfg,
                force=bool(args.force),
                state_lock=container.mutation_lock,
            )
            human_tick_tpl = (
                f"tick templates: checked={res_tpl.checked_nodes}, "
                f"due={len(res_tpl.due_nodes)}, "
                f"rebuilt={len(res_tpl.rebuilt)}, "
                f"failed={len(res_tpl.failed)}"
            )
            if res_tpl.failed:
                err_summary = "; ".join(
                    f"{r.node.name}: {r.error}" for r in res_tpl.failed
                )
                raise _CliFailureWithResult(
                    err_summary, result=res_tpl, human_text=human_tick_tpl
                )
            return res_tpl, human_tick_tpl
        async with container.mutation_lock:
            if which == "1m":
                res_1m = await run_1m_tasks(
                    registry=container.registry,
                    hypervisor=container.hypervisor,
                    smb=container.smb,
                    tailscale=container.tailscale,
                    metrics=container.metrics,
                    notifier=container.notifier,
                    clock=container.clock,
                    config=cfg,
                )
                return res_1m, (
                    f"tick 1m: expiring={res_1m.expiring_notified}, "
                    f"expired={res_1m.expired_shutdown}, "
                    f"poweroff={res_1m.poweroff_synced}, "
                    f"restarted={res_1m.node_reboot_restarted}, "
                    f"missing={res_1m.missing_synced}, "
                    f"dispatched={res_1m.dispatched}, "
                    f"storage={res_1m.storage_published}, "
                    f"errors={len(res_1m.errors)}"
                )
            if which == "5m":
                res_5m = await run_5m_tasks(
                    git_source=container.git_source,
                    registry=container.registry,
                    metrics=container.metrics,
                    notifier=container.notifier,
                    clock=container.clock,
                    self_updater=container.self_updater,
                    config=cfg,
                )
                if res_5m.error:
                    raise _CliFailureWithResult(
                        res_5m.error,
                        result=res_5m,
                        human_text=f"tick 5m failed: {res_5m.error}",
                    )
                return res_5m, (
                    f"tick 5m: git_synced={res_5m.git_synced}, "
                    f"updated={res_5m.self_update.updated if res_5m.self_update else False}"
                )
            res_1h = await run_1h_tasks(
                registry=container.registry,
                hypervisor=container.hypervisor,
                smb=container.smb,
                tailscale=container.tailscale,
                metrics=container.metrics,
                notifier=container.notifier,
                backup=container.backup_runner,
                clock=container.clock,
                config=cfg,
            )
            return res_1h, (
                f"tick 1h: purged={len(res_1h.due_deletions.processed)}, "
                f"retired={res_1h.retried_retired_nodes}, "
                f"reconciled={res_1h.reconciled_vms}"
            )

    if cmd == "backup":
        _require_cli_admin(actor)
        async with container.mutation_lock:
            bk_res = await container.backup_runner.run_backup()
        if not bk_res.local_ok or not bk_res.remote_ok:
            human_bk = _format_discord_message(
                render_backup_failed_alert(bk_res, env_tag=cfg.env_tag)
            )
            errors = [
                msg
                for msg in (bk_res.local_error, bk_res.remote_error)
                if msg is not None
            ]
            raise _CliFailureWithResult(
                "; ".join(errors) if errors else "backup failed",
                result=bk_res,
                human_text=human_bk,
            )
        return bk_res, (
            f"backup ok: local_ok={bk_res.local_ok}, remote_ok={bk_res.remote_ok}"
        )

    raise ValidationError(f"Unknown command: {cmd}")


async def _run_owned_container(
    args: argparse.Namespace,
    container: RuntimeContainer,
    *,
    close_container: bool,
    out: TextIO,
    inp: TextIO,
) -> tuple[object, str]:
    try:
        return await _dispatch_async(args, container, out=out, inp=inp)
    finally:
        if close_container:
            await container.aclose()


def _emit_error(
    exc: Exception,
    *,
    json_mode: bool,
    out: TextIO,
    err: TextIO,
) -> None:
    if isinstance(exc, _CliFailureWithResult):
        if json_mode:
            payload = {
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "result": _to_jsonable(exc.result),
            }
            out.write(json.dumps(payload, ensure_ascii=False) + "\n")
            out.flush()
        else:
            err.write(exc.human_text + "\n")
            err.flush()
        return

    if json_mode:
        payload_err: dict[str, object] = {
            "ok": False,
            "error": str(exc),
        }
        if isinstance(exc, MlgateError):
            payload_err["error_type"] = type(exc).__name__
        out.write(json.dumps(payload_err, ensure_ascii=False) + "\n")
        out.flush()
    else:
        err.write(f"error: {exc}\n")
        err.flush()


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime_override: RuntimeContainer | None = None,
    runtime_factory: RuntimeFactory | None = None,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    tailscale_transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Run ``mlgatectl`` with ``argv`` and return a POSIX exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    inp = sys.stdin if stdin is None else stdin

    parser = _build_parser()
    try:
        with contextlib.ExitStack() as stack:
            if stdout is not None:
                stack.enter_context(contextlib.redirect_stdout(out))
            if stderr is not None:
                stack.enter_context(contextlib.redirect_stderr(err))
            args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1

    json_mode = bool(args.json_output)

    try:
        if runtime_override is not None:
            settings = runtime_override.settings
        else:
            settings = load_settings(
                env=cast(EnvironmentName | None, args.env),
                config_dir=cast(Path | None, args.config_dir),
                environ=environ,
            )
    except Exception as exc:
        _emit_error(exc, json_mode=json_mode, out=out, err=err)
        return 2

    onboard_log_handler: logging.Handler | None = None
    onboard_logger = logging.getLogger("provision.node_onboard")
    prev_onboard_level = onboard_logger.level
    prev_onboard_propagate = onboard_logger.propagate
    if not json_mode and (
        (
            getattr(args, "command", None) == "node"
            and getattr(args, "node_command", None)
            in {"onboard", "rebuild-templates", "wipe-extra"}
        )
        or (
            getattr(args, "command", None) == "tick"
            and getattr(args, "which", None) == "templates"
        )
    ):
        onboard_log_handler = logging.StreamHandler(err)
        onboard_log_handler.setFormatter(
            logging.Formatter("%(asctime)s [onboard] %(message)s", datefmt="%H:%M:%S")
        )
        onboard_logger.addHandler(onboard_log_handler)
        onboard_logger.setLevel(logging.INFO)
        onboard_logger.propagate = False

    try:
        _validate_actor_flags(args, settings)
        cmd = cast(str, args.command)
        if cmd == "check-config":
            result, human_text = _build_check_config_summary(settings)
        elif cmd == "check-tailscale":
            result, human_text = asyncio.run(
                _run_check_tailscale(
                    settings,
                    runtime_override=runtime_override,
                    transport=tailscale_transport,
                )
            )
        elif runtime_override is not None:
            result, human_text = asyncio.run(
                _run_owned_container(
                    args,
                    runtime_override,
                    close_container=False,
                    out=out,
                    inp=inp,
                )
            )
        else:
            factory: RuntimeFactory = (
                build_runtime if runtime_factory is None else runtime_factory
            )
            container = factory(settings)
            result, human_text = asyncio.run(
                _run_owned_container(
                    args,
                    container,
                    close_container=True,
                    out=out,
                    inp=inp,
                )
            )
    except Exception as exc:
        _emit_error(exc, json_mode=json_mode, out=out, err=err)
        return 1
    finally:
        if onboard_log_handler is not None:
            onboard_logger.removeHandler(onboard_log_handler)
            onboard_logger.setLevel(prev_onboard_level)
            onboard_logger.propagate = prev_onboard_propagate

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
