#!/usr/bin/env python3
"""Render a USB-ready Debian preseed file from the git-tracked Ventoy template.

Secrets (the admin password hash) and operator SSH public keys are injected at
render time so real credentials never enter the public repository.

Usage:
    VENTOY_ADMIN_PASSWORD_HASH="$(openssl passwd -6)" \\
      python3 provision/ventoy/render_preseed.py \\
        --authorized-keys ~/.config/ml-infra/ventoy-authorized_keys \\
        --ventoy-dir /mnt/ventoy
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_TEMPLATE = _SCRIPT_DIR / "debian-preseed.cfg.template"
_DEFAULT_VENTOY_JSON = _SCRIPT_DIR / "ventoy.json"
_DEFAULT_ADMIN_USER = "gop"
_PASSWORD_HASH_ENV = "VENTOY_ADMIN_PASSWORD_HASH"

_ADMIN_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_CRYPT_HASH_RE = re.compile(r"^\$(?:6|5|y)\$[A-Za-z0-9./$+=_-]+$")
_ALLOWED_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
_BASE64_KEY_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_UNSAFE_SHELL_CHARS = frozenset({"'", '"', "`", "$", "\\", "\n", "\r"})

_PLACEHOLDER_USER = "__ADMIN_USER__"
_PLACEHOLDER_HASH = "__ADMIN_PASSWORD_HASH__"
_PLACEHOLDER_KEYS = "__ADMIN_SSH_KEYS_PRINTF_ARGS__"


def validate_admin_user(admin_user: str) -> str:
    """Validate that ``admin_user`` is a safe POSIX login name."""
    if not _ADMIN_USER_RE.fullmatch(admin_user):
        raise ValueError(
            f"Invalid admin username {admin_user!r}: expected lowercase POSIX name"
        )
    return admin_user


def validate_password_hash(password_hash: str) -> str:
    """Validate a Linux crypt(5) password hash (SHA-512, SHA-256, or yescrypt)."""
    cleaned = password_hash.strip()
    if not _CRYPT_HASH_RE.fullmatch(cleaned):
        raise ValueError(
            "Invalid password hash: expected a crypt(5) hash starting with "
            "'$6$', '$5$', or '$y$' (generate with `openssl passwd -6`)."
        )
    return cleaned


def parse_authorized_keys(text: str) -> list[str]:
    """Parse and validate OpenSSH public keys from ``authorized_keys`` text."""
    keys: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if any(ch in _UNSAFE_SHELL_CHARS for ch in line):
            raise ValueError(
                f"authorized_keys line {lineno} contains characters unsafe for "
                "preseed shell quoting."
            )
        parts = line.split()
        if len(parts) < 2 or parts[0] not in _ALLOWED_KEY_TYPES:
            raise ValueError(
                f"authorized_keys line {lineno} does not start with a supported "
                "OpenSSH public key type."
            )
        if not _BASE64_KEY_RE.fullmatch(parts[1]):
            raise ValueError(
                f"authorized_keys line {lineno} has an invalid base64 key payload."
            )
        keys.append(line)
    if not keys:
        raise ValueError("authorized_keys file contains no valid SSH public keys.")
    return keys


def render_preseed(
    template_text: str,
    *,
    password_hash: str,
    authorized_keys: Sequence[str],
    admin_user: str = _DEFAULT_ADMIN_USER,
) -> str:
    """Substitute validated admin settings into the Debian preseed template."""
    user = validate_admin_user(admin_user)
    hashed_password = validate_password_hash(password_hash)
    if not authorized_keys:
        raise ValueError("At least one SSH public key is required.")
    validated_keys = parse_authorized_keys("\n".join(authorized_keys))

    for placeholder in (_PLACEHOLDER_USER, _PLACEHOLDER_HASH, _PLACEHOLDER_KEYS):
        if placeholder not in template_text:
            raise ValueError(f"Template is missing required placeholder: {placeholder}")

    printf_args = " \\\n".join(f'    "{key}"' for key in validated_keys)
    rendered = (
        template_text.replace(_PLACEHOLDER_USER, user)
        .replace(_PLACEHOLDER_HASH, hashed_password)
        .replace(_PLACEHOLDER_KEYS, printf_args)
    )
    return rendered


def write_ventoy_files(
    *,
    ventoy_dir: Path,
    rendered_preseed: str,
    ventoy_json_path: Path = _DEFAULT_VENTOY_JSON,
) -> tuple[Path, Path]:
    """Write ``ventoy/ventoy.json`` and ``ventoy/script/debian-preseed.cfg``."""
    ventoy_subdir = ventoy_dir / "ventoy"
    script_subdir = ventoy_subdir / "script"
    script_subdir.mkdir(parents=True, exist_ok=True)

    dest_json = ventoy_subdir / "ventoy.json"
    dest_preseed = script_subdir / "debian-preseed.cfg"

    shutil.copyfile(ventoy_json_path, dest_json)
    dest_preseed.write_text(rendered_preseed, encoding="utf-8")
    return dest_json, dest_preseed


def _load_password_hash(password_hash_file: str | None) -> str:
    if password_hash_file is not None:
        if password_hash_file == "-":
            return sys.stdin.read().strip()
        return Path(password_hash_file).read_text(encoding="utf-8").strip()
    env_value = os.environ.get(_PASSWORD_HASH_ENV, "").strip()
    if not env_value:
        raise ValueError(
            f"Password hash not provided. Set {_PASSWORD_HASH_ENV} (for example, "
            f'`{_PASSWORD_HASH_ENV}="$(openssl passwd -6)"`) or pass '
            "`--password-hash-file`."
        )
    return env_value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Render Debian preseed configuration for Ventoy auto-installation "
            "without storing password hashes or SSH keys in git."
        )
    )
    parser.add_argument(
        "--authorized-keys",
        required=True,
        type=Path,
        help="Path to a local authorized_keys file (include ml-gates and admin keys).",
    )
    parser.add_argument(
        "--password-hash-file",
        default=None,
        help=(
            f"Read crypt(5) password hash from file ('-' for stdin). "
            f"Defaults to the {_PASSWORD_HASH_ENV} environment variable."
        ),
    )
    parser.add_argument(
        "--admin-user",
        default=_DEFAULT_ADMIN_USER,
        help=f"Admin login name to create (default: {_DEFAULT_ADMIN_USER}).",
    )
    parser.add_argument(
        "--template",
        type=Path,
        default=_DEFAULT_TEMPLATE,
        help="Path to debian-preseed.cfg.template.",
    )
    parser.add_argument(
        "--ventoy-json",
        type=Path,
        default=_DEFAULT_VENTOY_JSON,
        help="Path to ventoy.json copied when --ventoy-dir is used.",
    )
    target_group = parser.add_mutually_exclusive_group(required=True)
    target_group.add_argument(
        "--ventoy-dir",
        type=Path,
        help=(
            "Mount point of the Ventoy USB partition. Writes "
            "<dir>/ventoy/ventoy.json and <dir>/ventoy/script/debian-preseed.cfg."
        ),
    )
    target_group.add_argument(
        "--output",
        help="Write rendered preseed to this file path ('-' for stdout).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        keys = parse_authorized_keys(args.authorized_keys.read_text(encoding="utf-8"))
        password_hash = _load_password_hash(args.password_hash_file)
        template_text = args.template.read_text(encoding="utf-8")
        rendered = render_preseed(
            template_text,
            password_hash=password_hash,
            authorized_keys=keys,
            admin_user=args.admin_user,
        )
        if args.ventoy_dir is not None:
            dest_json, dest_preseed = write_ventoy_files(
                ventoy_dir=args.ventoy_dir,
                rendered_preseed=rendered,
                ventoy_json_path=args.ventoy_json,
            )
            print(f"Wrote {dest_json}", file=sys.stderr)
            print(f"Wrote {dest_preseed}", file=sys.stderr)
        elif args.output == "-":
            sys.stdout.write(rendered)
        else:
            output_path = Path(args.output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(rendered, encoding="utf-8")
            print(f"Wrote {output_path}", file=sys.stderr)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
