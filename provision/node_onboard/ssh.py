"""SSH command runner protocol and ``asyncssh`` implementation for node onboarding."""

import asyncio
import logging
import posixpath
import shlex
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

import asyncssh

from mlgate_core.errors import ExternalServiceError

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class SshResult:
    """Captured result from executing a shell command over SSH."""

    exit_status: int
    stdout: str = ""
    stderr: str = ""


class SshRunner(Protocol):
    """Injectable SSH command execution interface for ``ProxmoxNodeProvisioner``."""

    async def run(
        self, command: str, *, input_data: str | None = None
    ) -> SshResult: ...


class AsyncSshRunner:
    """Default ``SshRunner`` backed by ``asyncssh.connect``."""

    def __init__(
        self,
        *,
        host: str,
        username: str = "root",
        port: int = 22,
        private_key_path: Path | None = None,
        known_hosts_path: Path | None = None,
        connect_timeout_s: float = 15.0,
    ) -> None:
        self._host = host
        self._username = username
        self._port = port
        self._private_key_path = private_key_path
        self._known_hosts_path = known_hosts_path
        self._connect_timeout_s = connect_timeout_s

    async def run(self, command: str, *, input_data: str | None = None) -> SshResult:
        """Execute ``command`` on the target Proxmox host over SSH."""
        client_keys = (
            [str(self._private_key_path)]
            if self._private_key_path is not None
            else None
        )
        known_hosts = (
            str(self._known_hosts_path) if self._known_hosts_path is not None else None
        )
        try:
            async with asyncssh.connect(
                self._host,
                port=self._port,
                username=self._username,
                client_keys=client_keys,
                known_hosts=known_hosts,
                connect_timeout=self._connect_timeout_s,
            ) as conn:
                result = await conn.run(command, input=input_data, check=False)
        except (OSError, asyncssh.Error) as exc:
            raise ExternalServiceError(
                f"SSH connection to Proxmox node ({self._host}) failed: {exc}"
            ) from exc

        exit_status = result.exit_status if result.exit_status is not None else -1
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        stderr = result.stderr if isinstance(result.stderr, str) else ""
        return SshResult(exit_status=exit_status, stdout=stdout, stderr=stderr)


async def run_checked(
    runner: SshRunner,
    command: str,
    *,
    input_data: str | None = None,
    error_context: str = "Remote command failed",
) -> SshResult:
    """Execute ``command`` and raise ``ExternalServiceError`` on non-zero exit."""
    result = await runner.run(command, input_data=input_data)
    if result.exit_status != 0:
        detail = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"exit status {result.exit_status}"
        )
        raise ExternalServiceError(f"{error_context}: {detail}")
    return result


async def run_with_heartbeat(
    awaitable: Awaitable[_T],
    *,
    label: str,
    logger: logging.Logger,
    interval_s: float = 30.0,
) -> _T:
    """Await ``awaitable`` while periodically logging elapsed progress."""
    started = time.monotonic()

    async def _heartbeat() -> None:
        while True:
            await asyncio.sleep(interval_s)
            elapsed = int(time.monotonic() - started)
            logger.info("%s... still running (%ds elapsed)", label, elapsed)

    hb_task = asyncio.create_task(_heartbeat())
    try:
        return await awaitable
    finally:
        hb_task.cancel()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass


async def write_remote_file(
    runner: SshRunner,
    remote_path: str,
    content: str,
    *,
    mode: str = "0644",
) -> None:
    """Atomically write ``content`` to ``remote_path`` with permissions ``mode``."""
    parent = posixpath.dirname(remote_path)
    base = posixpath.basename(remote_path)
    q_parent = shlex.quote(parent)
    q_dest = shlex.quote(remote_path)
    q_mode = shlex.quote(mode)
    q_prefix = shlex.quote(f"{parent}/.{base}.XXXXXX")
    # Proxmox pmxcfs (/etc/pve) enforces fixed FUSE permissions and rejects chmod.
    is_pmxcfs = remote_path == "/etc/pve" or remote_path.startswith("/etc/pve/")
    mkdir_step = (
        f"mkdir -p {q_parent}" if is_pmxcfs else f"install -d -m 0755 {q_parent}"
    )
    chmod_step = "" if is_pmxcfs else f' && chmod {q_mode} "$tmp"'
    cmd = (
        f"{mkdir_step}"
        f" && tmp=$(mktemp {q_prefix})"
        f' && cat > "$tmp"'
        f"{chmod_step}"
        f' && mv -f "$tmp" {q_dest}'
    )
    await run_checked(
        runner,
        cmd,
        input_data=content,
        error_context=f"Failed to write remote file {remote_path}",
    )
