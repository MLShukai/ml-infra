#!/usr/bin/env bash
set -euo pipefail

# Ensure at least one DRM connector reports a headless 1920x1080 virtual display
# via debugfs edid_override + sysfs connector force on NVIDIA/AMD passthrough GPUs.
# Usage:
#   /usr/local/sbin/mlgate-virtual-display

python3 - <<'PYEOF'
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

drm_sysfs = Path(os.environ.get("MLGATE_DRM_SYSFS", "/sys/class/drm"))
dri_debugfs = Path(os.environ.get("MLGATE_DRI_DEBUGFS", "/sys/kernel/debug/dri"))
edid_path = Path(
    os.environ.get("MLGATE_EDID_PATH", "/usr/lib/firmware/edid/mlgate-1920x1080.bin")
)
display_gpu_cfg = Path(
    os.environ.get("MLGATE_DISPLAY_GPU_CONFIG", "/etc/mlgate/display-gpu.json")
)


def build_edid_1920x1080() -> bytes:
    """Build a valid 128-byte EDID 1.3 block with 1920x1080@60Hz preferred timing."""
    edid = bytearray(128)
    edid[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    edid[8:10] = b"\x31\xd8"  # Manufacturer ID: LNX
    edid[16] = 5  # Week
    edid[17] = 22  # Year (2012)
    edid[18] = 1  # EDID version 1.3
    edid[19] = 3
    edid[20] = 0x80  # Digital input
    edid[21] = 52  # 52 cm width
    edid[22] = 29  # 29 cm height
    edid[23] = 120  # Gamma 2.2
    edid[24] = 0x0A  # RGB, preferred timing in DTD1
    edid[25:35] = bytes([0xEE, 0x91, 0xA3, 0x54, 0x4C, 0x99, 0x26, 0x0F, 0x50, 0x54])
    edid[35:38] = bytes([0x21, 0x08, 0x00])  # 640x480, 800x600, 1024x768 @ 60Hz
    standard_timings = [
        (0xD1, 0xC0),  # 1920x1080 16:9 @ 60Hz
        (0xB3, 0x00),  # 1680x1050 16:10 @ 60Hz
        (0xA9, 0xC0),  # 1600x900 16:9 @ 60Hz
        (0x81, 0x80),  # 1280x1024 5:4 @ 60Hz
        (0x81, 0xC0),  # 1280x720 16:9 @ 60Hz
        (0x01, 0x01),
        (0x01, 0x01),
        (0x01, 0x01),
    ]
    for idx, (b0, b1) in enumerate(standard_timings):
        edid[38 + idx * 2] = b0
        edid[38 + idx * 2 + 1] = b1
    # DTD1: 1920x1080 @ 60Hz (148.50 MHz, CEA-861 / VESA standard)
    edid[54:72] = bytes(
        [
            0x02,
            0x3A,
            0x80,
            0x18,
            0x71,
            0x38,
            0x2D,
            0x40,
            0x58,
            0x2C,
            0x45,
            0x00,
            0x08,
            0x22,
            0x21,
            0x00,
            0x00,
            0x1E,
        ]
    )
    # DTD2: Monitor name
    edid[72:90] = b"\x00\x00\x00\xfc\x00MLGate-1080p\n"
    # DTD3: Display range limits (50-120 Hz, 30-140 kHz, 300 MHz max pixel clock)
    edid[90:108] = bytes(
        [
            0x00,
            0x00,
            0x00,
            0xFD,
            0x00,
            50,
            120,
            30,
            140,
            30,
            0x00,
            0x0A,
            0x20,
            0x20,
            0x20,
            0x20,
            0x20,
            0x20,
        ]
    )
    # DTD4: Dummy descriptor
    edid[108:126] = b"\x00\x00\x00\x10\x00" + b"\x00" * 13
    edid[126] = 0
    edid[127] = (256 - (sum(edid[:127]) % 256)) % 256
    return bytes(edid)


def ensure_edid_file() -> bytes:
    if edid_path.is_file() and edid_path.stat().st_size >= 128:
        return edid_path.read_bytes()
    edid_bytes = build_edid_1920x1080()
    edid_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = edid_path.with_suffix(".tmp")
    tmp_path.write_bytes(edid_bytes)
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, edid_path)
    return edid_bytes


def ensure_debugfs() -> None:
    if dri_debugfs.is_dir():
        return
    if str(dri_debugfs) == "/sys/kernel/debug/dri":
        subprocess.run(
            ["mount", "-t", "debugfs", "none", "/sys/kernel/debug"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def connector_priority(name: str) -> tuple[int, str]:
    if name.startswith("DP-"):
        return (0, name)
    if name.startswith("HDMI-A-"):
        return (1, name)
    return (2, name)


def card_pci_address(card_dir: Path) -> str | None:
    dev_link = card_dir / "device"
    if not dev_link.exists():
        return None
    try:
        return os.path.basename(os.path.realpath(dev_link)).lower()
    except OSError:
        return None


def load_target_pci_address() -> str | None:
    if not display_gpu_cfg.is_file():
        return None
    try:
        loaded = json.loads(display_gpu_cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    raw = loaded.get("pci_address")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return None


def card_sort_key(card_dir: Path) -> tuple[int, int]:
    match = re.fullmatch(r"card(\d+)", card_dir.name)
    card_num = int(match.group(1)) if match else 9999
    boot_vga_path = card_dir / "device" / "boot_vga"
    boot_vga = 0
    try:
        if boot_vga_path.read_text(encoding="utf-8").strip() == "1":
            boot_vga = 1
    except OSError:
        pass
    return (0 if boot_vga else 1, card_num)


edid_bytes = ensure_edid_file()
ensure_debugfs()
target_pci = load_target_pci_address()

if not drm_sysfs.is_dir():
    raise SystemExit(f"DRM sysfs directory not found: {drm_sysfs}")

# Wait briefly for DRM card connectors to appear during early boot.
def _list_cards() -> list[Path]:
    found = [
        p
        for p in drm_sysfs.iterdir()
        if p.is_dir() and re.fullmatch(r"card\d+", p.name)
    ]
    found.sort(key=card_sort_key)
    return found


def _has_connectors(card_names: set[str]) -> bool:
    for status_path in drm_sysfs.glob("card*-*/status"):
        card_name = status_path.parent.name.split("-", 1)[0]
        if card_name in card_names:
            return True
    return False


for _ in range(10):
    all_cards = _list_cards()
    if target_pci is not None:
        matched_names = {c.name for c in all_cards if card_pci_address(c) == target_pci}
        if matched_names and _has_connectors(matched_names):
            break
    elif any(drm_sysfs.glob("card*-*/status")):
        break
    time.sleep(0.5)

all_cards = _list_cards()
if target_pci is not None:
    cards = [c for c in all_cards if card_pci_address(c) == target_pci]
    if not cards:
        print(
            f"Failed to enable virtual DRM display: designated display GPU PCI '{target_pci}' not found under {drm_sysfs}",
            file=sys.stderr,
        )
        raise SystemExit(1)
    # Reset any stale forced virtual display on non-target cards (e.g. from first boot
    # before display-gpu.json was written) back to hardware detection.
    target_names = {c.name for c in cards}
    for status_path in sorted(drm_sysfs.glob("card*-*/status")):
        card_name = status_path.parent.name.split("-", 1)[0]
        if card_name in target_names:
            continue
        try:
            if status_path.read_text(encoding="utf-8").strip() in {"connected", "on"}:
                status_path.write_text("detect\n", encoding="utf-8")
        except OSError:
            pass
else:
    cards = all_cards

allowed_card_names = {c.name for c in cards}

for status_path in sorted(drm_sysfs.glob("card*-*/status")):
    conn_dir_name = status_path.parent.name
    card_name = conn_dir_name.split("-", 1)[0]
    if card_name not in allowed_card_names:
        continue
    try:
        if status_path.read_text(encoding="utf-8").strip() == "connected":
            print(f"already_connected:{conn_dir_name}")
            raise SystemExit(0)
    except OSError:
        continue

last_error = "no suitable DRM connector found"
for card_dir in cards:
    card_num = card_dir.name.removeprefix("card")
    prefix = f"{card_dir.name}-"
    connectors: list[tuple[str, Path]] = []
    for entry in drm_sysfs.iterdir():
        if not entry.name.startswith(prefix):
            continue
        status_file = entry / "status"
        if not status_file.exists():
            continue
        connectors.append((entry.name.removeprefix(prefix), status_file))
    connectors.sort(key=lambda item: connector_priority(item[0]))

    for conn_name, status_file in connectors:
        edid_override = dri_debugfs / card_num / conn_name / "edid_override"
        if not edid_override.exists():
            continue
        try:
            edid_override.write_bytes(edid_bytes)
            status_file.write_text("on\n", encoding="utf-8")
            print(f"forced:{card_dir.name}-{conn_name}")
            raise SystemExit(0)
        except OSError as exc:
            last_error = f"{card_dir.name}-{conn_name}: {exc}"

print(f"Failed to enable virtual DRM display: {last_error}", file=sys.stderr)
raise SystemExit(1)
PYEOF
