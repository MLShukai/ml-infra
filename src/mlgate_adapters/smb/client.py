"""AsyncSSH implementation of ``mlgate_core.ports.SmbGateway`` for ``ml-smb``."""

import asyncio
import json
import os
import secrets
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypedDict, cast

import asyncssh

from mlgate_core.errors import ExternalServiceError, ValidationError
from mlgate_core.types import SmbAccountCredentials
from mlgate_core.validation import USERNAME_RE

_SMB_USERS_ROOT = "/srv/ml/users"
_REMOTE_USERS_FILE = "/var/lib/ml-smb/users.json"
_REMOTE_SYNC_SCRIPT = (
    "import os, pathlib, sys, tempfile; "
    f"p = pathlib.Path({_REMOTE_USERS_FILE!r}); "
    "p.parent.mkdir(parents=True, exist_ok=True); "
    "data = sys.stdin.read(); "
    "fd, tmp = tempfile.mkstemp(dir=p.parent, prefix='.users.', suffix='.tmp'); "
    "os.fchmod(fd, 0o600); "
    "f = os.fdopen(fd, 'w', encoding='utf-8'); "
    "f.write(data); f.flush(); os.fsync(f.fileno()); f.close(); "
    "os.replace(tmp, p)"
)


class _PersistedSmbUser(TypedDict):
    uid: int
    secret: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class SshRunResult:
    """Captured result from executing a command on ``ml-smb`` over SSH."""

    exit_status: int
    stdout: str = ""
    stderr: str = ""


class SshCommandRunner(Protocol):
    """Injectable SSH command execution interface for ``AsyncSshSmbGateway``."""

    async def run(
        self, command: str, *, input_data: str | None = None
    ) -> SshRunResult: ...


class _AsyncSshCommandRunner:
    """Default ``SshCommandRunner`` using ``asyncssh.connect``."""

    def __init__(
        self,
        *,
        host: str,
        username: str,
        port: int,
        private_key_path: Path | None,
        known_hosts_path: Path | None,
        connect_timeout_s: float,
    ) -> None:
        self._host = host
        self._username = username
        self._port = port
        self._private_key_path = private_key_path
        self._known_hosts_path = known_hosts_path
        self._connect_timeout_s = connect_timeout_s

    async def run(self, command: str, *, input_data: str | None = None) -> SshRunResult:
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
                f"SSH connection to ml-smb ({self._host}) failed: {exc}"
            ) from exc

        exit_status = result.exit_status if result.exit_status is not None else -1
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        stderr = result.stderr if isinstance(result.stderr, str) else ""
        return SshRunResult(exit_status=exit_status, stdout=stdout, stderr=stderr)


def _validate_username(username: str) -> str:
    if not USERNAME_RE.match(username):
        raise ValidationError(
            f"Invalid SMB username {username!r}: must match {USERNAME_RE.pattern}"
        )
    return username


def _validate_uid(uid: int) -> int:
    if isinstance(uid, bool) or uid < 1:
        raise ValidationError(f"Invalid POSIX UID {uid!r}")
    return uid


def _user_home_dir(username: str) -> str:
    return f"{_SMB_USERS_ROOT}/{username}"


class AsyncSshSmbGateway:
    """Manage POSIX/Samba accounts on ``ml-smb`` and persist secrets in ``smb_users_file``."""

    def __init__(
        self,
        host: str,
        smb_users_file: Path,
        *,
        ssh_user: str = "root",
        ssh_port: int = 22,
        private_key_path: Path | None = None,
        known_hosts_path: Path | None = None,
        connect_timeout_s: float = 15.0,
        runner: SshCommandRunner | None = None,
    ) -> None:
        self._host = host
        self._smb_users_file = smb_users_file
        self._lock = asyncio.Lock()
        self._runner: SshCommandRunner = (
            runner
            if runner is not None
            else _AsyncSshCommandRunner(
                host=host,
                username=ssh_user,
                port=ssh_port,
                private_key_path=private_key_path,
                known_hosts_path=known_hosts_path,
                connect_timeout_s=connect_timeout_s,
            )
        )

    async def ensure_user(self, username: str, uid: int) -> SmbAccountCredentials:
        """Idempotently provision POSIX/Samba user and ``/srv/ml/users/<username>``."""
        validated_user = _validate_username(username)
        validated_uid = _validate_uid(uid)

        async with self._lock:
            users = self._load_users()
            existing = users.get(validated_user)
            secret = (
                existing["secret"]
                if existing is not None
                else secrets.token_urlsafe(24)
            )

            q_user = shlex.quote(validated_user)
            q_dir = shlex.quote(_user_home_dir(validated_user))

            await self._run_checked(
                f"getent group {q_user} >/dev/null 2>&1 "
                f"|| groupadd -g {validated_uid} {q_user}"
            )
            await self._run_checked(
                f"if id -u {q_user} >/dev/null 2>&1; then "
                f"usermod -aG mlusers {q_user}; "
                f"else "
                f"useradd -M -u {validated_uid} -g {validated_uid} "
                f"-G mlusers -s /usr/sbin/nologin {q_user}; "
                f"fi"
            )
            await self._run_checked(
                f"smbpasswd -s -a {q_user}",
                input_data=f"{secret}\n{secret}\n",
            )
            await self._run_checked(f"smbpasswd -e {q_user}")
            await self._run_checked(
                f"mkdir -p {q_dir} "
                f"&& chown {validated_uid}:{validated_uid} {q_dir} "
                f"&& chmod 0700 {q_dir}"
            )

            users[validated_user] = {
                "uid": validated_uid,
                "secret": secret,
                "enabled": True,
            }
            await self._sync_remote_users(users)
            self._save_users(users)
            return SmbAccountCredentials(
                username=validated_user,
                uid=validated_uid,
                secret=secret,
            )

    async def get_user_secret(self, username: str) -> str | None:
        """Return persisted Samba secret for ``username`` or ``None`` if absent."""
        validated_user = _validate_username(username)
        async with self._lock:
            users = self._load_users()
            entry = users.get(validated_user)
            return entry["secret"] if entry is not None else None

    async def disable_user(self, username: str) -> None:
        """Lock Samba and POSIX login for ``username`` and persist disabled state."""
        validated_user = _validate_username(username)
        q_user = shlex.quote(validated_user)
        async with self._lock:
            await self._run_checked(f"smbpasswd -d {q_user}")
            await self._run_checked(f"usermod -L {q_user}")
            users = self._load_users()
            if validated_user in users:
                users[validated_user]["enabled"] = False
                await self._sync_remote_users(users)
                self._save_users(users)

    async def enable_user(self, username: str) -> None:
        """Unlock POSIX and Samba account for ``username`` and persist enabled state."""
        validated_user = _validate_username(username)
        q_user = shlex.quote(validated_user)
        async with self._lock:
            await self._run_checked(f"usermod -U {q_user}")
            await self._run_checked(f"smbpasswd -e {q_user}")
            users = self._load_users()
            if validated_user in users:
                users[validated_user]["enabled"] = True
                await self._sync_remote_users(users)
                self._save_users(users)

    async def delete_user(self, username: str) -> None:
        """Remove Samba/POSIX user and ``/srv/ml/users/<username>``, preserving datasets."""
        validated_user = _validate_username(username)
        q_user = shlex.quote(validated_user)
        q_dir = shlex.quote(_user_home_dir(validated_user))
        async with self._lock:
            await self._run_checked(
                f"! pdbedit -u {q_user} >/dev/null 2>&1 || smbpasswd -x {q_user}"
            )
            await self._run_checked(
                f"! id -u {q_user} >/dev/null 2>&1 || userdel {q_user}"
            )
            await self._run_checked(f"rm -rf {q_dir}")
            users = self._load_users()
            if users.pop(validated_user, None) is not None:
                await self._sync_remote_users(users)
                self._save_users(users)

    async def _sync_remote_users(self, users: dict[str, _PersistedSmbUser]) -> None:
        payload = json.dumps(users, indent=2, sort_keys=True) + "\n"
        await self._run_checked(
            f"python3 -c {shlex.quote(_REMOTE_SYNC_SCRIPT)}",
            input_data=payload,
        )

    async def _run_checked(
        self, command: str, *, input_data: str | None = None
    ) -> SshRunResult:
        result = await self._runner.run(command, input_data=input_data)
        if result.exit_status != 0:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"exit status {result.exit_status}"
            )
            raise ExternalServiceError(f"ml-smb command failed: {detail}")
        return result

    def _load_users(self) -> dict[str, _PersistedSmbUser]:
        if not self._smb_users_file.exists():
            return {}
        try:
            raw_text = self._smb_users_file.read_text(encoding="utf-8")
            parsed = cast(object, json.loads(raw_text))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExternalServiceError(
                f"Failed to read smb_users_file ({self._smb_users_file}): {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ExternalServiceError(
                f"Invalid smb_users_file structure in {self._smb_users_file}"
            )

        out: dict[str, _PersistedSmbUser] = {}
        for raw_key, raw_entry in cast(dict[object, object], parsed).items():
            if not isinstance(raw_key, str) or not isinstance(raw_entry, dict):
                raise ExternalServiceError(
                    f"Invalid entry in smb_users_file ({self._smb_users_file})"
                )
            entry_map = cast(dict[object, object], raw_entry)
            uid = entry_map.get("uid")
            secret = entry_map.get("secret")
            enabled = entry_map.get("enabled")
            if (
                not isinstance(uid, int)
                or isinstance(uid, bool)
                or not isinstance(secret, str)
                or not isinstance(enabled, bool)
            ):
                raise ExternalServiceError(
                    f"Malformed user record for {raw_key!r} in {self._smb_users_file}"
                )
            out[raw_key] = {"uid": uid, "secret": secret, "enabled": enabled}
        return out

    def _save_users(self, users: dict[str, _PersistedSmbUser]) -> None:
        parent = self._smb_users_file.parent
        parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(users, indent=2, sort_keys=True) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=f".{self._smb_users_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._smb_users_file)
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise ExternalServiceError(
                f"Failed to write smb_users_file ({self._smb_users_file}): {exc}"
            ) from exc
