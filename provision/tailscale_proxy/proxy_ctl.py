#!/usr/bin/env python3
"""Manage the client-side Docker Tailscale proxy and ~/.ssh/config block.

Uses only the Python standard library so end users can run it directly with
``python3`` without installing project dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

BLOCK_START = "# >>> ml-infra tailscale-proxy >>>"
BLOCK_END = "# <<< ml-infra tailscale-proxy <<<"
_MATCH_HOSTS = "192.168.200.*,192.168.201.*,192.168.202.*,192.168.203.*"
_TAILSCALE_SOCKET = "/tmp/tailscaled.sock"
_LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/\S+")
_WINDOWS_GIT_CONNECT = Path("C:/Program Files/Git/mingw64/bin/connect.exe")

type CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
type WhichFn = Callable[[str], str | None]


def _default_runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        check=False,
    )


def _validate_port(port: int) -> None:
    if not (1 <= port <= 65535):
        raise ValueError(f"SOCKS5 port must be between 1 and 65535, got {port}")


def _format_executable(path_str: str) -> str:
    normalized = path_str.replace("\\", "/")
    return f'"{normalized}"' if " " in normalized else normalized


def detect_socks5_proxy_command(
    port: int,
    *,
    which: WhichFn = shutil.which,
    runner: CommandRunner = _default_runner,
    platform: str = sys.platform,
    windows_git_connect: Path = _WINDOWS_GIT_CONNECT,
) -> str:
    """Detect an available local SOCKS5 ProxyCommand for OpenSSH."""
    _validate_port(port)

    if platform == "win32":
        connect_path = which("connect")
        if connect_path:
            return f"{_format_executable(connect_path)} -S 127.0.0.1:{port} %h %p"
        if windows_git_connect.is_file():
            return f"{_format_executable(str(windows_git_connect))} -S 127.0.0.1:{port} %h %p"

    nc_path = which("nc")
    if nc_path:
        help_res = runner([nc_path, "-h"])
        help_text = f"{help_res.stdout}\n{help_res.stderr}"
        if "-X" in help_text:
            return f"nc -X 5 -x 127.0.0.1:{port} %h %p"

    if which("ncat"):
        return f"ncat --proxy-type socks5 --proxy 127.0.0.1:{port} %h %p"

    if which("connect"):
        return f"connect -S 127.0.0.1:{port} %h %p"

    raise RuntimeError(
        "No SOCKS5 proxy helper found (checked OpenBSD nc, ncat, connect). "
        "Install openbsd-netcat/nmap (or Git for Windows) or pass --proxy-command explicitly."
    )


def render_ssh_config_block(proxy_command: str) -> str:
    """Render the managed OpenSSH Match block for ML Infra subnets."""
    cleaned = proxy_command.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError("ProxyCommand must be a non-empty single line")
    return (
        f"{BLOCK_START}\n"
        f"Match host {_MATCH_HOSTS}\n"
        f"    ProxyCommand {cleaned}\n"
        f"{BLOCK_END}\n"
    )


def _find_block_span(text: str) -> tuple[int, int] | None:
    start = text.find(BLOCK_START)
    end = text.find(BLOCK_END)
    if start == -1 and end == -1:
        return None
    if start == -1 or end == -1 or end < start:
        raise ValueError(
            "Found unterminated ml-infra tailscale-proxy block in SSH config"
        )
    end_after = end + len(BLOCK_END)
    if end_after < len(text) and text[end_after] == "\n":
        end_after += 1
    return start, end_after


def _atomic_write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def install_ssh_config(ssh_config: Path, proxy_command: str) -> bool:
    """Idempotently install or update the managed ProxyCommand block."""
    block = render_ssh_config_block(proxy_command)
    existing = ssh_config.read_text(encoding="utf-8") if ssh_config.exists() else ""

    span = _find_block_span(existing)
    if span is not None:
        start, end = span
        updated = existing[:start] + block + existing[end:]
    elif not existing:
        updated = block
    else:
        sep = "\n" if existing.endswith("\n") else "\n\n"
        updated = existing + sep + block

    if updated == existing and ssh_config.exists():
        return False

    _atomic_write_private(ssh_config, updated)
    return True


def remove_ssh_config(ssh_config: Path) -> bool:
    """Idempotently remove the managed ProxyCommand block without touching other entries."""
    if not ssh_config.exists():
        return False

    existing = ssh_config.read_text(encoding="utf-8")
    span = _find_block_span(existing)
    if span is None:
        return False

    start, end = span
    before = existing[:start]
    after = existing[end:]

    if before and after:
        updated = before.rstrip("\n") + "\n\n" + after.lstrip("\n")
    elif before:
        updated = before.rstrip("\n") + "\n"
    else:
        updated = after.lstrip("\n")

    _atomic_write_private(ssh_config, updated)
    return True


def _extract_login_url_from_logs(
    compose_file: Path, runner: CommandRunner
) -> str | None:
    logs_res = runner(
        [
            "docker",
            "compose",
            "-f",
            str(compose_file),
            "logs",
            "--tail=50",
            "ts-proxy",
        ]
    )
    combined = f"{logs_res.stdout}\n{logs_res.stderr}"
    matches = _LOGIN_URL_RE.findall(combined)
    return matches[-1] if matches else None


def _wait_for_tailscale_running(
    compose_file: Path,
    *,
    timeout_seconds: float,
    poll_interval_seconds: float,
    runner: CommandRunner,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
) -> list[str]:
    deadline = monotonic() + timeout_seconds
    shown_url: str | None = None

    while True:
        status_res = runner(
            [
                "docker",
                "compose",
                "-f",
                str(compose_file),
                "exec",
                "-T",
                "ts-proxy",
                "tailscale",
                f"--socket={_TAILSCALE_SOCKET}",
                "status",
                "--json",
            ]
        )
        if status_res.returncode == 0 and status_res.stdout.strip():
            try:
                payload: dict[str, Any] = json.loads(status_res.stdout)
            except json.JSONDecodeError:
                payload = {}

            state = str(payload.get("BackendState", ""))
            if state == "Running":
                raw_ips = payload.get("TailscaleIPs")
                if isinstance(raw_ips, list):
                    return [str(ip) for ip in raw_ips]
                return []

            auth_url = str(payload.get("AuthURL") or "").strip()
            if not auth_url and state in {"NeedsLogin", "NoState", "Starting"}:
                auth_url = _extract_login_url_from_logs(compose_file, runner) or ""
            if auth_url and auth_url != shown_url:
                shown_url = auth_url
                print(
                    'Login required: open this URL and select the "ML Infra" tailnet:\n'
                    f"  {auth_url}",
                    flush=True,
                )

        if monotonic() >= deadline:
            raise TimeoutError(
                "Timed out waiting for Tailscale proxy login/connection. "
                "Check `just ts-logs` and retry `just ts-up`."
            )
        sleep(poll_interval_seconds)


def run_up(
    *,
    compose_file: Path,
    ssh_config: Path,
    port: int,
    proxy_command: str | None = None,
    skip_ssh_config: bool = False,
    timeout_seconds: float = 300.0,
    poll_interval_seconds: float = 1.0,
    runner: CommandRunner = _default_runner,
    which: WhichFn = shutil.which,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Start ts-proxy, wait until Tailscale is Running, and configure ~/.ssh/config."""
    _validate_port(port)

    up_res = runner(["docker", "compose", "-f", str(compose_file), "up", "-d"])
    if up_res.returncode != 0:
        detail = (up_res.stderr or up_res.stdout).strip()
        raise RuntimeError(f"Failed to start Tailscale proxy container: {detail}")

    ts_ips = _wait_for_tailscale_running(
        compose_file,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        runner=runner,
        monotonic=monotonic,
        sleep=sleep,
    )
    ip_note = f" ({', '.join(ts_ips)})" if ts_ips else ""
    print(f"Tailscale proxy connected{ip_note}.", flush=True)

    if not skip_ssh_config:
        resolved_cmd = proxy_command or detect_socks5_proxy_command(
            port, which=which, runner=runner
        )
        changed = install_ssh_config(ssh_config, resolved_cmd)
        action = "Updated" if changed else "Already configured"
        print(f"{action} {ssh_config} with: {resolved_cmd}", flush=True)

    http_port = os.environ.get("ML_TS_HTTP_PROXY_PORT", "1056")
    print(
        f"Ready! Connect via SSH (`ssh <user>@<vm-ip>`), VSCode Remote-SSH, "
        f"SOCKS5 (`127.0.0.1:{port}`), or HTTP proxy (`http://127.0.0.1:{http_port}`).",
        flush=True,
    )


def run_down(
    *,
    compose_file: Path,
    ssh_config: Path,
    remove_volumes: bool = False,
    keep_ssh_config: bool = False,
    runner: CommandRunner = _default_runner,
) -> None:
    """Stop client-side Tailscale proxy containers and clean up ~/.ssh/config."""
    cmd = [
        "docker",
        "compose",
        "-f",
        str(compose_file),
        "--profile",
        "desktop",
        "down",
    ]
    if remove_volumes:
        cmd.append("-v")

    down_res = runner(cmd)
    if down_res.returncode != 0:
        detail = (down_res.stderr or down_res.stdout).strip()
        raise RuntimeError(f"Failed to stop Tailscale proxy containers: {detail}")

    if not keep_ssh_config:
        removed = remove_ssh_config(ssh_config)
        if removed:
            print(f"Removed ml-infra tailscale-proxy block from {ssh_config}.")


def _default_socks5_port() -> int:
    raw = os.environ.get("ML_TS_SOCKS5_PORT", "1055")
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid ML_TS_SOCKS5_PORT value: {raw!r}") from exc
    _validate_port(port)
    return port


def _default_ssh_config_path() -> Path:
    return Path.home() / ".ssh" / "config"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage the ML Infra client-side Docker Tailscale proxy."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser(
        "up",
        help="Start ts-proxy, wait for Tailscale login if needed, and update ~/.ssh/config.",
    )
    p_up.add_argument(
        "--compose-file",
        type=Path,
        default=Path("compose.tailscale-proxy.yaml"),
    )
    p_up.add_argument(
        "--ssh-config",
        type=Path,
        default=None,
    )
    p_up.add_argument("--port", type=int, default=None)
    p_up.add_argument("--proxy-command", default=None)
    p_up.add_argument("--timeout", type=float, default=300.0)
    p_up.add_argument("--skip-ssh-config", action="store_true")

    p_down = sub.add_parser(
        "down",
        help="Stop proxy containers and remove the managed ~/.ssh/config block.",
    )
    p_down.add_argument(
        "--compose-file",
        type=Path,
        default=Path("compose.tailscale-proxy.yaml"),
    )
    p_down.add_argument("--ssh-config", type=Path, default=None)
    p_down.add_argument("-v", "--volumes", action="store_true")
    p_down.add_argument("--keep-ssh-config", action="store_true")

    p_install = sub.add_parser(
        "ssh-install",
        help="Only install or update the managed ~/.ssh/config block.",
    )
    p_install.add_argument("--ssh-config", type=Path, default=None)
    p_install.add_argument("--port", type=int, default=None)
    p_install.add_argument("--proxy-command", default=None)

    p_remove = sub.add_parser(
        "ssh-remove",
        help="Only remove the managed ~/.ssh/config block.",
    )
    p_remove.add_argument("--ssh-config", type=Path, default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        ssh_config: Path = (
            args.ssh_config if args.ssh_config is not None else _default_ssh_config_path()
        )
        if args.command == "up":
            port = args.port if args.port is not None else _default_socks5_port()
            run_up(
                compose_file=args.compose_file,
                ssh_config=ssh_config,
                port=port,
                proxy_command=args.proxy_command,
                skip_ssh_config=args.skip_ssh_config,
                timeout_seconds=args.timeout,
            )
        elif args.command == "down":
            run_down(
                compose_file=args.compose_file,
                ssh_config=ssh_config,
                remove_volumes=args.volumes,
                keep_ssh_config=args.keep_ssh_config,
            )
        elif args.command == "ssh-install":
            port = args.port if args.port is not None else _default_socks5_port()
            cmd = args.proxy_command or detect_socks5_proxy_command(port)
            changed = install_ssh_config(ssh_config, cmd)
            status = "Updated" if changed else "Already configured"
            print(f"{status} {ssh_config} with: {cmd}")
        elif args.command == "ssh-remove":
            removed = remove_ssh_config(ssh_config)
            if removed:
                print(f"Removed ml-infra tailscale-proxy block from {ssh_config}.")
            else:
                print(f"No ml-infra tailscale-proxy block found in {ssh_config}.")
    except (RuntimeError, TimeoutError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
