"""Remote desktop lifecycle (GDM autologin, GNOME Remote Desktop, Sunshine, nftables)."""

import secrets
from dataclasses import dataclass
from pathlib import Path

from agent.state import validate_username
from agent.system import CommandRunner, atomic_write_text

RDP_PORT = 3389
SUNSHINE_PORT = 47990
SUNSHINE_TCP_PORTS = (47984, 47989, 47990, 48010)
SUNSHINE_UDP_PORTS = (47998, 47999, 48000)
GDM_CONF_PATH = Path("/etc/gdm3/custom.conf")

_PASSWORD_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass(frozen=True, slots=True)
class DesktopCredentials:
    """Connection credentials returned when remote desktop is enabled."""

    user: str
    rdp_port: int
    sunshine_port: int
    password: str

    def to_dict(self) -> dict[str, object]:
        return {
            "user": self.user,
            "rdp_port": self.rdp_port,
            "sunshine_port": self.sunshine_port,
            "password": self.password,
        }


def generate_password(length: int = 20) -> str:
    """Generate a cryptographically random per-session remote desktop password."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


def render_gdm_custom_conf(existing: str, *, autologin_user: str | None) -> str:
    """Update the ``[daemon]`` autologin directives in ``/etc/gdm3/custom.conf``."""
    lines = existing.splitlines()
    out: list[str] = []
    in_daemon = False
    daemon_seen = False
    autologin_written = False

    def append_autologin_lines() -> None:
        if autologin_user is not None:
            out.append("AutomaticLoginEnable=True")
            out.append(f"AutomaticLogin={autologin_user}")
        else:
            out.append("AutomaticLoginEnable=False")

    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_daemon and not autologin_written:
                append_autologin_lines()
                autologin_written = True
            in_daemon = stripped.lower() == "[daemon]"
            if in_daemon:
                daemon_seen = True
            out.append(raw_line)
            continue

        if in_daemon and (
            stripped.startswith("AutomaticLoginEnable")
            or stripped.startswith("AutomaticLogin=")
            or stripped.startswith("AutomaticLogin ")
        ):
            continue

        out.append(raw_line)

    if in_daemon and not autologin_written:
        append_autologin_lines()
        autologin_written = True

    if not daemon_seen:
        if out and out[-1] != "":
            out.append("")
        out.append("[daemon]")
        append_autologin_lines()

    return "\n".join(out) + "\n"


def build_nft_rules(*, open_ports: bool) -> str:
    """Render an idempotent ``nft -f -`` ruleset for RDP and Sunshine ports."""
    action = "accept" if open_ports else "drop"
    tcp_ports = ", ".join(str(p) for p in (RDP_PORT, *SUNSHINE_TCP_PORTS))
    udp_range = f"{SUNSHINE_UDP_PORTS[0]}-{SUNSHINE_UDP_PORTS[-1]}"
    return "\n".join(
        [
            "add table inet mlgate",
            "flush table inet mlgate",
            "add chain inet mlgate input { type filter hook input priority 0 ; policy accept ; }",
            f"add rule inet mlgate input tcp dport {{ {tcp_ports} }} {action}",
            f"add rule inet mlgate input udp dport {udp_range} {action}",
            "",
        ]
    )


def _update_gdm_conf(gdm_conf_path: Path, *, autologin_user: str | None) -> None:
    existing = (
        gdm_conf_path.read_text(encoding="utf-8") if gdm_conf_path.is_file() else ""
    )
    rendered = render_gdm_custom_conf(existing, autologin_user=autologin_user)
    atomic_write_text(gdm_conf_path, rendered, mode=0o644)


def enable_desktop(
    runner: CommandRunner,
    user: str,
    *,
    gdm_conf_path: Path = GDM_CONF_PATH,
    password: str | None = None,
) -> DesktopCredentials:
    """Enable GDM autologin, graphical.target, GRD/Sunshine creds, and firewall ports."""
    validate_username(user)
    if runner.lookup_uid(user) is None:
        raise RuntimeError(f"Cannot enable desktop for missing OS user {user!r}")

    effective_password = password if password is not None else generate_password()
    _update_gdm_conf(gdm_conf_path, autologin_user=user)

    runner.run(
        [
            "runuser",
            "-u",
            user,
            "--",
            "grdctl",
            "rdp",
            "set-credentials",
            user,
            effective_password,
        ],
        check=True,
    )
    runner.run(
        ["runuser", "-u", user, "--", "grdctl", "rdp", "enable"],
        check=True,
    )
    runner.run(
        [
            "runuser",
            "-u",
            user,
            "--",
            "sunshine",
            "--creds",
            user,
            effective_password,
        ],
        check=True,
    )
    runner.run(["systemctl", "isolate", "graphical.target"], check=True)
    runner.run(
        ["systemctl", "--machine", f"{user}@.host", "--user", "restart", "sunshine"],
        check=True,
    )
    runner.run(
        ["nft", "-f", "-"],
        input_text=build_nft_rules(open_ports=True),
        check=True,
    )

    return DesktopCredentials(
        user=user,
        rdp_port=RDP_PORT,
        sunshine_port=SUNSHINE_PORT,
        password=effective_password,
    )


def _terminate_graphical_sessions(runner: CommandRunner, user: str) -> None:
    runner.run(
        ["systemctl", "--machine", f"{user}@.host", "--user", "stop", "sunshine"]
    )
    list_res = runner.run(["loginctl", "list-sessions", "--no-legend"])
    if list_res.returncode != 0:
        return
    for line in list_res.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 3:
            continue
        session_id, _, session_user = parts[0], parts[1], parts[2]
        if session_user != user:
            continue
        type_res = runner.run(
            ["loginctl", "show-session", session_id, "-p", "Type", "--value"]
        )
        if type_res.returncode == 0 and type_res.stdout.strip().lower() in {
            "wayland",
            "x11",
            "mir",
        }:
            runner.run(["loginctl", "terminate-session", session_id])


def disable_desktop(
    runner: CommandRunner,
    user: str | None = None,
    *,
    terminate_session: bool = False,
    gdm_conf_path: Path = GDM_CONF_PATH,
) -> None:
    """Close desktop ports, clear GDM autologin, and return to ``multi-user.target``."""
    runner.run(
        ["nft", "-f", "-"],
        input_text=build_nft_rules(open_ports=False),
    )
    if gdm_conf_path.is_file() or gdm_conf_path.parent.is_dir():
        _update_gdm_conf(gdm_conf_path, autologin_user=None)
    if terminate_session and user is not None:
        validate_username(user)
        _terminate_graphical_sessions(runner, user)
    runner.run(["systemctl", "isolate", "multi-user.target"])
