"""Command-line interface adapter (``mlgatectl``) for ml-gates."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from mlgate_adapters.config import EnvironmentName, load_settings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mlgatectl",
        description="Command-line adapter for ml-gates control-plane operations.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser(
        "check-config",
        help="Validate environment configuration and print non-secret summary.",
    )
    check.add_argument(
        "--env",
        choices=("dev", "test", "prod"),
        default=None,
        help="Target environment name (defaults to ML_GATES_ENV or 'dev').",
    )
    check.add_argument(
        "--config-dir",
        type=Path,
        default=None,
        help="Directory containing <env>.toml files.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``mlgatectl`` with ``argv`` and return an exit status code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check-config":
        env_arg = cast(EnvironmentName | None, args.env)
        settings = load_settings(env=env_arg, config_dir=args.config_dir)
        summary = {
            "env": settings.env,
            "env_tag": settings.env_tag,
            "notifier": settings.notifier,
            "registry_db": str(settings.paths.registry_db),
            "prometheus_url": settings.prometheus.url,
            "tailnet": settings.tailscale.tailnet,
        }
        print(json.dumps(summary))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
