"""GPU/host metric parsers and Prometheus textfile formatter."""

import csv
import io
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from agent.cgroup import ProcessSnapshot
from agent.state import State
from agent.system import CommandRunner, atomic_write_text

_CARD_INDEX_RE = re.compile(r"(\d+)$")
_PID_KEY_RE = re.compile(r"^PID(\d+)$")


@dataclass(frozen=True, slots=True)
class GpuDeviceMetric:
    """Normalized metrics for a single GPU device."""

    index: str
    uuid: str
    name: str
    utilization_ratio: float
    memory_used_bytes: int
    memory_total_bytes: int
    temperature_celsius: float
    power_watts: float


@dataclass(frozen=True, slots=True)
class GpuProcessUsage:
    """GPU VRAM consumption attributed to a single PID."""

    gpu_key: str
    pid: int
    used_memory_bytes: int


def _parse_float(raw: object, *, default: float = 0.0) -> float:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str):
        return default
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("[") or cleaned.upper() in {"N/A", "NA"}:
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def _mib_to_bytes(raw: object) -> int:
    return max(0, int(round(_parse_float(raw) * 1024 * 1024)))


def parse_nvidia_gpus_csv(output: str) -> list[GpuDeviceMetric]:
    """Parse ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits`` output."""
    gpus: list[GpuDeviceMetric] = []
    reader = csv.reader(io.StringIO(output))
    for row in reader:
        fields = [col.strip() for col in row]
        if not fields or all(not col for col in fields):
            continue
        if len(fields) >= 8:
            idx, uuid, name, util, used_mib, total_mib, temp, power = fields[:8]
        elif len(fields) == 7:
            idx, name, util, used_mib, total_mib, temp, power = fields
            uuid = idx
        else:
            continue

        util_pct = max(0.0, min(100.0, _parse_float(util)))
        gpus.append(
            GpuDeviceMetric(
                index=idx,
                uuid=uuid,
                name=name,
                utilization_ratio=round(util_pct / 100.0, 6),
                memory_used_bytes=_mib_to_bytes(used_mib),
                memory_total_bytes=_mib_to_bytes(total_mib),
                temperature_celsius=_parse_float(temp),
                power_watts=_parse_float(power),
            )
        )
    return gpus


def parse_nvidia_compute_apps_csv(output: str) -> list[GpuProcessUsage]:
    """Parse ``nvidia-smi --query-compute-apps=gpu_uuid,pid,used_memory`` CSV."""
    usages: list[GpuProcessUsage] = []
    reader = csv.reader(io.StringIO(output))
    for row in reader:
        fields = [col.strip() for col in row]
        if len(fields) < 3 or not fields[1]:
            continue
        gpu_uuid, pid_raw, used_mib = fields[:3]
        try:
            pid = int(pid_raw)
        except ValueError:
            continue
        usages.append(
            GpuProcessUsage(
                gpu_key=gpu_uuid,
                pid=pid,
                used_memory_bytes=_mib_to_bytes(used_mib),
            )
        )
    return usages


def _extract_amd_value_and_unit(node: object) -> tuple[float, str | None]:
    if isinstance(node, dict):
        mapping = cast(dict[str, object], node)
        val = _parse_float(mapping.get("value"))
        unit_raw = mapping.get("unit")
        unit = unit_raw.strip() if isinstance(unit_raw, str) else None
        return val, unit
    return _parse_float(node), None


def _amd_memory_to_bytes(node: object) -> int:
    val, unit = _extract_amd_value_and_unit(node)
    if val <= 0:
        return 0
    if unit is not None:
        lowered = unit.lower()
        if lowered in {"b", "bytes"}:
            return int(round(val))
        if lowered in {"kb", "kib"}:
            return int(round(val * 1024))
        if lowered in {"mb", "mib"}:
            return int(round(val * 1024 * 1024))
        if lowered in {"gb", "gib"}:
            return int(round(val * 1024 * 1024 * 1024))
    if val < 1_000_000:
        return int(round(val * 1024 * 1024))
    return int(round(val))


def parse_amd_smi_json(
    json_text: str,
) -> tuple[list[GpuDeviceMetric], list[GpuProcessUsage]]:
    """Parse ``amd-smi`` JSON output into normalized GPU metrics and PID usage."""
    stripped = json_text.strip()
    if not stripped:
        return [], []
    try:
        loaded = json.loads(stripped)
    except json.JSONDecodeError:
        return [], []

    items: list[object]
    if isinstance(loaded, list):
        items = list(cast(list[object], loaded))
    elif isinstance(loaded, dict):
        root_dict = cast(dict[str, object], loaded)
        gpu_data = root_dict.get("gpu_data")
        if isinstance(gpu_data, list):
            items = list(cast(list[object], gpu_data))
        else:
            return [], []
    else:
        return [], []

    gpus: list[GpuDeviceMetric] = []
    usages: list[GpuProcessUsage] = []

    for pos, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, object], raw_item)
        gpu_id_val = item.get("gpu", pos)
        idx = str(gpu_id_val)

        name = f"AMD GPU {idx}"
        asic = item.get("asic")
        if isinstance(asic, dict):
            asic_dict = cast(dict[str, object], asic)
            market_name = asic_dict.get("market_name") or asic_dict.get("asic_name")
            if isinstance(market_name, str) and market_name.strip():
                name = market_name.strip()
        elif isinstance(item.get("name"), str) and str(item["name"]).strip():
            name = str(item["name"]).strip()

        util_raw: object = item.get("gfx")
        usage_obj = item.get("usage")
        if util_raw is None and isinstance(usage_obj, dict):
            usage_dict = cast(dict[str, object], usage_obj)
            util_raw = usage_dict.get("gfx_activity", usage_dict.get("gfx"))
        util_val, _ = _extract_amd_value_and_unit(util_raw)
        util_ratio = round(max(0.0, min(100.0, util_val)) / 100.0, 6)

        used_bytes = 0
        total_bytes = 0
        mem_usage = item.get("mem_usage")
        if isinstance(mem_usage, dict):
            mem_dict = cast(dict[str, object], mem_usage)
            used_bytes = _amd_memory_to_bytes(
                mem_dict.get("used_vram", mem_dict.get("total_vram_used", 0))
            )
            total_bytes = _amd_memory_to_bytes(
                mem_dict.get("total_vram", mem_dict.get("vram_total", 0))
            )
        else:
            used_bytes = _amd_memory_to_bytes(item.get("vram_used", 0))
            total_bytes = _amd_memory_to_bytes(item.get("vram_total", 0))

        temp_raw: object = item.get("temp")
        temp_obj = item.get("temperature")
        if temp_raw is None and isinstance(temp_obj, dict):
            temp_dict = cast(dict[str, object], temp_obj)
            temp_raw = temp_dict.get("edge", temp_dict.get("junction", 0))
        temp_c, _ = _extract_amd_value_and_unit(temp_raw)

        power_obj = item.get("power")
        power_raw: object = power_obj
        if isinstance(power_obj, dict):
            power_dict = cast(dict[str, object], power_obj)
            if "socket_power" in power_dict:
                power_raw = power_dict["socket_power"]
            elif "average_socket_power" in power_dict:
                power_raw = power_dict["average_socket_power"]
        power_w, _ = _extract_amd_value_and_unit(power_raw)

        gpus.append(
            GpuDeviceMetric(
                index=idx,
                uuid=idx,
                name=name,
                utilization_ratio=util_ratio,
                memory_used_bytes=used_bytes,
                memory_total_bytes=total_bytes,
                temperature_celsius=temp_c,
                power_watts=power_w,
            )
        )

        proc_list = item.get("process_list", item.get("processes"))
        if isinstance(proc_list, list):
            for raw_proc in cast(list[object], proc_list):
                if not isinstance(raw_proc, dict):
                    continue
                proc = cast(dict[str, object], raw_proc)
                pid_obj = proc.get("pid")
                if isinstance(pid_obj, bool) or not isinstance(pid_obj, int):
                    continue
                proc_mem = proc.get(
                    "mem", proc.get("vram_usage", proc.get("vram_used", 0))
                )
                usages.append(
                    GpuProcessUsage(
                        gpu_key=idx,
                        pid=pid_obj,
                        used_memory_bytes=_amd_memory_to_bytes(proc_mem),
                    )
                )

    return gpus, usages


def parse_rocm_smi_json(
    json_text: str,
) -> tuple[list[GpuDeviceMetric], list[GpuProcessUsage]]:
    """Parse ``rocm-smi --json`` output into normalized GPU metrics and PID usage."""
    stripped = json_text.strip()
    if not stripped:
        return [], []
    try:
        loaded = json.loads(stripped)
    except json.JSONDecodeError:
        return [], []
    if not isinstance(loaded, dict):
        return [], []

    root = cast(dict[str, object], loaded)
    gpus: list[GpuDeviceMetric] = []
    usages: list[GpuProcessUsage] = []

    for key, value in sorted(root.items()):
        if key == "system" and isinstance(value, dict):
            sys_dict = cast(dict[str, object], value)
            for sys_k, sys_v in sys_dict.items():
                pid_match = _PID_KEY_RE.match(sys_k)
                if not pid_match:
                    continue
                pid = int(pid_match.group(1))
                if isinstance(sys_v, dict):
                    pdict = cast(dict[str, object], sys_v)
                    gpu_idx = str(pdict.get("gpu", pdict.get("GPU", "0")))
                    vram = pdict.get("VRAM Used", pdict.get("vram_used", 0))
                    usages.append(
                        GpuProcessUsage(
                            gpu_key=gpu_idx,
                            pid=pid,
                            used_memory_bytes=_amd_memory_to_bytes(vram),
                        )
                    )
            continue

        if not key.startswith("card") or not isinstance(value, dict):
            continue
        card = cast(dict[str, object], value)
        idx_match = _CARD_INDEX_RE.search(key)
        idx = idx_match.group(1) if idx_match else key

        name_raw = (
            card.get("Card Series")
            or card.get("Card series")
            or card.get("Card Model")
            or f"AMD GPU {idx}"
        )
        name = str(name_raw).strip()

        util_pct = _parse_float(card.get("GPU use (%)", 0.0))
        total_b = int(round(_parse_float(card.get("VRAM Total Memory (B)", 0.0))))
        used_b = int(round(_parse_float(card.get("VRAM Total Used Memory (B)", 0.0))))
        temp_c = _parse_float(
            card.get("Temperature (Sensor edge) (C)")
            or card.get("Temperature (Sensor junction) (C)")
            or 0.0
        )
        power_w = _parse_float(
            card.get("Average Graphics Package Power (W)")
            or card.get("Current Socket Graphics Package Power (W)")
            or 0.0
        )
        gpus.append(
            GpuDeviceMetric(
                index=idx,
                uuid=idx,
                name=name,
                utilization_ratio=round(max(0.0, min(100.0, util_pct)) / 100.0, 6),
                memory_used_bytes=max(0, used_b),
                memory_total_bytes=max(0, total_b),
                temperature_celsius=temp_c,
                power_watts=power_w,
            )
        )

    return gpus, usages


def collect_gpu_metrics(
    runner: CommandRunner, gpu_kind: str
) -> tuple[list[GpuDeviceMetric], list[GpuProcessUsage]]:
    """Collect GPU device metrics and per-PID VRAM usage using ``CommandRunner``."""
    if gpu_kind == "nvidia":
        gpu_res = runner.run(
            [
                "nvidia-smi",
                "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ]
        )
        if gpu_res.returncode != 0:
            return [], []
        gpus = parse_nvidia_gpus_csv(gpu_res.stdout)
        apps_res = runner.run(
            [
                "nvidia-smi",
                "--query-compute-apps=gpu_uuid,pid,used_memory",
                "--format=csv,noheader,nounits",
            ]
        )
        usages = (
            parse_nvidia_compute_apps_csv(apps_res.stdout)
            if apps_res.returncode == 0
            else []
        )
        return gpus, usages

    if gpu_kind == "amd":
        amd_res = runner.run(["amd-smi", "metric", "--json"])
        if amd_res.returncode == 0:
            gpus, usages = parse_amd_smi_json(amd_res.stdout)
            if gpus:
                return gpus, usages

        rocm_res = runner.run(
            [
                "rocm-smi",
                "--showuse",
                "--showmeminfo",
                "vram",
                "--showtemp",
                "--showpower",
                "--showpids",
                "--json",
            ]
        )
        if rocm_res.returncode == 0:
            return parse_rocm_smi_json(rocm_res.stdout)
        return [], []

    return [], []


def parse_logged_in_users(loginctl_stdout: str) -> tuple[str, ...]:
    """Parse ``loginctl list-users --no-legend`` into sorted logged-in usernames."""
    users: set[str] = set()
    for line in loginctl_stdout.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        uid_raw, username = parts[0], parts[1]
        try:
            uid = int(uid_raw)
        except ValueError:
            continue
        if uid >= 1000 and username:
            users.add(username)
    return tuple(sorted(users))


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(pairs: Mapping[str, str]) -> str:
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in pairs.items())
    return f"{{{inner}}}"


def _format_number(val: float | int) -> str:
    if isinstance(val, int):
        return str(val)
    if val.is_integer():
        return f"{val:.1f}"
    return f"{val:g}"


def format_metrics(
    *,
    state: State,
    snapshot: ProcessSnapshot,
    logged_in_users: Sequence[str],
    nas_mounted: bool,
    gpus: Sequence[GpuDeviceMetric],
    gpu_usages: Sequence[GpuProcessUsage],
    now: datetime,
    reboot_required_days: int = 0,
) -> str:
    """Format all ``mlgate_*`` Prometheus textfile metrics deterministically."""
    lines: list[str] = []

    def header(name: str, help_text: str) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")

    header("mlgate_holder_info", "Current active machine occupant.")
    if state.holder is not None:
        lines.append(f"mlgate_holder_info{_labels({'user': state.holder.user})} 1")

    header(
        "mlgate_holder_expires_seconds",
        "Unix timestamp when the current occupancy expires.",
    )
    if state.holder is not None:
        lines.append(
            f"mlgate_holder_expires_seconds {int(state.holder.expires.timestamp())}"
        )

    header("mlgate_queue_length", "Number of queued occupancy reservations.")
    lines.append(f"mlgate_queue_length {len(state.queue)}")

    header("mlgate_queue_info", "Queued reservation entries with 1-based position.")
    for idx, entry in enumerate(state.queue, start=1):
        lines.append(
            f"mlgate_queue_info{_labels({'user': entry.user, 'position': str(idx)})} 1"
        )

    header("mlgate_last_holder_info", "Previous machine holder.")
    if state.last_holder is not None:
        lines.append(f"mlgate_last_holder_info{_labels({'user': state.last_holder})} 1")

    header("mlgate_maintenance", "Whether the machine is in maintenance mode.")
    lines.append(f"mlgate_maintenance {1 if state.maintenance else 0}")

    header(
        "mlgate_leftover_info",
        "Non-admin processes or containers still running while machine is idle.",
    )
    for user, kind in sorted(set(snapshot.leftovers)):
        lines.append(f"mlgate_leftover_info{_labels({'user': user, 'kind': kind})} 1")

    header("mlgate_logged_in_info", "Currently logged-in users from loginctl.")
    for user in sorted(set(logged_in_users)):
        lines.append(f"mlgate_logged_in_info{_labels({'user': user})} 1")

    header("mlgate_nas_mounted", "Whether /nas is mounted and healthy.")
    lines.append(f"mlgate_nas_mounted {1 if nas_mounted else 0}")

    header("mlgate_gpu_info", "GPU device index and model name.")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_info{_labels({'gpu': gpu.index, 'name': gpu.name})} 1"
        )

    header("mlgate_gpu_utilization_ratio", "GPU utilization ratio (0..1).")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_utilization_ratio{_labels({'gpu': gpu.index})} {_format_number(gpu.utilization_ratio)}"
        )

    header("mlgate_gpu_memory_used_bytes", "GPU VRAM used in bytes.")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_memory_used_bytes{_labels({'gpu': gpu.index})} {gpu.memory_used_bytes}"
        )

    header("mlgate_gpu_memory_total_bytes", "GPU VRAM total in bytes.")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_memory_total_bytes{_labels({'gpu': gpu.index})} {gpu.memory_total_bytes}"
        )

    header("mlgate_gpu_temperature_celsius", "GPU temperature in Celsius.")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_temperature_celsius{_labels({'gpu': gpu.index})} {_format_number(gpu.temperature_celsius)}"
        )

    header("mlgate_gpu_power_watts", "GPU power draw in watts.")
    for gpu in gpus:
        lines.append(
            f"mlgate_gpu_power_watts{_labels({'gpu': gpu.index})} {_format_number(gpu.power_watts)}"
        )

    uuid_to_index = {gpu.uuid: gpu.index for gpu in gpus}
    index_set = {gpu.index for gpu in gpus}
    user_gpu_bytes: dict[tuple[str, str, str], int] = defaultdict(int)
    for usage in gpu_usages:
        owner = snapshot.pid_owners.get(usage.pid)
        if owner is None:
            continue
        gpu_idx = uuid_to_index.get(usage.gpu_key)
        if gpu_idx is None and usage.gpu_key in index_set:
            gpu_idx = usage.gpu_key
        if gpu_idx is None:
            continue
        owner_user, owner_kind = owner
        user_gpu_bytes[(gpu_idx, owner_user, owner_kind)] += usage.used_memory_bytes

    header(
        "mlgate_gpu_user_memory_bytes",
        "GPU VRAM consumed per user and process/container kind.",
    )
    for (gpu_idx, owner_user, owner_kind), total_bytes in sorted(
        user_gpu_bytes.items()
    ):
        lines.append(
            f"mlgate_gpu_user_memory_bytes{_labels({'gpu': gpu_idx, 'user': owner_user, 'kind': owner_kind})} {total_bytes}"
        )

    header(
        "mlgate_tick_timestamp_seconds",
        "Unix timestamp of the last completed mlgate tick.",
    )
    lines.append(f"mlgate_tick_timestamp_seconds {int(now.timestamp())}")

    header(
        "mlgate_reboot_required_days",
        "Days elapsed since /run/reboot-required was created (0 if absent).",
    )
    lines.append(f"mlgate_reboot_required_days {max(0, reboot_required_days)}")

    return "\n".join(lines) + "\n"


def write_metrics_file(prom_path: Path, metrics_text: str) -> None:
    """Atomically write Prometheus textfile metrics to ``prom_path``."""
    atomic_write_text(prom_path, metrics_text, mode=0o644)
