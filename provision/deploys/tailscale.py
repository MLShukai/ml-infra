"""Tailscale installation and interactive login URL emission deploy."""

from __future__ import annotations

import re

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, server, systemd

_LOGIN_URL_RE = re.compile(r"https://login\.tailscale\.com/\S+")


def parse_tailscale_login_url(output: str) -> str | None:
    """Extract the Tailscale login URL from ``tailscale up`` command output."""
    match = _LOGIN_URL_RE.search(output)
    return match.group(0) if match is not None else None


@deploy("Install Tailscale and prepare tailnet registration")
def deploy_tailscale(*, hostname: str) -> None:
    """Install Tailscale from its Debian repository and initiate ``tailscale up``."""
    apt.packages(
        packages=["ca-certificates", "curl", "gnupg"], update=True, cache_time=3600
    )
    server.shell(
        commands=[
            "if [ ! -f /usr/share/keyrings/tailscale-archive-keyring.gpg ]; then "
            'CODENAME=$(. /etc/os-release && echo "${VERSION_CODENAME:-trixie}"); '
            'curl -fsSL "https://pkgs.tailscale.com/stable/debian/${CODENAME}.noarmor.gpg" '
            "-o /usr/share/keyrings/tailscale-archive-keyring.gpg && "
            'curl -fsSL "https://pkgs.tailscale.com/stable/debian/${CODENAME}.tailscale-keyring.list" '
            "-o /etc/apt/sources.list.d/tailscale.list; fi"
        ]
    )
    apt.update(cache_time=0)
    apt.packages(packages=["tailscale"], update=False)
    systemd.service(service="tailscaled", running=True, enabled=True)

    # Emit any Tailscale auth URL without blocking forever on interactive login.
    server.shell(
        commands=[
            "STATE=$(tailscale status --json 2>/dev/null | python3 -c "
            "\"import json,sys; d=json.load(sys.stdin); print(d.get('BackendState', ''))\" || true); "
            'if [ "$STATE" = "Running" ]; then '
            f"tailscale up --hostname={hostname}; "
            "else "
            f"timeout 10 tailscale up --hostname={hostname} 2>&1 || true; "
            "fi"
        ]
    )
