"""Base OS configuration deploy (hostname, timezone, NTP, apt sources, base packages)."""

from __future__ import annotations

import io
from collections.abc import Sequence

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server, systemd

DEFAULT_TIMEZONE = "Asia/Tokyo"

_UNATTENDED_UPGRADES_CONF = """// Managed by ml-infra provision/deploys/base.py
Unattended-Upgrade::Allowed-Origins {
    "${distro_id}:${distro_codename}";
    "${distro_id}:${distro_codename}-security";
    "${distro_id}ESMApps:${distro_codename}-apps-security";
    "${distro_id}ESM:${distro_codename}-infra-security";
};
Unattended-Upgrade::Package-Blacklist {
    "nvidia-";
};
Unattended-Upgrade::Automatic-Reboot "false";
"""

_AUTO_UPGRADES_CONF = """// Managed by ml-infra provision/deploys/base.py
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
"""

_JOURNALD_PERSISTENT_CONF = """# Managed by ml-infra provision/deploys/base.py
[Journal]
Storage=persistent
"""

_NON_FREE_FIRMWARE_SCRIPT = """
set -eu
if [ -f /etc/apt/sources.list.d/debian.sources ]; then
    python3 -c '
from pathlib import Path
p = Path("/etc/apt/sources.list.d/debian.sources")
text = p.read_text(encoding="utf-8")
lines = []
changed = False
for line in text.splitlines():
    if line.startswith("Components:"):
        comps = line.split(":", 1)[1].split()
        for needed in ("main", "contrib", "non-free", "non-free-firmware"):
            if needed not in comps:
                comps.append(needed)
                changed = True
        lines.append("Components: " + " ".join(comps))
    else:
        lines.append(line)
if changed:
    p.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
'
elif [ -f /etc/apt/sources.list ]; then
    sed -i -E '/^deb(-src)? / { /non-free-firmware/! s/$/ non-free non-free-firmware/ }' /etc/apt/sources.list
fi
""".strip()


def deduplicate_packages(packages: Sequence[str]) -> list[str]:
    """Return unique package names preserving their original order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for pkg in packages:
        cleaned = pkg.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def render_unattended_upgrades_config() -> str:
    """Return the unattended-upgrades configuration excluding ``nvidia-*`` packages."""
    return _UNATTENDED_UPGRADES_CONF


def render_journald_persistent_config() -> str:
    """Return the systemd-journald drop-in enabling persistent logs."""
    return _JOURNALD_PERSISTENT_CONF


@deploy("Configure base OS, packages, NTP, journald, and unattended-upgrades")
def deploy_base(
    hostname: str,
    *,
    base_packages: Sequence[str] = (),
    timezone: str = DEFAULT_TIMEZONE,
) -> None:
    """Apply baseline Debian configuration and install synchronized base packages."""
    server.hostname(hostname=hostname)
    files.line(
        path="/etc/hosts",
        line=f"127.0.1.1 {hostname}",
        replace=r"^127\.0\.1\.1\s+.*$",
    )
    server.shell(
        commands=[
            f"timedatectl set-timezone {timezone}",
            _NON_FREE_FIRMWARE_SCRIPT,
        ]
    )

    all_packages = deduplicate_packages(
        ["systemd-timesyncd", "unattended-upgrades", *base_packages]
    )
    apt.update(cache_time=3600)
    apt.packages(packages=all_packages, update=False)

    systemd.service(service="systemd-timesyncd", running=True, enabled=True)
    server.shell(commands=["timedatectl set-ntp true"])

    files.put(
        src=io.StringIO(_UNATTENDED_UPGRADES_CONF),
        dest="/etc/apt/apt.conf.d/50unattended-upgrades-mlgate",
        user="root",
        group="root",
        mode="0644",
    )
    files.put(
        src=io.StringIO(_AUTO_UPGRADES_CONF),
        dest="/etc/apt/apt.conf.d/20auto-upgrades",
        user="root",
        group="root",
        mode="0644",
    )

    files.directory(
        path="/etc/systemd/journald.conf.d",
        user="root",
        group="root",
        mode="0755",
    )
    files.put(
        src=io.StringIO(_JOURNALD_PERSISTENT_CONF),
        dest="/etc/systemd/journald.conf.d/50-mlgate.conf",
        user="root",
        group="root",
        mode="0644",
    )
    systemd.service(service="systemd-journald", restarted=True)
