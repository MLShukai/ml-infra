"""CLI placeholder package for ``mlgatectl`` (implemented in M3)."""

import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from mlgate_adapters.config import EnvironmentName, load_settings

__all__ = ["main"]


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Placeholder entrypoint for ``mlgatectl``."""
    parser = argparse.ArgumentParser(prog="mlgatectl")
    subparsers = parser.add_subparsers(dest="command")
    check_parser = subparsers.add_parser("check-config")
    check_parser.add_argument("--env", choices=("dev", "test", "prod"), default=None)
    check_parser.add_argument("--config-dir", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "check-config":
        load_settings(
            env=cast(EnvironmentName | None, args.env),
            config_dir=cast(Path | None, args.config_dir),
            environ=environ,
        )
    return 0
