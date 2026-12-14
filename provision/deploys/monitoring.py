"""Prometheus node_exporter and textfile collector deploy."""

from __future__ import annotations

import io

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, systemd

DEFAULT_TEXTFILE_DIR = "/var/lib/prometheus/node-exporter"


def render_node_exporter_defaults(
    *,
    textfile_dir: str = DEFAULT_TEXTFILE_DIR,
) -> str:
    """Render ``/etc/default/prometheus-node-exporter`` enabling the textfile collector."""
    return f'ARGS="--collector.textfile.directory={textfile_dir}"\n'


@deploy("Install and configure prometheus-node-exporter")
def deploy_monitoring(
    *,
    textfile_dir: str = DEFAULT_TEXTFILE_DIR,
) -> None:
    """Install ``prometheus-node-exporter`` with the textfile collector enabled."""
    apt.packages(packages=["prometheus-node-exporter"], update=True, cache_time=3600)
    files.directory(path=textfile_dir, user="root", group="root", mode="0755")
    files.put(
        src=io.StringIO(render_node_exporter_defaults(textfile_dir=textfile_dir)),
        dest="/etc/default/prometheus-node-exporter",
        user="root",
        group="root",
        mode="0644",
    )
    systemd.service(
        service="prometheus-node-exporter",
        running=True,
        enabled=True,
        restarted=True,
    )
