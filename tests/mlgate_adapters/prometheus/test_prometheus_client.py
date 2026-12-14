"""Tests for ``HttpxMetricsClient`` using ``httpx.MockTransport``."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from mlgate_adapters.prometheus import HttpxMetricsClient
from mlgate_core.ports import MetricsClient
from mlgate_core.types import AlertRuleFile, Machine


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


def _make_machine(
    name: str, ip: str, *, tags: tuple[str, ...] = ("nvidia",)
) -> Machine:
    return Machine(
        name=name,
        ip=ip,
        ts_device_id=f"ts-{name}",
        tags=tags,
        state="active",
        onboard_step="10_publish",
        inventory=None,
        enabled=True,
        events_seq=0,
        config_synced=True,
        packages_synced=True,
        admins_synced=True,
        os="debian",
        gpu="amd" if "amd" in tags else "nvidia",
        gpus=1,
        shared=True,
        display="nvidia",
        sort_order=1,
    )


def _sample(
    labels: dict[str, str], value: float | int, ts: float = 1797249600.0
) -> dict[str, object]:
    return {"metric": labels, "value": [ts, str(value)]}


class TestHttpxMetricsClient:
    async def test_query_cluster_status_parses_occupied_leftover_amd_and_down(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        now_ts = int(now.timestamp())
        exp_ts = int((now + timedelta(hours=6)).timestamp())
        clock = _FixedClock(now)

        m_nv = _make_machine("gpu-nv", "192.168.250.21", tags=("nvidia",))
        m_amd = _make_machine("gpu-amd", "192.168.250.22", tags=("amd",))
        m_down = _make_machine("gpu-down", "192.168.250.23", tags=("nvidia",))

        instant_map: dict[str, list[dict[str, object]]] = {
            'up{job="node"}': [
                _sample({"instance": "gpu-nv"}, 1),
                _sample({"instance": "192.168.250.22:9100"}, 1),
                _sample({"instance": "gpu-down"}, 0),
            ],
            "mlgate_tick_timestamp_seconds": [
                _sample({"instance": "gpu-nv"}, now_ts - 10),
                _sample({"instance": "192.168.250.22:9100"}, now_ts - 20),
                _sample({"instance": "gpu-down"}, now_ts - 900),
            ],
            "mlgate_holder_info": [
                _sample({"instance": "gpu-nv", "user": "alice"}, 1),
            ],
            "mlgate_holder_expires_seconds": [
                _sample({"instance": "gpu-nv"}, exp_ts),
            ],
            "mlgate_queue_info": [
                _sample({"instance": "gpu-nv", "user": "carol", "position": "2"}, 1),
                _sample({"instance": "gpu-nv", "user": "bob", "position": "1"}, 1),
            ],
            "mlgate_last_holder_info": [
                _sample({"instance": "192.168.250.22:9100", "user": "dave"}, 1),
            ],
            "mlgate_maintenance": [
                _sample({"instance": "gpu-nv"}, 0),
                _sample({"instance": "192.168.250.22:9100"}, 0),
            ],
            "mlgate_leftover_info": [
                _sample(
                    {
                        "instance": "192.168.250.22:9100",
                        "user": "dave",
                        "kind": "process",
                    },
                    1,
                ),
            ],
            "mlgate_logged_in_info": [
                _sample({"instance": "gpu-nv", "user": "alice"}, 1),
            ],
            "mlgate_nas_mounted": [
                _sample({"instance": "gpu-nv"}, 1),
                _sample({"instance": "192.168.250.22:9100"}, 1),
            ],
            "mlgate_gpu_info": [
                _sample({"instance": "gpu-nv", "gpu": "0", "name": "RTX 4090"}, 1),
                _sample(
                    {
                        "instance": "192.168.250.22:9100",
                        "gpu": "0",
                        "name": "Radeon RX 7900 XTX",
                    },
                    1,
                ),
            ],
            "mlgate_gpu_utilization_ratio": [
                _sample({"instance": "gpu-nv", "gpu": "0"}, 0.85),
                _sample({"instance": "192.168.250.22:9100", "gpu": "0"}, 0.40),
            ],
            "mlgate_gpu_memory_used_bytes": [
                _sample({"instance": "gpu-nv", "gpu": "0"}, 12 * 1024**3),
                _sample({"instance": "192.168.250.22:9100", "gpu": "0"}, 4 * 1024**3),
            ],
            "mlgate_gpu_memory_total_bytes": [
                _sample({"instance": "gpu-nv", "gpu": "0"}, 24 * 1024**3),
                _sample({"instance": "192.168.250.22:9100", "gpu": "0"}, 24 * 1024**3),
            ],
            "mlgate_gpu_temperature_celsius": [
                _sample({"instance": "gpu-nv", "gpu": "0"}, 68.0),
                _sample({"instance": "192.168.250.22:9100", "gpu": "0"}, 55.0),
            ],
            "mlgate_gpu_power_watts": [
                _sample({"instance": "gpu-nv", "gpu": "0"}, 310.0),
                _sample({"instance": "192.168.250.22:9100", "gpu": "0"}, 180.0),
            ],
            "mlgate_gpu_user_memory_bytes": [
                _sample(
                    {
                        "instance": "gpu-nv",
                        "gpu": "0",
                        "user": "alice",
                        "kind": "container",
                    },
                    12 * 1024**3,
                ),
                _sample(
                    {
                        "instance": "192.168.250.22:9100",
                        "gpu": "0",
                        "user": "dave",
                        "kind": "process",
                    },
                    4 * 1024**3,
                ),
            ],
            "mlgate_reboot_required_days": [
                _sample({"instance": "gpu-nv"}, 3),
            ],
            'count by (instance) (node_cpu_seconds_total{mode="idle"})': [
                _sample({"instance": "gpu-nv"}, 32),
                _sample({"instance": "192.168.250.22:9100"}, 16),
            ],
            "node_load1": [
                _sample({"instance": "gpu-nv"}, 1.5),
                _sample({"instance": "192.168.250.22:9100"}, 0.75),
            ],
            "node_memory_MemTotal_bytes": [
                _sample({"instance": "gpu-nv"}, 64 * 1024**3),
                _sample({"instance": "192.168.250.22:9100"}, 32 * 1024**3),
            ],
            "node_memory_MemAvailable_bytes": [
                _sample({"instance": "gpu-nv"}, 48 * 1024**3),
                _sample({"instance": "192.168.250.22:9100"}, 24 * 1024**3),
            ],
            'node_filesystem_avail_bytes{mountpoint=~"/|/home",fstype!~"tmpfs|overlay"}': [
                _sample({"instance": "gpu-nv", "mountpoint": "/"}, 70),
                _sample({"instance": "gpu-nv", "mountpoint": "/home"}, 80),
            ],
            'node_filesystem_size_bytes{mountpoint=~"/|/home",fstype!~"tmpfs|overlay"}': [
                _sample({"instance": "gpu-nv", "mountpoint": "/"}, 100),
                _sample({"instance": "gpu-nv", "mountpoint": "/home"}, 100),
            ],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/query":
                q = request.url.params.get("query", "")
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "vector",
                            "result": instant_map.get(q, []),
                        },
                    },
                )
            if request.url.path == "/api/v1/query_range":
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "matrix",
                            "result": [
                                {
                                    "metric": {"instance": "gpu-down"},
                                    "values": [
                                        [now_ts - 1200, "1"],
                                        [now_ts - 720, "1"],
                                        [now_ts - 660, "0"],
                                    ],
                                }
                            ],
                        },
                    },
                )
            return httpx.Response(404)

        client: MetricsClient = HttpxMetricsClient(
            base_url="http://127.0.0.1:9090",
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        snapshot = await client.query_cluster_status([m_nv, m_amd, m_down])
        assert snapshot.collected_at == now

        nv = snapshot.machines["gpu-nv"]
        assert nv.up is True
        assert nv.holder == "alice"
        assert nv.holder_expires == datetime.fromtimestamp(exp_ts, tz=UTC)
        assert [u for u, _ in nv.queue] == ["bob", "carol"]
        assert nv.logged_in_users == ("alice",)
        assert nv.nas_mounted is True
        assert nv.cpu_cores == 32
        assert nv.load1 == 1.5
        assert nv.mem_total_bytes == 64 * 1024**3
        assert nv.mem_used_bytes == 16 * 1024**3
        assert nv.disk_root_ratio == pytest.approx(0.30)
        assert nv.disk_home_ratio == pytest.approx(0.20)
        assert nv.reboot_required_days == 3
        assert len(nv.gpus) == 1
        assert nv.gpus[0].name == "RTX 4090"
        assert nv.gpus[0].user_memories == (("alice", "container", 12 * 1024**3),)

        amd = snapshot.machines["gpu-amd"]
        assert amd.up is True
        assert amd.holder is None
        assert amd.last_holder == "dave"
        assert amd.leftovers == (("dave", "process"),)
        assert amd.gpus[0].name == "Radeon RX 7900 XTX"
        assert amd.gpus[0].user_memories == (("dave", "process", 4 * 1024**3),)

        down = snapshot.machines["gpu-down"]
        assert down.up is False
        assert down.down_since_seconds == 720

    async def test_down_since_seconds_falls_back_to_timestamp_up_query(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        now_ts = int(now.timestamp())
        m_down = _make_machine("gpu-down", "192.168.250.23")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/query":
                q = request.url.params.get("query", "")
                if q == 'up{job="node"}':
                    return httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {"result": [_sample({"instance": "gpu-down"}, 0)]},
                        },
                    )
                if q == 'timestamp(up{job="node"} == 1)':
                    return httpx.Response(
                        200,
                        json={
                            "status": "success",
                            "data": {
                                "result": [
                                    _sample({"instance": "gpu-down"}, now_ts - 450)
                                ]
                            },
                        },
                    )
                return httpx.Response(
                    200, json={"status": "success", "data": {"result": []}}
                )
            if request.url.path == "/api/v1/query_range":
                return httpx.Response(
                    200, json={"status": "success", "data": {"result": []}}
                )
            return httpx.Response(404)

        client = HttpxMetricsClient(
            base_url="http://127.0.0.1:9090",
            transport=httpx.MockTransport(handler),
            clock=_FixedClock(now),
        )
        snap = await client.query_cluster_status([m_down])
        assert snap.machines["gpu-down"].down_since_seconds == 450

    async def test_sync_targets_and_alerts_write_atomically_and_reload(
        self, tmp_path: Path
    ):
        reloads: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/-/reload":
                reloads.append(str(request.url))
                return httpx.Response(200)
            return httpx.Response(404)

        targets_path = tmp_path / "targets" / "mlgate.json"
        alerts_dir = tmp_path / "rules"
        alerts_dir.mkdir(parents=True)
        (alerts_dir / "stale.yml").write_text("stale", encoding="utf-8")

        client = HttpxMetricsClient(
            base_url="http://127.0.0.1:9090",
            targets_path=targets_path,
            alerts_dir=alerts_dir,
            transport=httpx.MockTransport(handler),
        )

        m1 = _make_machine("gpu-a", "192.168.250.21", tags=("nvidia", "debian"))
        await client.sync_targets([m1])

        targets_data = json.loads(targets_path.read_text(encoding="utf-8"))
        assert targets_data == [
            {
                "targets": ["192.168.250.21:9100"],
                "labels": {
                    "instance": "gpu-a",
                    "machine": "gpu-a",
                    "tags": "nvidia,debian",
                },
            }
        ]
        assert len(reloads) == 1

        await client.sync_alerts(
            [AlertRuleFile(filename="mlgate.rules.yml", content="groups: []\n")]
        )
        assert (alerts_dir / "mlgate.rules.yml").read_text(
            encoding="utf-8"
        ) == "groups: []\n"
        assert not (alerts_dir / "stale.yml").exists()
        assert len(reloads) == 2

        with pytest.raises(ValueError, match="Invalid alert rule filename"):
            await client.sync_alerts(
                [AlertRuleFile(filename="../evil.yml", content="bad")]
            )
