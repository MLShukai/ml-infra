#!/usr/bin/env python3
"""Collect hardware and OS inventory from candidate ML machines over SSH.

Usage:
    python3 provision/inventory_probe.py <ip>... > inventory.json
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime

type ProbeRunner = Callable[[str, Sequence[str]], str | None]

_DEFAULT_ADMIN_USER = "gop"
_DEFAULT_SSH_PORT = 22
_DEFAULT_TIMEOUT_S = 10
_NVIDIA_QUERY_FIELDS = "index,name,memory.total,driver_version"
_PCI_GPU_CLASS_RE = re.compile(
    r"^(?P<slot>[0-9a-fA-F:.]+)\s+(?P<class>VGA compatible controller|3D controller|Display controller)\s+\[[0-9a-fA-F]{4}\]:\s+(?P<description>.+)$"
)
_PCI_IDS_RE = re.compile(r"\[(?P<vendor>[0-9a-fA-F]{4}):(?P<device>[0-9a-fA-F]{4})\]")
_MEM_TOTAL_RE = re.compile(r"^MemTotal:\s+(\d+)\s+kB$", re.MULTILINE)
_CPU_MODEL_RE = re.compile(r"^model name\s*:\s*(.+)$", re.MULTILINE)
_LSCPU_MODEL_RE = re.compile(r"^Model name:\s*(.+)$", re.MULTILINE)


def parse_os_release(text: str) -> dict[str, str]:
    """Parse ``/etc/os-release`` key-value pairs into a dictionary."""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        result[key.strip()] = val
    return result


def parse_meminfo_bytes(text: str) -> int | None:
    """Extract total physical RAM in bytes from ``/proc/meminfo`` output."""
    match = _MEM_TOTAL_RE.search(text)
    if match is None:
        return None
    return int(match.group(1)) * 1024


def parse_cpuinfo_model(text: str) -> str | None:
    """Extract the CPU model string from ``lscpu`` or ``/proc/cpuinfo``."""
    lscpu_match = _LSCPU_MODEL_RE.search(text)
    if lscpu_match is not None:
        return lscpu_match.group(1).strip()
    cpuinfo_match = _CPU_MODEL_RE.search(text)
    if cpuinfo_match is not None:
        return cpuinfo_match.group(1).strip()
    return None


def _classify_pci_vendor(vendor_id: str | None, description: str) -> str:
    if vendor_id == "10de" or "nvidia" in description.lower():
        return "nvidia"
    if (
        vendor_id in {"1002", "1022"}
        or "amd" in description.lower()
        or "ati" in description.lower()
    ):
        return "amd"
    if vendor_id == "8086" or "intel" in description.lower():
        return "intel"
    if vendor_id == "1a03" or "aspeed" in description.lower():
        return "aspeed"
    return "unknown"


def parse_lspci_gpus(text: str) -> list[dict[str, str]]:
    """Parse ``lspci -nn`` output into structured PCI GPU / display controller entries."""
    gpus: list[dict[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _PCI_GPU_CLASS_RE.match(line)
        if match is None:
            continue
        description = match.group("description").strip()
        ids = _PCI_IDS_RE.findall(description)
        vendor_id: str | None = None
        device_id: str | None = None
        if ids:
            vendor_id, device_id = ids[-1][0].lower(), ids[-1][1].lower()
        entry: dict[str, str] = {
            "slot": match.group("slot"),
            "class": match.group("class"),
            "vendor": _classify_pci_vendor(vendor_id, description),
            "description": description,
        }
        if vendor_id is not None and device_id is not None:
            entry["pci_id"] = f"{vendor_id}:{device_id}"
        gpus.append(entry)
    return gpus


def parse_nvidia_smi_csv(text: str) -> list[dict[str, object]]:
    """Parse ``nvidia-smi --query-gpu=index,name,memory.total,driver_version --format=csv,noheader,nounits``."""
    devices: list[dict[str, object]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            index = int(parts[0])
            memory_mib = int(float(parts[2]))
        except ValueError:
            continue
        entry: dict[str, object] = {
            "index": index,
            "name": parts[1],
            "memory_total_mib": memory_mib,
        }
        if len(parts) >= 4 and parts[3]:
            entry["driver_version"] = parts[3]
        devices.append(entry)
    return devices


def parse_rocm_smi_json(text: str) -> list[dict[str, object]]:
    """Parse JSON output from ``rocm-smi`` or ``amd-smi``."""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return []

    devices: list[dict[str, object]] = []
    if isinstance(payload, dict) and isinstance(payload.get("gpu_data"), list):
        payload = payload["gpu_data"]

    if isinstance(payload, dict):
        for card_key, card_data in sorted(payload.items()):
            if not isinstance(card_data, dict):
                continue
            idx_match = re.search(r"(\d+)$", str(card_key))
            index = int(idx_match.group(1)) if idx_match else len(devices)
            name = (
                card_data.get("Card Series")
                or card_data.get("Card Model")
                or card_data.get("Market Name")
                or str(card_key)
            )
            vram_raw = (
                card_data.get("VRAM Total Memory (B)")
                or card_data.get("VRAM Total")
                or card_data.get("vram_total_bytes")
            )
            entry: dict[str, object] = {
                "index": index,
                "card": str(card_key),
                "name": str(name),
            }
            if vram_raw is not None:
                try:
                    entry["vram_total_bytes"] = int(vram_raw)
                except (TypeError, ValueError):
                    pass
            devices.append(entry)
    elif isinstance(payload, list):
        for idx, item in enumerate(payload):
            if not isinstance(item, dict):
                continue
            gpu_idx = item.get("gpu", idx)
            raw_asic = item.get("asic")
            asic = raw_asic if isinstance(raw_asic, dict) else {}
            raw_vram = item.get("vram")
            vram = raw_vram if isinstance(raw_vram, dict) else {}
            name = (
                asic.get("market_name")
                or asic.get("asic_name")
                or item.get("market_name")
                or item.get("name")
                or f"amd-gpu-{gpu_idx}"
            )
            entry = {
                "index": int(gpu_idx) if isinstance(gpu_idx, int) else idx,
                "name": str(name),
            }
            vram_size = vram.get("size")
            if isinstance(vram_size, dict) and "value" in vram_size:
                try:
                    entry["vram_total_mb"] = int(vram_size["value"])
                except (TypeError, ValueError):
                    pass
            devices.append(entry)
    return devices


def parse_lsblk_json(text: str) -> list[dict[str, object]]:
    """Parse ``lsblk -J -b -d -o NAME,SIZE,ROTA,TRAN,MODEL,TYPE`` into disk records."""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    blockdevices = payload.get("blockdevices")
    if not isinstance(blockdevices, list):
        return []

    disks: list[dict[str, object]] = []
    for dev in blockdevices:
        if not isinstance(dev, dict):
            continue
        if dev.get("type") != "disk":
            continue
        name = str(dev.get("name", ""))
        tran = str(dev.get("tran") or "")
        rota_val = dev.get("rota")
        is_rotational = (
            bool(rota_val) if isinstance(rota_val, bool | int) else str(rota_val) == "1"
        )
        if tran == "nvme" or name.startswith("nvme"):
            media = "nvme"
        elif is_rotational:
            media = "hdd"
        else:
            media = "ssd"
        size_raw = dev.get("size")
        size_bytes = (
            int(size_raw)
            if isinstance(size_raw, int | float | str) and str(size_raw).isdigit()
            else None
        )
        disks.append(
            {
                "name": name,
                "size_bytes": size_bytes,
                "media": media,
                "transport": tran or None,
                "model": (str(dev["model"]).strip() if dev.get("model") else None),
            }
        )
    return disks


def parse_nic_speeds(
    ip_link_json: str,
    sysfs_speeds: Mapping[str, str],
) -> list[dict[str, object]]:
    """Combine ``ip -j link`` output with ``/sys/class/net/<iface>/speed`` readings."""
    stripped = ip_link_json.strip()
    if not stripped:
        return []
    try:
        links = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    if not isinstance(links, list):
        return []

    nics: list[dict[str, object]] = []
    for link in links:
        if not isinstance(link, dict):
            continue
        ifname = str(link.get("ifname") or "")
        if not ifname or ifname == "lo" or link.get("link_type") == "loopback":
            continue
        if ifname.startswith(("docker", "br-", "veth", "tailscale", "virbr")):
            continue
        raw_speed = sysfs_speeds.get(ifname, "").strip()
        speed_mbps: int | None = None
        if raw_speed:
            try:
                parsed = int(raw_speed)
                if parsed > 0:
                    speed_mbps = parsed
            except ValueError:
                pass
        nics.append(
            {
                "name": ifname,
                "state": str(link.get("operstate") or "UNKNOWN"),
                "mac": link.get("address"),
                "speed_mbps": speed_mbps,
            }
        )
    return nics


def _parse_sysfs_speed_dump(text: str) -> dict[str, str]:
    speeds: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, val = line.split(":", 1)
        speeds[iface.strip()] = val.strip()
    return speeds


def assemble_inventory(
    ip: str,
    probe_outputs: Mapping[str, str | None],
) -> dict[str, object]:
    """Assemble a normalized machine inventory dictionary from raw probe command outputs."""
    os_info = parse_os_release(probe_outputs.get("os_release") or "")
    cores_raw = (probe_outputs.get("cores") or "").strip()
    cores = int(cores_raw) if cores_raw.isdigit() else None
    ram_bytes = parse_meminfo_bytes(probe_outputs.get("meminfo") or "")
    pci_gpus = parse_lspci_gpus(probe_outputs.get("lspci") or "")
    nvidia_gpus = parse_nvidia_smi_csv(probe_outputs.get("nvidia_smi") or "")
    rocm_gpus = parse_rocm_smi_json(probe_outputs.get("rocm_smi") or "")
    disks = parse_lsblk_json(probe_outputs.get("lsblk") or "")
    sysfs_speeds = _parse_sysfs_speed_dump(probe_outputs.get("nic_speeds") or "")
    nics = parse_nic_speeds(probe_outputs.get("ip_link") or "", sysfs_speeds)

    inferred_gpu = "none"
    inferred_gpu_count = 0
    if nvidia_gpus:
        inferred_gpu = "nvidia"
        inferred_gpu_count = len(nvidia_gpus)
    elif rocm_gpus:
        inferred_gpu = "amd"
        inferred_gpu_count = len(rocm_gpus)
    else:
        nv_pci = [g for g in pci_gpus if g.get("vendor") == "nvidia"]
        amd_pci = [g for g in pci_gpus if g.get("vendor") == "amd"]
        if nv_pci:
            inferred_gpu = "nvidia"
            inferred_gpu_count = len(nv_pci)
        elif amd_pci:
            inferred_gpu = "amd"
            inferred_gpu_count = len(amd_pci)

    return {
        "ip": ip,
        "hostname": (probe_outputs.get("hostname") or "").strip() or None,
        "os": {
            "id": os_info.get("ID"),
            "version_id": os_info.get("VERSION_ID"),
            "pretty_name": os_info.get("PRETTY_NAME"),
        },
        "kernel": (probe_outputs.get("kernel") or "").strip() or None,
        "cpu": parse_cpuinfo_model(probe_outputs.get("cpu") or ""),
        "cores": cores,
        "ram_bytes": ram_bytes,
        "ram_gib": round(ram_bytes / (1024**3), 2) if ram_bytes is not None else None,
        "pci_gpus": pci_gpus,
        "nvidia_smi": nvidia_gpus or None,
        "rocm_smi": rocm_gpus or None,
        "inferred_gpu": inferred_gpu,
        "inferred_gpus": inferred_gpu_count,
        "disks": disks,
        "nics": nics,
    }


def _make_ssh_runner(
    *,
    admin_user: str,
    port: int,
    ssh_key: str | None,
    timeout: int,
) -> ProbeRunner:
    def _run(ip: str, remote_argv: Sequence[str]) -> str | None:
        cmd: list[str] = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={timeout}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-p",
            str(port),
        ]
        if ssh_key:
            cmd.extend(["-i", ssh_key])
        cmd.append(f"{admin_user}@{ip}")
        cmd.extend(remote_argv)
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 5,
            check=False,
        )
        if completed.returncode != 0:
            return None
        return completed.stdout

    return _run


def probe_host(
    ip: str,
    *,
    admin_user: str = _DEFAULT_ADMIN_USER,
    port: int = _DEFAULT_SSH_PORT,
    ssh_key: str | None = None,
    timeout: int = _DEFAULT_TIMEOUT_S,
    runner: ProbeRunner | None = None,
) -> dict[str, object]:
    """Collect hardware/OS inventory from a single host over SSH (or injected runner)."""
    run = runner or _make_ssh_runner(
        admin_user=admin_user,
        port=port,
        ssh_key=ssh_key,
        timeout=timeout,
    )

    nic_speed_script = (
        "for p in /sys/class/net/*; do "
        'n=${p##*/}; [ -f "$p/speed" ] && printf "%s:%s\\n" "$n" "$(cat "$p/speed" 2>/dev/null || true)"; '
        "done"
    )
    rocm_script = (
        "if command -v amd-smi >/dev/null 2>&1; then amd-smi static --json; "
        "elif command -v rocm-smi >/dev/null 2>&1; then rocm-smi --showproductname --showmeminfo vram --json; "
        "fi"
    )

    outputs: dict[str, str | None] = {
        "hostname": run(ip, ["hostname", "-f"]) or run(ip, ["hostname"]),
        "os_release": run(ip, ["cat", "/etc/os-release"]),
        "kernel": run(ip, ["uname", "-r"]),
        "cpu": run(ip, ["lscpu"]) or run(ip, ["cat", "/proc/cpuinfo"]),
        "cores": run(ip, ["nproc"]),
        "meminfo": run(ip, ["cat", "/proc/meminfo"]),
        "lspci": run(ip, ["lspci", "-nn"]),
        "nvidia_smi": run(
            ip,
            [
                "nvidia-smi",
                f"--query-gpu={_NVIDIA_QUERY_FIELDS}",
                "--format=csv,noheader,nounits",
            ],
        ),
        "rocm_smi": run(ip, ["sh", "-c", rocm_script]),
        "lsblk": run(
            ip, ["lsblk", "-J", "-b", "-d", "-o", "NAME,SIZE,ROTA,TRAN,MODEL,TYPE"]
        ),
        "ip_link": run(ip, ["ip", "-j", "link"]),
        "nic_speeds": run(ip, ["sh", "-c", nic_speed_script]),
    }
    return assemble_inventory(ip, outputs)


def probe_hosts(
    ips: Sequence[str],
    *,
    admin_user: str = _DEFAULT_ADMIN_USER,
    port: int = _DEFAULT_SSH_PORT,
    ssh_key: str | None = None,
    timeout: int = _DEFAULT_TIMEOUT_S,
    runner: ProbeRunner | None = None,
) -> dict[str, object]:
    """Collect inventory across multiple hosts and return a structured payload."""
    hosts: dict[str, object] = {}
    for target in ips:
        hosts[target] = probe_host(
            target,
            admin_user=admin_user,
            port=port,
            ssh_key=ssh_key,
            timeout=timeout,
            runner=runner,
        )
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "admin_user": admin_user,
        "hosts": hosts,
    }


def _validate_target(value: str) -> str:
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        if re.fullmatch(r"[A-Za-z0-9._-]+", value):
            return value
    raise argparse.ArgumentTypeError(f"Invalid target host or IP: {value!r}")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint emitting JSON hardware inventory to stdout."""
    parser = argparse.ArgumentParser(
        prog="inventory_probe.py",
        description="Collect hardware and OS inventory from ML machines over SSH.",
    )
    parser.add_argument(
        "targets",
        nargs="+",
        type=_validate_target,
        help="Target machine IP addresses or hostnames",
    )
    parser.add_argument(
        "--admin-user",
        default=_DEFAULT_ADMIN_USER,
        help=f"Admin SSH username (default: {_DEFAULT_ADMIN_USER})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_SSH_PORT,
        help=f"SSH port (default: {_DEFAULT_SSH_PORT})",
    )
    parser.add_argument(
        "--ssh-key",
        default=None,
        help="Path to SSH private key",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=_DEFAULT_TIMEOUT_S,
        help=f"SSH connect timeout in seconds (default: {_DEFAULT_TIMEOUT_S})",
    )
    args = parser.parse_args(argv)
    payload = probe_hosts(
        args.targets,
        admin_user=args.admin_user,
        port=args.port,
        ssh_key=args.ssh_key,
        timeout=args.timeout,
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
