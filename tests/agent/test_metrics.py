"""Tests for ``agent/metrics.py`` NVIDIA/AMD GPU parsers and Prometheus textfile formatting."""

import json
from datetime import datetime, timedelta
from pathlib import Path

from agent.cgroup import ProcessSnapshot
from agent.metrics import (
    GpuDeviceMetric,
    GpuProcessUsage,
    collect_gpu_metrics,
    format_metrics,
    parse_amd_smi_json,
    parse_logged_in_users,
    parse_nvidia_compute_apps_csv,
    parse_nvidia_gpus_csv,
    parse_rocm_smi_json,
    write_metrics_file,
)
from agent.state import Holder, QueueEntry, State
from agent.system import CommandResult
from tests.agent.conftest import FakeCommandRunner


class TestGpuParsers:
    def test_parses_nvidia_csv_and_compute_apps(self):
        gpu_csv = (
            "0, GPU-1111, NVIDIA GeForce RTX 4090, 92, 22528, 24576, 71, 350.5\n"
            "1, GPU-2222, NVIDIA GeForce RTX 4090, [N/A], 0, 24576, 40, [Not Supported]\n"
        )
        apps_csv = "GPU-1111, 1001, 1024\nGPU-1111, 1002, 2048\n"

        gpus = parse_nvidia_gpus_csv(gpu_csv)
        usages = parse_nvidia_compute_apps_csv(apps_csv)

        assert len(gpus) == 2
        assert gpus[0].index == "0"
        assert gpus[0].uuid == "GPU-1111"
        assert gpus[0].utilization_ratio == 0.92
        assert gpus[0].memory_used_bytes == 22528 * 1024 * 1024
        assert gpus[0].power_watts == 350.5
        assert gpus[1].utilization_ratio == 0.0
        assert gpus[1].power_watts == 0.0

        assert len(usages) == 2
        assert usages[0].pid == 1001
        assert usages[0].used_memory_bytes == 1024 * 1024 * 1024

    def test_parses_amd_smi_json_and_falls_back_to_rocm_smi(
        self, fake_runner: FakeCommandRunner
    ):
        amd_json = json.dumps(
            [
                {
                    "gpu": 0,
                    "asic": {"market_name": "AMD Radeon RX 7900 XTX"},
                    "usage": {"gfx_activity": {"value": 60, "unit": "%"}},
                    "mem_usage": {
                        "used_vram": {"value": 4096, "unit": "MB"},
                        "total_vram": {"value": 24576, "unit": "MB"},
                    },
                    "temperature": {"edge": {"value": 64, "unit": "C"}},
                    "power": {"socket_power": {"value": 210, "unit": "W"}},
                    "process_list": [
                        {"pid": 500, "mem": {"value": 2048, "unit": "MB"}}
                    ],
                }
            ]
        )
        gpus, usages = parse_amd_smi_json(amd_json)
        assert len(gpus) == 1
        assert gpus[0].name == "AMD Radeon RX 7900 XTX"
        assert gpus[0].utilization_ratio == 0.6
        assert gpus[0].memory_used_bytes == 4096 * 1024 * 1024
        assert usages[0].pid == 500

        # Fallback to rocm-smi when amd-smi fails.
        fake_runner.when(["amd-smi"], CommandResult(returncode=127, stderr="not found"))
        rocm_json = json.dumps(
            {
                "card0": {
                    "Card Series": "AMD Instinct MI210",
                    "GPU use (%)": "75",
                    "VRAM Total Memory (B)": "68719476736",
                    "VRAM Total Used Memory (B)": "1073741824",
                    "Temperature (Sensor edge) (C)": "58.0",
                    "Average Graphics Package Power (W)": "180.5",
                },
                "system": {
                    "PID900": {"gpu": "0", "VRAM Used": {"value": 512, "unit": "MB"}}
                },
            }
        )
        rgpus, rusages = parse_rocm_smi_json(rocm_json)
        assert len(rgpus) == 1
        assert rgpus[0].name == "AMD Instinct MI210"
        assert rgpus[0].utilization_ratio == 0.75
        assert rusages[0].pid == 900

        fake_runner.when(["rocm-smi"], CommandResult(returncode=0, stdout=rocm_json))
        collected_gpus, collected_usages = collect_gpu_metrics(fake_runner, "amd")
        assert len(collected_gpus) == 1
        assert collected_gpus[0].name == "AMD Instinct MI210"
        assert len(collected_usages) == 1


class TestMetricsFormatting:
    def test_formats_occupied_metrics_and_aggregates_user_gpu_memory(
        self, tmp_path: Path, fixed_now: datetime
    ):
        expires = fixed_now + timedelta(hours=5)
        state = State(
            holder=Holder(user="alice", since=fixed_now, expires=expires),
            queue=(QueueEntry(user="bob", duration_s=3600, requested_at=fixed_now),),
            last_holder="carol",
            maintenance=False,
        )
        snap = ProcessSnapshot(
            pid_owners={
                1001: ("alice", "process"),
                1002: ("alice", "process"),
                1003: ("alice", "container"),
            },
            leftovers=(),
            leftover_user_uids=(),
            non_keep_containers=(),
        )
        gpus = [
            GpuDeviceMetric(
                index="0",
                uuid="GPU-1111",
                name="RTX 4090",
                utilization_ratio=0.92,
                memory_used_bytes=2000,
                memory_total_bytes=24000,
                temperature_celsius=71.0,
                power_watts=350.0,
            )
        ]
        usages = [
            GpuProcessUsage("GPU-1111", 1001, 500),
            GpuProcessUsage("GPU-1111", 1002, 700),
            GpuProcessUsage("GPU-1111", 1003, 800),
        ]

        text = format_metrics(
            state=state,
            snapshot=snap,
            logged_in_users=parse_logged_in_users(
                "20001 alice active\n0 root active\n"
            ),
            nas_mounted=True,
            gpus=gpus,
            gpu_usages=usages,
            now=fixed_now,
            reboot_required_days=2,
        )

        assert 'mlgate_holder_info{user="alice"} 1' in text
        assert f"mlgate_holder_expires_seconds {int(expires.timestamp())}" in text
        assert "mlgate_queue_length 1" in text
        assert 'mlgate_queue_info{user="bob",position="1"} 1' in text
        assert 'mlgate_last_holder_info{user="carol"} 1' in text
        assert "mlgate_maintenance 0" in text
        assert 'mlgate_logged_in_info{user="alice"} 1' in text
        assert "root" not in text
        assert "mlgate_nas_mounted 1" in text
        assert 'mlgate_gpu_info{gpu="0",name="RTX 4090"} 1' in text
        assert 'mlgate_gpu_utilization_ratio{gpu="0"} 0.92' in text
        assert (
            'mlgate_gpu_user_memory_bytes{gpu="0",user="alice",kind="process"} 1200'
            in text
        )
        assert (
            'mlgate_gpu_user_memory_bytes{gpu="0",user="alice",kind="container"} 800'
            in text
        )
        assert f"mlgate_tick_timestamp_seconds {int(fixed_now.timestamp())}" in text
        assert "mlgate_reboot_required_days 2" in text

        prom_path = tmp_path / "mlgate.prom"
        write_metrics_file(prom_path, text)
        assert prom_path.read_text(encoding="utf-8") == text

    def test_formats_idle_with_leftover_omits_holder_metrics(self, fixed_now: datetime):
        state = State(last_holder="bob", maintenance=True)
        snap = ProcessSnapshot(
            pid_owners={101: ("bob", "process")},
            leftovers=(("bob", "process"), ("bob", "container")),
            leftover_user_uids=(("bob", 20002),),
            non_keep_containers=(),
        )

        text = format_metrics(
            state=state,
            snapshot=snap,
            logged_in_users=(),
            nas_mounted=False,
            gpus=(),
            gpu_usages=(),
            now=fixed_now,
            reboot_required_days=0,
        )

        sample_lines = [
            line for line in text.splitlines() if line and not line.startswith("#")
        ]
        assert not any(line.startswith("mlgate_holder_info") for line in sample_lines)
        assert not any(
            line.startswith("mlgate_holder_expires_seconds") for line in sample_lines
        )
        assert "mlgate_maintenance 1" in text
        assert 'mlgate_leftover_info{user="bob",kind="container"} 1' in text
        assert 'mlgate_leftover_info{user="bob",kind="process"} 1' in text
        assert "mlgate_nas_mounted 0" in text
        assert "mlgate_reboot_required_days 0" in text
