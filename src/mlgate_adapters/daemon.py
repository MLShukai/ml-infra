"""Daemon entrypoint placeholder for ``ml-gate`` (implemented in M3)."""

from collections.abc import Mapping, Sequence

__all__ = ["main"]


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Placeholder entrypoint for the ``ml-gate`` daemon."""
    _ = (argv, environ)
    return 0
