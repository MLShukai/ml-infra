"""Shared path constants and small internal helpers for pyinfra deploys."""

from __future__ import annotations

from pathlib import Path

PROVISION_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PROVISION_DIR.parent
TEMPLATES_DIR = PROVISION_DIR / "templates"
DEFAULT_AGENT_DIR = REPO_ROOT / "agent"


def template_path(name: str) -> str:
    """Return the absolute path string to a template under ``provision/templates/``."""
    return str(TEMPLATES_DIR / name)
