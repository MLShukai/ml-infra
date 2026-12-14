"""Pure SSH key authorization logic and ``mlgate-keys`` AuthorizedKeysCommand."""

import argparse
import sys
import syslog
from collections.abc import Callable, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

from agent.state import USERNAME_RE, State, StateStore


@dataclass(frozen=True, slots=True)
class KeyAuthDecision:
    """Result of deciding whether ``username`` may authenticate via SSH keys."""

    allowed: bool
    keys: tuple[str, ...]
    log_level: Literal["info", "warning", "none"]
    reason: str


def authorize_keys(
    username: str,
    *,
    key_lines: Sequence[str] | None,
    admins: Set[str],
    state: State,
    now: datetime,
    state_problem: str | None = None,
) -> KeyAuthDecision:
    """Purely decide which SSH public key lines (if any) to emit for ``username``."""
    if not USERNAME_RE.fullmatch(username):
        return KeyAuthDecision(
            allowed=False,
            keys=(),
            log_level="none",
            reason="invalid_username",
        )

    if key_lines is None:
        return KeyAuthDecision(
            allowed=False,
            keys=(),
            log_level="none",
            reason="missing_keyfile",
        )

    cleaned_keys = tuple(
        stripped
        for line in key_lines
        if (stripped := line.strip()) and not stripped.startswith("#")
    )
    if not cleaned_keys:
        return KeyAuthDecision(
            allowed=False,
            keys=(),
            log_level="none",
            reason="empty_keyfile",
        )

    if username in admins:
        return KeyAuthDecision(
            allowed=True,
            keys=cleaned_keys,
            log_level="warning" if state_problem is not None else "none",
            reason="admin_with_state_warning" if state_problem is not None else "admin",
        )

    if state_problem is not None or state.corrupted:
        return KeyAuthDecision(
            allowed=False,
            keys=(),
            log_level="warning",
            reason=f"state_{state_problem or 'corrupt'}",
        )

    if state.maintenance:
        return KeyAuthDecision(
            allowed=False,
            keys=(),
            log_level="info",
            reason="maintenance",
        )

    if (
        state.holder is not None
        and state.holder.user == username
        and now < state.holder.expires
    ):
        return KeyAuthDecision(
            allowed=True,
            keys=cleaned_keys,
            log_level="none",
            reason="active_holder",
        )

    return KeyAuthDecision(
        allowed=False,
        keys=(),
        log_level="info",
        reason="not_holder",
    )


def _default_syslog(level: int, message: str) -> None:
    syslog.openlog("mlgate-keys", syslog.LOG_PID, syslog.LOG_AUTH)
    syslog.syslog(level, message)


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    log_fn: Callable[[int, str], None] | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Entrypoint for ``mlgate-keys [--root DIR] <user>``."""
    parser = argparse.ArgumentParser(prog="mlgate-keys", add_help=False)
    parser.add_argument("--root", type=Path, default=Path("/etc/mlgate"))
    parser.add_argument("user", nargs="?")
    try:
        parsed, unknown = parser.parse_known_args(
            list(argv) if argv is not None else sys.argv[1:]
        )
    except SystemExit:
        return 0

    if unknown or parsed.user is None:
        return 0

    username: str = parsed.user
    if not USERNAME_RE.fullmatch(username):
        return 0

    store = StateStore(root=parsed.root)
    key_lines = store.load_keys(username)
    if key_lines is None:
        return 0

    admins = store.load_admins()
    state, state_problem = store.load_state_status()
    effective_now = now if now is not None else datetime.now(UTC)

    decision = authorize_keys(
        username,
        key_lines=key_lines,
        admins=admins,
        state=state,
        now=effective_now,
        state_problem=state_problem,
    )

    emit_log = log_fn if log_fn is not None else _default_syslog
    if decision.log_level == "warning":
        emit_log(
            syslog.LOG_WARNING,
            f"mlgate-keys user={username!r} allowed={decision.allowed} reason={decision.reason}",
        )
    elif decision.log_level == "info":
        emit_log(
            syslog.LOG_INFO,
            f"mlgate-keys denied user={username!r} reason={decision.reason}",
        )

    out = stdout if stdout is not None else sys.stdout
    if decision.allowed:
        for line in decision.keys:
            out.write(f"{line}\n")
    return 0
