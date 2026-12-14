"""OS, process, user-lookup, and atomic filesystem primitives for the mlgate agent."""

import fcntl
import grp
import os
import pwd
import subprocess
import tempfile
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class CommandError(RuntimeError):
    """Raised when an external command fails under ``check=True``."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        self._args = tuple(args)
        self._returncode = returncode
        self._stderr = stderr
        super().__init__(
            f"Command {list(args)!r} failed with exit code {returncode}: {stderr.strip()}"
        )

    @property
    def args_tuple(self) -> tuple[str, ...]:
        return self._args

    @property
    def returncode(self) -> int:
        return self._returncode

    @property
    def stderr(self) -> str:
        return self._stderr


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result of executing an external command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


class CommandRunner(Protocol):
    """Abstraction over subprocess execution and OS user lookups."""

    def run(
        self,
        args: Sequence[str],
        *,
        input_text: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> CommandResult:
        """Execute a command using an argument sequence (never via a shell)."""
        ...

    def lookup_uid(self, user: str) -> int | None:
        """Return the POSIX UID for ``user`` or ``None`` if absent."""
        ...

    def list_mlusers(self, group_name: str = "mlusers") -> list[tuple[str, int]]:
        """Return sorted ``(username, uid)`` pairs belonging to ``group_name``."""
        ...


class SubprocessRunner:
    """Real ``CommandRunner`` backed by ``subprocess.run``, ``pwd``, and ``grp``."""

    def run(
        self,
        args: Sequence[str],
        *,
        input_text: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> CommandResult:
        arg_list = list(args)
        merged_env: dict[str, str] | None = None
        if env is not None:
            merged_env = {**os.environ, **env}
        try:
            completed = subprocess.run(
                arg_list,
                input=input_text,
                text=True,
                capture_output=True,
                env=merged_env,
                check=False,
            )
        except FileNotFoundError as exc:
            result = CommandResult(returncode=127, stdout="", stderr=str(exc))
            if check:
                raise CommandError(arg_list, 127, str(exc)) from exc
            return result

        result = CommandResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )
        if check and result.returncode != 0:
            raise CommandError(arg_list, result.returncode, result.stderr)
        return result

    def lookup_uid(self, user: str) -> int | None:
        try:
            return pwd.getpwnam(user).pw_uid
        except KeyError:
            return None

    def list_mlusers(self, group_name: str = "mlusers") -> list[tuple[str, int]]:
        try:
            group = grp.getgrnam(group_name)
        except KeyError:
            return []

        members: dict[str, int] = {}
        for username in group.gr_mem:
            try:
                members[username] = pwd.getpwnam(username).pw_uid
            except KeyError:
                continue

        for entry in pwd.getpwall():
            if entry.pw_gid == group.gr_gid:
                members[entry.pw_name] = entry.pw_uid

        return sorted(members.items(), key=lambda item: (item[1], item[0]))


def atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    """Write ``content`` to ``path`` atomically via temporary file, fsync, and replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def flock_exclusive(
    lock_path: Path, *, mode: int = 0o600
) -> Generator[None, None, None]:
    """Acquire an exclusive ``fcntl.flock`` lock on ``lock_path``."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, mode)
    try:
        os.chmod(lock_path, mode)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
