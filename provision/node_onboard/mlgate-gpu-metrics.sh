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
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

out_path = Path(sys.argv[1])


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


rows: list[tuple[int, str, float, int, int, float, float]] = []

if shutil.which("nvidia-smi"):
    proc = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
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
            rows.append(
                (
                    idx,
                    name,
                    max(0.0, min(1.0, util_pct / 100.0)),
                    max(0, int(round(mem_used_mib * 1024 * 1024))),
                    max(0, int(round(mem_total_mib * 1024 * 1024))),
                    temp_c,
                    power_w,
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
        gpu_list = payload if isinstance(payload, list) else payload.get("gpu_data", [])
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
            rows.append(
                (
                    gpu_idx,
                    name,
                    max(0.0, min(1.0, util_pct / 100.0)),
                    max(0, int(round(used_mb * 1024 * 1024))),
                    max(0, int(round(total_mb * 1024 * 1024))),
                    temp_c,
                    power_w,
                )
            )
elif shutil.which("rocm-smi"):
    proc = subprocess.run(
        ["rocm-smi", "--showuse", "--showmeminfo", "vram", "--showtemp", "--showpower", "--json"],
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
                rows.append(
                    (
                        gpu_idx,
                        name,
                        max(0.0, min(1.0, util_pct / 100.0)),
                        max(0, used_b),
                        max(0, total_b),
                        temp_c,
                        power_w,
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
for idx, _, _, _, _, temp_c, _ in rows:
    lines.append(f'mlgate_gpu_temperature_celsius{{gpu="{idx}"}} {temp_c:.1f}')

lines.extend([
    "# HELP mlgate_gpu_power_watts GPU power draw in Watts.",
    "# TYPE mlgate_gpu_power_watts gauge",
])
for idx, _, _, _, _, _, power_w in rows:
    lines.append(f'mlgate_gpu_power_watts{{gpu="{idx}"}} {power_w:.2f}')

out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF

chmod 0644 "$TMP_FILE"
mv -f "$TMP_FILE" "$OUT_FILE"
