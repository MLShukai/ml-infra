"""NVIDIA CUDA apt repository and pinned driver installation deploy."""

from __future__ import annotations

import re

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server

from ._common import template_path

DEFAULT_NVIDIA_DRIVER_BRANCH = "580"
_BRANCH_RE = re.compile(r"^[1-9][0-9]{2,3}$")


def nvidia_pinning_package(branch: str = DEFAULT_NVIDIA_DRIVER_BRANCH) -> str:
    """Return the NVIDIA driver pinning package name for ``branch``."""
    if not _BRANCH_RE.fullmatch(branch):
        raise ValueError(f"Invalid NVIDIA driver branch: {branch!r}")
    return f"nvidia-driver-pinning-{branch}"


def select_nvidia_packages(
    *,
    branch: str = DEFAULT_NVIDIA_DRIVER_BRANCH,
    remote_desktop: bool = False,
    display: str = "nvidia",
) -> list[str]:
    """Select NVIDIA driver packages based on compute vs remote-desktop display role."""
    pin_pkg = nvidia_pinning_package(branch)
    if remote_desktop and display == "nvidia":
        return [pin_pkg, "nvidia-driver"]
    return [pin_pkg, "nvidia-driver-cuda", "nvidia-kernel-open-dkms"]


def cuda_keyring_deb_url(distro_tag: str = "debian13") -> str:
    """Return the official NVIDIA CUDA keyring ``.deb`` URL for Debian."""
    return (
        "https://developer.download.nvidia.com/compute/cuda/repos/"
        f"{distro_tag}/x86_64/cuda-keyring_1.1-1_all.deb"
    )


@deploy("Install NVIDIA driver via official CUDA repository")
def deploy_gpu_nvidia(
    *,
    branch: str = DEFAULT_NVIDIA_DRIVER_BRANCH,
    remote_desktop: bool = False,
    display: str = "nvidia",
    distro_tag: str = "debian13",
) -> None:
    """Configure NVIDIA CUDA apt repository, pin driver branch, and set modprobe options."""
    packages = select_nvidia_packages(
        branch=branch,
        remote_desktop=remote_desktop,
        display=display,
    )
    apt.packages(
        packages=["ca-certificates", "curl", "gnupg", "linux-headers-amd64"],
        update=True,
        cache_time=3600,
    )
    keyring_url = cuda_keyring_deb_url(distro_tag)
    server.shell(
        commands=[
            "if ! dpkg -s cuda-keyring >/dev/null 2>&1; then "
            f"curl -fsSL {keyring_url} -o /tmp/cuda-keyring.deb && "
            "dpkg -i /tmp/cuda-keyring.deb && rm -f /tmp/cuda-keyring.deb; fi"
        ]
    )
    apt.update(cache_time=0)
    apt.packages(packages=packages, update=False)

    files.directory(path="/etc/modprobe.d", user="root", group="root", mode="0755")
    files.put(
        src=template_path("nvidia-mlgate.conf"),
        dest="/etc/modprobe.d/nvidia-mlgate.conf",
        user="root",
        group="root",
        mode="0644",
    )
