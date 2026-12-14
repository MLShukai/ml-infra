"""NFS /nas systemd automount configuration deploy."""

from __future__ import annotations

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, systemd

from ._common import template_path

DEFAULT_MOUNT_POINT = "/nas"


@deploy("Configure NFS /nas systemd automount")
def deploy_nas(
    *,
    nas_export: str,
    mount_point: str = DEFAULT_MOUNT_POINT,
) -> None:
    """Install ``nfs-common`` and configure ``/nas`` via systemd mount + automount units."""
    if ":" not in nas_export or not nas_export.strip():
        raise ValueError(f"Invalid NFS export specification: {nas_export!r}")

    apt.packages(packages=["nfs-common"], update=True, cache_time=3600)
    files.directory(path=mount_point, user="root", group="root", mode="0755")

    files.template(
        src=template_path("nas.mount"),
        dest="/etc/systemd/system/nas.mount",
        user="root",
        group="root",
        mode="0644",
        nas_export=nas_export,
        nas_mount_point=mount_point,
    )
    files.template(
        src=template_path("nas.automount"),
        dest="/etc/systemd/system/nas.automount",
        user="root",
        group="root",
        mode="0644",
        nas_mount_point=mount_point,
    )
    systemd.daemon_reload()
    systemd.service(service="nas.automount", running=True, enabled=True)
