#!/usr/bin/env python3
"""PostToolUse + PreInvocation hook: warn on architectural boundary violations.

Targets ``.py`` files under:
- ``src/mlgate_core/``: must stay decoupled from Discord, SSH, HTTP, SQLite,
  pyinfra, and ``mlgate_adapters``.
- ``agent/``: must use Python's standard library only (no third-party imports)
  and avoid ``shell=True`` in subprocess calls.

Also inspects worktrees under ``.agents/worktrees/<name>/`` and
``.claude/worktrees/<name>/``.

Edits are never blocked; PostToolUse records a warning keyed by
``conversationId`` and the next PreInvocation injects it once as a
``systemMessage``. Lines annotated with ``# mlgate: allow-boundary`` are
exempt. Always fails open (exit 0, valid JSON on stdout). Uses the stdlib only.
"""

import ast
import json
import re
import sys
import tempfile
from pathlib import Path

_ALLOW_MARKER = "# mlgate: allow-boundary"
_WORKTREE_ROOTS = {(".agents", "worktrees"), (".claude", "worktrees")}
_CORE_FORBIDDEN_IMPORTS = {
    "asyncssh",
    "discord",
    "httpx",
    "mlgate_adapters",
    "pyinfra",
    "sqlite3",
}
_AGENT_ALLOWED_LOCAL = {"agent"}


def _classify_target(path: Path, project_dir: Path) -> str | None:
    try:
        parts = path.resolve().relative_to(project_dir.resolve()).parts
    except ValueError:
        return None
    if parts[:2] in _WORKTREE_ROOTS:
        parts = parts[3:]
    if path.suffix != ".py":
        return None
    if parts[:2] == ("src", "mlgate_core"):
        return "core"
    if parts[:1] == ("agent",):
        return "agent"
    return None


def _line_has_marker(lines: list[str], lineno: int) -> bool:
    if 1 <= lineno <= len(lines):
        return _ALLOW_MARKER in lines[lineno - 1]
    return False


def _top_level_imports(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".", 1)[0]))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.lineno, node.module.split(".", 1)[0]))
    return found


def _find_core_hits(text: str) -> list[str]:
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    hits: list[str] = []
    for lineno, root in _top_level_imports(tree):
        if _line_has_marker(lines, lineno):
            continue
        if root in _CORE_FORBIDDEN_IMPORTS:
            hits.append(f"  L{lineno}: forbidden import `{root}` in `mlgate_core`")
    return hits


def _find_agent_hits(text: str) -> list[str]:
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    hits: list[str] = []
    stdlib = sys.stdlib_module_names
    for lineno, root in _top_level_imports(tree):
        if _line_has_marker(lines, lineno):
            continue
        if root not in stdlib and root not in _AGENT_ALLOWED_LOCAL:
            hits.append(f"  L{lineno}: non-stdlib import `{root}` in `agent/`")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                    and not _line_has_marker(lines, node.lineno)
                ):
                    hits.append(f"  L{node.lineno}: `shell=True` in `agent/`")
    return hits


def _pending_file(conversation_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", conversation_id)
    return Path(tempfile.gettempdir()) / "ml-infra-boundary-guard" / f"{safe_id}.txt"


def _project_roots(data: dict[str, object]) -> list[Path]:
    roots: list[Path] = []
    workspace_paths = data.get("workspacePaths")
    if isinstance(workspace_paths, list):
        for entry in workspace_paths:
            if isinstance(entry, str) and entry:
                roots.append(Path(entry))
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd:
        roots.append(Path(cwd))
    return roots or [Path(".")]


def _handle_post_tool_use(data: dict[str, object]) -> dict[str, object]:
    tool_call = data.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}
    raw_path = args.get("Path")
    conversation_id = data.get("conversationId")
    if not isinstance(raw_path, str) or not isinstance(conversation_id, str):
        return {}
    if not raw_path or not conversation_id:
        return {}

    path = Path(raw_path)
    target: str | None = None
    for root in _project_roots(data):
        target = _classify_target(path, root)
        if target is not None:
            break
    if target is None or not path.is_file():
        return {}

    text = path.read_text(encoding="utf-8")
    hits = _find_core_hits(text) if target == "core" else _find_agent_hits(text)
    if not hits:
        return {}

    guidance = (
        [
            "- `src/mlgate_core/` は Discord / SSH / HTTP / SQLite / pyinfra / `mlgate_adapters` に依存してはならない（skill `architecture-boundaries`）",
            "- 外部境界は差し替え口（抽象）を定義し、`src/mlgate_adapters/` から注入せよ",
        ]
        if target == "core"
        else [
            "- `agent/` は各 ML マシンへ単体配置するため Python 標準ライブラリのみで書く（skill `architecture-boundaries`）",
            "- 外部コマンド実行は引数リストで渡し、`shell=True` を使わないこと",
        ]
    )
    warning = "\n".join(
        [
            f"[BOUNDARY GUARD] {path} に設計境界の違反候補がある。",
            *hits,
            *guidance,
            f"- やむを得ない例外がある場合は、その行に `{_ALLOW_MARKER}` と理由をコメントせよ",
        ]
    )
    pending = _pending_file(conversation_id)
    pending.parent.mkdir(parents=True, exist_ok=True)
    with pending.open("a", encoding="utf-8") as handle:
        if pending.stat().st_size > 0:
            handle.write("\n\n")
        handle.write(warning)
    return {}


def _handle_pre_invocation(data: dict[str, object]) -> dict[str, object]:
    conversation_id = data.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        return {}
    pending = _pending_file(conversation_id)
    if not pending.is_file():
        return {}
    text = pending.read_text(encoding="utf-8")
    pending.unlink(missing_ok=True)
    if not text.strip():
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def main() -> int:
    output: dict[str, object] = {}
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if isinstance(data, dict):
            event = data.get("hookEventName")
            if event == "PostToolUse":
                output = _handle_post_tool_use(data)
            elif event == "PreInvocation":
                output = _handle_pre_invocation(data)
    except Exception:
        output = {}

    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
