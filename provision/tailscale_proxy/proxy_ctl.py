#!/usr/bin/env python3
"""Manage the client-side Docker Tailscale + local WireGuard L3 gateway.

Uses only the Python standard library so end users can run it directly with
``python3`` (or ``python`` on Windows) without installing project dependencies.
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

DEFAULT_COMPOSE_FILE = Path("compose.tailscale-proxy.yaml")
# Keep the stem <= 15 chars so Linux wg-quick interface naming (IFNAMSIZ) succeeds.
DEFAULT_WG_CONFIG = Path("artifacts/ml-infra-wg.conf")
_DEFAULT_ENTRYPOINT = Path(__file__).resolve().with_name("entrypoint.sh")
_CONTAINER_WG_CONFIG = "/var/lib/wireguard/client.conf"
_TAILSCALE_SOCKET = "/tmp/tailscaled.sock"
_LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/\S+")
_MACOS_BASH4_CANDIDATES = (
    Path("/opt/homebrew/bin/bash"),
    Path("/usr/local/bin/bash"),
)
_SYSTEM_PATH_DIRS = ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")

type CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
type WhichFn = Callable[[str], str | None]


def _default_runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _atomic_write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = content.replace("\r\n", "\n")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(normalized)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _warn_if_crlf_entrypoint(entrypoint: Path) -> None:
    """Warn if entrypoint.sh has CRLF line endings (e.g. legacy Windows Git checkout)."""
    try:
        raw = entrypoint.read_bytes()
    except OSError:
        return
    if b"\r\n" not in raw:
        return
    print(
        f"WARNING: {entrypoint} has CRLF line endings (likely from Windows Git "
        "`core.autocrlf=true`). The Docker build strips CR automatically so "
        "startup can continue, but normalizing your checkout to LF is recommended "
        "(e.g. `git checkout-index --force -- provision/tailscale_proxy/entrypoint.sh`).",
        file=sys.stderr,
        flush=True,
    )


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
                "Timed out waiting for Tailscale gateway login/connection. "
                "Check `just ts-logs` and retry `just ts-up`."
            )
        sleep(poll_interval_seconds)


def _export_wg_config(
    compose_file: Path, wg_config: Path, runner: CommandRunner
) -> None:
    res = runner(
        [
            "docker",
            "compose",
            "-f",
            str(compose_file),
            "exec",
            "-T",
            "ts-proxy",
            "cat",
            _CONTAINER_WG_CONFIG,
        ]
    )
    if res.returncode != 0 or "[Interface]" not in res.stdout:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Failed to read WireGuard client config: {detail}")
    _atomic_write_private(wg_config, res.stdout)


def _print_next_steps(wg_config: Path, platform: str) -> None:
    print(f"Wrote WireGuard client config to {wg_config} (mode 0600).", flush=True)
    if platform == "darwin":
        print(
            "Next step (macOS):\n"
            f"  - GUI app (recommended): import `{wg_config}` into the WireGuard app (first time only) and toggle ON.\n"
            "  - CLI (`brew install wireguard-tools`): run `just ts-wg-up`.",
            flush=True,
        )
    elif platform == "win32":
        print(
            "Next step (Windows):\n"
            f"  - Import `{wg_config}` into the WireGuard app (first time only) and click Activate.",
            flush=True,
        )
    else:
        print(
            "Next step (Linux):\n"
            "  - Run `just ts-wg-up` (requires `wireguard-tools` and sudo).",
            flush=True,
        )
    print(
        "Once active, ping / SSH / VSCode / browser / RDP / Sunshine all work directly via 192.168.201.x.",
        flush=True,
    )


def run_up(
    *,
    compose_file: Path = DEFAULT_COMPOSE_FILE,
    wg_config: Path = DEFAULT_WG_CONFIG,
    entrypoint_path: Path = _DEFAULT_ENTRYPOINT,
    timeout_seconds: float = 300.0,
    poll_interval_seconds: float = 1.0,
    runner: CommandRunner = _default_runner,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    platform: str = sys.platform,
) -> None:
    """Build/start ts-proxy, wait for Tailscale Running, and export WireGuard config."""
    _warn_if_crlf_entrypoint(entrypoint_path)

    up_res = runner(
        ["docker", "compose", "-f", str(compose_file), "up", "-d", "--build"]
    )
    if up_res.returncode != 0:
        detail = (up_res.stderr or up_res.stdout).strip()
        raise RuntimeError(f"Failed to start Tailscale gateway container: {detail}")

    ts_ips = _wait_for_tailscale_running(
        compose_file,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        runner=runner,
        monotonic=monotonic,
        sleep=sleep,
    )
    ip_note = f" ({', '.join(ts_ips)})" if ts_ips else ""
    print(f"Tailscale gateway connected{ip_note}.", flush=True)

    _export_wg_config(compose_file, wg_config, runner)
    _print_next_steps(wg_config, platform)


def run_down(
    *,
    compose_file: Path = DEFAULT_COMPOSE_FILE,
    wg_config: Path = DEFAULT_WG_CONFIG,
    remove_volumes: bool = False,
    runner: CommandRunner = _default_runner,
) -> None:
    """Stop the gateway container (and remove exported WireGuard config when resetting volumes)."""
    cmd = ["docker", "compose", "-f", str(compose_file), "down"]
    if remove_volumes:
        cmd.append("-v")

    down_res = runner(cmd)
    if down_res.returncode != 0:
        detail = (down_res.stderr or down_res.stdout).strip()
        raise RuntimeError(f"Failed to stop Tailscale gateway container: {detail}")

    if remove_volumes and wg_config.exists():
        wg_config.unlink()
        print(f"Removed {wg_config} (new WireGuard keys will be generated on next up).")


def run_status(
    *,
    compose_file: Path = DEFAULT_COMPOSE_FILE,
    runner: CommandRunner = _default_runner,
) -> None:
    """Display both Tailscale status and local WireGuard peer status."""
    ts_res = runner(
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
        ]
    )
    if ts_res.returncode != 0:
        detail = (ts_res.stderr or ts_res.stdout).strip()
        raise RuntimeError(f"Failed to read Tailscale status: {detail}")
    print("=== Tailscale ===", flush=True)
    print(ts_res.stdout.rstrip(), flush=True)

    wg_res = runner(
        [
            "docker",
            "compose",
            "-f",
            str(compose_file),
            "exec",
            "-T",
            "ts-proxy",
            "wg",
            "show",
            "wg0",
        ]
    )
    if wg_res.returncode != 0:
        detail = (wg_res.stderr or wg_res.stdout).strip()
        raise RuntimeError(f"Failed to read WireGuard status: {detail}")
    print("\n=== WireGuard (wg0) ===", flush=True)
    print(wg_res.stdout.rstrip(), flush=True)


def _find_macos_bash4(wg_quick_path: Path, candidates: Sequence[Path]) -> Path | None:
    search_order = [wg_quick_path.parent / "bash", *candidates]
    for candidate in search_order:
        if candidate.is_file():
            return candidate
    return None


def _build_env_path(extra_dirs: Sequence[Path]) -> str:
    ordered: list[str] = []
    for raw in [*(str(d) for d in extra_dirs), *_SYSTEM_PATH_DIRS]:
        if raw and raw not in ordered:
            ordered.append(raw)
    return ":".join(ordered)


def run_wg_toggle(
    action: str,
    *,
    wg_config: Path = DEFAULT_WG_CONFIG,
    which: WhichFn = shutil.which,
    runner: CommandRunner | None = None,
    platform: str = sys.platform,
    geteuid: Callable[[], int] | None = None,
    macos_bash_candidates: Sequence[Path] = _MACOS_BASH4_CANDIDATES,
) -> None:
    """Bring the host WireGuard tunnel up or down using wg-quick (Linux / macOS CLI)."""
    if action not in {"up", "down"}:
        raise ValueError(f"Unsupported wg-quick action: {action}")
    if not wg_config.is_file():
        raise RuntimeError(
            f"WireGuard config not found at {wg_config}. Run `just ts-up` first."
        )
    if platform == "win32":
        raise RuntimeError(
            "On Windows, toggle the tunnel in the official WireGuard app "
            f"(import `{wg_config}` first)."
        )

    wg_quick = which("wg-quick")
    if not wg_quick:
        hint = (
            "brew install wireguard-tools (or use the WireGuard App Store app)"
            if platform == "darwin"
            else "sudo apt install wireguard-tools"
        )
        raise RuntimeError(f"`wg-quick` not found in PATH. Install via: {hint}")

    is_root = False
    if geteuid is not None:
        is_root = geteuid() == 0
    elif hasattr(os, "geteuid"):
        is_root = os.geteuid() == 0

    cmd: list[str] = [] if is_root else ["sudo"]
    if platform == "darwin":
        # macOS ships bash 3.2 at /bin/bash and sudo resets PATH via secure_path;
        # invoke Homebrew bash 4+ explicitly and keep wg/wireguard-go on PATH.
        wg_quick_path = Path(wg_quick)
        bash4 = _find_macos_bash4(wg_quick_path, macos_bash_candidates)
        if bash4 is None:
            raise RuntimeError(
                "macOS `wg-quick` requires bash 4+ (system /bin/bash is 3.2). "
                "Run `brew install bash` (or use the WireGuard App Store app)."
            )
        env_path = _build_env_path([wg_quick_path.parent, bash4.parent])
        cmd.extend(
            [
                "env",
                f"PATH={env_path}",
                str(bash4),
                wg_quick,
                action,
                str(wg_config.resolve()),
            ]
        )
    else:
        cmd.extend([wg_quick, action, str(wg_config.resolve())])

    if runner is not None:
        res = runner(cmd)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"wg-quick {action} failed: {detail}")
        return

    # Inherit TTY so sudo can prompt for a password interactively.
    interactive = subprocess.run(cmd, check=False)
    if interactive.returncode != 0:
        raise RuntimeError(
            f"wg-quick {action} exited with code {interactive.returncode}"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage the ML Infra client-side Docker Tailscale + WireGuard gateway."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser(
        "up",
        help="Start ts-proxy, wait for Tailscale login, and export artifacts/ml-infra-wg.conf.",
    )
    p_up.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE_FILE)
    p_up.add_argument("--wg-config", type=Path, default=DEFAULT_WG_CONFIG)
    p_up.add_argument("--timeout", type=float, default=300.0)

    p_down = sub.add_parser("down", help="Stop the Tailscale gateway container.")
    p_down.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE_FILE)
    p_down.add_argument("--wg-config", type=Path, default=DEFAULT_WG_CONFIG)
    p_down.add_argument("-v", "--volumes", action="store_true")

    p_status = sub.add_parser("status", help="Show Tailscale and WireGuard status.")
    p_status.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE_FILE)

    for action in ("wg-up", "wg-down"):
        p_wg = sub.add_parser(
            action,
            help=f"Run `wg-quick {action.removeprefix('wg-')}` for the exported WireGuard config.",
        )
        p_wg.add_argument("--wg-config", type=Path, default=DEFAULT_WG_CONFIG)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "up":
            run_up(
                compose_file=args.compose_file,
                wg_config=args.wg_config,
                timeout_seconds=args.timeout,
            )
        elif args.command == "down":
            run_down(
                compose_file=args.compose_file,
                wg_config=args.wg_config,
                remove_volumes=args.volumes,
            )
        elif args.command == "status":
            run_status(compose_file=args.compose_file)
        elif args.command == "wg-up":
            run_wg_toggle("up", wg_config=args.wg_config)
        elif args.command == "wg-down":
            run_wg_toggle("down", wg_config=args.wg_config)
    except (RuntimeError, TimeoutError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
