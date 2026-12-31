#!/usr/bin/env bash
set -euo pipefail

# Apply or enforce per-GPU power limits inside a guest VM.
# Usage:
#   /usr/local/sbin/mlgate-gpu-power-limit --apply
#   /usr/local/sbin/mlgate-gpu-power-limit --enforce --json-stdin

MODE="${1:-}"
EXTRA_ARG="${2:-}"

if [[ "$MODE" == "--apply" && -z "$EXTRA_ARG" ]]; then
    :
elif [[ "$MODE" == "--enforce" && "$EXTRA_ARG" == "--json-stdin" ]]; then
    :
else
    echo "Usage: $0 (--apply | --enforce --json-stdin)" >&2
    exit 2
fi

exec 3<&0
python3 - "$MODE" <<'PYEOF'
import csv
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

mode = sys.argv[1]
config_path = Path(
    os.environ.get("MLGATE_POWER_LIMIT_CONFIG", "/etc/mlgate/power-limit.json")
)
TOLERANCE_W = 1.0


def parse_float(raw: str) -> float | None:
    cleaned = raw.strip().split()[0] if raw.strip() else ""
    if not cleaned or cleaned.upper() in {"N/A", "[N/A]", "NONE", "-"}:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def validate_limits(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError("limits must be a JSON object")
    out: dict[str, int] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Invalid GPU type key: {key!r}")
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise ValueError(f"Invalid power limit watts for {key!r}: {val!r}")
        out[key.strip()] = val
    return out


def read_config_limits(path: Path) -> tuple[dict[str, int] | None, bool]:
    """Return ``(limits_or_none, invalid)`` for persisted config file."""
    if not path.is_file():
        return None, True
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            return None, True
        return validate_limits(loaded.get("limits")), False
    except Exception:
        return None, True


def write_config_limits(path: Path, limits: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".power-limit-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"limits": limits}, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def resolve_target_watts(gpu_name: str, limits: dict[str, int]) -> int:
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


def _amd_drm_cards() -> list[Path]:
    """Return DRM card directories belonging to AMD GPUs (vendor 0x1002), sorted numerically."""
    cards: list[tuple[int, Path]] = []
    for raw_dir in glob.glob("/sys/class/drm/card[0-9]*"):
        name = Path(raw_dir).name
        if "-" in name:
            continue
        suffix = name.removeprefix("card")
        if not suffix.isdigit():
            continue
        card_path = Path(raw_dir)
        vendor_file = card_path / "device" / "vendor"
        try:
            vendor = vendor_file.read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if vendor == "0x1002":
            cards.append((int(suffix), card_path))
    cards.sort(key=lambda item: item[0])
    return [card for _, card in cards]


def _amd_sysfs_cap_path(amd_idx: int) -> Path | None:
    amd_cards = _amd_drm_cards()
    if 0 <= amd_idx < len(amd_cards):
        matches = sorted(amd_cards[amd_idx].glob("device/hwmon/hwmon*/power1_cap"))
        if matches:
            return matches[0]
    return None


def _read_amd_sysfs_cap(amd_idx: int) -> float | None:
    cap_path = _amd_sysfs_cap_path(amd_idx)
    if cap_path is None:
        return None
    try:
        uw = int(cap_path.read_text(encoding="utf-8").strip())
        return uw / 1_000_000.0
    except (OSError, ValueError):
        return None


def _write_amd_sysfs_cap(amd_idx: int, watts: int) -> str | None:
    cap_path = _amd_sysfs_cap_path(amd_idx)
    if cap_path is None:
        return f"AMD sysfs power1_cap not found for gpu {amd_idx}"
    try:
        cap_path.write_text(f"{watts * 1_000_000}\n", encoding="utf-8")
        return None
    except OSError as exc:
        return str(exc)


def list_gpus() -> tuple[str, list[tuple[int, str, float | None]]]:
    """Return ``(backend, [(index, name, current_limit_watts), ...])``."""
    if shutil.which("nvidia-smi"):
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,power.limit",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"nvidia-smi query failed ({proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        gpus: list[tuple[int, str, float | None]] = []
        for parts in csv.reader(io.StringIO(proc.stdout)):
            if len(parts) < 3:
                continue
            try:
                idx = int(parts[0].strip())
            except ValueError:
                continue
            name = parts[1].strip() or f"NVIDIA GPU {idx}"
            limit_w = parse_float(parts[2])
            gpus.append((idx, name, limit_w))
        return "nvidia", gpus

    if shutil.which("amd-smi"):
        proc = subprocess.run(
            ["amd-smi", "static", "--power", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"amd-smi query failed ({proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        try:
            payload = json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"amd-smi returned invalid JSON: {exc}") from exc
        if isinstance(payload, list):
            gpu_list = payload
        elif isinstance(payload, dict) and isinstance(payload.get("gpu_data"), list):
            gpu_list = payload["gpu_data"]
        else:
            raise RuntimeError("amd-smi returned unexpected JSON structure")
        gpus = []
        for idx, entry in enumerate(gpu_list):
            if not isinstance(entry, dict):
                continue
            gpu_idx = int(entry.get("gpu", idx))
            asic = entry.get("asic") or {}
            name = str(
                (asic.get("market_name") if isinstance(asic, dict) else None)
                or entry.get("market_name")
                or entry.get("name")
                or f"AMD GPU {gpu_idx}"
            )
            limit_info = entry.get("limit") or {}
            raw_lim = (
                limit_info.get("max_power", {}).get("value")
                if isinstance(limit_info, dict)
                and isinstance(limit_info.get("max_power"), dict)
                else None
            )
            limit_w = (
                float(raw_lim)
                if isinstance(raw_lim, (int, float))
                else _read_amd_sysfs_cap(gpu_idx)
            )
            gpus.append((gpu_idx, name, limit_w))
        return "amd-smi", gpus

    if shutil.which("rocm-smi"):
        proc = subprocess.run(
            ["rocm-smi", "--showmaxpower", "--showproductname", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"rocm-smi query failed ({proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        try:
            payload = json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"rocm-smi returned invalid JSON: {exc}") from exc
        gpus = []
        if isinstance(payload, dict):
            for key, entry in sorted(payload.items()):
                if not key.startswith("card") or not isinstance(entry, dict):
                    continue
                try:
                    gpu_idx = int(key.removeprefix("card"))
                except ValueError:
                    continue
                name = str(
                    entry.get("Card series")
                    or entry.get("Card Series")
                    or f"AMD GPU {gpu_idx}"
                )
                raw_max = entry.get("Max Graphics Package Power (W)")
                limit_w = (
                    parse_float(str(raw_max))
                    if raw_max is not None
                    else _read_amd_sysfs_cap(gpu_idx)
                )
                gpus.append((gpu_idx, name, limit_w))
        return "rocm-smi", gpus

    raise RuntimeError(
        "No supported GPU management tool (nvidia-smi / amd-smi / rocm-smi) found"
    )


def enable_nvidia_persistence() -> None:
    subprocess.run(
        ["nvidia-smi", "-pm", "1"],
        capture_output=True,
        text=True,
        check=False,
    )


def apply_limit(backend: str, gpu_idx: int, watts: int) -> str | None:
    """Apply power limit to one GPU; return error string or ``None`` on success."""
    if backend == "nvidia":
        proc = subprocess.run(
            ["nvidia-smi", "-i", str(gpu_idx), "-pl", str(watts)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return None

    if backend == "amd-smi":
        proc = subprocess.run(
            ["amd-smi", "set", "--gpu", str(gpu_idx), "--power-cap", str(watts)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return None
        sysfs_err = _write_amd_sysfs_cap(gpu_idx, watts)
        if sysfs_err is None:
            return None
        return proc.stderr.strip() or sysfs_err

    if backend == "rocm-smi":
        proc = subprocess.run(
            [
                "rocm-smi",
                "-d",
                str(gpu_idx),
                "--setpoweroverdrive",
                str(watts),
                "--autorespond",
                "YES",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            return None
        sysfs_err = _write_amd_sysfs_cap(gpu_idx, watts)
        if sysfs_err is None:
            return None
        return proc.stderr.strip() or sysfs_err

    return f"Unsupported backend: {backend}"


def apply_limits_parallel(
    backend: str, targets: list[tuple[int, int]]
) -> dict[int, str | None]:
    """Apply power limits across GPUs in parallel when multiple GPUs need updates."""
    if not targets:
        return {}
    if len(targets) == 1:
        gpu_idx, watts = targets[0]
        return {gpu_idx: apply_limit(backend, gpu_idx, watts)}
    max_workers = min(len(targets), 8)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            (gpu_idx, pool.submit(apply_limit, backend, gpu_idx, watts))
            for gpu_idx, watts in targets
        ]
        return {gpu_idx: fut.result() for gpu_idx, fut in futures}


if mode == "--apply":
    if not config_path.is_file():
        sys.exit(0)
    saved_limits, invalid = read_config_limits(config_path)
    if invalid or not saved_limits:
        print(f"Invalid power-limit config: {config_path}", file=sys.stderr)
        sys.exit(1)
    backend, gpus = list_gpus()
    if not gpus:
        print("No GPUs detected to apply power limits", file=sys.stderr)
        sys.exit(1)
    if backend == "nvidia":
        enable_nvidia_persistence()
    to_apply: list[tuple[int, str, int]] = []
    for idx, name, current_w in gpus:
        target = resolve_target_watts(name, saved_limits)
        if current_w is not None and abs(current_w - float(target)) <= TOLERANCE_W:
            continue
        to_apply.append((idx, name, target))
    apply_errors = apply_limits_parallel(
        backend, [(idx, target) for idx, _name, target in to_apply]
    )
    errors: list[str] = []
    for idx, name, _target in to_apply:
        err = apply_errors.get(idx)
        if err is not None:
            errors.append(f"GPU {idx} ({name}): {err}")
    if errors:
        print("; ".join(errors), file=sys.stderr)
        sys.exit(1)
    sys.exit(0)

# --enforce --json-stdin
with os.fdopen(3, "r", encoding="utf-8") as stdin_fh:
    raw_input = stdin_fh.read()
payload = json.loads(raw_input)
if not isinstance(payload, dict):
    raise SystemExit("stdin payload must be a JSON object")
target_limits = validate_limits(payload.get("limits"))
if not target_limits:
    print(json.dumps({"gpus": [], "config_tampered": False}))
    sys.exit(0)

previous_limits, file_invalid = read_config_limits(config_path)
config_tampered = file_invalid or (previous_limits != target_limits)
if config_tampered:
    write_config_limits(config_path, target_limits)

backend, gpus = list_gpus()
if not gpus:
    print("No GPUs detected during power-limit enforcement", file=sys.stderr)
    sys.exit(1)

if backend == "nvidia":
    enable_nvidia_persistence()

planned: list[tuple[int, str, int, float | None, bool]] = []
to_reset: list[tuple[int, int]] = []
for idx, name, current_w in gpus:
    target_w = resolve_target_watts(name, target_limits)
    matches_target = (
        current_w is not None and abs(current_w - float(target_w)) <= TOLERANCE_W
    )
    changed = not matches_target
    if changed:
        to_reset.append((idx, target_w))
    planned.append((idx, name, target_w, current_w, changed))

reset_errors = apply_limits_parallel(backend, to_reset)
pending: list[tuple[int, str, int, float | None, bool, str | None]] = []
any_applied = False
for idx, name, target_w, current_w, changed in planned:
    err_msg = reset_errors.get(idx) if changed else None
    if changed and err_msg is None:
        any_applied = True
    pending.append((idx, name, target_w, current_w, changed, err_msg))

verified_limits: dict[int, float | None] = {}
if any_applied:
    try:
        _, refreshed = list_gpus()
        verified_limits = {idx: lim for idx, _name, lim in refreshed}
    except Exception:
        verified_limits = {}

results: list[dict[str, object]] = []
for idx, name, target_w, current_w, changed, err_msg in pending:
    applied_w = current_w
    reset_ok = True
    error_msg = err_msg
    if changed:
        if err_msg is not None:
            reset_ok = False
        else:
            applied_w = verified_limits.get(idx)
            if (
                applied_w is None
                or abs(applied_w - float(target_w)) > TOLERANCE_W
            ):
                reset_ok = False
                error_msg = (
                    f"verified limit {applied_w}W does not match target {target_w}W"
                )
    results.append(
        {
            "index": idx,
            "name": name,
            "target_watts": target_w,
            "previous_watts": current_w,
            "applied_watts": applied_w,
            "changed": changed,
            "reset_ok": reset_ok,
            "error": error_msg,
        }
    )

print(json.dumps({"gpus": results, "config_tampered": config_tampered}))
PYEOF
