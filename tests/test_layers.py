"""Architectural boundary checks for ``src/``."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = REPO_ROOT / "src" / "mlgate_core"
ADAPTERS_DIR = REPO_ROOT / "src" / "mlgate_adapters"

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

    def test_imports_are_at_module_top_level(self):
        nested: list[str] = []
        for directory in (CORE_DIR, ADAPTERS_DIR):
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
