#!/usr/bin/env bash
set -euo pipefail

# Emit per-GPU Prometheus textfile metrics atomically to:
#   /var/lib/prometheus/node-exporter/mlgate_vm.prom

OUT_DIR="/var/lib/prometheus/node-exporter"
OUT_FILE="${OUT_DIR}/mlgate_vm.prom"
mkdir -p "$OUT_DIR"

TMP_FILE="$(mktemp "${OUT_DIR}/.mlgate_vm.prom.XXXXXX")"
cleanup() {
    rm -f "$TMP_FILE"
}
trap cleanup EXIT

python3 - "$TMP_FILE" <<'PYEOF'
import csv
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

out_path = Path(sys.argv[1])
pl_cfg_path = Path(
    os.environ.get("MLGATE_POWER_LIMIT_CONFIG", "/etc/mlgate/power-limit.json")
)


def esc(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def parse_float(raw: str) -> float | None:
    cleaned = raw.strip().split()[0] if raw.strip() else ""
    if not cleaned or cleaned.upper() in {"N/A", "[N/A]", "NONE", "-"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def load_target_limits() -> dict[str, int]:
    if not pl_cfg_path.is_file():
        return {}
    try:
        loaded = json.loads(pl_cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(loaded, dict):
        return {}
    raw_limits = loaded.get("limits")
    if not isinstance(raw_limits, dict):
        return {}
    return {
        str(k): int(v)
        for k, v in raw_limits.items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 1
    }


def resolve_target_watts(gpu_name: str, limits: dict[str, int]) -> int | None:
    if not limits:
        return None
    if len(limits) == 1:
        return next(iter(limits.values()))
    compact_name = re.sub(r"[^a-z0-9]+", "", gpu_name.lower())
    best_watts: int | None = None
    best_score: tuple[int, int, int] = (0, 0, 0)
    for gpu_type, watts in limits.items():
        compact_key = re.sub(r"[^a-z0-9]+", "", gpu_type.lower())
        full_match = len(compact_key) if compact_key and compact_key in compact_name else 0
        tokens = [t for t in re.split(r"[^a-z0-9]+", gpu_type.lower()) if t]
        matched_tokens = sum(1 for t in tokens if t in compact_name)
        matched_chars = sum(len(t) for t in tokens if t in compact_name)
        score = (full_match, matched_tokens, matched_chars)
        if score > best_score:
            best_score = score
            best_watts = watts
    if best_watts is not None and best_score > (0, 0, 0):
        return best_watts
    return min(limits.values())


def amd_drm_cards() -> list[Path]:
    cards: list[tuple[int, Path]] = []
    for raw_dir in glob.glob("/sys/class/drm/card[0-9]*"):
        name = Path(raw_dir).name
        if "-" in name:
            continue
        suffix = name.removeprefix("card")
        if not suffix.isdigit():
            continue
        card_path = Path(raw_dir)
        try:
            vendor = (card_path / "device" / "vendor").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if vendor == "0x1002":
            cards.append((int(suffix), card_path))
    cards.sort(key=lambda item: item[0])
    return [card for _, card in cards]


def read_amd_sysfs_cap(amd_idx: int) -> float | None:
    cards = amd_drm_cards()
    if not (0 <= amd_idx < len(cards)):
        return None
    for match in sorted(cards[amd_idx].glob("device/hwmon/hwmon*/power1_cap")):
        try:
            uw = int(match.read_text(encoding="utf-8").strip())
            return uw / 1_000_000.0
        except (OSError, ValueError):
            continue
    return None


target_limits = load_target_limits()
rows: list[tuple[int, str, float, int, int, float, float, float | None]] = []

if shutil.which("nvidia-smi"):
    proc = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        reader = csv.reader(io.StringIO(proc.stdout))
        for parts in reader:
            if len(parts) < 7:
                continue
            try:
                idx = int(parts[0].strip())
            except ValueError:
                continue
            name = parts[1].strip() or f"NVIDIA GPU {idx}"
            util_pct = parse_float(parts[2]) or 0.0
            mem_used_mib = parse_float(parts[3]) or 0.0
            mem_total_mib = parse_float(parts[4]) or 0.0
            temp_c = parse_float(parts[5]) or 0.0
            power_w = parse_float(parts[6]) or 0.0
            limit_w = parse_float(parts[7]) if len(parts) >= 8 else None
            rows.append(
                (
                    idx,
                    name,
                    max(0.0, min(1.0, util_pct / 100.0)),
                    max(0, int(round(mem_used_mib * 1024 * 1024))),
                    max(0, int(round(mem_total_mib * 1024 * 1024))),
                    temp_c,
                    power_w,
                    limit_w,
                )
            )
elif shutil.which("amd-smi"):
    proc = subprocess.run(
        ["amd-smi", "metric", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = []
        if isinstance(payload, list):
            gpu_list = payload
        elif isinstance(payload, dict) and isinstance(payload.get("gpu_data"), list):
            gpu_list = payload["gpu_data"]
        else:
            gpu_list = []
        for idx, entry in enumerate(gpu_list):
            if not isinstance(entry, dict):
                continue
            gpu_idx = int(entry.get("gpu", idx))
            name = str(entry.get("market_name") or entry.get("name") or f"AMD GPU {gpu_idx}")
            usage = entry.get("usage") or {}
            util_pct = float(usage.get("gfx_activity", {}).get("value", 0.0)) if isinstance(usage, dict) else 0.0
            vram = entry.get("mem_usage") or {}
            used_mb = float(vram.get("used_vram", {}).get("value", 0.0)) if isinstance(vram, dict) else 0.0
            total_mb = float(vram.get("total_vram", {}).get("value", 0.0)) if isinstance(vram, dict) else 0.0
            temp = entry.get("temperature") or {}
            temp_c = float(temp.get("edge", {}).get("value", 0.0)) if isinstance(temp, dict) else 0.0
            power = entry.get("power") or {}
            power_w = float(power.get("socket_power", {}).get("value", 0.0)) if isinstance(power, dict) else 0.0
            limit_w = read_amd_sysfs_cap(gpu_idx)
            rows.append(
                (
                    gpu_idx,
                    name,
                    max(0.0, min(1.0, util_pct / 100.0)),
                    max(0, int(round(used_mb * 1024 * 1024))),
                    max(0, int(round(total_mb * 1024 * 1024))),
                    temp_c,
                    power_w,
                    limit_w,
                )
            )
elif shutil.which("rocm-smi"):
    proc = subprocess.run(
        ["rocm-smi", "--showuse", "--showmeminfo", "vram", "--showtemp", "--showpower", "--showmaxpower", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            for key, entry in sorted(payload.items()):
                if not key.startswith("card") or not isinstance(entry, dict):
                    continue
                try:
                    gpu_idx = int(key.removeprefix("card"))
                except ValueError:
                    continue
                name = str(entry.get("Card series") or f"AMD GPU {gpu_idx}")
                util_pct = parse_float(str(entry.get("GPU use (%)", "0"))) or 0.0
                used_b = int(round(parse_float(str(entry.get("VRAM Total Used Memory (B)", "0"))) or 0.0))
                total_b = int(round(parse_float(str(entry.get("VRAM Total Memory (B)", "0"))) or 0.0))
                temp_c = parse_float(str(entry.get("Temperature (Sensor edge) (C)", "0"))) or 0.0
                power_w = parse_float(str(entry.get("Average Graphics Package Power (W)", "0"))) or 0.0
                raw_max = entry.get("Max Graphics Package Power (W)")
                limit_w = (
                    parse_float(str(raw_max))
                    if raw_max is not None
                    else read_amd_sysfs_cap(gpu_idx)
                )
                rows.append(
                    (
                        gpu_idx,
                        name,
                        max(0.0, min(1.0, util_pct / 100.0)),
                        max(0, used_b),
                        max(0, total_b),
                        temp_c,
                        power_w,
                        limit_w,
                    )
                )

lines = [
    "# HELP mlgate_gpu_info GPU index and model name.",
    "# TYPE mlgate_gpu_info gauge",
]
for idx, name, *_ in rows:
    lines.append(f'mlgate_gpu_info{{gpu="{idx}",name="{esc(name)}"}} 1')

lines.extend([
    "# HELP mlgate_gpu_utilization_ratio GPU compute utilization ratio (0..1).",
    "# TYPE mlgate_gpu_utilization_ratio gauge",
])
for idx, _, util, *_ in rows:
    lines.append(f'mlgate_gpu_utilization_ratio{{gpu="{idx}"}} {util:.4f}')

lines.extend([
    "# HELP mlgate_gpu_memory_used_bytes GPU VRAM used in bytes.",
    "# TYPE mlgate_gpu_memory_used_bytes gauge",
])
for idx, _, _, used_b, *_ in rows:
    lines.append(f'mlgate_gpu_memory_used_bytes{{gpu="{idx}"}} {used_b}')

lines.extend([
    "# HELP mlgate_gpu_memory_total_bytes GPU VRAM total in bytes.",
    "# TYPE mlgate_gpu_memory_total_bytes gauge",
])
for idx, _, _, _, total_b, *_ in rows:
    lines.append(f'mlgate_gpu_memory_total_bytes{{gpu="{idx}"}} {total_b}')

lines.extend([
    "# HELP mlgate_gpu_temperature_celsius GPU temperature in Celsius.",
    "# TYPE mlgate_gpu_temperature_celsius gauge",
])
for idx, _, _, _, _, temp_c, _, _ in rows:
    lines.append(f'mlgate_gpu_temperature_celsius{{gpu="{idx}"}} {temp_c:.1f}')

lines.extend([
    "# HELP mlgate_gpu_power_watts GPU power draw in Watts.",
    "# TYPE mlgate_gpu_power_watts gauge",
])
for idx, _, _, _, _, _, power_w, _ in rows:
    lines.append(f'mlgate_gpu_power_watts{{gpu="{idx}"}} {power_w:.2f}')

lines.extend([
    "# HELP mlgate_gpu_power_limit_watts Current effective GPU power limit in Watts.",
    "# TYPE mlgate_gpu_power_limit_watts gauge",
])
for idx, _, _, _, _, _, _, limit_w in rows:
    if limit_w is not None:
        lines.append(f'mlgate_gpu_power_limit_watts{{gpu="{idx}"}} {limit_w:.2f}')

lines.extend([
    "# HELP mlgate_gpu_power_limit_target_watts Configured target GPU power limit in Watts.",
    "# TYPE mlgate_gpu_power_limit_target_watts gauge",
])
for idx, name, *_ in rows:
    target_w = resolve_target_watts(name, target_limits)
    if target_w is not None:
        lines.append(f'mlgate_gpu_power_limit_target_watts{{gpu="{idx}"}} {target_w}')

out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF

chmod 0644 "$TMP_FILE"
mv -f "$TMP_FILE" "$OUT_FILE"
