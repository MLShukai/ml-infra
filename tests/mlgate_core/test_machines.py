"""Tests for ``mlgate_core.machines``."""

import copy
from typing import Any

import pytest

from mlgate_core.errors import ValidationError
from mlgate_core.machines import (
    FlavorDef,
    MachinesConfig,
    flavor_total_vram_gb,
    node_wants_gpu_unlock,
    normalize_mac,
    normalize_pci_address,
    parse_machines_data,
    resolve_effective_flavor,
    resolve_gpu_power_limits,
)
from tests.mlgate_core.conftest import make_node


def _valid_raw_machines() -> dict[str, Any]:
    return {
        "gpu_types": {
            "rtx4090": {"vendor": "nvidia", "vram_gb": 24},
            "radeon-pro": {"vendor": "amd", "vram_gb": 48},
            "mi100": {"vendor": "amd", "vram_gb": 32},
        },
        "flavors": {
            "4090-1": {
                "gpus": {"rtx4090": 1},
                "vcpus": 8,
                "ram_gb": 32,
                "disk_gb": 100,
            },
            "4090-2": {
                "gpus": {"rtx4090": 2},
                "vcpus": 16,
                "ram_gb": 64,
                "disk_gb": 200,
            },
            "radeon-set": {
                "gpus": {"radeon-pro": 1, "mi100": 1},
                "vcpus": 16,
                "ram_gb": 64,
                "disk_gb": 200,
            },
        },
        "nodes": {
            "gpu-01": {
                "ip": "192.168.250.21",
                "mac": "AA-BB-CC-DD-EE-01",
                "install_disk": "/dev/nvme0n1",
                "gpus": {"rtx4090": 2},
                "extra_pools": {
                    "fast": {
                        "device": "/dev/nvme1n1",
                        "kind": "zfs",
                        "vm_quota_gb": 200,
                    },
                    "hdd": {
                        "device": "/dev/sda",
                        "kind": "lvmthin",
                        "vm_quota_gb": 1000,
                    },
                },
                "pci_devices": ["0000:01:00.0", "0000:02:00.0"],
            },
            "amd-set": {
                "ip": "192.168.250.22",
                "mac": "aa:bb:cc:dd:ee:02",
                "install_disk": "/dev/sda",
                "gpus": {"radeon-pro": 1, "mi100": 1},
                "allow_flavors": ["radeon-set"],
            },
        },
    }


class TestMachinesParser:
    def test_valid_multi_gpu_heterogeneous_and_json_roundtrip(self):
        raw = _valid_raw_machines()
        cfg = parse_machines_data(raw)

        assert cfg.gpu_types["rtx4090"].vendor == "nvidia"
        assert cfg.flavors["radeon-set"].gpus == {"radeon-pro": 1, "mi100": 1}
        assert cfg.nodes["gpu-01"].mac == "aa:bb:cc:dd:ee:01"
        assert cfg.nodes["gpu-01"].extra_pools["fast"].kind == "zfs"
        assert cfg.nodes["gpu-01"].extra_pools["hdd"].kind == "lvmthin"
        assert cfg.nodes["gpu-01"].pci_devices == ("0000:01:00.0", "0000:02:00.0")
        assert cfg.nodes["amd-set"].allow_flavors == ("radeon-set",)

        json_text = cfg.to_json()
        reloaded = MachinesConfig.from_json(json_text)
        assert reloaded == cfg

    @pytest.mark.parametrize(
        ("raw_mac", "expected"),
        [
            ("AA:BB:CC:DD:EE:FF", "aa:bb:cc:dd:ee:ff"),
            ("aa-bb-cc-dd-ee-01", "aa:bb:cc:dd:ee:01"),
            (" 00:11:22:33:44:55 ", "00:11:22:33:44:55"),
        ],
    )
    def test_normalize_mac_valid(self, raw_mac, expected):
        assert normalize_mac(raw_mac) == expected

    @pytest.mark.parametrize(
        "bad_mac",
        [
            "",
            "aabbccddeeff",
            "aa:bb:cc:dd:ee",
            "gg:bb:cc:dd:ee:ff",
            "aa:bb:cc:dd:ee:fff",
        ],
    )
    def test_normalize_mac_invalid(self, bad_mac):
        with pytest.raises(ValidationError):
            normalize_mac(bad_mac)

    def test_extra_pool_kind_constraints(self):
        raw_fast_bad = copy.deepcopy(_valid_raw_machines())
        raw_fast_bad["nodes"]["gpu-01"]["extra_pools"]["fast"]["kind"] = "lvmthin"  # type: ignore[index]
        with pytest.raises(ValidationError) as exc_fast:
            parse_machines_data(raw_fast_bad)
        assert "zfs" in str(exc_fast.value)

        raw_hdd_bad = copy.deepcopy(_valid_raw_machines())
        raw_hdd_bad["nodes"]["gpu-01"]["extra_pools"]["hdd"]["kind"] = "zfs"  # type: ignore[index]
        with pytest.raises(ValidationError) as exc_hdd:
            parse_machines_data(raw_hdd_bad)
        assert "lvmthin" in str(exc_hdd.value)

        raw_unknown_pool = copy.deepcopy(_valid_raw_machines())
        raw_unknown_pool["nodes"]["gpu-01"]["extra_pools"]["nvme"] = {  # type: ignore[index]
            "device": "/dev/sdb",
            "kind": "zfs",
            "vm_quota_gb": 100,
        }
        with pytest.raises(ValidationError):
            parse_machines_data(raw_unknown_pool)

    @pytest.mark.parametrize(
        "bad_path",
        ["/tmp/disk", "dev/nvme0n1", "/dev/../etc/passwd", "/dev/disk/../sda", "/dev/"],
    )
    def test_rejects_path_traversal_and_non_dev_paths(self, bad_path):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["nodes"]["gpu-01"]["install_disk"] = bad_path  # type: ignore[index]
        with pytest.raises(ValidationError):
            parse_machines_data(raw)

    def test_rejects_same_disk_for_install_and_extra_pool(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["nodes"]["gpu-01"]["extra_pools"]["fast"]["device"] = "/dev/nvme0n1"  # type: ignore[index]
        with pytest.raises(ValidationError) as exc:
            parse_machines_data(raw)
        assert "重複" in str(exc.value)

        raw_dup_pools = copy.deepcopy(_valid_raw_machines())
        raw_dup_pools["nodes"]["gpu-01"]["extra_pools"]["hdd"]["device"] = (
            "/dev/nvme1n1"
        )
        with pytest.raises(ValidationError) as exc2:
            parse_machines_data(raw_dup_pools)
        assert "重複" in str(exc2.value)

    def test_rejects_invalid_allow_flavors_empty_node_gpus_and_duplicates(self):
        raw_af = copy.deepcopy(_valid_raw_machines())
        raw_af["nodes"]["amd-set"]["allow_flavors"] = ["nonexistent"]  # type: ignore[index]
        with pytest.raises(ValidationError) as exc_af:
            parse_machines_data(raw_af)
        assert "Flavor" in str(exc_af.value)

        raw_empty_node_gpus = copy.deepcopy(_valid_raw_machines())
        raw_empty_node_gpus["nodes"]["gpu-01"]["gpus"] = {}  # type: ignore[index]
        with pytest.raises(ValidationError):
            parse_machines_data(raw_empty_node_gpus)

        raw_dup_ip = copy.deepcopy(_valid_raw_machines())
        raw_dup_ip["nodes"]["amd-set"]["ip"] = "192.168.250.21"  # type: ignore[index]
        with pytest.raises(ValidationError) as exc_ip:
            parse_machines_data(raw_dup_ip)
        assert "IP" in str(exc_ip.value)

        raw_dup_mac = copy.deepcopy(_valid_raw_machines())
        raw_dup_mac["nodes"]["amd-set"]["mac"] = "aa:bb:cc:dd:ee:01"  # type: ignore[index]
        with pytest.raises(ValidationError) as exc_mac:
            parse_machines_data(raw_dup_mac)
        assert "MAC" in str(exc_mac.value)

    def test_from_json_rejects_non_object(self):
        with pytest.raises(ValidationError):
            MachinesConfig.from_json("[]")

    def test_power_limit_watts_parse_roundtrip_and_resolution(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["gpu_types"]["rtx4090"]["power_limit_watts"] = 350
        raw["gpu_types"]["radeon-pro"]["power_limit_watts"] = 250
        raw["gpu_types"]["mi100"]["power_limit_watts"] = 200
        raw["nodes"]["gpu-01"]["power_limit_watts"] = {"rtx4090": 300}

        cfg = parse_machines_data(raw)
        assert cfg.gpu_types["rtx4090"].power_limit_watts == 350
        assert cfg.nodes["gpu-01"].power_limit_watts == {"rtx4090": 300}
        assert cfg.nodes["amd-set"].power_limit_watts == {}

        reloaded = MachinesConfig.from_json(cfg.to_json())
        assert reloaded == cfg

        node_override = make_node(
            "gpu-01",
            gpus={"rtx4090": 2},
            power_limit_watts={"rtx4090": 300},
        )
        node_default = make_node("gpu-02", gpus={"rtx4090": 2})
        node_amd = make_node("amd-set", gpus={"radeon-pro": 1, "mi100": 1})

        assert resolve_gpu_power_limits(
            node_override, cfg.gpu_types, cfg.flavors["4090-1"]
        ) == {"rtx4090": 300}
        assert resolve_gpu_power_limits(
            node_default, cfg.gpu_types, cfg.flavors["4090-1"]
        ) == {"rtx4090": 350}
        assert resolve_gpu_power_limits(
            node_amd, cfg.gpu_types, cfg.flavors["radeon-set"]
        ) == {"radeon-pro": 250, "mi100": 200}

    @pytest.mark.parametrize("bad_val", [0, -100, True, "300"])
    def test_rejects_invalid_gpu_type_power_limit(self, bad_val: object):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["gpu_types"]["rtx4090"]["power_limit_watts"] = bad_val
        with pytest.raises(ValidationError):
            parse_machines_data(raw)

    def test_rejects_invalid_node_power_limit_entries(self):
        raw_unmounted = copy.deepcopy(_valid_raw_machines())
        raw_unmounted["nodes"]["gpu-01"]["power_limit_watts"] = {"mi100": 200}
        with pytest.raises(ValidationError) as exc1:
            parse_machines_data(raw_unmounted)
        assert "mi100" in str(exc1.value)

        raw_unknown = copy.deepcopy(_valid_raw_machines())
        raw_unknown["nodes"]["gpu-01"]["power_limit_watts"] = {"nonexistent": 200}
        with pytest.raises(ValidationError):
            parse_machines_data(raw_unknown)

        raw_bad_watts = copy.deepcopy(_valid_raw_machines())
        raw_bad_watts["nodes"]["gpu-01"]["power_limit_watts"] = {"rtx4090": 0}
        with pytest.raises(ValidationError):
            parse_machines_data(raw_bad_watts)

    def test_gpu_unlock_parse_roundtrip_and_node_resolution(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["gpu_types"]["rtx4090"]["gpu_unlock"] = True
        raw["gpu_types"]["rtx5070ti"] = {"vendor": "nvidia", "vram_gb": 16}

        cfg = parse_machines_data(raw)
        assert cfg.gpu_types["rtx4090"].gpu_unlock is True
        assert cfg.gpu_types["rtx5070ti"].gpu_unlock is False
        assert cfg.gpu_types["radeon-pro"].gpu_unlock is False

        reloaded = MachinesConfig.from_json(cfg.to_json())
        assert reloaded == cfg
        assert reloaded.gpu_types["rtx4090"].gpu_unlock is True
        assert reloaded.gpu_types["rtx5070ti"].gpu_unlock is False

        assert node_wants_gpu_unlock(cfg.nodes["gpu-01"], cfg.gpu_types) is True
        assert node_wants_gpu_unlock(cfg.nodes["amd-set"], cfg.gpu_types) is False
        node_5070ti = make_node("pve-5070ti", gpus={"rtx5070ti": 1})
        assert node_wants_gpu_unlock(node_5070ti, cfg.gpu_types) is False
        node_mixed = make_node("pve-mixed", gpus={"rtx4090": 1, "rtx5070ti": 1})
        assert node_wants_gpu_unlock(node_mixed, cfg.gpu_types) is True

    @pytest.mark.parametrize("bad_val", ["true", 1, 0, []])
    def test_rejects_non_bool_gpu_unlock(self, bad_val: object):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["gpu_types"]["rtx4090"]["gpu_unlock"] = bad_val
        with pytest.raises(ValidationError):
            parse_machines_data(raw)

    def test_rejects_gpu_unlock_on_amd_gpu_type(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["gpu_types"]["radeon-pro"]["gpu_unlock"] = True
        with pytest.raises(ValidationError) as exc:
            parse_machines_data(raw)
        assert "nvidia" in str(exc.value)

    def test_desktop_display_pci_parse_normalize_and_roundtrip(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["nodes"]["gpu-01"]["desktop_display_pci"] = "C6:00.0"

        cfg = parse_machines_data(raw)
        assert cfg.nodes["gpu-01"].desktop_display_pci == "0000:c6:00.0"
        assert cfg.nodes["amd-set"].desktop_display_pci is None

        reloaded = MachinesConfig.from_json(cfg.to_json())
        assert reloaded == cfg
        assert reloaded.nodes["gpu-01"].desktop_display_pci == "0000:c6:00.0"

        assert normalize_pci_address("0000:05:00.0") == "0000:05:00.0"
        assert normalize_pci_address("05:00.0") == "0000:05:00.0"

    @pytest.mark.parametrize(
        "bad_pci",
        ["", "0000:05:00", "zzzz:05:00.0", "05:00.g", "0000:05:00.0;rm", 123],
    )
    def test_rejects_invalid_desktop_display_pci(self, bad_pci: object):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["nodes"]["gpu-01"]["desktop_display_pci"] = bad_pci
        with pytest.raises(ValidationError):
            parse_machines_data(raw)

    @pytest.mark.parametrize("bad_node_name", ["-gpu", "gpu-", "a" * 64])
    def test_rejects_invalid_rfc1123_node_names(self, bad_node_name: str):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["nodes"][bad_node_name] = raw["nodes"].pop("gpu-01")
        with pytest.raises(ValidationError):
            parse_machines_data(raw)

    def test_flavor_total_vram_gb_sums_single_multi_heterogeneous_and_unknown(self):
        cfg = parse_machines_data(_valid_raw_machines())

        assert flavor_total_vram_gb(cfg.flavors["4090-1"], cfg.gpu_types) == 24
        assert flavor_total_vram_gb(cfg.flavors["4090-2"], cfg.gpu_types) == 48
        assert flavor_total_vram_gb(cfg.flavors["radeon-set"], cfg.gpu_types) == 80

        unknown_flavor = FlavorDef(
            name="mystery-1",
            gpus={"nonexistent-gpu": 2},
            vcpus=8,
            ram_gb=32,
            disk_gb=100,
        )
        assert flavor_total_vram_gb(unknown_flavor, cfg.gpu_types) is None
        empty_flavor = FlavorDef(
            name="empty",
            gpus={},
            vcpus=4,
            ram_gb=16,
            disk_gb=50,
        )
        assert flavor_total_vram_gb(empty_flavor, cfg.gpu_types) is None

    def test_cpu_only_flavor_parse_roundtrip_and_effective_flavor_override(self):
        raw = copy.deepcopy(_valid_raw_machines())
        raw["flavors"]["cpu-4"] = {
            "gpus": {},
            "vcpus": 4,
            "ram_gb": 8,
            "disk_gb": 120,
        }
        raw["flavors"]["cpu-omitted"] = {
            "vcpus": 8,
            "ram_gb": 16,
            "disk_gb": 120,
        }
        cfg = parse_machines_data(raw)
        assert cfg.flavors["cpu-4"].gpus == {}
        assert cfg.flavors["cpu-omitted"].gpus == {}
        assert flavor_total_vram_gb(cfg.flavors["cpu-4"], cfg.gpu_types) is None
        node = make_node(
            "gpu-01", gpus={"rtx4090": 2}, power_limit_watts={"rtx4090": 300}
        )
        assert resolve_gpu_power_limits(node, cfg.gpu_types, cfg.flavors["cpu-4"]) == {}

        reloaded = MachinesConfig.from_json(cfg.to_json())
        assert reloaded == cfg

        base = cfg.flavors["4090-2"]
        assert resolve_effective_flavor(base) == base
        custom = resolve_effective_flavor(base, vcpus=12, ram_gb=24)
        assert custom.name == "4090-2"
        assert custom.gpus == {"rtx4090": 2}
        assert custom.vcpus == 12
        assert custom.ram_gb == 24
        assert custom.disk_gb == base.disk_gb

        vcpu_only = resolve_effective_flavor(base, vcpus=10)
        assert vcpu_only.vcpus == 10 and vcpu_only.ram_gb == base.ram_gb

    def test_node_cpu_label_and_inventory_cpu_model_roundtrip(self):
        from mlgate_core.types import NodeInventory

        raw = _valid_raw_machines()
        raw["nodes"]["gpu-01"]["cpu_label"] = "Ryzen 9 7950X"
        cfg = parse_machines_data(raw)
        assert cfg.nodes["gpu-01"].cpu_label == "Ryzen 9 7950X"
        assert MachinesConfig.from_json(cfg.to_json()) == cfg

        # Blank cpu_label rejected
        bad_blank = copy.deepcopy(raw)
        bad_blank["nodes"]["gpu-01"]["cpu_label"] = "   "
        with pytest.raises(ValidationError) as exc_blank:
            parse_machines_data(bad_blank)
        assert "cpu_label" in str(exc_blank.value)

        # Overly long cpu_label rejected
        bad_long = copy.deepcopy(raw)
        bad_long["nodes"]["gpu-01"]["cpu_label"] = "x" * 65
        with pytest.raises(ValidationError) as exc_long:
            parse_machines_data(bad_long)
        assert "cpu_label" in str(exc_long.value)

        # Multiline cpu_label rejected
        bad_newline = copy.deepcopy(raw)
        bad_newline["nodes"]["gpu-01"]["cpu_label"] = "Ryzen\n9"
        with pytest.raises(ValidationError) as exc_nl:
            parse_machines_data(bad_newline)
        assert "cpu_label" in str(exc_nl.value)

        # NodeInventory cpu_model JSON roundtrip and validation
        inv = NodeInventory(
            cpu_cores=32,
            ram_gb=128,
            gpus=(),
            cpu_model="AMD Ryzen 9 7950X 16-Core Processor",
        )
        reloaded_inv = NodeInventory.from_json(inv.to_json())
        assert reloaded_inv.cpu_model == "AMD Ryzen 9 7950X 16-Core Processor"

        inv_without_cpu = NodeInventory.from_dict(
            {"cpu_cores": 16, "ram_gb": 64, "gpus": []}
        )
        assert inv_without_cpu.cpu_model is None

        with pytest.raises(ValidationError):
            NodeInventory.from_dict(
                {"cpu_cores": 16, "ram_gb": 64, "gpus": [], "cpu_model": 123}
            )
