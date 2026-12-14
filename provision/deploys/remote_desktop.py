"""Remote desktop stack deploy (GDM3, minimal GNOME, Sunshine, Steam, EDID, nftables)."""

from __future__ import annotations

import io
import struct

from pyinfra.api.deploy import deploy
from pyinfra.operations import apt, files, server, systemd

from ._common import template_path

DEFAULT_SUNSHINE_DEB_URL = "https://github.com/LizardByte/Sunshine/releases/latest/download/sunshine-debian-bookworm-amd64.deb"


def select_32bit_gl_package(display: str = "nvidia") -> str:
    """Return the 32-bit GL library package required by Steam for the configured display GPU."""
    return "nvidia-driver-libs:i386" if display == "nvidia" else "libgl1-mesa-dri:i386"


def steam_debconf_preseed() -> str:
    """Return ``debconf-set-selections`` input accepting the Steam EULA non-interactively."""
    return "steam steam/question select I AGREE\nsteam steam/license note \n"


def generate_1080p_edid() -> bytes:
    """Generate a valid 128-byte VESA EDID 1.3 block for a virtual 1920x1080@60Hz display."""
    edid = bytearray(128)
    # Fixed EDID 1.x header
    edid[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    # Manufacturer "MLG" ((13<<10)|(12<<5)|7 = 0x3587)
    struct.pack_into(">H", edid, 8, 0x3587)
    # Product code 0x0001, serial 1, week 1, year 2026 (1990 + 36)
    struct.pack_into("<HI", edid, 10, 0x0001, 1)
    edid[16] = 1
    edid[17] = 36
    # EDID version 1.3
    edid[18] = 1
    edid[19] = 3
    # Digital input, 52cm x 29cm, gamma 2.2, RGB color + preferred timing mode
    edid[20:25] = bytes((0x80, 0x34, 0x1D, 0x78, 0x0A))
    # Standard sRGB chromaticity coordinates
    edid[25:35] = bytes((0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54))
    # Established timings
    edid[35:38] = bytes((0x21, 0x08, 0x00))
    # Standard timing #1: 1920x1080 @ 60Hz (16:9) -> (1920/8-31=209=0xD1, 0xC0)
    edid[38:40] = bytes((0xD1, 0xC0))
    for offset in range(40, 54, 2):
        edid[offset : offset + 2] = bytes((0x01, 0x01))
    # Detailed Timing Descriptor #1: 1920x1080@60Hz, 148.5 MHz pixel clock
    edid[54:72] = bytes(
        (
            0x02,
            0x3A,  # 14850 * 10kHz
            0x80,  # H active low (1920 = 0x780)
            0x18,  # H blank low (280 = 0x118)
            0x71,  # H active/blank high nibbles (7, 1)
            0x38,  # V active low (1080 = 0x438)
            0x2D,  # V blank low (45 = 0x02D)
            0x40,  # V active/blank high nibbles (4, 0)
            0x58,  # H sync offset low (88)
            0x2C,  # H sync pulse width low (44)
            0x45,  # V sync offset (4) & pulse width (5)
            0x00,  # high bits
            0x09,  # H image size low (521mm)
            0x25,  # V image size low (293mm)
            0x21,  # image size high nibbles
            0x00,  # borders
            0x00,
            0x1E,  # non-interlaced, digital separate sync (+H, +V)
        )
    )
    # Descriptor #2: Monitor Name "mlgate-1080p"
    edid[72:77] = bytes((0x00, 0x00, 0x00, 0xFC, 0x00))
    name_bytes = b"mlgate-1080p\n"
    edid[77 : 77 + len(name_bytes)] = name_bytes
    # Descriptors #3 and #4: dummy descriptors
    edid[90:95] = bytes((0x00, 0x00, 0x00, 0x10, 0x00))
    edid[108:113] = bytes((0x00, 0x00, 0x00, 0x10, 0x00))
    edid[126] = 0
    edid[127] = (256 - (sum(edid[:127]) % 256)) % 256
    return bytes(edid)


@deploy(
    "Configure remote desktop (GDM3, minimal GNOME, Sunshine, Steam, EDID, nftables)"
)
def deploy_remote_desktop(
    *,
    display: str = "nvidia",
    sunshine_deb_url: str | None = None,
) -> None:
    """Install and configure the remote desktop stack while keeping GUI off by default."""
    apt.packages(
        packages=[
            "gdm3",
            "gnome-session",
            "gnome-shell",
            "nautilus",
            "gnome-terminal",
            "gnome-remote-desktop",
            "libcap2-bin",
            "nftables",
            "debconf-utils",
        ],
        update=True,
        cache_time=3600,
    )

    deb_url = sunshine_deb_url or DEFAULT_SUNSHINE_DEB_URL
    server.shell(
        commands=[
            "if ! dpkg -s sunshine >/dev/null 2>&1; then "
            f"curl -fsSL {deb_url} -o /tmp/sunshine.deb && "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y /tmp/sunshine.deb && "
            "rm -f /tmp/sunshine.deb; fi",
            "SUNSHINE_BIN=$(command -v sunshine || true); "
            'if [ -n "$SUNSHINE_BIN" ]; then setcap cap_sys_admin+ep "$SUNSHINE_BIN"; fi',
        ]
    )

    files.directory(path="/etc/modules-load.d", user="root", group="root", mode="0755")
    files.put(
        src=io.StringIO("v4l2loopback\n"),
        dest="/etc/modules-load.d/v4l2loopback.conf",
        user="root",
        group="root",
        mode="0644",
    )
    files.directory(path="/etc/modprobe.d", user="root", group="root", mode="0755")
    files.put(
        src=io.StringIO(
            'options v4l2loopback exclusive_caps=1 card_label="OBS Virtual Camera"\n'
        ),
        dest="/etc/modprobe.d/v4l2loopback.conf",
        user="root",
        group="root",
        mode="0644",
    )

    # Enable contrib + i386 for Steam and 32-bit GL libraries.
    preseed = steam_debconf_preseed().replace("'", "'\"'\"'")
    server.shell(
        commands=[
            "if [ -f /etc/apt/sources.list.d/debian.sources ]; then "
            "sed -i '/^Components:/ { /contrib/! s/$/ contrib/ }' /etc/apt/sources.list.d/debian.sources; "
            "elif [ -f /etc/apt/sources.list ]; then "
            "sed -i -E '/^deb(-src)? / { /contrib/! s/$/ contrib/ }' /etc/apt/sources.list; fi",
            "dpkg --add-architecture i386",
            f"printf '%s' '{preseed}' | debconf-set-selections",
        ]
    )
    apt.update(cache_time=0)
    apt.packages(
        packages=["steam-installer", select_32bit_gl_package(display)],
        update=False,
    )

    # Install virtual monitor EDID and kernel command-line parameter for headless NVIDIA display.
    files.directory(path="/lib/firmware/edid", user="root", group="root", mode="0755")
    files.put(
        src=io.BytesIO(generate_1080p_edid()),
        dest="/lib/firmware/edid/mlgate-1080p.bin",
        user="root",
        group="root",
        mode="0644",
    )
    if display == "nvidia":
        files.directory(
            path="/etc/default/grub.d", user="root", group="root", mode="0755"
        )
        files.put(
            src=io.StringIO(
                'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT '
                'drm.edid_firmware=edid/mlgate-1080p.bin"\n'
            ),
            dest="/etc/default/grub.d/50-mlgate-edid.cfg",
            user="root",
            group="root",
            mode="0644",
        )
        server.shell(
            commands=["if command -v update-grub >/dev/null 2>&1; then update-grub; fi"]
        )

    server.shell(commands=["systemctl set-default multi-user.target"])

    files.directory(path="/etc/nftables.d", user="root", group="root", mode="0755")
    files.put(
        src=template_path("mlgate-nftables.conf"),
        dest="/etc/nftables.d/mlgate.conf",
        user="root",
        group="root",
        mode="0644",
    )
    files.line(
        path="/etc/nftables.conf",
        line='include "/etc/nftables.d/*.conf"',
    )
    server.shell(commands=["nft -f /etc/nftables.d/mlgate.conf"])
    systemd.service(service="nftables", running=True, enabled=True)
