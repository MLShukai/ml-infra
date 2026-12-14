"""Architectural boundary checks for ``src/`` and ``agent/``."""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = REPO_ROOT / "src" / "mlgate_core"
ADAPTERS_DIR = REPO_ROOT / "src" / "mlgate_adapters"
AGENT_DIR = REPO_ROOT / "agent"

CORE_FORBIDDEN_IMPORTS = {
    "asyncssh",
    "discord",
    "httpx",
    "mlgate_adapters",
    "pydantic",
    "pydantic_settings",
    "pyinfra",
    "sqlite3",
    "yaml",
}
AGENT_ALLOWED_LOCAL = {"agent"}


def _python_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), str(path))


def _imported_roots(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name.split(".", 1)[0]))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module.split(".", 1)[0]))
    return found


class TestArchitectureBoundaries:
    def test_core_has_no_adapter_or_io_imports(self):
        violations: list[str] = []
        for path in _python_files(CORE_DIR):
            for lineno, root in _imported_roots(_parse(path)):
                if root in CORE_FORBIDDEN_IMPORTS:
                    rel = path.relative_to(REPO_ROOT)
                    violations.append(f"{rel}:{lineno} imports {root}")
        assert violations == []

    def test_agent_uses_stdlib_only(self):
        violations: list[str] = []
        stdlib = sys.stdlib_module_names
        for path in _python_files(AGENT_DIR):
            for lineno, root in _imported_roots(_parse(path)):
                if root not in stdlib and root not in AGENT_ALLOWED_LOCAL:
                    rel = path.relative_to(REPO_ROOT)
                    violations.append(f"{rel}:{lineno} imports non-stdlib {root}")
        assert violations == []

    def test_agent_never_passes_shell_true(self):
        violations: list[str] = []
        for path in _python_files(AGENT_DIR):
            for node in ast.walk(_parse(path)):
                if not isinstance(node, ast.Call):
                    continue
                for kw in node.keywords:
                    if (
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        rel = path.relative_to(REPO_ROOT)
                        violations.append(f"{rel}:{node.lineno} uses shell=True")
        assert violations == []

    def test_imports_are_at_module_top_level(self):
        nested: list[str] = []
        for directory in (CORE_DIR, ADAPTERS_DIR, AGENT_DIR):
            for path in _python_files(directory):
                module = _parse(path)
                for node in ast.walk(module):
                    if (
                        isinstance(node, ast.Import | ast.ImportFrom)
                        and node not in module.body
                    ):
                        rel = path.relative_to(REPO_ROOT)
                        nested.append(f"{rel}:{node.lineno}")
        assert nested == []
