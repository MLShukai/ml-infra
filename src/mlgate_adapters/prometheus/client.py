"""Prometheus HTTP API client, file_sd target sync, storage textfile, and alert sync."""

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

from mlgate_core.errors import ExternalServiceError
from mlgate_core.ports import Clock
from mlgate_core.types import (
    AlertRuleFile,
    ClusterMetricsSnapshot,
    GpuMetric,
    Node,
    NodeHostMetrics,
    NodeStorageMetric,
    Vm,
    VmMetrics,
)

type PromSample = tuple[dict[str, str], float]
type PromRangeSeries = tuple[dict[str, str], list[tuple[float, float]]]

_HOST_QUERIES: tuple[tuple[str, str], ...] = (
    ("up_node", 'up{job="pve_node"}'),
    (
        "cpu_cores",
        'count by (node) (node_cpu_seconds_total{job="pve_node",mode="idle"})',
    ),
    ("load1", 'node_load1{job="pve_node"}'),
    ("mem_total", 'node_memory_MemTotal_bytes{job="pve_node"}'),
    ("mem_avail", 'node_memory_MemAvailable_bytes{job="pve_node"}'),
    ("storage_used", "mlgate_node_storage_used_bytes"),
    ("storage_total", "mlgate_node_storage_total_bytes"),
    ("fs_avail", 'node_filesystem_avail_bytes{job="pve_node",mountpoint="/"}'),
    ("fs_size", 'node_filesystem_size_bytes{job="pve_node",mountpoint="/"}'),
)

_VM_QUERIES: tuple[tuple[str, str], ...] = (
    ("up_vm", 'up{job="ml_vm"}'),
    ("gpu_info", "mlgate_gpu_info"),
    ("gpu_util", "mlgate_gpu_utilization_ratio"),
    ("gpu_mem_used", "mlgate_gpu_memory_used_bytes"),
    ("gpu_mem_total", "mlgate_gpu_memory_total_bytes"),
    ("gpu_temp", "mlgate_gpu_temperature_celsius"),
    ("gpu_power", "mlgate_gpu_power_watts"),
)


class HttpxMetricsClient:
    """Prometheus query, separated node/VM ``file_sd_configs``, textfile, and alert sync."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:9090",
        reload_url: str | None = None,
        node_targets_path: Path | None = None,
        vm_targets_path: Path | None = None,
        alerts_dir: Path | None = None,
        storage_textfile_path: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        down_lookback_hours: int = 24,
        timeout_s: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._reload_url = reload_url
        self._node_targets_path = node_targets_path
        self._vm_targets_path = vm_targets_path
        self._alerts_dir = alerts_dir
        self._storage_textfile_path = storage_textfile_path
        self._clock = clock
        self._down_lookback_hours = max(1, down_lookback_hours)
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
        try:
            resp = await self._client.get(
                "/api/v1/query",
                params={"query": promql},
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Prometheus request failed ({self._base_url}): {exc}"
            ) from exc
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

    async def _query_last_up_timestamps(
        self,
        now: datetime,
        node_lookup: dict[str, str],
    ) -> dict[str, float]:
        last_up_by_node: dict[str, float] = {}
        try:
            range_series = await self._query_range(
                'up{job="pve_node"}',
                start=now - timedelta(hours=self._down_lookback_hours),
                end=now,
                step="60",
            )
            for labels, points in range_series:
                node_name = _match_label_target(labels, node_lookup, "node")
                if node_name is None:
                    continue
                up_timestamps = [ts for ts, val in points if val == 1.0]
                if not up_timestamps:
                    continue
                latest = max(up_timestamps)
                prev = last_up_by_node.get(node_name)
                if prev is None or latest > prev:
                    last_up_by_node[node_name] = latest
        except httpx.HTTPError:
            pass

        if last_up_by_node:
            return last_up_by_node

        try:
            instant_samples = await self._query_instant(
                'timestamp(up{job="pve_node"} == 1)'
            )
            for labels, ts_val in instant_samples:
                node_name = _match_label_target(labels, node_lookup, "node")
                if node_name is None:
                    continue
                prev = last_up_by_node.get(node_name)
                if prev is None or ts_val > prev:
                    last_up_by_node[node_name] = ts_val
        except (httpx.HTTPError, ExternalServiceError):
            pass
        return last_up_by_node

    async def query_cluster_metrics(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> ClusterMetricsSnapshot:
        """Query Prometheus for host node metrics and running VM GPU metrics."""
        now = self._now()
        if not nodes and not running_vms:
            return ClusterMetricsSnapshot(collected_at=now, nodes={}, vms={})

        query_specs: list[tuple[str, str]] = []
        if nodes:
            query_specs.extend(_HOST_QUERIES)
        if running_vms:
            query_specs.extend(_VM_QUERIES)

        raw_results = await asyncio.gather(
            *(self._query_instant(promql) for _, promql in query_specs)
        )
        by_metric: dict[str, list[PromSample]] = {
            name: samples
            for (name, _), samples in zip(query_specs, raw_results, strict=True)
        }

        node_lookup = _build_node_lookup(nodes)
        per_node: dict[str, dict[str, list[PromSample]]] = {
            n.name: defaultdict(list) for n in nodes
        }
        for key, _ in _HOST_QUERIES:
            for labels, val in by_metric.get(key, []):
                node_name = _match_label_target(labels, node_lookup, "node")
                if node_name is not None:
                    per_node[node_name][key].append((labels, val))

        down_nodes = [
            n for n in nodes if not _is_up(per_node[n.name].get("up_node", []))
        ]
        last_up_by_node: dict[str, float] = {}
        if down_nodes:
            last_up_by_node = await self._query_last_up_timestamps(now, node_lookup)

        node_snapshots: dict[str, NodeHostMetrics] = {}
        for node in nodes:
            bucket = per_node[node.name]
            is_up = _is_up(bucket.get("up_node", []))
            down_since_seconds: int | None = None
            if not is_up and node.name in last_up_by_node:
                down_since_seconds = max(
                    0, int(now.timestamp() - last_up_by_node[node.name])
                )
            node_snapshots[node.name] = _assemble_node_metrics(
                node=node,
                bucket=bucket,
                up=is_up,
                down_since_seconds=down_since_seconds,
            )

        vm_lookup = _build_vm_lookup(running_vms)
        per_vm: dict[str, dict[str, list[PromSample]]] = {
            vm.name: defaultdict(list) for vm in running_vms
        }
        for key, _ in _VM_QUERIES:
            for labels, val in by_metric.get(key, []):
                vm_name = _match_label_target(labels, vm_lookup, "vm")
                if vm_name is not None:
                    per_vm[vm_name][key].append((labels, val))

        vm_snapshots: dict[str, VmMetrics] = {}
        for vm in running_vms:
            bucket = per_vm[vm.name]
            vm_snapshots[vm.name] = VmMetrics(
                vm_name=vm.name,
                ip=vm.ip,
                up=_is_up(bucket.get("up_vm", [])),
                gpus=_assemble_gpu_metrics(bucket),
            )

        return ClusterMetricsSnapshot(
            collected_at=now,
            nodes=node_snapshots,
            vms=vm_snapshots,
        )

    async def sync_targets(
        self,
        nodes: Sequence[Node],
        running_vms: Sequence[Vm],
    ) -> None:
        """Atomically write separated ``pve_node`` and ``ml_vm`` ``file_sd_configs``."""
        if self._node_targets_path is not None:
            node_payload = [
                {
                    "targets": [f"{node.ip}:9100"],
                    "labels": {
                        "job": "pve_node",
                        "node": node.name,
                        "maintenance": "true" if node.maintenance else "false",
                    },
                }
                for node in nodes
                if node.state in {"active", "retiring"}
            ]
            encoded_nodes = (
                json.dumps(node_payload, indent=2, ensure_ascii=False) + "\n"
            )
            _atomic_write_text(self._node_targets_path, encoded_nodes)

        if self._vm_targets_path is not None:
            vm_payload = [
                {
                    "targets": [f"{vm.ip}:9100"],
                    "labels": {
                        "job": "ml_vm",
                        "vm": vm.name,
                        "node": vm.node or "",
                        "flavor": vm.flavor,
                    },
                }
                for vm in running_vms
                if vm.state == "running"
            ]
            encoded_vms = json.dumps(vm_payload, indent=2, ensure_ascii=False) + "\n"
            _atomic_write_text(self._vm_targets_path, encoded_vms)

    async def publish_node_storage(self, metrics: Sequence[NodeStorageMetric]) -> None:
        """Atomically write ``mlgate_node_storage_*`` Prometheus textfile metrics."""
        if self._storage_textfile_path is None:
            return
        ordered = sorted(metrics, key=lambda m: (m.node, m.pool))
        lines = [
            "# HELP mlgate_node_storage_used_bytes Used bytes in Proxmox node storage pool.",
            "# TYPE mlgate_node_storage_used_bytes gauge",
        ]
        for item in ordered:
            n_esc = _escape_prom_label(item.node)
            p_esc = _escape_prom_label(item.pool)
            lines.append(
                f'mlgate_node_storage_used_bytes{{node="{n_esc}",pool="{p_esc}"}} {item.used_bytes}'
            )
        lines.extend(
            [
                "# HELP mlgate_node_storage_total_bytes Total bytes in Proxmox node storage pool.",
                "# TYPE mlgate_node_storage_total_bytes gauge",
            ]
        )
        for item in ordered:
            n_esc = _escape_prom_label(item.node)
            p_esc = _escape_prom_label(item.pool)
            lines.append(
                f'mlgate_node_storage_total_bytes{{node="{n_esc}",pool="{p_esc}"}} {item.total_bytes}'
            )
        _atomic_write_text(self._storage_textfile_path, "\n".join(lines) + "\n")

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None:
        """Atomically sync alert rule files to ``alerts_dir`` and optionally reload."""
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

        if self._reload_url:
            try:
                resp = await self._client.post(self._reload_url)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise ExternalServiceError(
                    f"Prometheus reload request failed ({self._reload_url}): {exc}"
                ) from exc


def _escape_prom_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _build_node_lookup(nodes: Sequence[Node]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for node in nodes:
        lookup[node.name] = node.name
        lookup[node.ip] = node.name
        lookup[f"{node.ip}:9100"] = node.name
    return lookup


def _build_vm_lookup(vms: Sequence[Vm]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for vm in vms:
        lookup[vm.name] = vm.name
        lookup[vm.ip] = vm.name
        lookup[f"{vm.ip}:9100"] = vm.name
    return lookup


def _match_label_target(
    labels: dict[str, str],
    lookup: dict[str, str],
    primary_label: str,
) -> str | None:
    primary = labels.get(primary_label)
    if primary and primary in lookup:
        return lookup[primary]
    instance = labels.get("instance")
    if instance:
        if instance in lookup:
            return lookup[instance]
        host_only = instance.rsplit(":", 1)[0]
        if host_only in lookup:
            return lookup[host_only]
    return None


def _is_up(up_samples: Sequence[PromSample]) -> bool:
    return any(val == 1.0 for _, val in up_samples)


def _scalar_value(samples: Sequence[PromSample]) -> float | None:
    if not samples:
        return None
    return samples[0][1]


def _assemble_node_metrics(
    *,
    node: Node,
    bucket: dict[str, list[PromSample]],
    up: bool,
    down_since_seconds: int | None,
) -> NodeHostMetrics:
    cpu_val = _scalar_value(bucket.get("cpu_cores", []))
    cpu_cores = max(0, int(round(cpu_val))) if cpu_val is not None else 0

    load1_val = _scalar_value(bucket.get("load1", []))
    load1 = float(load1_val) if load1_val is not None else 0.0

    mem_total_val = _scalar_value(bucket.get("mem_total", []))
    mem_avail_val = _scalar_value(bucket.get("mem_avail", []))
    mem_total_bytes = (
        max(0, int(round(mem_total_val))) if mem_total_val is not None else 0
    )
    if mem_total_val is not None and mem_avail_val is not None:
        mem_avail_bytes = max(0, int(round(mem_avail_val)))
        mem_used_bytes = max(0, mem_total_bytes - mem_avail_bytes)
    else:
        mem_used_bytes = 0

    storage_pools = _assemble_node_storage(node.name, bucket)
    return NodeHostMetrics(
        node=node.name,
        up=up,
        down_since_seconds=down_since_seconds,
        cpu_cores=cpu_cores,
        load1=load1,
        mem_used_bytes=mem_used_bytes,
        mem_total_bytes=mem_total_bytes,
        storage_pools=storage_pools,
    )


def _assemble_node_storage(
    node_name: str,
    bucket: dict[str, list[PromSample]],
) -> tuple[NodeStorageMetric, ...]:
    used_by_pool: dict[str, int] = {}
    for labels, val in bucket.get("storage_used", []):
        pool = labels.get("pool", "")
        if pool:
            used_by_pool[pool] = max(0, int(round(val)))

    total_by_pool: dict[str, int] = {}
    for labels, val in bucket.get("storage_total", []):
        pool = labels.get("pool", "")
        if pool:
            total_by_pool[pool] = max(0, int(round(val)))

    pool_names = sorted(set(used_by_pool) | set(total_by_pool))
    if pool_names:
        return tuple(
            NodeStorageMetric(
                node=node_name,
                pool=pool,
                used_bytes=used_by_pool.get(pool, 0),
                total_bytes=total_by_pool.get(pool, 0),
            )
            for pool in pool_names
        )

    avail_root: int | None = None
    for labels, val in bucket.get("fs_avail", []):
        if labels.get("mountpoint") == "/" and labels.get("fstype") not in {
            "tmpfs",
            "overlay",
        }:
            avail_root = max(0, int(round(val)))
            break

    size_root: int | None = None
    for labels, val in bucket.get("fs_size", []):
        if labels.get("mountpoint") == "/" and labels.get("fstype") not in {
            "tmpfs",
            "overlay",
        }:
            size_root = max(0, int(round(val)))
            break

    if size_root is not None and size_root > 0 and avail_root is not None:
        return (
            NodeStorageMetric(
                node=node_name,
                pool="/",
                used_bytes=max(0, size_root - avail_root),
                total_bytes=size_root,
            ),
        )
    return ()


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
        gpus.append(
            GpuMetric(
                index=idx,
                name=gpu_names.get(gpu_id, f"GPU {gpu_id}"),
                utilization_ratio=float(util_map.get(gpu_id, 0.0)),
                memory_used_bytes=max(0, int(round(mem_used_map.get(gpu_id, 0.0)))),
                memory_total_bytes=max(0, int(round(mem_total_map.get(gpu_id, 0.0)))),
                temperature_celsius=float(temp_map.get(gpu_id, 0.0)),
                power_watts=float(power_map.get(gpu_id, 0.0)),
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
