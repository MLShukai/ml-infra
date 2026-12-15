"""mlgate agent, service user, sudoers, systemd timers, and sshd drop-in deploy."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from pyinfra.api.deploy import deploy
from pyinfra.operations import files, server, systemd

from mlgate_core.types import StorageVolumeDef

from ._common import DEFAULT_AGENT_DIR, template_path
from .storage import render_storage_json

# Pinned below the 20000..59999 user UID range so NFSv3 sec=sys checks match across machines.
MLUSERS_GID = 19999
_MLGATE_HOME = "/var/lib/mlgate-ssh"


def initial_state_json() -> str:
    """Return the initial idle ``/etc/mlgate/state.json`` payload."""
    return (
        json.dumps(
            {
                "version": 1,
                "holder": None,
                "queue": [],
                "last_holder": None,
                "maintenance": False,
            },
            indent=2,
        )
        + "\n"
    )


def build_forced_command_line(ssh_public_key: str) -> str:
    """Wrap an SSH public key in a restricted forced-command authorized_keys entry."""
    cleaned = ssh_public_key.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError("ssh_public_key must be a single non-empty public key line")
    return (
        'command="/usr/local/sbin/mlgate-ssh-dispatch",'
        "no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty "
        f"{cleaned}\n"
    )


def render_mlgate_wrapper() -> str:
    """Return the ``/usr/local/sbin/mlgate`` executable Python wrapper script."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Wrapper invoking agent.cli.main from /usr/local/lib/mlgate."""\n\n'
        "import sys\n\n"
        'if "/usr/local/lib/mlgate" not in sys.path:\n'
        '    sys.path.insert(0, "/usr/local/lib/mlgate")\n\n'
        "from agent.cli import main\n\n"
        'if __name__ == "__main__":\n'
        "    sys.exit(main())\n"
    )


def render_mlgate_keys_wrapper() -> str:
    """Return the ``/usr/local/sbin/mlgate-keys`` executable Python wrapper script."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Wrapper invoking agent.keys.main from /usr/local/lib/mlgate."""\n\n'
        "import sys\n\n"
        'if "/usr/local/lib/mlgate" not in sys.path:\n'
        '    sys.path.insert(0, "/usr/local/lib/mlgate")\n\n'
        "from agent.keys import main\n\n"
        'if __name__ == "__main__":\n'
        "    sys.exit(main())\n"
    )


def render_ssh_dispatch_wrapper() -> str:
    """Return the forced-command SSH dispatcher invoking ``sudo -n /usr/local/sbin/mlgate``."""
    return (
        "#!/usr/bin/env python3\n"
        '"""Forced-command dispatcher for the mlgate SSH service account."""\n\n'
        "import os\n"
        "import shlex\n"
        "import sys\n\n"
        "def main() -> int:\n"
        '    raw = os.environ.get("SSH_ORIGINAL_COMMAND", "").strip()\n'
        "    if not raw:\n"
        '        sys.stderr.write("Missing SSH_ORIGINAL_COMMAND\\n")\n'
        "        return 2\n"
        "    try:\n"
        "        tokens = shlex.split(raw)\n"
        "    except ValueError as exc:\n"
        '        sys.stderr.write(f"Invalid command syntax: {exc}\\n")\n'
        "        return 2\n"
        '    if tokens and tokens[0] == "sudo":\n'
        "        tokens = tokens[1:]\n"
        '    if tokens and tokens[0] in {"/usr/local/sbin/mlgate", "mlgate"}:\n'
        "        tokens = tokens[1:]\n"
        "    if not tokens:\n"
        '        sys.stderr.write("Missing mlgate subcommand\\n")\n'
        "        return 2\n"
        '    os.execvp("sudo", ["sudo", "-n", "/usr/local/sbin/mlgate", *tokens])\n'
        "    return 1\n\n"
        'if __name__ == "__main__":\n'
        "    sys.exit(main())\n"
    )


@deploy("Deploy mlgate agent, users, sudoers, systemd units, and sshd drop-in")
def deploy_mlgate(
    *,
    ssh_public_key: str = "",
    admins: Sequence[str] = (),
    config_payload: Mapping[str, object] | None = None,
    storage_volumes: Sequence[StorageVolumeDef] | None = None,
    include_nas_links: bool = False,
    nas_mount_point: str = "/nas",
    agent_src_dir: Path | None = None,
) -> None:
    """Deploy the machine-side ``mlgate`` agent, service account, and SSH access rules."""
    agent_dir = DEFAULT_AGENT_DIR if agent_src_dir is None else agent_src_dir

    server.group(group="mlusers", gid=MLUSERS_GID, present=True)
    server.user(
        user="mlgate",
        present=True,
        system=True,
        shell="/bin/bash",
        home=_MLGATE_HOME,
        create_home=True,
        password_lock=True,
    )

    if ssh_public_key.strip():
        files.directory(
            path=f"{_MLGATE_HOME}/.ssh",
            user="mlgate",
            group="mlgate",
            mode="0700",
        )
        files.put(
            src=io.StringIO(build_forced_command_line(ssh_public_key)),
            dest=f"{_MLGATE_HOME}/.ssh/authorized_keys",
            user="mlgate",
            group="mlgate",
            mode="0600",
        )

    files.directory(path="/etc/sudoers.d", user="root", group="root", mode="0750")
    files.put(
        src=template_path("sudoers-mlgate"),
        dest="/etc/sudoers.d/mlgate",
        user="root",
        group="root",
        mode="0440",
    )
    files.put(
        src=template_path("sudoers-mlusers"),
        dest="/etc/sudoers.d/mlusers",
        user="root",
        group="root",
        mode="0440",
    )
    server.shell(
        commands=[
            "visudo -cf /etc/sudoers.d/mlgate",
            "visudo -cf /etc/sudoers.d/mlusers",
        ]
    )

    for directory in (
        "/usr/local/lib/mlgate",
        "/usr/local/lib/mlgate/agent",
        "/usr/local/sbin",
        "/etc/mlgate",
        "/etc/mlgate/keys",
        "/var/lib/mlgate",
        "/var/lib/prometheus/node-exporter",
    ):
        files.directory(path=directory, user="root", group="root", mode="0755")

    files.sync(
        src=str(agent_dir),
        dest="/usr/local/lib/mlgate/agent",
        user="root",
        group="root",
        mode="0644",
        dir_mode="0755",
        delete=True,
        exclude=["__pycache__", "*.pyc"],
    )

    files.put(
        src=io.StringIO(render_mlgate_wrapper()),
        dest="/usr/local/sbin/mlgate",
        user="root",
        group="root",
        mode="0755",
    )
    files.put(
        src=io.StringIO(render_mlgate_keys_wrapper()),
        dest="/usr/local/sbin/mlgate-keys",
        user="root",
        group="root",
        mode="0755",
    )
    files.put(
        src=io.StringIO(render_ssh_dispatch_wrapper()),
        dest="/usr/local/sbin/mlgate-ssh-dispatch",
        user="root",
        group="root",
        mode="0755",
    )

    state_literal = initial_state_json().replace("'", "'\"'\"'")
    server.shell(
        commands=[
            "if [ ! -f /etc/mlgate/state.json ]; then "
            f"printf '%s' '{state_literal}' > /etc/mlgate/state.json && "
            "chmod 0644 /etc/mlgate/state.json; fi",
            "if [ ! -f /etc/mlgate/banner ]; then "
            "printf 'Status: IDLE (request access via Discord /request)\\n' > /etc/mlgate/banner && "
            "chmod 0644 /etc/mlgate/banner; fi",
        ]
    )

    if admins:
        admins_content = (
            "\n".join(sorted({a.strip() for a in admins if a.strip()})) + "\n"
        )
        files.put(
            src=io.StringIO(admins_content),
            dest="/etc/mlgate/admins",
            user="root",
            group="root",
            mode="0644",
        )
    else:
        server.shell(
            commands=[
                "if [ ! -f /etc/mlgate/admins ]; then "
                "touch /etc/mlgate/admins && chmod 0644 /etc/mlgate/admins; fi"
            ]
        )

    if config_payload is not None:
        files.put(
            src=io.StringIO(json.dumps(dict(config_payload), indent=2) + "\n"),
            dest="/etc/mlgate/config.json",
            user="root",
            group="root",
            mode="0644",
        )

    if storage_volumes is not None:
        files.put(
            src=io.StringIO(
                render_storage_json(
                    storage_volumes,
                    include_nas_links=include_nas_links,
                    nas_mount_point=nas_mount_point,
                )
            ),
            dest="/etc/mlgate/storage.json",
            user="root",
            group="root",
            mode="0644",
        )

    for unit_name in (
        "mlgate-tick.service",
        "mlgate-tick.timer",
        "mlgate-boot.service",
    ):
        files.put(
            src=template_path(unit_name),
            dest=f"/etc/systemd/system/{unit_name}",
            user="root",
            group="root",
            mode="0644",
        )

    systemd.daemon_reload()
    systemd.service(service="mlgate-tick.timer", running=True, enabled=True)
    systemd.service(service="mlgate-boot.service", running=False, enabled=True)

    files.directory(
        path="/etc/ssh/sshd_config.d", user="root", group="root", mode="0755"
    )
    server.shell(
        commands=[
            "if [ -f /etc/ssh/sshd_config.d/50-mlgate.conf ]; then "
            "cp -a /etc/ssh/sshd_config.d/50-mlgate.conf /etc/ssh/sshd_config.d/50-mlgate.conf.bak; fi"
        ]
    )
    files.put(
        src=template_path("50-mlgate.conf"),
        dest="/etc/ssh/sshd_config.d/50-mlgate.conf",
        user="root",
        group="root",
        mode="0644",
    )
    server.shell(
        commands=[
            "if ! sshd -t; then "
            "if [ -f /etc/ssh/sshd_config.d/50-mlgate.conf.bak ]; then "
            "mv -f /etc/ssh/sshd_config.d/50-mlgate.conf.bak /etc/ssh/sshd_config.d/50-mlgate.conf; "
            "else rm -f /etc/ssh/sshd_config.d/50-mlgate.conf; fi; "
            "exit 1; fi; "
            "rm -f /etc/ssh/sshd_config.d/50-mlgate.conf.bak; "
            "systemctl reload ssh || systemctl reload sshd"
        ]
    )
