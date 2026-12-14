"""Unit tests for provision.inventory_probe and e2e fake GPU binaries."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from provision import inventory_probe

REPO_ROOT = Path(__file__).resolve().parents[2]
FAKE_NVIDIA_SMI = REPO_ROOT / "e2e" / "fake-bin" / "nvidia-smi"
FAKE_ROCM_SMI = REPO_ROOT / "e2e" / "fake-bin" / "rocm-smi"


class TestInventoryProbeParsers:
    def test_parse_os_release(self):
        raw = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_ID="13"\n'
        parsed = inventory_probe.parse_os_release(raw)
        assert parsed == {
            "PRETTY_NAME": "Debian GNU/Linux 13 (trixie)",
            "ID": "debian",
            "VERSION_ID": "13",
        }

    def test_parse_meminfo_bytes(self):
        raw = "MemTotal:       65728512 kB\nMemFree:        12345678 kB\n"
        assert inventory_probe.parse_meminfo_bytes(raw) == 65728512 * 1024
        assert inventory_probe.parse_meminfo_bytes("nothing here") is None

    def test_parse_cpuinfo_model_prefers_lscpu_and_falls_back_to_proc(self):
        lscpu_out = (
            "Architecture: x86_64\nModel name: AMD EPYC 9354P 32-Core Processor\n"
        )
        proc_out = "processor\t: 0\nmodel name\t: Intel(R) Xeon(R) Gold 6338\n"
        assert (
            inventory_probe.parse_cpuinfo_model(lscpu_out)
            == "AMD EPYC 9354P 32-Core Processor"
        )
        assert (
            inventory_probe.parse_cpuinfo_model(proc_out)
            == "Intel(R) Xeon(R) Gold 6338"
        )
        assert inventory_probe.parse_cpuinfo_model("") is None

    def test_parse_lspci_gpus_classifies_vendors(self):
        raw = "\n".join(
            [
                "01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)",
                "41:00.0 Display controller [0380]: Advanced Micro Devices, Inc. [AMD/ATI] Aldebaran/MI200 [Instinct MI210] [1002:740f] (rev 02)",
                "08:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000] (rev 52)",
                "00:1f.0 ISA bridge [0601]: Intel Corporation Device [8086:7a00]",
            ]
        )
        gpus = inventory_probe.parse_lspci_gpus(raw)
        assert len(gpus) == 3
        assert gpus[0]["vendor"] == "nvidia"
        assert gpus[0]["pci_id"] == "10de:2684"
        assert gpus[1]["vendor"] == "amd"
        assert gpus[2]["vendor"] == "aspeed"

    def test_parse_nvidia_smi_csv(self):
        raw = "0, NVIDIA GeForce RTX 4090, 24564, 580.65.06\n1, NVIDIA GeForce RTX 4090, 24564, 580.65.06\n"
        parsed = inventory_probe.parse_nvidia_smi_csv(raw)
        assert parsed == [
            {
                "index": 0,
                "name": "NVIDIA GeForce RTX 4090",
                "memory_total_mib": 24564,
                "driver_version": "580.65.06",
            },
            {
                "index": 1,
                "name": "NVIDIA GeForce RTX 4090",
                "memory_total_mib": 24564,
                "driver_version": "580.65.06",
            },
        ]

    @pytest.mark.parametrize(
        ("raw", "expected_name"),
        [
            (
                '{"card0": {"Card Series": "AMD Instinct MI210", "VRAM Total Memory (B)": "68719476736"}}',
                "AMD Instinct MI210",
            ),
            (
                '[{"gpu": 0, "asic": {"market_name": "Radeon RX 7900 XTX"}, "vram": {"size": {"value": 24576}}}]',
                "Radeon RX 7900 XTX",
            ),
            (
                '{"gpu_data": [{"gpu": 0, "asic": {"market_name": "AMD Instinct MI300X"}, "vram": {"size": {"value": 196608}}}]}',
                "AMD Instinct MI300X",
            ),
        ],
    )
    def test_parse_rocm_smi_json_variants(self, raw: str, expected_name: str):
        parsed = inventory_probe.parse_rocm_smi_json(raw)
        assert len(parsed) == 1
        assert parsed[0]["index"] == 0
        assert parsed[0]["name"] == expected_name

    def test_parse_lsblk_json(self):
        raw = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "nvme0n1",
                        "size": 2000398934016,
                        "rota": False,
                        "tran": "nvme",
                        "model": "Samsung 990 PRO",
                        "type": "disk",
                    },
                    {
                        "name": "sda",
                        "size": 4000787030016,
                        "rota": True,
                        "tran": "sata",
                        "model": "ST4000VN006",
                        "type": "disk",
                    },
                    {
                        "name": "loop0",
                        "size": 1048576,
                        "rota": False,
                        "tran": None,
                        "model": None,
                        "type": "loop",
                    },
                ]
            }
        )
        disks = inventory_probe.parse_lsblk_json(raw)
        assert len(disks) == 2
        assert disks[0]["media"] == "nvme"
        assert disks[1]["media"] == "hdd"

    def test_parse_nic_speeds_filters_virtual_interfaces(self):
        ip_link = json.dumps(
            [
                {"ifname": "lo", "operstate": "UNKNOWN", "link_type": "loopback"},
                {"ifname": "docker0", "operstate": "DOWN", "link_type": "ether"},
                {"ifname": "tailscale0", "operstate": "UNKNOWN", "link_type": "none"},
                {
                    "ifname": "enp5s0",
                    "operstate": "UP",
                    "address": "aa:bb:cc:dd:ee:ff",
                    "link_type": "ether",
                },
            ]
        )
        nics = inventory_probe.parse_nic_speeds(
            ip_link, {"enp5s0": "10000", "lo": "-1"}
        )
        assert nics == [
            {
                "name": "enp5s0",
                "state": "UP",
                "mac": "aa:bb:cc:dd:ee:ff",
                "speed_mbps": 10000,
            }
        ]


class TestInventoryProbeRunnerAndFakeBins:
    def test_probe_hosts_with_fake_runner(self):
        responses: dict[tuple[str, ...], str] = {
            ("hostname", "-f"): "t-ml-1\n",
            (
                "cat",
                "/etc/os-release",
            ): 'ID=debian\nVERSION_ID="13"\nPRETTY_NAME="Debian 13"\n',
            ("uname", "-r"): "6.12.0-amd64\n",
            ("lscpu",): "Model name: QEMU Virtual CPU\n",
            ("nproc",): "2\n",
            ("cat", "/proc/meminfo"): "MemTotal:        2097152 kB\n",
            (
                "lspci",
                "-nn",
            ): "01:00.0 VGA compatible controller [0300]: NVIDIA Corporation RTX 4090 [10de:2684]\n",
            (
                "nvidia-smi",
                "--query-gpu=index,name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ): "0, NVIDIA GeForce RTX 4090, 24576, 580.65.06\n1, NVIDIA GeForce RTX 4090, 24576, 580.65.06\n",
            (
                "lsblk",
                "-J",
                "-b",
                "-d",
                "-o",
                "NAME,SIZE,ROTA,TRAN,MODEL,TYPE",
            ): json.dumps(
                {
                    "blockdevices": [
                        {
                            "name": "vda",
                            "size": 34359738368,
                            "rota": False,
                            "tran": "virtio",
                            "model": "QEMU HARDDISK",
                            "type": "disk",
                        }
                    ]
                }
            ),
            ("ip", "-j", "link"): json.dumps(
                [
                    {
                        "ifname": "ens18",
                        "operstate": "UP",
                        "address": "52:54:00:12:34:56",
                        "link_type": "ether",
                    }
                ]
            ),
        }

        def fake_runner(ip: str, argv: Sequence[str]) -> str | None:
            key = tuple(argv)
            if key in responses:
                return responses[key]
            if len(key) >= 3 and key[0] == "sh" and "/sys/class/net" in key[2]:
                return "ens18:10000\n"
            return None

        payload = inventory_probe.probe_hosts(["192.168.250.21"], runner=fake_runner)
        host = payload["hosts"]["192.168.250.21"]  # type: ignore[index]
        assert host["hostname"] == "t-ml-1"
        assert host["cores"] == 2
        assert host["inferred_gpu"] == "nvidia"
        assert host["inferred_gpus"] == 2
        assert host["nics"][0]["speed_mbps"] == 10000

    def test_fake_nvidia_smi_output_parses_cleanly(self, tmp_path: Path):
        fake_state = tmp_path / "fake-nvidia.json"
        fake_state.write_text(
            json.dumps(
                {
                    "driver_version": "580.99.01",
                    "gpus": [
                        {
                            "index": 0,
                            "uuid": "GPU-test-0",
                            "name": "NVIDIA GeForce RTX 4090",
                            "utilization_gpu": 55,
                            "memory_used_mib": 4096,
                            "memory_total_mib": 24576,
                            "temperature_c": 61,
                            "power_draw_w": 210.5,
                        }
                    ],
                    "compute_apps": [
                        {"gpu_uuid": "GPU-test-0", "pid": 4321, "used_memory": 4096}
                    ],
                }
            ),
            encoding="utf-8",
        )
        env = {**os.environ, "MLGATE_FAKE_GPU_FILE": str(fake_state)}
        gpu_proc = subprocess.run(
            [
                sys.executable,
                str(FAKE_NVIDIA_SMI),
                "--query-gpu=index,name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = inventory_probe.parse_nvidia_smi_csv(gpu_proc.stdout)
        assert parsed == [
            {
                "index": 0,
                "name": "NVIDIA GeForce RTX 4090",
                "memory_total_mib": 24576,
                "driver_version": "580.99.01",
            }
        ]

        apps_proc = subprocess.run(
            [
                sys.executable,
                str(FAKE_NVIDIA_SMI),
                "--query-compute-apps=gpu_uuid,pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert apps_proc.stdout.strip() == "GPU-test-0, 4321, 4096"

    def test_fake_rocm_smi_output_parses_cleanly(self, tmp_path: Path):
        fake_state = tmp_path / "fake-rocm.json"
        fake_state.write_text(
            json.dumps(
                {
                    "card0": {
                        "Card Series": "AMD Instinct MI300X",
                        "VRAM Total Memory (B)": "206158430208",
                    }
                }
            ),
            encoding="utf-8",
        )
        env = {**os.environ, "MLGATE_FAKE_ROCM_FILE": str(fake_state)}
        proc = subprocess.run(
            [
                sys.executable,
                str(FAKE_ROCM_SMI),
                "--showuse",
                "--showmeminfo",
                "vram",
                "--showtemp",
                "--showpower",
                "--showpids",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = inventory_probe.parse_rocm_smi_json(proc.stdout)
        assert parsed == [
            {
                "index": 0,
                "card": "card0",
                "name": "AMD Instinct MI300X",
                "vram_total_bytes": 206158430208,
            }
        ]

    def test_cli_main_emits_json(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        monkeypatch.setattr(
            inventory_probe,
            "probe_hosts",
            lambda targets, **_: {
                "generated_at": "2026-12-14T00:00:00+00:00",
                "hosts": {targets[0]: {"ip": targets[0]}},
            },
        )
        rc = inventory_probe.main(["192.168.250.21"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert "192.168.250.21" in out["hosts"]
