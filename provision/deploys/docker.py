"""Docker Engine, NVIDIA Container Toolkit, and auditd socket rule deploy."""

from __future__ import annotations

import io
import json

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server, systemd

from ._common import template_path

DEFAULT_DOCKER_DATA_ROOT = "/var/lib/docker"


def select_docker_packages(*, gpu: str = "none") -> list[str]:
    """Return Docker and GPU runtime packages required for the host GPU type."""
    packages = [
        "docker-ce",
        "docker-ce-cli",
        "containerd.io",
        "docker-buildx-plugin",
        "docker-compose-plugin",
    ]
    if gpu == "nvidia":
        packages.append("nvidia-container-toolkit")
    return packages


def render_docker_daemon_json(*, data_root: str = DEFAULT_DOCKER_DATA_ROOT) -> str:
    """Render ``/etc/docker/daemon.json`` placing container storage on local disk."""
    return json.dumps({"data-root": data_root}, indent=2) + "\n"


@deploy("Install Docker Engine, GPU container runtime, and docker.sock audit rule")
def deploy_docker(
    *,
    gpu: str = "none",
    data_root: str = DEFAULT_DOCKER_DATA_ROOT,
) -> None:
    """Install Docker Engine, configure nvidia-container-toolkit if needed, and audit docker.sock."""
    apt.packages(
        packages=["ca-certificates", "curl", "gnupg", "auditd"],
        update=True,
        cache_time=3600,
    )
    files.directory(path="/etc/apt/keyrings", user="root", group="root", mode="0755")
    server.shell(
        commands=[
            "if [ ! -f /etc/apt/keyrings/docker.asc ]; then "
            "curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc && "
            "chmod a+r /etc/apt/keyrings/docker.asc; fi",
            'CODENAME=$(. /etc/os-release && echo "${VERSION_CODENAME:-trixie}"); '
            "ARCH=$(dpkg --print-architecture); "
            'echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.asc] '
            'https://download.docker.com/linux/debian ${CODENAME} stable" '
            "> /etc/apt/sources.list.d/docker.list",
        ]
    )

    if gpu == "nvidia":
        server.shell(
            commands=[
                "if [ ! -f /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg ]; then "
                "curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | "
                "gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg; fi",
                "curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | "
                "sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' "
                "> /etc/apt/sources.list.d/nvidia-container-toolkit.list",
            ]
        )

    apt.update(cache_time=0)
    apt.packages(packages=select_docker_packages(gpu=gpu), update=False)

    files.directory(path="/etc/docker", user="root", group="root", mode="0755")
    files.put(
        src=io.StringIO(render_docker_daemon_json(data_root=data_root)),
        dest="/etc/docker/daemon.json",
        user="root",
        group="root",
        mode="0644",
    )

    if gpu == "nvidia":
        server.shell(commands=["nvidia-ctk runtime configure --runtime=docker"])

    systemd.service(service="docker", running=True, enabled=True, restarted=True)

    files.directory(path="/etc/audit/rules.d", user="root", group="root", mode="0750")
    files.put(
        src=template_path("audit-docker.rules"),
        dest="/etc/audit/rules.d/docker.rules",
        user="root",
        group="root",
        mode="0640",
    )
    server.shell(commands=["augenrules --load || true"])
    systemd.service(service="auditd", running=True, enabled=True)
