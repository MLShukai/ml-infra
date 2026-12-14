"""Prometheus HTTP API client implementing ``mlgate_core.ports.MetricsClient``."""

import asyncio
import json
import os
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import httpx

from mlgate_core.ports import Clock
from mlgate_core.types import (
    AlertRuleFile,
    ClusterSnapshot,
    GpuMetric,
    Machine,
    MachineMetrics,
)

type PromSample = tuple[dict[str, str], float]
type PromRangeSeries = tuple[dict[str, str], list[tuple[float, float]]]

_FS_FILTER = 'mountpoint=~"/|/home",fstype!~"tmpfs|overlay"'
_QUERY_SPECS: tuple[tuple[str, str], ...] = (
    ("up", 'up{job="node"}'),
    ("tick", "mlgate_tick_timestamp_seconds"),
    ("holder", "mlgate_holder_info"),
    ("holder_expires", "mlgate_holder_expires_seconds"),
    ("queue", "mlgate_queue_info"),
    ("last_holder", "mlgate_last_holder_info"),
    ("maintenance", "mlgate_maintenance"),
    ("leftover", "mlgate_leftover_info"),
    ("logged_in", "mlgate_logged_in_info"),
    ("nas_mounted", "mlgate_nas_mounted"),
    ("gpu_info", "mlgate_gpu_info"),
    ("gpu_util", "mlgate_gpu_utilization_ratio"),
    ("gpu_mem_used", "mlgate_gpu_memory_used_bytes"),
    ("gpu_mem_total", "mlgate_gpu_memory_total_bytes"),
    ("gpu_temp", "mlgate_gpu_temperature_celsius"),
    ("gpu_power", "mlgate_gpu_power_watts"),
    ("gpu_user_mem", "mlgate_gpu_user_memory_bytes"),
    ("reboot_days", "mlgate_reboot_required_days"),
    ("cpu_cores", 'count by (instance) (node_cpu_seconds_total{mode="idle"})'),
    ("load1", "node_load1"),
    ("mem_total", "node_memory_MemTotal_bytes"),
    ("mem_avail", "node_memory_MemAvailable_bytes"),
    ("fs_avail", f"node_filesystem_avail_bytes{{{_FS_FILTER}}}"),
    ("fs_size", f"node_filesystem_size_bytes{{{_FS_FILTER}}}"),
)


class HttpxMetricsClient:
    """Prometheus query, ``file_sd_configs`` target sync, and alert rules sync."""

    def __init__(
        self,
        *,
        base_url: str,
        reload_url: str | None = None,
        targets_path: Path | None = None,
        alerts_dir: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._reload_url = reload_url or f"{self._base_url}/-/reload"
        self._targets_path = targets_path
        self._alerts_dir = alerts_dir
        self._clock = clock
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            timeout=timeout_s,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock.now()
        return datetime.now(UTC)

    async def _query_instant(self, promql: str) -> list[PromSample]:
        resp = await self._client.get(
            "/api/v1/query",
            params={"query": promql},
        )
        resp.raise_for_status()
        payload_obj: object = resp.json()
        if not isinstance(payload_obj, dict):
            raise RuntimeError(f"Unexpected Prometheus response for {promql!r}")
        payload = cast(dict[str, object], payload_obj)
        if payload.get("status") != "success":
            raise RuntimeError(
                f"Prometheus query failed ({promql!r}): {payload.get('error')}"
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            return []
        result = cast(dict[str, object], data).get("result")
        if not isinstance(result, list):
            return []

        samples: list[PromSample] = []
        for raw_entry in cast(list[object], result):
            if not isinstance(raw_entry, dict):
                continue
            entry = cast(dict[str, object], raw_entry)
            metric_raw = entry.get("metric")
            value_raw = entry.get("value")
            if not isinstance(metric_raw, dict) or not isinstance(value_raw, list):
                continue
            val_list = cast(list[object], value_raw)
            if len(val_list) < 2:
                continue
            try:
                val = float(str(val_list[1]))
            except ValueError:
                continue
            labels = {
                str(k): str(v)
                for k, v in cast(dict[object, object], metric_raw).items()
            }
            samples.append((labels, val))
        return samples

    async def _query_range(
        self,
        promql: str,
        *,
        start: datetime,
        end: datetime,
        step: str = "60",
    ) -> list[PromRangeSeries]:
        resp = await self._client.get(
            "/api/v1/query_range",
            params={
                "query": promql,
                "start": str(int(start.timestamp())),
                "end": str(int(end.timestamp())),
                "step": step,
            },
        )
        resp.raise_for_status()
        payload_obj: object = resp.json()
        if not isinstance(payload_obj, dict):
            return []
        payload = cast(dict[str, object], payload_obj)
        if payload.get("status") != "success":
            return []
        data = payload.get("data")
        if not isinstance(data, dict):
            return []
        result = cast(dict[str, object], data).get("result")
        if not isinstance(result, list):
            return []

        series: list[PromRangeSeries] = []
        for raw_entry in cast(list[object], result):
            if not isinstance(raw_entry, dict):
                continue
            entry = cast(dict[str, object], raw_entry)
            metric_raw = entry.get("metric")
            values_raw = entry.get("values")
            if not isinstance(metric_raw, dict) or not isinstance(values_raw, list):
                continue
            labels = {
                str(k): str(v)
                for k, v in cast(dict[object, object], metric_raw).items()
            }
            points: list[tuple[float, float]] = []
            for pair in cast(list[object], values_raw):
                if not isinstance(pair, list):
                    continue
                pair_list = cast(list[object], pair)
                if len(pair_list) < 2:
                    continue
                try:
                    ts = float(str(pair_list[0]))
                    val = float(str(pair_list[1]))
                except ValueError:
                    continue
                points.append((ts, val))
            series.append((labels, points))
        return series

    async def _query_last_up_timestamps(self, now: datetime) -> dict[str, float]:
        last_up_by_key: dict[str, float] = {}
        try:
            range_series = await self._query_range(
                'up{job="node"}',
                start=now - timedelta(days=2),
                end=now,
                step="60",
            )
            for labels, points in range_series:
                up_timestamps = [ts for ts, val in points if val == 1.0]
                if not up_timestamps:
                    continue
                latest = max(up_timestamps)
                for key in _candidate_keys(labels):
                    prev = last_up_by_key.get(key)
                    if prev is None or latest > prev:
                        last_up_by_key[key] = latest
        except httpx.HTTPError:
            pass

        if last_up_by_key:
            return last_up_by_key

        try:
            instant_samples = await self._query_instant(
                'timestamp(up{job="node"} == 1)'
            )
            for labels, ts_val in instant_samples:
                for key in _candidate_keys(labels):
                    prev = last_up_by_key.get(key)
                    if prev is None or ts_val > prev:
                        last_up_by_key[key] = ts_val
        except httpx.HTTPError:
            pass
        return last_up_by_key

    async def query_cluster_status(
        self, machines: Sequence[Machine]
    ) -> ClusterSnapshot:
        """Query Prometheus for all host, occupancy, and GPU metrics."""
        now = self._now()
        if not machines:
            return ClusterSnapshot(collected_at=now, machines={})

        raw_results = await asyncio.gather(
            *(self._query_instant(promql) for _, promql in _QUERY_SPECS)
        )
        by_metric: dict[str, list[PromSample]] = {
            name: samples
            for (name, _), samples in zip(_QUERY_SPECS, raw_results, strict=True)
        }

        index_lookup = _build_machine_lookup(machines)
        per_machine: dict[str, dict[str, list[PromSample]]] = {
            m.name: defaultdict(list) for m in machines
        }
        for metric_name, samples in by_metric.items():
            for labels, val in samples:
                machine_name = _match_machine(labels, index_lookup)
                if machine_name is not None:
                    per_machine[machine_name][metric_name].append((labels, val))

        down_machines = [
            m for m in machines if not _is_machine_up(per_machine[m.name].get("up", []))
        ]
        last_up_by_key: dict[str, float] = {}
        if down_machines:
            last_up_by_key = await self._query_last_up_timestamps(now)

        snapshots: dict[str, MachineMetrics] = {}
        for machine in machines:
            bucket = per_machine[machine.name]
            up_samples = bucket.get("up", [])
            is_up = _is_machine_up(up_samples)

            down_since_seconds: int | None = None
            if not is_up:
                last_up_ts = _lookup_last_up(machine, last_up_by_key)
                if last_up_ts is not None:
                    down_since_seconds = max(0, int(now.timestamp() - last_up_ts))

            snapshots[machine.name] = _assemble_machine_metrics(
                machine=machine,
                bucket=bucket,
                up=is_up,
                down_since_seconds=down_since_seconds,
            )

        return ClusterSnapshot(collected_at=now, machines=snapshots)

    async def sync_targets(self, machines: Sequence[Machine]) -> None:
        """Atomically write Prometheus ``file_sd_configs`` JSON and reload Prometheus."""
        if self._targets_path is None:
            return
        targets_payload = [
            {
                "targets": [f"{machine.ip}:9100"],
                "labels": {
                    "instance": machine.name,
                    "machine": machine.name,
                    "tags": ",".join(machine.tags),
                },
            }
            for machine in machines
        ]
        encoded = json.dumps(targets_payload, indent=2, ensure_ascii=False) + "\n"
        _atomic_write_text(self._targets_path, encoded)
        await self._reload_prometheus()

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None:
        """Atomically sync alert rule files to ``alerts_dir`` and reload Prometheus."""
        if self._alerts_dir is None:
            return
        self._alerts_dir.mkdir(parents=True, exist_ok=True)
        expected_names: set[str] = set()
        for rule_file in alerts:
            filename = rule_file.filename
            if (
                not filename
                or Path(filename).name != filename
                or filename in {".", ".."}
            ):
                raise ValueError(f"Invalid alert rule filename: {filename!r}")
            expected_names.add(filename)
            _atomic_write_text(self._alerts_dir / filename, rule_file.content)

        for existing in self._alerts_dir.iterdir():
            if (
                existing.is_file()
                and existing.suffix in {".yml", ".yaml"}
                and existing.name not in expected_names
            ):
                existing.unlink()

        await self._reload_prometheus()

    async def _reload_prometheus(self) -> None:
        resp = await self._client.post(self._reload_url)
        resp.raise_for_status()


def _candidate_keys(labels: dict[str, str]) -> list[str]:
    keys: list[str] = []
    for field in ("machine", "instance"):
        val = labels.get(field)
        if val:
            keys.append(val)
    return keys


def _build_machine_lookup(machines: Sequence[Machine]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for m in machines:
        lookup[m.name] = m.name
        lookup[m.ip] = m.name
        lookup[f"{m.ip}:9100"] = m.name
    return lookup


def _match_machine(labels: dict[str, str], lookup: dict[str, str]) -> str | None:
    machine_label = labels.get("machine")
    if machine_label and machine_label in lookup:
        return lookup[machine_label]
    instance = labels.get("instance")
    if instance:
        if instance in lookup:
            return lookup[instance]
        host_only = instance.rsplit(":", 1)[0]
        if host_only in lookup:
            return lookup[host_only]
    return None


def _is_machine_up(up_samples: Sequence[PromSample]) -> bool:
    if not up_samples:
        return False
    return any(val == 1.0 for _, val in up_samples)


def _lookup_last_up(machine: Machine, last_up_by_key: dict[str, float]) -> float | None:
    for key in (machine.name, f"{machine.ip}:9100", machine.ip):
        if key in last_up_by_key:
            return last_up_by_key[key]
    return None


def _scalar_value(samples: Sequence[PromSample]) -> float | None:
    if not samples:
        return None
    return samples[0][1]


def _assemble_machine_metrics(
    *,
    machine: Machine,
    bucket: dict[str, list[PromSample]],
    up: bool,
    down_since_seconds: int | None,
) -> MachineMetrics:
    tick_val = _scalar_value(bucket.get("tick", []))
    tick_timestamp = (
        datetime.fromtimestamp(tick_val, tz=UTC)
        if tick_val is not None and tick_val > 0
        else None
    )

    holder: str | None = None
    for labels, val in bucket.get("holder", []):
        if val == 1.0 and labels.get("user"):
            holder = labels["user"]
            break

    expires_val = _scalar_value(bucket.get("holder_expires", []))
    holder_expires = (
        datetime.fromtimestamp(expires_val, tz=UTC)
        if holder is not None and expires_val is not None and expires_val > 0
        else None
    )

    queue_entries: list[tuple[int, str, int]] = []
    for labels, val in bucket.get("queue", []):
        if val != 1.0:
            continue
        user = labels.get("user")
        if not user:
            continue
        pos_raw = labels.get("position", "0")
        pos = int(pos_raw) if pos_raw.isdigit() else 0
        dur_raw = labels.get("duration_s", "0")
        dur_s = int(dur_raw) if dur_raw.isdigit() else 0
        queue_entries.append((pos, user, dur_s))
    queue_entries.sort(key=lambda item: (item[0], item[1]))
    queue = tuple((user, dur_s) for _, user, dur_s in queue_entries)

    last_holder: str | None = None
    for labels, val in bucket.get("last_holder", []):
        if val == 1.0 and labels.get("user"):
            last_holder = labels["user"]
            break

    maint_val = _scalar_value(bucket.get("maintenance", []))
    maintenance = bool(maint_val is not None and maint_val >= 1.0)

    leftovers_set: set[tuple[str, str]] = set()
    for labels, val in bucket.get("leftover", []):
        if val == 1.0 and labels.get("user") and labels.get("kind"):
            leftovers_set.add((labels["user"], labels["kind"]))
    leftovers = tuple(sorted(leftovers_set))

    logged_in_set: set[str] = set()
    for labels, val in bucket.get("logged_in", []):
        if val == 1.0 and labels.get("user"):
            logged_in_set.add(labels["user"])
    logged_in_users = tuple(sorted(logged_in_set))

    nas_val = _scalar_value(bucket.get("nas_mounted", []))
    nas_mounted = bool(nas_val is not None and nas_val >= 1.0)

    cpu_cores_val = _scalar_value(bucket.get("cpu_cores", []))
    cpu_cores = max(0, int(round(cpu_cores_val))) if cpu_cores_val is not None else 0

    load1_val = _scalar_value(bucket.get("load1", []))
    load1 = float(load1_val) if load1_val is not None else 0.0

    mem_total_val = _scalar_value(bucket.get("mem_total", []))
    mem_avail_val = _scalar_value(bucket.get("mem_avail", []))
    mem_total_bytes = (
        max(0, int(round(mem_total_val))) if mem_total_val is not None else 0
    )
    mem_avail_bytes = (
        max(0, int(round(mem_avail_val))) if mem_avail_val is not None else 0
    )
    mem_used_bytes = max(0, mem_total_bytes - mem_avail_bytes)

    disk_root_ratio = _compute_fs_ratio(
        bucket.get("fs_avail", []), bucket.get("fs_size", []), "/"
    )
    disk_home_ratio = _compute_fs_ratio(
        bucket.get("fs_avail", []), bucket.get("fs_size", []), "/home"
    )

    reboot_val = _scalar_value(bucket.get("reboot_days", []))
    reboot_required_days = (
        max(0, int(round(reboot_val))) if reboot_val is not None else 0
    )

    gpus = _assemble_gpu_metrics(bucket)

    return MachineMetrics(
        machine=machine.name,
        up=up,
        tick_timestamp=tick_timestamp,
        down_since_seconds=down_since_seconds,
        cpu_cores=cpu_cores,
        load1=load1,
        mem_used_bytes=mem_used_bytes,
        mem_total_bytes=mem_total_bytes,
        disk_root_ratio=disk_root_ratio,
        disk_home_ratio=disk_home_ratio,
        nas_mounted=nas_mounted,
        maintenance=maintenance,
        holder=holder,
        holder_expires=holder_expires,
        queue=queue,
        last_holder=last_holder,
        leftovers=leftovers,
        logged_in_users=logged_in_users,
        gpus=gpus,
        reboot_required_days=reboot_required_days,
    )


def _compute_fs_ratio(
    avail_samples: Sequence[PromSample],
    size_samples: Sequence[PromSample],
    mountpoint: str,
) -> float:
    avail: float | None = None
    size: float | None = None
    for labels, val in avail_samples:
        if labels.get("mountpoint") == mountpoint:
            avail = val
            break
    for labels, val in size_samples:
        if labels.get("mountpoint") == mountpoint:
            size = val
            break
    if avail is None or size is None or size <= 0:
        return 0.0
    used_ratio = 1.0 - (avail / size)
    return max(0.0, min(1.0, used_ratio))


def _assemble_gpu_metrics(bucket: dict[str, list[PromSample]]) -> tuple[GpuMetric, ...]:
    gpu_names: dict[str, str] = {}
    for labels, val in bucket.get("gpu_info", []):
        if val == 1.0 and "gpu" in labels:
            gpu_names[labels["gpu"]] = labels.get("name", f"GPU {labels['gpu']}")

    def _by_gpu(metric_key: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for labels, val in bucket.get(metric_key, []):
            if "gpu" in labels:
                out[labels["gpu"]] = val
        return out

    util_map = _by_gpu("gpu_util")
    mem_used_map = _by_gpu("gpu_mem_used")
    mem_total_map = _by_gpu("gpu_mem_total")
    temp_map = _by_gpu("gpu_temp")
    power_map = _by_gpu("gpu_power")

    user_mem_map: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for labels, val in bucket.get("gpu_user_mem", []):
        gpu_id = labels.get("gpu")
        user = labels.get("user")
        kind = labels.get("kind")
        if gpu_id is not None and user and kind:
            user_mem_map[gpu_id].append((user, kind, max(0, int(round(val)))))

    all_gpu_ids = sorted(
        set(gpu_names)
        | set(util_map)
        | set(mem_used_map)
        | set(mem_total_map)
        | set(temp_map)
        | set(power_map),
        key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
    )

    gpus: list[GpuMetric] = []
    for gpu_id in all_gpu_ids:
        idx = int(gpu_id) if gpu_id.isdigit() else 0
        user_mems = tuple(sorted(user_mem_map.get(gpu_id, [])))
        gpus.append(
            GpuMetric(
                index=idx,
                name=gpu_names.get(gpu_id, f"GPU {gpu_id}"),
                utilization_ratio=float(util_map.get(gpu_id, 0.0)),
                memory_used_bytes=max(0, int(round(mem_used_map.get(gpu_id, 0.0)))),
                memory_total_bytes=max(0, int(round(mem_total_map.get(gpu_id, 0.0)))),
                temperature_celsius=float(temp_map.get(gpu_id, 0.0)),
                power_watts=float(power_map.get(gpu_id, 0.0)),
                user_memories=user_mems,
            )
        )
    return tuple(gpus)


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent),
        prefix=f".{dest.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
