"""AMD ROCm apt repository and SMI tooling installation deploy."""

from __future__ import annotations

import io
import re

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server

DEFAULT_ROCM_VERSION = "6.3.2"
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+(\.[0-9]+)?$")


def select_amd_packages() -> list[str]:
    """Return the AMD GPU monitoring packages to install from the ROCm repository."""
    return ["rocm-smi", "amd-smi"]


def render_rocm_sources_list(
    *,
    rocm_version: str = DEFAULT_ROCM_VERSION,
    codename: str = "bookworm",
) -> str:
    """Render the ROCm apt repository source entry."""
    if not _VERSION_RE.fullmatch(rocm_version):
        raise ValueError(f"Invalid ROCm version: {rocm_version!r}")
    return (
        f"deb [arch=amd64 signed-by=/etc/apt/keyrings/rocm.gpg] "
        f"https://repo.radeon.com/rocm/apt/{rocm_version} {codename} main\n"
    )


@deploy("Install AMD ROCm repository and SMI packages")
def deploy_gpu_amd(
    *,
    rocm_version: str = DEFAULT_ROCM_VERSION,
    codename: str = "bookworm",
) -> None:
    """Configure the ROCm apt repository and install ``rocm-smi`` / ``amd-smi``."""
    apt.packages(
        packages=["ca-certificates", "curl", "gnupg"], update=True, cache_time=3600
    )
    files.directory(path="/etc/apt/keyrings", user="root", group="root", mode="0755")
    server.shell(
        commands=[
            "if [ ! -f /etc/apt/keyrings/rocm.gpg ]; then "
            "curl -fsSL https://repo.radeon.com/rocm/rocm.gpg.key | "
            "gpg --dearmor -o /etc/apt/keyrings/rocm.gpg; fi"
        ]
    )
    files.put(
        src=io.StringIO(
            render_rocm_sources_list(rocm_version=rocm_version, codename=codename)
        ),
        dest="/etc/apt/sources.list.d/rocm.list",
        user="root",
        group="root",
        mode="0644",
    )
    apt.update(cache_time=0)
    apt.packages(packages=select_amd_packages(), update=False)
