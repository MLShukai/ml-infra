"""Shared fakes and fixtures for ``tests/agent/`` unit tests."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from agent.system import CommandError, CommandResult


@dataclass(frozen=True, slots=True)
class RecordedCall:
    """Captured invocation recorded by ``FakeCommandRunner``."""

    args: tuple[str, ...]
    input_text: str | None
    env: dict[str, str] | None


class FakeCommandRunner:
    """Deterministic in-memory ``CommandRunner`` fake."""

    def __init__(self) -> None:
        self._users: dict[str, int] = {}
        self._mlusers: dict[str, int] = {}
        self._handlers: list[
            tuple[
                Callable[[Sequence[str]], bool],
                Callable[[Sequence[str], str | None], CommandResult],
            ]
        ] = []
        self.calls: list[RecordedCall] = []

    def add_user(self, username: str, uid: int, *, in_mlusers: bool = True) -> None:
        self._users[username] = uid
        if in_mlusers:
            self._mlusers[username] = uid

    def remove_user(self, username: str) -> None:
        self._users.pop(username, None)
        self._mlusers.pop(username, None)

    def when(
        self,
        prefix: Sequence[str],
        result: CommandResult | Callable[[Sequence[str], str | None], CommandResult],
    ) -> None:
        prefix_tuple = tuple(prefix)

        def matcher(args: Sequence[str]) -> bool:
            return tuple(args[: len(prefix_tuple)]) == prefix_tuple

        if isinstance(result, CommandResult):
            static_result = result
            self._handlers.append((matcher, lambda _a, _i: static_result))
        else:
            self._handlers.append((matcher, result))

    def when_predicate(
        self,
        predicate: Callable[[Sequence[str]], bool],
        handler: Callable[[Sequence[str], str | None], CommandResult],
    ) -> None:
        self._handlers.append((predicate, handler))

    def run(
        self,
        args: Sequence[str],
        *,
        input_text: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = False,
    ) -> CommandResult:
        arg_tuple = tuple(args)
        self.calls.append(
            RecordedCall(
                args=arg_tuple,
                input_text=input_text,
                env=dict(env) if env is not None else None,
            )
        )
        result = CommandResult(returncode=0, stdout="", stderr="")
        for matcher, handler in reversed(self._handlers):
            if matcher(arg_tuple):
                result = handler(arg_tuple, input_text)
                break
        if check and result.returncode != 0:
            raise CommandError(arg_tuple, result.returncode, result.stderr)
        return result

    def lookup_uid(self, user: str) -> int | None:
        return self._users.get(user)

    def list_mlusers(self, group_name: str = "mlusers") -> list[tuple[str, int]]:
        if group_name != "mlusers":
            return []
        return sorted(self._mlusers.items(), key=lambda item: (item[1], item[0]))


@pytest.fixture
def fake_runner() -> FakeCommandRunner:
    return FakeCommandRunner()


@pytest.fixture
def fixed_now() -> datetime:
    return datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
