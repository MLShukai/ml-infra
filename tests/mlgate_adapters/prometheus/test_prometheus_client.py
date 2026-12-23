"""Tests for ``HttpxMetricsClient`` and ``alerts/mlgate.rules.yml``."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from mlgate_adapters.prometheus import HttpxMetricsClient
from mlgate_core.types import AlertRuleFile, Node, NodeStorageMetric, Vm

REPO_ROOT = Path(__file__).resolve().parents[3]


class _StaticClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def _make_node(
    name: str,
    *,
    ip: str,
    state: str = "active",
    maintenance: bool = False,
) -> Node:
    return Node(
        name=name,
        ip=ip,
        mac="aa:bb:cc:dd:ee:01",
        state=state,  # type: ignore[arg-type]
        install_locked=True,
        maintenance=maintenance,
        onboard_step="completed",
        inventory=None,
        templates_rev=None,
    )


def _make_vm(
    vm_id: int,
    name: str,
    *,
    ip: str,
    node: str | None = "gpu-01",
    flavor: str = "4090-1",
    state: str = "running",
    now: datetime,
) -> Vm:
    return Vm(
        id=vm_id,
        name=name,
        user_id=1,
        node=node,
        vmid=100 + vm_id,
        ip=ip,
        flavor=flavor,
        image="default",
        state=state,  # type: ignore[arg-type]
        assigned_gpus=("gpu-0",) if state == "running" else None,
        requested_duration_s=3600,
        queued_at=None,
        started_at=now if state == "running" else None,
        expires_at=now + timedelta(hours=1) if state == "running" else None,
        expiring_notified=False,
        created_at=now,
    )


class TestHttpxMetricsClientTargetsAndStorage:
    async def test_sync_targets_writes_separated_node_and_vm_files_atomically(
        self, tmp_path: Path
    ):
        node_targets = tmp_path / "targets" / "pve_nodes.json"
        vm_targets = tmp_path / "targets" / "ml_vms.json"
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)

        client = HttpxMetricsClient(
            node_targets_path=node_targets,
            vm_targets_path=vm_targets,
        )
        try:
            nodes = [
                _make_node(
                    "gpu-01", ip="192.168.250.20", state="active", maintenance=False
                ),
                _make_node(
                    "gpu-02", ip="192.168.250.21", state="retiring", maintenance=True
                ),
                _make_node("gpu-03", ip="192.168.250.22", state="pending_install"),
                _make_node("gpu-04", ip="192.168.250.23", state="installing"),
                _make_node("gpu-05", ip="192.168.250.24", state="retired"),
            ]
            vms = [
                _make_vm(
                    1,
                    "alice-1",
                    ip="192.168.249.10",
                    node="gpu-01",
                    flavor="4090-1",
                    state="running",
                    now=now,
                ),
                _make_vm(
                    2,
                    "bob-1",
                    ip="192.168.249.11",
                    node="gpu-01",
                    flavor="4090-1",
                    state="stopped",
                    now=now,
                ),
                _make_vm(
                    3,
                    "carol-1",
                    ip="192.168.249.12",
                    node=None,
                    flavor="4090-1",
                    state="create_queued",
                    now=now,
                ),
            ]
            await client.sync_targets(nodes, vms)
        finally:
            await client.aclose()

        parsed_nodes = json.loads(node_targets.read_text(encoding="utf-8"))
        assert parsed_nodes == [
            {
                "targets": ["192.168.250.20:9100"],
                "labels": {
                    "job": "pve_node",
                    "node": "gpu-01",
                    "maintenance": "false",
                },
            },
            {
                "targets": ["192.168.250.21:9100"],
                "labels": {
                    "job": "pve_node",
                    "node": "gpu-02",
                    "maintenance": "true",
                },
            },
        ]

        parsed_vms = json.loads(vm_targets.read_text(encoding="utf-8"))
        assert parsed_vms == [
            {
                "targets": ["192.168.249.10:9100"],
                "labels": {
                    "job": "ml_vm",
                    "vm": "alice-1",
                    "node": "gpu-01",
                    "flavor": "4090-1",
                },
            }
        ]
        assert list(node_targets.parent.glob("*.tmp")) == []

    async def test_publish_node_storage_writes_prometheus_textfile_atomically(
        self, tmp_path: Path
    ):
        textfile = tmp_path / "node_exporter" / "mlgate_node_storage.prom"
        client = HttpxMetricsClient(storage_textfile_path=textfile)
        try:
            await client.publish_node_storage(
                [
                    NodeStorageMetric("gpu-01", "fast", 20 * 1024**3, 100 * 1024**3),
                    NodeStorageMetric(
                        "gpu-01", "local-zfs", 10 * 1024**3, 50 * 1024**3
                    ),
                ]
            )
        finally:
            await client.aclose()

        body = textfile.read_text(encoding="utf-8")
        assert "# TYPE mlgate_node_storage_used_bytes gauge" in body
        assert "# TYPE mlgate_node_storage_total_bytes gauge" in body
        assert (
            f'mlgate_node_storage_used_bytes{{node="gpu-01",pool="fast"}} {20 * 1024**3}'
            in body
        )
        assert (
            f'mlgate_node_storage_total_bytes{{node="gpu-01",pool="local-zfs"}} {50 * 1024**3}'
            in body
        )
        assert list(textfile.parent.glob("*.tmp")) == []


class TestHttpxMetricsClientQueriesAndAlerts:
    async def test_query_cluster_metrics_parses_host_vm_gpu_and_down_since(self):
        now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
        last_up_ts = int((now - timedelta(minutes=15)).timestamp())
        requests_seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            query = request.url.params.get("query", "")
            requests_seen.append((path, query))
            if path == "/api/v1/query_range":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "result": [
                                {
                                    "metric": {"job": "pve_node", "node": "gpu-02"},
                                    "values": [
                                        [last_up_ts - 60, "1"],
                                        [last_up_ts, "1"],
                                        [last_up_ts + 60, "0"],
                                    ],
                                }
                            ]
                        },
                    },
                )

            instant_map: dict[str, list[dict[str, object]]] = {
                'up{job="pve_node"}': [
                    {"metric": {"node": "gpu-01"}, "value": [1, "1"]},
                    {"metric": {"node": "gpu-02"}, "value": [1, "0"]},
                ],
                'count by (node) (node_cpu_seconds_total{job="pve_node",mode="idle"})': [
                    {"metric": {"node": "gpu-01"}, "value": [1, "32"]},
                ],
                'node_load1{job="pve_node"}': [
                    {"metric": {"node": "gpu-01"}, "value": [1, "1.75"]},
                ],
                'node_memory_MemTotal_bytes{job="pve_node"}': [
                    {"metric": {"node": "gpu-01"}, "value": [1, str(128 * 1024**3)]},
                ],
                'node_memory_MemAvailable_bytes{job="pve_node"}': [
                    {"metric": {"node": "gpu-01"}, "value": [1, str(96 * 1024**3)]},
                ],
                "mlgate_node_storage_used_bytes": [
                    {
                        "metric": {"node": "gpu-01", "pool": "local-zfs"},
                        "value": [1, str(25 * 1024**3)],
                    }
                ],
                "mlgate_node_storage_total_bytes": [
                    {
                        "metric": {"node": "gpu-01", "pool": "local-zfs"},
                        "value": [1, str(100 * 1024**3)],
                    }
                ],
                'node_filesystem_avail_bytes{job="pve_node",mountpoint="/"}': [
                    {
                        "metric": {
                            "node": "gpu-02",
                            "mountpoint": "/",
                            "fstype": "zfs",
                        },
                        "value": [1, str(20 * 1024**3)],
                    }
                ],
                'node_filesystem_size_bytes{job="pve_node",mountpoint="/"}': [
                    {
                        "metric": {
                            "node": "gpu-02",
                            "mountpoint": "/",
                            "fstype": "zfs",
                        },
                        "value": [1, str(80 * 1024**3)],
                    }
                ],
                'up{job="ml_vm"}': [
                    {"metric": {"vm": "alice-1"}, "value": [1, "1"]},
                ],
                "mlgate_gpu_info": [
                    {
                        "metric": {"vm": "alice-1", "gpu": "0", "name": "RTX 4090"},
                        "value": [1, "1"],
                    }
                ],
                "mlgate_gpu_utilization_ratio": [
                    {"metric": {"vm": "alice-1", "gpu": "0"}, "value": [1, "0.85"]},
                ],
                "mlgate_gpu_memory_used_bytes": [
                    {
                        "metric": {"vm": "alice-1", "gpu": "0"},
                        "value": [1, str(12 * 1024**3)],
                    }
                ],
                "mlgate_gpu_memory_total_bytes": [
                    {
                        "metric": {"vm": "alice-1", "gpu": "0"},
                        "value": [1, str(24 * 1024**3)],
                    }
                ],
                "mlgate_gpu_temperature_celsius": [
                    {"metric": {"vm": "alice-1", "gpu": "0"}, "value": [1, "68.5"]},
                ],
                "mlgate_gpu_power_watts": [
                    {"metric": {"vm": "alice-1", "gpu": "0"}, "value": [1, "245.0"]},
                ],
            }
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"result": instant_map.get(query, [])},
                },
            )

        client = HttpxMetricsClient(
            base_url="http://prometheus.local",
            transport=httpx.MockTransport(handler),
            clock=_StaticClock(now),
        )
        try:
            nodes = [
                _make_node("gpu-01", ip="192.168.250.20"),
                _make_node("gpu-02", ip="192.168.250.21"),
            ]
            vms = [_make_vm(1, "alice-1", ip="192.168.249.10", now=now)]
            snap = await client.query_cluster_metrics(nodes, vms)
        finally:
            await client.aclose()

        assert snap.collected_at == now
        n1 = snap.nodes["gpu-01"]
        assert n1.up is True
        assert n1.down_since_seconds is None
        assert n1.cpu_cores == 32
        assert n1.load1 == 1.75
        assert n1.mem_total_bytes == 128 * 1024**3
        assert n1.mem_used_bytes == 32 * 1024**3
        assert n1.storage_pools == (
            NodeStorageMetric("gpu-01", "local-zfs", 25 * 1024**3, 100 * 1024**3),
        )

        n2 = snap.nodes["gpu-02"]
        assert n2.up is False
        assert n2.down_since_seconds == 900
        # Falls back to `/` filesystem when mlgate_node_storage_* is absent
        assert n2.storage_pools == (
            NodeStorageMetric("gpu-02", "/", 60 * 1024**3, 80 * 1024**3),
        )

        vm1 = snap.vms["alice-1"]
        assert vm1.up is True
        assert len(vm1.gpus) == 1
        assert vm1.gpus[0].name == "RTX 4090"
        assert vm1.gpus[0].utilization_ratio == 0.85
        assert vm1.gpus[0].memory_used_bytes == 12 * 1024**3
        assert vm1.gpus[0].memory_total_bytes == 24 * 1024**3
        assert vm1.gpus[0].temperature_celsius == 68.5
        assert vm1.gpus[0].power_watts == 245.0
        assert any(path == "/api/v1/query_range" for path, _ in requests_seen)

    async def test_sync_alerts_writes_rules_removes_stale_and_optionally_reloads(
        self, tmp_path: Path
    ):
        alerts_dir = tmp_path / "rules"
        alerts_dir.mkdir()
        (alerts_dir / "old.yml").write_text("groups: []\n", encoding="utf-8")

        reloads: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            reloads.append(str(request.url))
            return httpx.Response(200)

        client_no_reload = HttpxMetricsClient(
            alerts_dir=alerts_dir,
            reload_url=None,
            transport=httpx.MockTransport(handler),
        )
        try:
            await client_no_reload.sync_alerts(
                [AlertRuleFile("mlgate.rules.yml", "groups: []\n")]
            )
        finally:
            await client_no_reload.aclose()

        assert not (alerts_dir / "old.yml").exists()
        assert (alerts_dir / "mlgate.rules.yml").read_text(
            encoding="utf-8"
        ) == "groups: []\n"
        assert reloads == []

        client_with_reload = HttpxMetricsClient(
            alerts_dir=alerts_dir,
            reload_url="http://prometheus.local/-/reload",
            transport=httpx.MockTransport(handler),
        )
        try:
            await client_with_reload.sync_alerts(
                [AlertRuleFile("mlgate.rules.yml", "groups: []\n")]
            )
            with pytest.raises(ValueError, match="Invalid alert rule filename"):
                await client_with_reload.sync_alerts(
                    [AlertRuleFile("../escape.yml", "groups: []\n")]
                )
        finally:
            await client_with_reload.aclose()

        assert reloads == ["http://prometheus.local/-/reload"]


class TestV2AlertRulesYaml:
    def test_alerts_mlgate_rules_yml_defines_v2_rules(self):
        rules_path = REPO_ROOT / "alerts" / "mlgate.rules.yml"
        raw = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        groups = raw["groups"]
        assert len(groups) == 1
        rules_by_name = {r["alert"]: r for r in groups[0]["rules"]}

        assert set(rules_by_name) == {
            "NodeDown",
            "NodeStorageHigh",
            "GpuTemperatureHigh",
            "GpuPowerLimitExceeded",
            "BackupStale",
        }
        assert 'job="pve_node"' in rules_by_name["NodeDown"]["expr"]
        assert 'maintenance="false"' in rules_by_name["NodeDown"]["expr"]
        assert rules_by_name["NodeDown"]["for"] == "5m"
        assert rules_by_name["NodeDown"]["labels"]["severity"] == "critical"

        storage_expr = rules_by_name["NodeStorageHigh"]["expr"]
        assert 'job="pve_node"' in storage_expr
        assert "mlgate_node_storage_used_bytes" in storage_expr
        assert "0.85" in storage_expr
        assert rules_by_name["NodeStorageHigh"]["labels"]["severity"] == "warning"

        assert (
            "mlgate_gpu_temperature_celsius > 85"
            in rules_by_name["GpuTemperatureHigh"]["expr"]
        )
        assert rules_by_name["GpuTemperatureHigh"]["labels"]["severity"] == "warning"

        assert (
            "mlgate_backup_last_success_timestamp_seconds"
            in rules_by_name["BackupStale"]["expr"]
        )
        assert "7200" in rules_by_name["BackupStale"]["expr"]
        assert rules_by_name["BackupStale"]["labels"]["severity"] == "critical"
