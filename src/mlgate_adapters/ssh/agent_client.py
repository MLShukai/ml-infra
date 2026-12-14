"""AsyncSSH client adapter implementing ``mlgate_core.ports.MachineAgent``."""

import asyncio
import json
import shlex
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

import asyncssh

from mlgate_adapters.config import SshConfig
from mlgate_core.types import (
    AccountCreateResult,
    AccountDisableResult,
    AccountPurgeResult,
    AdminsSetResult,
    AgentDesktopResult,
    AgentEvent,
    AgentEventsResult,
    AgentPkgApplyItem,
    AgentPkgApplyResult,
    AgentPkgCheckRemoveResult,
    AgentPkgCheckResult,
    AgentReleaseResult,
    AgentRequestResult,
    AgentStatusResult,
    AgentWipeResult,
    DesktopCredentials,
    KeysSetResult,
    Machine,
    MachineAccountInfo,
    PackageInstallState,
)


@dataclass(frozen=True, slots=True)
class SshCommandResult:
    """Captured stdout, stderr, and exit code from a remote SSH command."""

    returncode: int
    stdout: str
    stderr: str = ""


type SshCommandExecutor = Callable[
    [Machine, Sequence[str], str | None], Awaitable[SshCommandResult]
]


class AsyncSshMachineAgent:
    """Execute ``mlgate`` subcommands on ML machines over SSH."""

    def __init__(
        self,
        ssh_config: SshConfig,
        *,
        executor: SshCommandExecutor | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self._ssh_config = ssh_config
        self._executor = executor
        self._timeout_s = timeout_s

    async def _execute(
        self,
        machine: Machine,
        args: Sequence[str],
        stdin_data: str | None = None,
        *,
        timeout_s: float | None = None,
    ) -> SshCommandResult:
        if self._executor is not None:
            return await self._executor(machine, args, stdin_data)
        return await self._run_asyncssh(machine, args, stdin_data, timeout_s=timeout_s)

    async def _run_asyncssh(
        self,
        machine: Machine,
        args: Sequence[str],
        stdin_data: str | None,
        *,
        timeout_s: float | None = None,
    ) -> SshCommandResult:
        effective_timeout = self._timeout_s if timeout_s is None else timeout_s
        client_keys = (
            [str(self._ssh_config.private_key_path)]
            if self._ssh_config.private_key_path is not None
            else None
        )
        known_hosts = (
            str(self._ssh_config.known_hosts_path)
            if self._ssh_config.known_hosts_path is not None
            else None
        )
        remote_cmd = shlex.join(["mlgate", *args])

        async with asyncssh.connect(
            host=machine.ip,
            port=self._ssh_config.port,
            username=self._ssh_config.agent_user,
            client_keys=client_keys,
            known_hosts=known_hosts,
            connect_timeout=self._timeout_s,
        ) as conn:
            proc = await asyncio.wait_for(
                conn.run(remote_cmd, input=stdin_data, check=False),
                timeout=effective_timeout,
            )
            stdout = proc.stdout if isinstance(proc.stdout, str) else ""
            stderr = proc.stderr if isinstance(proc.stderr, str) else ""
            returncode = proc.exit_status if proc.exit_status is not None else 1
            return SshCommandResult(
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )

    async def _run_json(
        self,
        machine: Machine,
        args: Sequence[str],
        *,
        stdin_data: str | None = None,
        allow_domain_rejection: bool = False,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        result = await self._execute(machine, args, stdin_data, timeout_s=timeout_s)
        raw_stdout = result.stdout.strip()
        payload: dict[str, object] | None = None
        if raw_stdout:
            try:
                loaded = json.loads(raw_stdout)
            except json.JSONDecodeError as exc:
                if result.returncode != 0:
                    err_detail = result.stderr.strip() or raw_stdout
                    raise RuntimeError(
                        f"mlgate {args[0]} failed on {machine.name} "
                        f"(exit {result.returncode}): {err_detail}"
                    ) from exc
                raise RuntimeError(
                    f"Invalid JSON from mlgate {args[0]} on {machine.name}: {raw_stdout!r}"
                ) from exc
            if not isinstance(loaded, dict):
                raise RuntimeError(
                    f"Unexpected JSON root from mlgate {args[0]} on {machine.name}"
                )
            payload = cast(dict[str, object], loaded)

        if result.returncode != 0:
            if payload is not None:
                msg = payload.get("message") or payload.get("error_code")
                raise RuntimeError(f"mlgate {args[0]} failed on {machine.name}: {msg}")
            detail = result.stderr.strip() or f"exit status {result.returncode}"
            raise RuntimeError(f"mlgate {args[0]} failed on {machine.name}: {detail}")

        if payload is None:
            raise RuntimeError(f"Empty stdout from mlgate {args[0]} on {machine.name}")

        if not allow_domain_rejection and payload.get("ok") is False:
            msg = payload.get("message") or payload.get("error_code") or "rejected"
            raise RuntimeError(f"mlgate {args[0]} rejected on {machine.name}: {msg}")

        return payload

    async def account_create(
        self, machine: Machine, username: str, uid: int, keys: Sequence[str]
    ) -> AccountCreateResult:
        """Invoke ``mlgate account-create`` with optional ``--amd`` flag."""
        args = ["account-create", username, str(uid)]
        if machine.gpu == "amd":
            args.append("--amd")
        data = await self._run_json(machine, args, stdin_data=_join_lines(keys))
        return AccountCreateResult(
            user=_require_str(data, "user"),
            uid=_require_int(data, "uid"),
            created=bool(data.get("created", False)),
        )

    async def keys_set(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult:
        """Invoke ``mlgate keys-set <user>`` with newline-separated public keys."""
        data = await self._run_json(
            machine,
            ["keys-set", username],
            stdin_data=_join_lines(keys),
        )
        return KeysSetResult(
            user=_require_str(data, "user"),
            count=_require_int(data, "count"),
        )

    async def admins_set(
        self, machine: Machine, admins: Sequence[str]
    ) -> AdminsSetResult:
        """Invoke ``mlgate admins-set`` with newline-separated admin usernames."""
        data = await self._run_json(
            machine,
            ["admins-set"],
            stdin_data=_join_lines(admins),
        )
        return AdminsSetResult(count=_require_int(data, "count"))

    async def account_disable(
        self, machine: Machine, username: str
    ) -> AccountDisableResult:
        """Invoke ``mlgate account-disable <user>``."""
        data = await self._run_json(machine, ["account-disable", username])
        return AccountDisableResult(
            user=_require_str(data, "user"),
            released=bool(data.get("released", False)),
            emitted_seqs=_parse_int_tuple(data.get("emitted_seqs")),
        )

    async def account_enable(
        self, machine: Machine, username: str, keys: Sequence[str]
    ) -> KeysSetResult:
        """Invoke ``mlgate account-enable <user>`` with restored public keys."""
        data = await self._run_json(
            machine,
            ["account-enable", username],
            stdin_data=_join_lines(keys),
        )
        return KeysSetResult(
            user=_require_str(data, "user"),
            count=_require_int(data, "count"),
        )

    async def account_purge(
        self, machine: Machine, username: str
    ) -> AccountPurgeResult:
        """Invoke ``mlgate account-purge <user>``."""
        data = await self._run_json(machine, ["account-purge", username])
        return AccountPurgeResult(
            user=_require_str(data, "user"),
            purged=bool(data.get("purged", False)),
            emitted_seqs=_parse_int_tuple(data.get("emitted_seqs")),
        )

    async def accounts(self, machine: Machine) -> list[MachineAccountInfo]:
        """Invoke ``mlgate accounts`` and return discovered ``mlusers`` entries."""
        data = await self._run_json(machine, ["accounts"])
        raw_accounts = data.get("accounts", [])
        if not isinstance(raw_accounts, list):
            raise RuntimeError("Invalid 'accounts' list in mlgate accounts response")
        items: list[MachineAccountInfo] = []
        for entry in cast(list[object], raw_accounts):
            if not isinstance(entry, dict):
                continue
            mapping = cast(dict[str, object], entry)
            items.append(
                MachineAccountInfo(
                    user=_require_str(mapping, "user"),
                    uid=_require_int(mapping, "uid"),
                )
            )
        return items

    async def config_set(self, machine: Machine, payload: dict[str, object]) -> None:
        """Invoke ``mlgate config-set`` with JSON configuration on stdin."""
        await self._run_json(
            machine,
            ["config-set"],
            stdin_data=json.dumps(payload),
        )

    async def request(
        self,
        machine: Machine,
        username: str,
        duration_s: int,
        *,
        desktop: bool = False,
    ) -> AgentRequestResult:
        """Invoke ``mlgate request <user> <seconds> [--desktop]``."""
        args = ["request", username, str(duration_s)]
        if desktop:
            args.append("--desktop")
        data = await self._run_json(machine, args, allow_domain_rejection=True)
        if data.get("ok") is False:
            raw_pos = data.get("position")
            pos = (
                raw_pos
                if isinstance(raw_pos, int) and not isinstance(raw_pos, bool)
                else None
            )
            return AgentRequestResult(
                ok=False,
                status="error",
                position=pos,
                error_code=_opt_str(data.get("error_code")),
                message=_opt_str(data.get("message")),
            )

        raw_status = _require_str(data, "status")
        if raw_status not in {"acquired", "queued"}:
            raise RuntimeError(f"Unexpected mlgate request status: {raw_status!r}")
        status: Literal["acquired", "queued"] = (
            "acquired" if raw_status == "acquired" else "queued"
        )
        raw_pos = data.get("position")
        pos = (
            raw_pos
            if isinstance(raw_pos, int) and not isinstance(raw_pos, bool)
            else None
        )
        return AgentRequestResult(
            ok=True,
            status=status,
            expires=_parse_opt_iso(data.get("expires")),
            position=pos,
            leftover_killed=_parse_str_tuple(data.get("leftover_killed")),
            desktop=_parse_desktop_creds(data.get("desktop_credentials")),
            desktop_error=_opt_str(data.get("desktop_error")),
            emitted_seqs=_parse_int_tuple(data.get("emitted_seqs")),
        )

    async def release(
        self, machine: Machine, username: str, *, admin: bool = False
    ) -> AgentReleaseResult:
        """Invoke ``mlgate release <user> [--admin]``."""
        args = ["release", username]
        if admin:
            args.append("--admin")
        data = await self._run_json(machine, args)
        raw_status = _require_str(data, "status")
        if raw_status not in {"handover", "released", "unbooked", "noop"}:
            raise RuntimeError(f"Unexpected mlgate release status: {raw_status!r}")
        status = cast(Literal["handover", "released", "unbooked", "noop"], raw_status)
        return AgentReleaseResult(
            status=status,
            previous_holder=_opt_str(data.get("previous_holder")),
            new_holder=_opt_str(data.get("new_holder")),
            new_expires=_parse_opt_iso(data.get("new_expires")),
            desktop=_parse_desktop_creds(data.get("desktop_credentials")),
            desktop_error=_opt_str(data.get("desktop_error")),
            emitted_seqs=_parse_int_tuple(data.get("emitted_seqs")),
        )

    async def wipe(self, machine: Machine, username: str) -> AgentWipeResult:
        """Invoke ``mlgate wipe <user>``."""
        data = await self._run_json(machine, ["wipe", username])
        return AgentWipeResult(
            user=_require_str(data, "user"),
            emitted_seqs=_parse_int_tuple(data.get("emitted_seqs")),
        )

    async def maintenance(self, machine: Machine, enabled: bool) -> bool:
        """Invoke ``mlgate maintenance <on|off>``."""
        mode = "on" if enabled else "off"
        data = await self._run_json(machine, ["maintenance", mode])
        return bool(data.get("maintenance", enabled))

    async def desktop(
        self,
        machine: Machine,
        action: Literal["on", "off"],
        username: str,
        *,
        admin: bool = False,
    ) -> AgentDesktopResult:
        """Invoke ``mlgate desktop <on|off> <user> [--admin]``."""
        args = ["desktop", action, username]
        if admin:
            args.append("--admin")
        data = await self._run_json(machine, args)
        raw_state = _require_str(data, "state")
        if raw_state not in {"on", "off"}:
            raise RuntimeError(f"Unexpected mlgate desktop state: {raw_state!r}")
        state: Literal["on", "off"] = "on" if raw_state == "on" else "off"
        user = _require_str(data, "user")
        creds: DesktopCredentials | None = None
        if state == "on":
            creds = DesktopCredentials(
                user=user,
                rdp_port=_require_int(data, "rdp_port"),
                sunshine_port=_require_int(data, "sunshine_port"),
                password=_require_str(data, "password"),
            )
        return AgentDesktopResult(state=state, user=user, credentials=creds)

    async def events(self, machine: Machine, since: int) -> AgentEventsResult:
        """Invoke ``mlgate events --since <seq>``."""
        data = await self._run_json(machine, ["events", "--since", str(since)])
        raw_events = data.get("events", [])
        if not isinstance(raw_events, list):
            raise RuntimeError("Invalid 'events' list in mlgate events response")
        parsed: list[AgentEvent] = []
        for raw_item in cast(list[object], raw_events):
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, object], raw_item)
            raw_payload = item.get("payload", {})
            payload = (
                cast(dict[str, object], raw_payload)
                if isinstance(raw_payload, dict)
                else {}
            )
            at_dt = _parse_opt_iso(item.get("at"))
            if at_dt is None:
                raise RuntimeError(f"Missing or invalid event timestamp: {item!r}")
            parsed.append(
                AgentEvent(
                    seq=_require_int(item, "seq"),
                    at=at_dt,
                    kind=_require_str(item, "kind"),
                    user=_opt_str(item.get("user")),
                    payload=payload,
                )
            )
        return AgentEventsResult(
            events=tuple(parsed),
            last_seq=_require_int(data, "last_seq"),
        )

    async def pkg_check(self, machine: Machine, name: str) -> AgentPkgCheckResult:
        """Invoke ``mlgate pkg-check <name>``."""
        data = await self._run_json(machine, ["pkg-check", name])
        return AgentPkgCheckResult(
            name=_require_str(data, "name"),
            found=bool(data.get("found", False)),
            version=_opt_str(data.get("version")),
            description=_opt_str(data.get("description")),
            is_base=bool(data.get("is_base", False)),
        )

    async def pkg_check_remove(
        self, machine: Machine, name: str
    ) -> AgentPkgCheckRemoveResult:
        """Invoke ``mlgate pkg-check-remove <name>``."""
        data = await self._run_json(machine, ["pkg-check-remove", name])
        return AgentPkgCheckRemoveResult(
            name=_require_str(data, "name"),
            safe=bool(data.get("safe", False)),
            blocked_by_base=_parse_str_tuple(data.get("blocked_by_base")),
        )

    async def pkg_apply(
        self, machine: Machine, base: Sequence[str], extra: Sequence[str]
    ) -> AgentPkgApplyResult:
        """Invoke ``mlgate pkg-apply`` with ``{"base": ..., "extra": ...}`` stdin."""
        stdin_json = json.dumps({"base": list(base), "extra": list(extra)})
        data = await self._run_json(
            machine,
            ["pkg-apply"],
            stdin_data=stdin_json,
            timeout_s=max(self._timeout_s, 600.0),
        )
        raw_results = data.get("results", [])
        if not isinstance(raw_results, list):
            raise RuntimeError("Invalid 'results' list in mlgate pkg-apply response")
        items: list[AgentPkgApplyItem] = []
        for raw_item in cast(list[object], raw_results):
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, object], raw_item)
            raw_state = _require_str(item, "state")
            if raw_state not in {"installed", "failed", "removed"}:
                raise RuntimeError(f"Invalid package install state: {raw_state!r}")
            state = cast(PackageInstallState, raw_state)
            items.append(
                AgentPkgApplyItem(
                    name=_require_str(item, "name"),
                    state=state,
                    version=_opt_str(item.get("version")),
                    message=_opt_str(item.get("message")),
                )
            )
        return AgentPkgApplyResult(results=tuple(items))

    async def status(self, machine: Machine) -> AgentStatusResult:
        """Invoke ``mlgate status`` and parse summary state."""
        data = await self._run_json(machine, ["status"])
        raw_state = data.get("state")
        if not isinstance(raw_state, dict):
            raise RuntimeError("Missing 'state' object in mlgate status response")
        state = cast(dict[str, object], raw_state)

        holder_name: str | None = None
        holder_expires: datetime | None = None
        raw_holder = state.get("holder")
        if isinstance(raw_holder, dict):
            holder_map = cast(dict[str, object], raw_holder)
            holder_name = _opt_str(holder_map.get("user"))
            holder_expires = _parse_opt_iso(holder_map.get("expires"))

        queue_users: list[str] = []
        raw_queue = state.get("queue", [])
        if isinstance(raw_queue, list):
            for entry in cast(list[object], raw_queue):
                if isinstance(entry, dict):
                    entry_map = cast(dict[str, object], entry)
                    q_user = _opt_str(entry_map.get("user"))
                    if q_user is not None:
                        queue_users.append(q_user)
                elif isinstance(entry, str):
                    queue_users.append(entry)

        return AgentStatusResult(
            holder=holder_name,
            holder_expires=holder_expires,
            queue=tuple(queue_users),
            maintenance=bool(state.get("maintenance", False)),
        )


def _join_lines(items: Sequence[str]) -> str:
    if not items:
        return ""
    return "\n".join(items) + "\n"


def _require_str(mapping: dict[str, object], key: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str):
        raise RuntimeError(f"Expected string field {key!r}, got {val!r}")
    return val


def _opt_str(val: object) -> str | None:
    return val if isinstance(val, str) else None


def _require_int(mapping: dict[str, object], key: str) -> int:
    val = mapping.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        raise RuntimeError(f"Expected integer field {key!r}, got {val!r}")
    return val


def _parse_int_tuple(raw: object) -> tuple[int, ...]:
    if not isinstance(raw, list):
        return ()
    out: list[int] = []
    for item in cast(list[object], raw):
        if isinstance(item, int) and not isinstance(item, bool):
            out.append(item)
    return tuple(out)


def _parse_str_tuple(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(item for item in cast(list[object], raw) if isinstance(item, str))


def _parse_opt_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_desktop_creds(raw: object) -> DesktopCredentials | None:
    if not isinstance(raw, dict):
        return None
    mapping = cast(dict[str, object], raw)
    user = mapping.get("user")
    rdp_port = mapping.get("rdp_port")
    sunshine_port = mapping.get("sunshine_port")
    password = mapping.get("password")
    if (
        isinstance(user, str)
        and isinstance(rdp_port, int)
        and not isinstance(rdp_port, bool)
        and isinstance(sunshine_port, int)
        and not isinstance(sunshine_port, bool)
        and isinstance(password, str)
    ):
        return DesktopCredentials(
            user=user,
            rdp_port=rdp_port,
            sunshine_port=sunshine_port,
            password=password,
        )
    return None
