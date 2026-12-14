#!/usr/bin/env python3
"""PreToolUse hook: block unsafe commands and sensitive host path accesses.

Blocks:
- ``pip install`` variants (dependencies are managed with ``uv add`` / ``uv sync``).
- ``git commit --no-verify`` / ``-n`` (pre-commit must not be bypassed).
- Destructive git operations: ``git push --force`` / ``-f`` / ``--force-with-lease`` /
  ``+refspec``, ``git reset --hard``, ``git clean -f``, ``git checkout .``.
- Recursive forced removals (``rm -rf`` / ``rm -fr``) and ``sudo`` invocations.
- ``.ssh`` directory accesses via file tools or shell commands.

Follows the Antigravity PreToolUse JSON contract on stdin/stdout and fails open
(returns ``{"decision": "allow"}``) on parse errors. Uses the stdlib only.
"""

import json
import os
import re
import shlex
import sys
from pathlib import PurePosixPath

# Command separators after which a new simple command starts.
_SEPARATORS = {"&&", "||", ";", "|", "&"}
_FILE_TOOLS = {"read_file", "edit_file", "write_file"}

_PIP_HINT = (
    "pip での install は禁止。依存は uv で管理する: "
    "ランタイム依存は `uv add <pkg>`、開発依存は `uv add --dev <pkg>`、"
    "環境の再現は `uv sync`。"
)
_NO_VERIFY_HINT = (
    "`git commit --no-verify` は禁止。pre-commit を通してからコミットする"
    "（`just format` で事前に整形できる）。"
)
_DESTRUCTIVE_GIT_HINT = (
    "破壊的な git 操作（force push / `git reset --hard` / `git clean -f` / "
    "`git checkout .`）は禁止されている。"
)
_RM_RF_HINT = (
    "`rm -rf` による再帰強制削除は禁止（生成物削除には `just clean` を使う）。"
)
_SUDO_HINT = "`sudo` の実行は禁止されている。"
_SSH_DIR_HINT = "`.ssh` ディレクトリ配下の秘密鍵・設定へのアクセスは禁止されている。"


def _split_commands(command: str) -> list[list[str]]:
    """Split a shell line into simple commands (token lists)."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token in _SEPARATORS:
            commands.append([])
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def _strip_env_prefix(tokens: list[str]) -> list[str]:
    """Drop leading ``VAR=value`` assignments."""
    index = 0
    while index < len(tokens) and re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[index]
    ):
        index += 1
    return tokens[index:]


def _strip_uv_run(tokens: list[str]) -> list[str]:
    """Drop a leading ``uv run`` and its flags (``uv run --frozen pip ...``)."""
    if tokens[:2] != ["uv", "run"]:
        return tokens
    index = 2
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 1
    return tokens[index:]


def _has_short_flag(tokens: list[str], flag: str) -> bool:
    """Check whether short option ``flag`` appears in ``-x`` or ``-xyz`` clusters."""
    return any(
        re.fullmatch(r"-[a-zA-Z]+", token) and flag in token[1:] for token in tokens
    )


def _is_ssh_path(value: str) -> bool:
    """Return True if ``value`` points into a ``.ssh`` directory."""
    normalized = value.replace("\\", "/")
    return ".ssh" in PurePosixPath(normalized).parts


def _references_ssh_dir(tokens: list[str]) -> bool:
    for token in tokens:
        candidate = token.partition("=")[2] if "=" in token else token
        if _is_ssh_path(candidate) or _is_ssh_path(token):
            return True
    return False


def _is_pip_install(tokens: list[str]) -> bool:
    program = os.path.basename(tokens[0]) if tokens else ""
    if len(tokens) >= 2 and re.fullmatch(r"pip3?(\.\d+)?", program):
        return tokens[1] == "install"
    if len(tokens) >= 3 and program == "uv" and tokens[1] == "pip":
        return tokens[2] == "install"
    if len(tokens) >= 4 and re.fullmatch(r"python3?(\.\d+)?t?", program):
        return tokens[1:4] == ["-m", "pip", "install"]
    return False


def _is_sudo(tokens: list[str]) -> bool:
    return bool(tokens) and os.path.basename(tokens[0]) == "sudo"


def _is_rm_recursive_force(tokens: list[str]) -> bool:
    if not tokens or os.path.basename(tokens[0]) != "rm":
        return False
    args = tokens[1:]
    recursive = (
        "--recursive" in args
        or _has_short_flag(args, "r")
        or _has_short_flag(args, "R")
    )
    force = "--force" in args or _has_short_flag(args, "f")
    return recursive and force


def _strip_git_options(tokens: list[str]) -> list[str]:
    """Drop global options between ``git`` and the subcommand."""
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in ("-c", "-C") else 1
    return ["git", *tokens[index:]]


def _is_commit_no_verify(tokens: list[str]) -> bool:
    if not tokens or tokens[0] != "git":
        return False
    git_tokens = _strip_git_options(tokens)
    if len(git_tokens) < 2 or git_tokens[1] != "commit":
        return False
    args = git_tokens[2:]
    return "--no-verify" in args or _has_short_flag(args, "n")


def _is_destructive_git(tokens: list[str]) -> bool:
    if not tokens or tokens[0] != "git":
        return False
    git_tokens = _strip_git_options(tokens)
    if len(git_tokens) < 2:
        return False
    subcommand = git_tokens[1]
    args = git_tokens[2:]
    if subcommand == "push":
        force_flags = {"--force", "--force-with-lease", "--force-if-includes"}
        has_plus_refspec = any(
            not arg.startswith("-") and arg.startswith("+") and len(arg) > 1
            for arg in args
        )
        return (
            bool(force_flags.intersection(args))
            or _has_short_flag(args, "f")
            or has_plus_refspec
        )
    if subcommand == "reset":
        return "--hard" in args
    if subcommand == "clean":
        return "--force" in args or _has_short_flag(args, "f")
    if subcommand == "checkout":
        return args in (["."], ["--", "."])
    return False


def _check_command(command: str) -> str | None:
    """Return a denial reason if ``command`` violates policy, else ``None``."""
    for raw in _split_commands(command):
        if _references_ssh_dir(raw):
            return _SSH_DIR_HINT
        after_env = _strip_env_prefix(raw)
        if _is_sudo(after_env):
            return _SUDO_HINT
        tokens = _strip_uv_run(after_env)
        if _is_pip_install(tokens):
            return _PIP_HINT
        if _is_rm_recursive_force(tokens):
            return _RM_RF_HINT
        if _is_commit_no_verify(tokens):
            return _NO_VERIFY_HINT
        if _is_destructive_git(tokens):
            return _DESTRUCTIVE_GIT_HINT
    return None


def _emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload))


def main() -> int:
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        tool_call = data["toolCall"]
        tool_name = tool_call.get("name", "")
        args = tool_call.get("args", {})
        if not isinstance(args, dict):
            _emit({"decision": "allow"})
            return 0
        if tool_name in _FILE_TOOLS:
            path = args.get("Path", "")
            if isinstance(path, str) and _is_ssh_path(path):
                _emit({"decision": "deny", "reason": _SSH_DIR_HINT})
                return 0
            _emit({"decision": "allow"})
            return 0
        command = args.get("CommandLine")
        if not isinstance(command, str):
            _emit({"decision": "allow"})
            return 0
        reason = _check_command(command)
    except Exception:
        _emit({"decision": "allow"})
        return 0

    if reason is not None:
        _emit({"decision": "deny", "reason": reason})
        return 0

    _emit({"decision": "allow"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
