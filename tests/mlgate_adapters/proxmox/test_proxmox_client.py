"""Contract tests for ``mlgate_adapters.proxmox`` using ``httpx.MockTransport``."""

import base64
import json
import stat
import urllib.parse
from pathlib import Path
from typing import cast, override

import httpx
import pytest

from mlgate_adapters.proxmox import (
    HttpxProxmoxHypervisor,
    PveNodeToken,
    PveTokenStore,
)
from mlgate_core.errors import ExternalServiceError
from mlgate_core.machines import ExtraPoolDef, FlavorDef, GpuTypeDef
from mlgate_core.scheduler import build_vm_firewall_rules
from mlgate_core.types import CoreConfig, Node, NodeGpuInfo
from provision.node_onboard.scripts import (
    load_desktop_init_script,
    load_guest_init_script,
    load_virtual_display_script,
)


async def _instant_sleep(_seconds: float) -> None:
    return None


def _sample_node(
    name: str = "pve-test-a",
    ip: str = "192.168.250.21",
    *,
    gpus: dict[str, int] | None = None,
) -> Node:
    return Node(
        name=name,
        ip=ip,
        mac="aa:bb:cc:dd:ee:01",
        state="active",
        install_locked=True,
        maintenance=False,
        onboard_step="completed",
        inventory=None,
        templates_rev=None,
        install_disk="/dev/nvme0n1",
        gpus=gpus or {"rtx-4090": 2},
        extra_pools={
            "fast": ExtraPoolDef(
                name="fast",
                device="/dev/nvme1n1",
                kind="zfs",
                vm_quota_gb=500,
            ),
            "hdd": ExtraPoolDef(
                name="hdd",
                device="/dev/sda",
                kind="lvmthin",
                vm_quota_gb=2000,
            ),
        },
    )


def _sample_flavor() -> FlavorDef:
    return FlavorDef(
        name="4090-1",
        gpus={"rtx-4090": 1},
        vcpus=8,
        ram_gb=64,
        disk_gb=150,
    )


def _sample_gpu(idx: int = 0) -> NodeGpuInfo:
    return NodeGpuInfo(
        gpu_id=f"gpu-{idx}",
        gpu_type="rtx-4090",
        pci_address=f"0000:0{idx + 1}:00.0",
        iommu_group=14 + idx,
        vram_gb=24,
    )


def _sample_pci_hardware(*, include_subsystem: bool = True) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for idx in range(2):
        entry: dict[str, object] = {
            "id": f"0000:0{idx + 1}:00.0",
            "class": "0x030000",
            "vendor": "0x10de",
            "vendor_name": "NVIDIA Corporation",
            "device": "0x2684",
            "device_name": "AD102 [GeForce RTX 4090]",
            "iommugroup": 14 + idx,
        }
        if include_subsystem:
            entry["subsystem_vendor"] = "0x10de"
            entry["subsystem_device"] = "0x1234"
        entries.append(entry)
    return entries


def _token_store(tmp_path: Path, node_name: str = "pve-test-a") -> PveTokenStore:
    store = PveTokenStore(tmp_path / "pve-tokens.json")
    store.set(
        node_name,
        PveNodeToken(token_id="mlgate@pve!api", secret="test-secret-token"),
    )
    return store


def _json_body(request: httpx.Request) -> dict[str, object]:
    if not request.content:
        return {}
    return cast(dict[str, object], json.loads(request.content.decode("utf-8")))


class TestPveTokenStore:
    def test_atomic_write_sets_0600_and_roundtrips(self, tmp_path: Path):
        token_file = tmp_path / "nested" / "pve-tokens.json"
        store = PveTokenStore(token_file)
        assert store.load_all() == {}
        assert store.get("pve-a") is None

        store.set("pve-a", PveNodeToken(token_id="root@pam!mlgate", secret="sec-1"))
        store.set("pve-b", PveNodeToken(token_id="root@pam!mlgate", secret="sec-2"))

        mode = stat.S_IMODE(token_file.stat().st_mode)
        assert mode == 0o600

        reloaded = PveTokenStore(token_file).load_all()
        assert reloaded == {
            "pve-a": PveNodeToken(token_id="root@pam!mlgate", secret="sec-1"),
            "pve-b": PveNodeToken(token_id="root@pam!mlgate", secret="sec-2"),
        }

        assert store.remove("pve-a") is True
        assert store.remove("pve-a") is False
        assert store.get("pve-a") is None
        assert store.get("pve-b") is not None

    async def test_missing_node_token_raises(self, tmp_path: Path):
        store = PveTokenStore(tmp_path / "pve-tokens.json")
        hv = HttpxProxmoxHypervisor(store, sleep_fn=_instant_sleep)
        with pytest.raises(ExternalServiceError) as exc_info:
            await hv.get_vm_status(_sample_node(), vmid=100)
        assert "token" in str(exc_info.value).lower()


class TestHttpxProxmoxHypervisor:
    async def test_create_vm_full_flow_with_upid_and_qga_polling(self, tmp_path: Path):
        calls: list[tuple[str, str, dict[str, object]]] = []
        task_polls = 0
        qga_pings = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal task_polls, qga_pings
            assert (
                request.headers.get("Authorization")
                == "PVEAPIToken=mlgate@pve!api=test-secret-token"
            )
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))

            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path == "/nodes/pve-test-a/qemu/9001/clone":
                return httpx.Response(200, json={"data": "UPID:pve-test-a:0001:clone"})
            if path.startswith("/nodes/pve-test-a/tasks/") and path.endswith("/status"):
                task_polls += 1
                if task_polls == 1:
                    return httpx.Response(200, json={"data": {"status": "running"}})
                return httpx.Response(
                    200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
                )
            if path == "/nodes/pve-test-a/qemu/105/agent/ping":
                qga_pings += 1
                if qga_pings < 3:
                    return httpx.Response(
                        500,
                        json={"data": None, "errors": "QEMU guest agent not running"},
                    )
                return httpx.Response(200, json={"data": {}})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            task_poll_interval_s=0.01,
            qga_poll_interval_s=0.01,
            qga_poll_timeout_s=1.0,
        )
        node = _sample_node()
        cfg = CoreConfig(
            ml_gate_ip="192.168.250.2",
            smb_ip="192.168.250.3",
            gateway_ip="192.168.250.1",
            vm_subnet_cidr="192.168.248.0/22",
            corp_subnet_cidr="192.168.100.0/23",
        )
        fw_rules = build_vm_firewall_rules(cfg)

        await hv.create_vm(
            node,
            vmid=105,
            name="alice-1",
            template_vmid=9001,
            flavor=_sample_flavor(),
            image="default",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAAkey1", "ssh-ed25519 AAAAkey2"],
            assigned_gpus=[_sample_gpu(0)],
            extra_pools=node.extra_pools,
            firewall_rules=fw_rules,
        )

        methods_paths = [(m, p) for m, p, _ in calls]
        assert ("POST", "/nodes/pve-test-a/qemu/9001/clone") in methods_paths
        assert ("PUT", "/nodes/pve-test-a/qemu/105/resize") in methods_paths
        assert ("POST", "/cluster/mapping/pci") in methods_paths
        assert ("PUT", "/nodes/pve-test-a/qemu/105/config") in methods_paths
        assert ("PUT", "/nodes/pve-test-a/qemu/105/firewall/options") in methods_paths
        assert ("POST", "/nodes/pve-test-a/qemu/105/status/start") in methods_paths
        assert task_polls == 2
        assert qga_pings == 3

        mapping_post_body = next(
            b for m, p, b in calls if m == "POST" and p == "/cluster/mapping/pci"
        )
        assert mapping_post_body["id"] == "mlgate-gpu-0000-01-00-0"
        assert mapping_post_body["map"] == [
            "node=pve-test-a,path=0000:01:00.0,id=10de:2684,iommugroup=14,subsystem-id=10de:1234"
        ]

        clone_body = next(b for m, p, b in calls if p.endswith("/clone"))
        assert clone_body == {"newid": 105, "name": "alice-1", "full": 0}

        resize_body = next(b for m, p, b in calls if p.endswith("/resize"))
        assert resize_body == {"disk": "scsi0", "size": "150G"}

        cfg_body = next(b for m, p, b in calls if p.endswith("/105/config"))
        assert cfg_body["cpu"] == "host"
        assert cfg_body["cores"] == 8
        assert cfg_body["memory"] == 64 * 1024
        assert cfg_body["ciuser"] == "alice"
        assert cfg_body["ipconfig0"] == "ip=192.168.249.10/22,gw=192.168.250.1"
        assert cfg_body["nameserver"] == "192.168.250.1"
        assert urllib.parse.unquote(str(cfg_body["sshkeys"])) == (
            "ssh-ed25519 AAAAkey1\nssh-ed25519 AAAAkey2"
        )
        assert str(cfg_body["scsi1"]).startswith("fast:500")
        assert str(cfg_body["scsi2"]).startswith("hdd:2000")
        assert cfg_body["hostpci0"] == "mapping=mlgate-gpu-0000-01-00-0,pcie=1"

        fw_posted = [
            b for m, p, b in calls if m == "POST" and p.endswith("/firewall/rules")
        ]
        assert len(fw_posted) == len(fw_rules)
        assert all(r["pos"] == 0 for r in fw_posted)
        assert [r["comment"] for r in fw_posted] == [
            r["comment"] for r in reversed(fw_rules)
        ]

    async def test_create_vm_reuses_matching_pci_mapping_idempotently(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "mlgate-gpu-0000-01-00-0",
                                "type": "pci",
                                "map": [
                                    "id=10de:2684,iommugroup=14,node=pve-test-a,path=0000:01:00.0,subsystem-id=10de:1234"
                                ],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.create_vm(
            _sample_node(),
            vmid=105,
            name="alice-1",
            template_vmid=9001,
            flavor=_sample_flavor(),
            image="default",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            assigned_gpus=[_sample_gpu(0)],
            extra_pools={},
            firewall_rules=[],
        )

        assert not any(
            m in {"POST", "PUT"} and p.startswith("/cluster/mapping/pci")
            for m, p, _ in calls
        )
        cfg_body = next(b for m, p, b in calls if p.endswith("/105/config"))
        assert cfg_body["hostpci0"] == "mapping=mlgate-gpu-0000-01-00-0,pcie=1"

    async def test_create_vm_updates_drifted_pci_mapping(self, tmp_path: Path):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "mlgate-gpu-0000-01-00-0",
                                "type": "pci",
                                "map": [
                                    "id=10de:2684,iommugroup=99,node=pve-test-a,path=0000:01:00.0,subsystem-id=10de:1234"
                                ],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.create_vm(
            _sample_node(),
            vmid=105,
            name="alice-1",
            template_vmid=9001,
            flavor=_sample_flavor(),
            image="default",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            assigned_gpus=[_sample_gpu(0)],
            extra_pools={},
            firewall_rules=[],
        )

        put_body = next(
            b
            for m, p, b in calls
            if m == "PUT" and p == "/cluster/mapping/pci/mlgate-gpu-0000-01-00-0"
        )
        assert put_body["map"] == [
            "node=pve-test-a,path=0000:01:00.0,id=10de:2684,iommugroup=14,subsystem-id=10de:1234"
        ]
        assert "id" not in put_body

    async def test_create_vm_creates_pci_mapping_without_subsystem_id(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(
                    200, json={"data": _sample_pci_hardware(include_subsystem=False)}
                )
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.create_vm(
            _sample_node(),
            vmid=105,
            name="alice-1",
            template_vmid=9001,
            flavor=_sample_flavor(),
            image="default",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            assigned_gpus=[_sample_gpu(0)],
            extra_pools={},
            firewall_rules=[],
        )

        post_body = next(
            b for m, p, b in calls if m == "POST" and p == "/cluster/mapping/pci"
        )
        assert post_body["map"] == [
            "node=pve-test-a,path=0000:01:00.0,id=10de:2684,iommugroup=14"
        ]

    async def test_create_vm_maps_whole_slot_for_multifunction_discrete_gpu_and_updates_legacy_mapping(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []
        pci_hardware = [
            {
                "id": "0000:01:00.0",
                "class": "0x030000",
                "vendor": "0x10de",
                "device": "0x2c05",
                "iommugroup": 14,
                "subsystem_vendor": "0x1043",
                "subsystem_device": "0x8a0d",
            },
            {
                "id": "0000:01:00.1",
                "class": "0x040300",
                "vendor": "0x10de",
                "device": "0x22e9",
                "iommugroup": 14,
                "subsystem_vendor": "0x10de",
                "subsystem_device": "0x0000",
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": pci_hardware})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                # Simulate an existing single-function mapping that must be upgraded
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "mlgate-gpu-0000-01-00-0",
                                "type": "pci",
                                "map": [
                                    "node=pve-test-a,path=0000:01:00.0,id=10de:2c05,iommugroup=14,subsystem-id=1043:8a0d"
                                ],
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.create_vm(
            _sample_node(),
            vmid=105,
            name="alice-1",
            template_vmid=9001,
            flavor=_sample_flavor(),
            image="default",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            assigned_gpus=[
                NodeGpuInfo(
                    gpu_id="gpu-0",
                    gpu_type="rtx-5070ti",
                    pci_address="0000:01:00.0",
                    iommu_group=14,
                    vram_gb=16,
                )
            ],
            extra_pools={},
            firewall_rules=[],
        )

        put_body = next(
            b
            for m, p, b in calls
            if m == "PUT" and p == "/cluster/mapping/pci/mlgate-gpu-0000-01-00-0"
        )
        assert put_body["map"] == [
            "node=pve-test-a,path=0000:01:00,id=10de:2c05,iommugroup=14,subsystem-id=1043:8a0d"
        ]

    @pytest.mark.parametrize(
        "siblings",
        [
            # Ryzen APU: HDMI audio in separate IOMMU group + host PSP/USB (vendor 0x1022)
            [
                {
                    "id": "0000:71:00.1",
                    "class": "0x040300",
                    "vendor": "0x1002",
                    "device": "0x1640",
                    "iommugroup": 23,
                },
                {
                    "id": "0000:71:00.2",
                    "class": "0x108000",
                    "vendor": "0x1022",
                    "device": "0x15c7",
                    "iommugroup": 24,
                },
                {
                    "id": "0000:71:00.3",
                    "class": "0x0c0330",
                    "vendor": "0x1022",
                    "device": "0x15b9",
                    "iommugroup": 25,
                },
            ],
            # Same vendor & IOMMU group, but non-GPU/companion class (encryption controller)
            [
                {
                    "id": "0000:71:00.2",
                    "class": "0x108000",
                    "vendor": "0x1002",
                    "device": "0x15c7",
                    "iommugroup": 22,
                },
            ],
        ],
    )
    async def test_create_vm_keeps_single_function_mapping_for_apu_or_non_gpu_siblings(
        self, tmp_path: Path, siblings: list[dict[str, object]]
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []
        pci_hardware = [
            {
                "id": "0000:71:00.0",
                "class": "0x030000",
                "vendor": "0x1002",
                "device": "0x15bf",
                "iommugroup": 22,
                "subsystem_vendor": "0x1043",
                "subsystem_device": "0x8877",
            },
            *siblings,
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": pci_hardware})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.create_vm(
            _sample_node(),
            vmid=105,
            name="alice-1",
            template_vmid=9002,
            flavor=_sample_flavor(),
            image="desktop",
            ip_cidr="192.168.249.10/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            assigned_gpus=[
                NodeGpuInfo(
                    gpu_id="igpu-0",
                    gpu_type="amd-igpu",
                    pci_address="0000:71:00.0",
                    iommu_group=22,
                    vram_gb=0,
                )
            ],
            extra_pools={},
            firewall_rules=[],
        )

        post_body = next(
            b for m, p, b in calls if m == "POST" and p == "/cluster/mapping/pci"
        )
        assert post_body["map"] == [
            "node=pve-test-a,path=0000:71:00.0,id=1002:15bf,iommugroup=22,subsystem-id=1043:8877"
        ]

    @pytest.mark.parametrize(
        "pci_payload",
        [
            [],
            [{"id": "0000:01:00.0", "vendor": "0x10de", "iommugroup": 14}],
        ],
    )
    async def test_create_vm_fails_when_gpu_missing_or_incomplete_in_hardware_pci(
        self, tmp_path: Path, pci_payload: list[dict[str, object]]
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": pci_payload})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError) as exc_info:
            await hv.create_vm(
                _sample_node(),
                vmid=105,
                name="alice-1",
                template_vmid=9001,
                flavor=_sample_flavor(),
                image="default",
                ip_cidr="192.168.249.10/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAA"],
                assigned_gpus=[_sample_gpu(0)],
                extra_pools={},
                firewall_rules=[],
            )
        assert "0000:01:00.0" in str(exc_info.value)

    async def test_create_vm_upid_failure_and_qga_timeout(self, tmp_path: Path):
        def failed_task_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/clone"):
                return httpx.Response(200, json={"data": "UPID:pve-test-a:fail"})
            if "/tasks/" in path:
                return httpx.Response(
                    200,
                    json={"data": {"status": "stopped", "exitstatus": "clone failed"}},
                )
            return httpx.Response(200, json={"data": None})

        hv_fail = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(failed_task_handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError) as exc_info:
            await hv_fail.create_vm(
                _sample_node(),
                vmid=105,
                name="alice-1",
                template_vmid=9001,
                flavor=_sample_flavor(),
                image="default",
                ip_cidr="192.168.249.10/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAA"],
                assigned_gpus=[_sample_gpu(0)],
                extra_pools={},
                firewall_rules=[],
            )
        assert "clone failed" in str(exc_info.value)

        def qga_timeout_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/agent/ping"):
                return httpx.Response(500, json={"data": None})
            return httpx.Response(200, json={"data": None})

        hv_timeout = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(qga_timeout_handler),
            sleep_fn=_instant_sleep,
            qga_poll_timeout_s=0.05,
            qga_poll_interval_s=0.02,
        )
        with pytest.raises(ExternalServiceError) as exc_info2:
            await hv_timeout.create_vm(
                _sample_node(),
                vmid=105,
                name="alice-1",
                template_vmid=9001,
                flavor=_sample_flavor(),
                image="default",
                ip_cidr="192.168.249.10/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAA"],
                assigned_gpus=[_sample_gpu(0)],
                extra_pools={},
                firewall_rules=[],
            )
        assert "timed out" in str(exc_info2.value).lower()

    async def test_start_vm_reconfigures_gpus_and_deletes_stale_hostpci(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cores": 16,
                            "memory": 131072,
                            "hostpci0": "mapping=mlgate-gpu-0000-01-00-0,pcie=1",
                            "hostpci1": "mapping=mlgate-gpu-0000-02-00-0,pcie=1",
                        }
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.start_vm(
            _sample_node(),
            vmid=105,
            flavor=_sample_flavor(),
            assigned_gpus=[_sample_gpu(0)],
        )

        assert any(m == "POST" and p == "/cluster/mapping/pci" for m, p, _ in calls)
        put_body = next(
            b for m, p, b in calls if m == "PUT" and p.endswith("/105/config")
        )
        assert put_body["cpu"] == "host"
        assert put_body["cores"] == 8
        assert put_body["memory"] == 64 * 1024
        assert put_body["hostpci0"] == "mapping=mlgate-gpu-0000-01-00-0,pcie=1"
        assert put_body["delete"] == "hostpci1"
        assert ("POST", "/nodes/pve-test-a/qemu/105/status/start", {}) in calls
        assert ("POST", "/nodes/pve-test-a/qemu/105/agent/ping", {}) in calls

    async def test_start_vm_skips_pci_mapping_when_no_gpus_assigned(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            calls.append((request.method, path, _json_body(request)))
            if path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(200, json={"data": {"cores": 4, "memory": 4096}})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.start_vm(
            _sample_node(),
            vmid=105,
            flavor=_sample_flavor(),
            assigned_gpus=(),
        )

        assert not any(
            p.endswith("/hardware/pci") or p.startswith("/cluster/mapping/pci")
            for _, p, _ in calls
        )
        put_body = next(
            b for m, p, b in calls if m == "PUT" and p.endswith("/105/config")
        )
        assert put_body["cpu"] == "host"

    async def test_start_vm_stops_stale_running_vm_before_reconfiguring_and_starting(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []
        vm_running = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal vm_running
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/status/current"):
                return httpx.Response(
                    200,
                    json={"data": {"status": "running" if vm_running else "stopped"}},
                )
            if request.method == "POST" and path.endswith("/status/shutdown"):
                vm_running = False
                return httpx.Response(200, json={"data": None})
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(200, json={"data": {"cores": 4, "memory": 4096}})
            if request.method == "POST" and path.endswith("/status/start"):
                if vm_running:
                    return httpx.Response(
                        500, json={"data": None, "errors": "VM 105 already running"}
                    )
                vm_running = True
                return httpx.Response(200, json={"data": None})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.start_vm(
            _sample_node(),
            vmid=105,
            flavor=_sample_flavor(),
            assigned_gpus=[_sample_gpu(0)],
        )

        ordered = [(m, p) for m, p, _ in calls]
        shut_idx = ordered.index(("POST", "/nodes/pve-test-a/qemu/105/status/shutdown"))
        cfg_idx = ordered.index(("PUT", "/nodes/pve-test-a/qemu/105/config"))
        start_idx = ordered.index(("POST", "/nodes/pve-test-a/qemu/105/status/start"))
        assert shut_idx < cfg_idx < start_idx

    async def test_shutdown_vm_graceful_and_forced_fallback_detach_gpus(
        self, tmp_path: Path
    ):
        # Graceful path
        graceful_calls: list[tuple[str, str, dict[str, object]]] = []
        status_checks = 0

        def graceful_handler(request: httpx.Request) -> httpx.Response:
            nonlocal status_checks
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            graceful_calls.append((request.method, path, body))
            if path.endswith("/status/current"):
                status_checks += 1
                state = "running" if status_checks == 1 else "stopped"
                return httpx.Response(200, json={"data": {"status": state}})
            if request.method == "GET" and path.endswith("/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "hostpci0": "mapping=mlgate-gpu-0000-01-00-0,pcie=1",
                            "hostpci1": "mapping=mlgate-gpu-0000-02-00-0,pcie=1",
                        }
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(graceful_handler),
            sleep_fn=_instant_sleep,
        )
        await hv.shutdown_vm(_sample_node(), vmid=105, timeout_s=30)

        assert not any(p.endswith("/status/stop") for _, p, _ in graceful_calls)
        detach = next(
            b for m, p, b in graceful_calls if m == "PUT" and p.endswith("/config")
        )
        assert detach == {"delete": "hostpci0,hostpci1"}

        # Forced fallback path when ACPI shutdown does not stop VM within timeout
        forced_calls: list[tuple[str, str, dict[str, object]]] = []

        def forced_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            forced_calls.append((request.method, path, body))
            if path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "running"}})
            if request.method == "GET" and path.endswith("/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {"hostpci0": "mapping=mlgate-gpu-0000-01-00-0,pcie=1"}
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv_forced = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(forced_handler),
            sleep_fn=_instant_sleep,
            task_poll_interval_s=0.5,
        )
        await hv_forced.shutdown_vm(_sample_node(), vmid=105, timeout_s=1)

        assert any(p.endswith("/status/shutdown") for _, p, _ in forced_calls)
        assert any(p.endswith("/status/stop") for _, p, _ in forced_calls)
        detach2 = next(
            b for m, p, b in forced_calls if m == "PUT" and p.endswith("/config")
        )
        assert detach2 == {"delete": "hostpci0"}

    async def test_clone_vm_detaches_extra_disks_around_full_clone_and_reattaches(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "scsi0": "local-zfs:vm-105-disk-0,size=150G",
                            "scsi1": "fast:vm-105-disk-0,size=500G",
                            "scsi2": "hdd:vm-105-disk-0,size=2000G",
                        }
                    },
                )
            if path == "/nodes/pve-test-a/qemu/105/clone":
                return httpx.Response(200, json={"data": "UPID:pve-test-a:clone"})
            if "/tasks/" in path:
                return httpx.Response(
                    200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
                )
            if request.method == "GET" and path.endswith("/106/firewall/rules"):
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"pos": 0, "type": "out", "action": "DROP"},
                            {"pos": 1, "type": "in", "action": "ACCEPT"},
                        ]
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()
        await hv.clone_vm(
            node,
            source_vmid=105,
            new_vmid=106,
            new_name="alice-copy",
            ip_cidr="192.168.249.11/22",
            gateway="192.168.250.1",
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA"],
            extra_pools=node.extra_pools,
            firewall_rules=[{"type": "out", "action": "ACCEPT", "enable": 1}],
        )

        put_105 = [b for m, p, b in calls if m == "PUT" and p.endswith("/105/config")]
        assert put_105[0] == {"delete": "scsi1,scsi2"}
        assert put_105[1] == {
            "scsi1": "fast:vm-105-disk-0,size=500G",
            "scsi2": "hdd:vm-105-disk-0,size=2000G",
        }
        idx_detach = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "PUT" and p.endswith("/105/config")
        )
        idx_clone = next(
            i for i, (_, p, _) in enumerate(calls) if p.endswith("/105/clone")
        )
        idx_reattach = next(
            i
            for i, (m, p, b) in enumerate(calls)
            if m == "PUT" and p.endswith("/105/config") and "scsi1" in b
        )
        assert idx_detach < idx_clone < idx_reattach

        clone_body = calls[idx_clone][2]
        assert clone_body == {
            "newid": 106,
            "name": "alice-copy",
            "full": 1,
            "storage": "local-zfs",
        }

        put_106 = next(
            b for m, p, b in calls if m == "PUT" and p.endswith("/106/config")
        )
        assert put_106["ipconfig0"] == "ip=192.168.249.11/22,gw=192.168.250.1"
        assert str(put_106["scsi1"]).startswith("fast:500")
        assert str(put_106["scsi2"]).startswith("hdd:2000")

        fw_ops_106 = [
            (m, p, b)
            for m, p, b in calls
            if p.startswith("/nodes/pve-test-a/qemu/106/firewall/")
        ]
        assert [(m, p) for m, p, _ in fw_ops_106] == [
            ("GET", "/nodes/pve-test-a/qemu/106/firewall/rules"),
            ("PUT", "/nodes/pve-test-a/qemu/106/firewall/options"),
            ("POST", "/nodes/pve-test-a/qemu/106/firewall/rules"),
            ("DELETE", "/nodes/pve-test-a/qemu/106/firewall/rules/2"),
            ("DELETE", "/nodes/pve-test-a/qemu/106/firewall/rules/1"),
        ]

    async def test_clone_vm_reattaches_source_disks_even_when_clone_fails(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(
                    200,
                    json={"data": {"scsi1": "fast:vm-105-disk-0,size=500G"}},
                )
            if path.endswith("/105/clone"):
                return httpx.Response(500, text="clone disk full")
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError):
            await hv.clone_vm(
                _sample_node(),
                source_vmid=105,
                new_vmid=106,
                new_name="alice-copy",
                ip_cidr="192.168.249.11/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAA"],
                extra_pools={},
                firewall_rules=[],
            )

        put_105 = [b for m, p, b in calls if m == "PUT" and p.endswith("/105/config")]
        assert put_105 == [
            {"delete": "scsi1"},
            {"scsi1": "fast:vm-105-disk-0,size=500G"},
        ]

    async def test_destroy_vm_and_get_vm_status(self, tmp_path: Path):
        calls: list[tuple[str, str, dict[str, str], dict[str, object]]] = []
        status_105_polls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal status_105_polls
            path = request.url.path.removeprefix("/api2/json")
            calls.append(
                (request.method, path, dict(request.url.params), _json_body(request))
            )
            if path.endswith("/105/status/current"):
                status_105_polls += 1
                state = "running" if status_105_polls <= 2 else "stopped"
                return httpx.Response(200, json={"data": {"status": state}})
            if path.endswith("/106/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if path.endswith("/107/status/current"):
                return httpx.Response(
                    500,
                    text="Configuration file 'nodes/pve-test-a/qemu-server/107.conf' does not exist",
                )
            if path.endswith("/108/status/current"):
                return httpx.Response(404, json={"data": None})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            destroy_shutdown_timeout_s=30,
        )
        node = _sample_node()
        assert await hv.get_vm_status(node, vmid=105) == "running"
        assert await hv.get_vm_status(node, vmid=106) == "stopped"
        assert await hv.get_vm_status(node, vmid=107) == "missing"
        assert await hv.get_vm_status(node, vmid=108) == "missing"

        # Running VM: graceful ACPI/QGA shutdown without hard status/stop, then purge
        calls.clear()
        await hv.destroy_vm(node, vmid=105)
        assert (
            "POST",
            "/nodes/pve-test-a/qemu/105/status/shutdown",
            {},
            {"timeout": 30},
        ) in calls
        assert not any(p.endswith("/status/stop") for _, p, _, _ in calls)
        assert (
            "DELETE",
            "/nodes/pve-test-a/qemu/105",
            {"purge": "1", "destroy-unreferenced-disks": "1"},
            {},
        ) in calls

        # Stopped VM: directly DELETE without shutdown or stop
        calls.clear()
        await hv.destroy_vm(node, vmid=106)
        assert not any(
            p.endswith(("/status/shutdown", "/status/stop")) for _, p, _, _ in calls
        )
        assert (
            "DELETE",
            "/nodes/pve-test-a/qemu/106",
            {"purge": "1", "destroy-unreferenced-disks": "1"},
            {},
        ) in calls

        # Missing VM: no-op
        calls.clear()
        await hv.destroy_vm(node, vmid=107)
        assert not any(m == "DELETE" for m, _, _, _ in calls)

    @pytest.mark.parametrize("failure_mode", ["timeout", "shutdown_error"])
    async def test_destroy_vm_falls_back_to_forced_stop_when_graceful_shutdown_fails(
        self, tmp_path: Path, failure_mode: str
    ):
        calls: list[tuple[str, str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            calls.append((request.method, path, dict(request.url.params)))
            if path.endswith("/105/status/current"):
                return httpx.Response(200, json={"data": {"status": "running"}})
            if failure_mode == "shutdown_error" and path.endswith(
                "/105/status/shutdown"
            ):
                return httpx.Response(500, text="ACPI shutdown failed")
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            task_poll_interval_s=0.5,
            destroy_shutdown_timeout_s=1,
        )
        await hv.destroy_vm(_sample_node(), vmid=105)

        idx_shutdown = next(
            i for i, (_, p, _) in enumerate(calls) if p.endswith("/status/shutdown")
        )
        idx_stop = next(
            i for i, (_, p, _) in enumerate(calls) if p.endswith("/status/stop")
        )
        idx_delete = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "DELETE" and p == "/nodes/pve-test-a/qemu/105"
        )
        assert idx_shutdown < idx_stop < idx_delete

    async def test_sync_ssh_keys_configure_guest_and_setup_desktop(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path.endswith("/agent/exec"):
                return httpx.Response(200, json={"data": {"pid": 4242}})
            if path.endswith("/agent/exec-status"):
                return httpx.Response(
                    200,
                    json={"data": {"exited": 1, "exitcode": 0, "out-data": ""}},
                )
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {"ipconfig0": "ip=192.168.249.15/22,gw=192.168.250.1"}
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()

        await hv.sync_ssh_keys(
            node,
            vmid=105,
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA1"],
            is_running=False,
        )
        put_body = next(
            b for m, p, b in calls if m == "PUT" and p.endswith("/105/config")
        )
        assert urllib.parse.unquote(str(put_body["sshkeys"])) == "ssh-ed25519 AAAA1"

        calls.clear()
        await hv.sync_ssh_keys(
            node,
            vmid=105,
            username="alice",
            ssh_keys=["ssh-ed25519 AAAA1", "ssh-ed25519 AAAA2"],
            is_running=True,
        )
        exec_body = next(b for m, p, b in calls if p.endswith("/agent/exec"))
        assert "extra-args" not in exec_body
        exec_cmd = cast(list[str], exec_body["command"])
        assert exec_cmd[0] == "/bin/sh"
        assert exec_cmd[-1] == "alice"
        assert "ssh-ed25519 AAAA2" in str(exec_body["input-data"])

        calls.clear()
        await hv.configure_guest(
            node,
            vmid=105,
            username="alice",
            uid=20001,
            image="default",
            smb_ip="192.168.250.3",
            smb_secret="s3cr3t",
            regenerate_identity=True,
            gpu_power_limits={"rtx4090": 300},
        )
        file_write_idx = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "POST" and p.endswith("/agent/file-write")
        )
        guest_exec_idx = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "POST" and p.endswith("/agent/exec")
        )
        assert file_write_idx < guest_exec_idx
        file_write_body = calls[file_write_idx][2]
        expected_b64 = base64.b64encode(
            load_guest_init_script().encode("utf-8")
        ).decode("ascii")
        assert file_write_body == {
            "file": "/usr/local/sbin/mlgate-guest-init",
            "content": expected_b64,
            "encode": 0,
        }
        guest_exec = calls[guest_exec_idx][2]
        assert "extra-args" not in guest_exec
        assert guest_exec["command"] == [
            "/usr/local/sbin/mlgate-guest-init",
            "--json-stdin",
        ]
        parsed_stdin = cast(
            dict[str, object], json.loads(str(guest_exec["input-data"]))
        )
        assert parsed_stdin == {
            "username": "alice",
            "uid": 20001,
            "image": "default",
            "smb_ip": "192.168.250.3",
            "smb_secret": "s3cr3t",
            "regenerate_identity": True,
            "gpu_power_limits": {"rtx4090": 300},
        }

        calls.clear()
        creds = await hv.setup_desktop(node, vmid=105, username="alice")
        file_writes = [
            (i, b)
            for i, (m, p, b) in enumerate(calls)
            if m == "POST" and p.endswith("/agent/file-write")
        ]
        desk_exec_idx = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "POST" and p.endswith("/agent/exec")
        )
        assert len(file_writes) == 2
        assert all(idx < desk_exec_idx for idx, _ in file_writes)
        assert file_writes[0][1] == {
            "file": "/usr/local/sbin/mlgate-virtual-display",
            "content": base64.b64encode(
                load_virtual_display_script().encode("utf-8")
            ).decode("ascii"),
            "encode": 0,
        }
        assert file_writes[1][1] == {
            "file": "/usr/local/sbin/mlgate-desktop-init",
            "content": base64.b64encode(
                load_desktop_init_script().encode("utf-8")
            ).decode("ascii"),
            "encode": 0,
        }
        desk_exec = calls[desk_exec_idx][2]
        assert "extra-args" not in desk_exec
        assert desk_exec["command"] == [
            "/usr/local/sbin/mlgate-desktop-init",
            "--json-stdin",
        ]
        desk_stdin = cast(dict[str, object], json.loads(str(desk_exec["input-data"])))
        assert desk_stdin == {"username": "alice"}
        assert creds.username == "alice"
        assert creds.ip == "192.168.249.15"
        assert creds.password == ""

        calls.clear()
        creds_reset = await hv.setup_desktop(
            node, vmid=105, username="alice", reset_password=True
        )
        desk_exec_reset = next(b for m, p, b in calls if p.endswith("/agent/exec"))
        desk_stdin_reset = cast(
            dict[str, object], json.loads(str(desk_exec_reset["input-data"]))
        )
        assert desk_stdin_reset["username"] == "alice"
        assert "display_gpu_index" not in desk_stdin_reset
        assert (
            isinstance(desk_stdin_reset["password"], str)
            and len(desk_stdin_reset["password"]) >= 16
        )
        assert creds_reset.username == "alice"
        assert creds_reset.ip == "192.168.249.15"
        assert creds_reset.password == desk_stdin_reset["password"]

        calls.clear()
        creds_gpu = await hv.setup_desktop(
            node, vmid=105, username="alice", display_gpu_index=1
        )
        desk_exec_2 = next(b for m, p, b in calls if p.endswith("/agent/exec"))
        desk_stdin_2 = cast(
            dict[str, object], json.loads(str(desk_exec_2["input-data"]))
        )
        assert desk_stdin_2 == {"username": "alice", "display_gpu_index": 1}
        assert creds_gpu.password == ""

    async def test_enforce_gpu_power_limits_executes_qga_and_parses_result(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []
        payload = {
            "gpus": [
                {
                    "index": 0,
                    "name": "NVIDIA GeForce RTX 4090",
                    "target_watts": 300,
                    "previous_watts": 450.0,
                    "applied_watts": 300.0,
                    "changed": True,
                    "reset_ok": True,
                    "error": None,
                }
            ],
            "config_tampered": False,
        }

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path.endswith("/agent/exec"):
                return httpx.Response(200, json={"data": {"pid": 5150}})
            if path.endswith("/agent/exec-status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "exited": 1,
                            "exitcode": 0,
                            "out-data": json.dumps(payload),
                        }
                    },
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        res = await hv.enforce_gpu_power_limits(
            _sample_node(),
            vmid=105,
            gpu_power_limits={"rtx4090": 300},
        )
        assert not any(p.endswith("/agent/ping") for _, p, _ in calls)
        exec_body = next(b for _, p, b in calls if p.endswith("/agent/exec"))
        assert exec_body["command"] == [
            "/usr/local/sbin/mlgate-gpu-power-limit",
            "--enforce",
            "--json-stdin",
        ]
        assert json.loads(str(exec_body["input-data"])) == {"limits": {"rtx4090": 300}}
        assert res.config_tampered is False
        assert len(res.gpus) == 1
        assert res.gpus[0].target_watts == 300
        assert res.gpus[0].previous_watts == 450.0
        assert res.gpus[0].applied_watts == 300.0
        assert res.gpus[0].changed is True
        assert res.gpus[0].reset_ok is True

    @pytest.mark.parametrize(
        "bad_out",
        [
            "",
            "not-json",
            "{}",
            json.dumps({"gpus": [], "config_tampered": False}),
            json.dumps(
                {"gpus": [{"index": 0, "target_watts": 300}], "config_tampered": False}
            ),
        ],
    )
    async def test_enforce_gpu_power_limits_rejects_malformed_or_empty_output(
        self, tmp_path: Path, bad_out: str
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/agent/exec"):
                return httpx.Response(200, json={"data": {"pid": 5151}})
            if path.endswith("/agent/exec-status"):
                return httpx.Response(
                    200,
                    json={"data": {"exited": 1, "exitcode": 0, "out-data": bad_out}},
                )
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError):
            await hv.enforce_gpu_power_limits(
                _sample_node(),
                vmid=105,
                gpu_power_limits={"rtx4090": 300},
            )

    async def test_get_node_storage_filters_tracked_pools(self, tmp_path: Path):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"storage": "local", "used": 100, "total": 1000},
                        {"storage": "hdd", "used": 500, "total": 5000},
                        {"storage": "local-zfs", "used": 200, "total": 2000},
                        {"storage": "fast", "used": 300, "total": 3000},
                    ]
                },
            )

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        metrics = await hv.get_node_storage(_sample_node())
        assert [(m.pool, m.used_bytes, m.total_bytes) for m in metrics] == [
            ("local-zfs", 200, 2000),
            ("fast", 300, 3000),
            ("hdd", 500, 5000),
        ]

    async def test_get_node_vm_disks_aggregates_tracked_pools_and_handles_optional_used(
        self, tmp_path: Path
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api2/json/nodes/pve-test-a/storage":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {"storage": "local"},
                            {"storage": "local-zfs"},
                            {"storage": "fast"},
                            {"storage": "hdd"},
                        ]
                    },
                )
            if path == "/api2/json/nodes/pve-test-a/storage/local-zfs/content":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "vmid": 100,
                                "volid": "local-zfs:vm-100-disk-0",
                                "size": 100 * 1024**3,
                                "used": 12 * 1024**3,
                            },
                            {
                                "vmid": 100,
                                "volid": "local-zfs:vm-100-disk-1",
                                "size": 4 * 1024**2,
                                "used": 1 * 1024**2,
                            },
                            {
                                "vmid": 101,
                                "volid": "local-zfs:vm-101-disk-0",
                                "size": 120 * 1024**3,
                                "used": 8 * 1024**3,
                            },
                        ]
                    },
                )
            if path == "/api2/json/nodes/pve-test-a/storage/fast/content":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "vmid": 100,
                                "volid": "fast:vm-100-disk-0",
                                "size": 500 * 1024**3,
                                "used": 6 * 1024**3,
                            }
                        ]
                    },
                )
            if path == "/api2/json/nodes/pve-test-a/storage/hdd/content":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "vmid": 101,
                                "volid": "hdd:vm-101-disk-0",
                                "size": 2000 * 1024**3,
                            }
                        ]
                    },
                )
            return httpx.Response(404, text="not found")

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        disks = await hv.get_node_vm_disks(_sample_node())
        assert set(disks.keys()) == {100, 101}
        d100 = disks[100]
        assert d100.used_bytes == 18 * 1024**3 + 1 * 1024**2
        assert d100.allocated_bytes == 600 * 1024**3 + 4 * 1024**2
        assert d100.used_partial is False
        assert [p.pool for p in d100.pools] == ["local-zfs", "fast"]

        d101 = disks[101]
        assert d101.used_bytes == 8 * 1024**3
        assert d101.allocated_bytes == 2120 * 1024**3
        assert d101.used_partial is True
        assert [p.pool for p in d101.pools] == ["local-zfs", "hdd"]
        assert d101.pools[1].used_bytes is None

    @pytest.mark.parametrize(
        ("pci_devices", "extra_pci", "expected_ids", "expected_isolated"),
        [
            (
                (),
                [
                    {
                        "id": "0000:05:00.0",
                        "class": "0x030000",
                        "vendor": "0x1a03",
                        "vendor_name": "ASPEED Technology, Inc.",
                        "device_name": "ASPEED Graphics Family",
                        "iommugroup": 5,
                    },
                    {
                        "id": "0000:01:00.1",
                        "class": "0x040300",
                        "vendor": "0x10de",
                        "device_name": "Audio",
                        "iommugroup": 14,
                    },
                    {
                        "id": "0000:00:01.0",
                        "class": "0x060400",
                        "vendor": "0x8086",
                        "device_name": "PCIe Root Port",
                        "iommugroup": 14,
                    },
                ],
                ("0000:01:00.0", "0000:02:00.0"),
                True,
            ),
            (
                ("01:00.0",),
                [],
                ("0000:01:00.0",),
                True,
            ),
            (
                (),
                [
                    {
                        "id": "0000:08:00.0",
                        "class": "0x020000",
                        "vendor": "0x8086",
                        "device_name": "Ethernet Controller",
                        "iommugroup": 14,
                    }
                ],
                ("0000:01:00.0", "0000:02:00.0"),
                False,
            ),
        ],
    )
    async def test_probe_node_inventory_filters_and_checks_iommu(
        self,
        tmp_path: Path,
        pci_devices: tuple[str, ...],
        extra_pci: list[dict[str, object]],
        expected_ids: tuple[str, ...],
        expected_isolated: bool,
    ):
        base_pci: list[dict[str, object]] = [
            {
                "id": "0000:01:00.0",
                "class": "0x030000",
                "vendor": "0x10de",
                "vendor_name": "NVIDIA Corporation",
                "device_name": "AD102 [GeForce RTX 4090]",
                "iommugroup": 14,
            },
            {
                "id": "0000:02:00.0",
                "class": "0x030200",
                "vendor": "0x10de",
                "vendor_name": "NVIDIA Corporation",
                "device_name": "AD102 [GeForce RTX 4090]",
                "iommugroup": 15,
            },
            *extra_pci,
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {
                                "cpus": 32,
                                "model": "AMD Ryzen 9 7950X 16-Core Processor",
                            },
                            "memory": {"total": 128 * (1024**3)},
                        }
                    },
                )
            if path.endswith("/hardware/pci"):
                return httpx.Response(200, json={"data": base_pci})
            return httpx.Response(404, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        inv = await hv.probe_node_inventory(_sample_node(), pci_devices=pci_devices)
        assert inv.cpu_cores == 32
        assert inv.cpu_model == "AMD Ryzen 9 7950X 16-Core Processor"
        assert inv.ram_gb == 128
        assert tuple(g.pci_address for g in inv.gpus) == expected_ids
        assert all(g.gpu_type == "rtx-4090" for g in inv.gpus)
        assert inv.iommu_isolated is expected_isolated

    async def test_probe_node_inventory_allows_shared_gpu_group_unless_unrelated_device_present(
        self, tmp_path: Path
    ):
        def shared_gpu_only_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "RTX 4060",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:01:00.1",
                            "class": "0x040300",
                            "vendor": "0x10de",
                            "device_name": "Audio",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:02:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "RTX 4060",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:02:00.1",
                            "class": "0x040300",
                            "vendor": "0x10de",
                            "device_name": "Audio",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:00:01.0",
                            "class": "0x060400",
                            "vendor": "0x8086",
                            "device_name": "PCIe Bridge",
                            "iommugroup": 14,
                        },
                    ]
                },
            )

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(shared_gpu_only_handler),
            sleep_fn=_instant_sleep,
        )
        inv = await hv.probe_node_inventory(_sample_node(gpus={"rtx-4060": 2}))
        assert len(inv.gpus) == 2
        assert inv.iommu_isolated is True

        def contaminated_group_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "RTX 4060",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:02:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "RTX 4060",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:07:00.0",
                            "class": "0x010802",
                            "vendor": "0x144d",
                            "device_name": "NVMe SSD Controller",
                            "iommugroup": 14,
                        },
                    ]
                },
            )

        hv_bad = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(contaminated_group_handler),
            sleep_fn=_instant_sleep,
        )
        inv_bad = await hv_bad.probe_node_inventory(_sample_node(gpus={"rtx-4060": 2}))
        assert len(inv_bad.gpus) == 2
        assert inv_bad.iommu_isolated is False

    async def test_probe_node_inventory_handles_desktop_display_pci_aux_igpu_and_shared_dgpu(
        self, tmp_path: Path
    ):
        # 1. RTX 5070 Ti + AMD Ryzen 8700G iGPU (both 10de and 1002 present):
        #    desktop_display_pci separates iGPU into inventory.desktop_display_gpu
        #    without counting it in compute inventory.gpus.
        def handler_5070ti_igpu(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "vendor_name": "NVIDIA Corporation",
                            "device_name": "GB203 [GeForce RTX 5070 Ti]",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:c6:00.0",
                            "class": "0x030000",
                            "vendor": "0x1002",
                            "vendor_name": "Advanced Micro Devices, Inc.",
                            "device_name": "Phoenix3 [Radeon 780M]",
                            "iommugroup": 25,
                        },
                        {
                            "id": "0000:c6:00.1",
                            "class": "0x040300",
                            "vendor": "0x1002",
                            "device_name": "Rembrandt Radeon High Definition Audio",
                            "iommugroup": 25,
                        },
                    ]
                },
            )

        hv_igpu = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_5070ti_igpu),
            sleep_fn=_instant_sleep,
        )
        inv_igpu = await hv_igpu.probe_node_inventory(
            _sample_node(gpus={"rtx-5070ti": 1}),
            desktop_display_pci="0000:c6:00.0",
        )
        assert len(inv_igpu.gpus) == 1
        assert inv_igpu.gpus[0].pci_address == "0000:01:00.0"
        assert inv_igpu.gpus[0].gpu_type == "rtx-5070ti"
        assert inv_igpu.desktop_display_gpu is not None
        assert inv_igpu.desktop_display_gpu.pci_address == "0000:c6:00.0"
        assert inv_igpu.desktop_display_gpu.iommu_group == 25
        assert inv_igpu.iommu_isolated is True

        # 2. Dual RTX 4060 where PCIe x4 card (0000:05:00.0) is desktop_display_pci:
        #    both stay in compute inventory.gpus, and desktop_display_gpu references the x4 card.
        def handler_dual_4060(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 24},
                            "memory": {"total": 128 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "AD107 [GeForce RTX 4060]",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:05:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "AD107 [GeForce RTX 4060]",
                            "iommugroup": 18,
                        },
                    ]
                },
            )

        hv_dual = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_dual_4060),
            sleep_fn=_instant_sleep,
        )
        inv_dual = await hv_dual.probe_node_inventory(
            _sample_node(gpus={"rtx-4060": 2}),
            desktop_display_pci="0000:05:00.0",
        )
        assert [g.pci_address for g in inv_dual.gpus] == [
            "0000:01:00.0",
            "0000:05:00.0",
        ]
        assert inv_dual.desktop_display_gpu is not None
        assert inv_dual.desktop_display_gpu.pci_address == "0000:05:00.0"
        assert inv_dual.iommu_isolated is True

        # 3. Contaminated IOMMU group on auxiliary desktop_display_pci fails isolation
        def handler_igpu_contaminated(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "GB203 [GeForce RTX 5070 Ti]",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:c6:00.0",
                            "class": "0x030000",
                            "vendor": "0x1002",
                            "device_name": "Phoenix3 [Radeon 780M]",
                            "iommugroup": 25,
                        },
                        {
                            "id": "0000:c7:00.0",
                            "class": "0x0c0330",
                            "vendor": "0x1022",
                            "device_name": "USB 3.1 Host Controller",
                            "iommugroup": 25,
                        },
                    ]
                },
            )

        hv_bad_igpu = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_igpu_contaminated),
            sleep_fn=_instant_sleep,
        )
        inv_bad_igpu = await hv_bad_igpu.probe_node_inventory(
            _sample_node(gpus={"rtx-5070ti": 1}),
            desktop_display_pci="0000:c6:00.0",
        )
        assert inv_bad_igpu.iommu_isolated is False

        # 4. Same-slot APU sibling with different vendor (e.g. AMD 1022 USB xHCI at c6:00.3)
        #    in the iGPU IOMMU group must fail isolation rather than being treated as GPU peer.
        def handler_same_slot_usb(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "GB203 [GeForce RTX 5070 Ti]",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:c6:00.0",
                            "class": "0x030000",
                            "vendor": "0x1002",
                            "device_name": "Phoenix3 [Radeon 780M]",
                            "iommugroup": 25,
                        },
                        {
                            "id": "0000:c6:00.3",
                            "class": "0x0c0330",
                            "vendor": "0x1022",
                            "device_name": "AMD USB 3.1 Host Controller",
                            "iommugroup": 25,
                        },
                    ]
                },
            )

        hv_same_slot_usb = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_same_slot_usb),
            sleep_fn=_instant_sleep,
        )
        inv_same_slot_usb = await hv_same_slot_usb.probe_node_inventory(
            _sample_node(gpus={"rtx-5070ti": 1}),
            desktop_display_pci="0000:c6:00.0",
        )
        assert inv_same_slot_usb.iommu_isolated is False

        # 5. Missing compute dGPU must NOT misclassify AMD 8700G iGPU as rtx-5070ti
        def handler_missing_dgpu(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:c6:00.0",
                            "class": "0x030000",
                            "vendor": "0x1002",
                            "device_name": "Phoenix3 [Radeon 780M]",
                            "iommugroup": 25,
                        }
                    ]
                },
            )

        hv_missing = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_missing_dgpu),
            sleep_fn=_instant_sleep,
        )
        inv_missing = await hv_missing.probe_node_inventory(
            _sample_node(gpus={"rtx-5070ti": 1}),
            desktop_display_pci="0000:c6:00.0",
            gpu_types={
                "rtx-5070ti": GpuTypeDef(name="rtx-5070ti", vendor="nvidia", vram_gb=16)
            },
        )
        assert inv_missing.gpus == ()
        assert inv_missing.desktop_display_gpu is not None
        assert inv_missing.desktop_display_gpu.pci_address == "0000:c6:00.0"

        # 6. Auxiliary iGPU sharing an IOMMU group with compute GPU fails isolation
        def handler_shared_aux_group(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            if path.endswith("/status"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cpuinfo": {"cpus": 16},
                            "memory": {"total": 64 * (1024**3)},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0000:01:00.0",
                            "class": "0x030000",
                            "vendor": "0x10de",
                            "device_name": "GB203 [GeForce RTX 5070 Ti]",
                            "iommugroup": 14,
                        },
                        {
                            "id": "0000:c6:00.0",
                            "class": "0x030000",
                            "vendor": "0x1002",
                            "device_name": "Phoenix3 [Radeon 780M]",
                            "iommugroup": 14,
                        },
                    ]
                },
            )

        hv_shared_aux = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler_shared_aux_group),
            sleep_fn=_instant_sleep,
        )
        inv_shared_aux = await hv_shared_aux.probe_node_inventory(
            _sample_node(gpus={"rtx-5070ti": 1}),
            desktop_display_pci="0000:c6:00.0",
            gpu_types={
                "rtx-5070ti": GpuTypeDef(name="rtx-5070ti", vendor="nvidia", vram_gb=16)
            },
        )
        assert inv_shared_aux.iommu_isolated is False

    async def test_rename_vm_updates_config_name_and_waits_for_upid(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []
        task_polls = 0
        responses: list[object] = ["UPID:pve-test-a:0001:rename", None]

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal task_polls
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if request.method == "PUT" and path == "/nodes/pve-test-a/qemu/105/config":
                return httpx.Response(200, json={"data": responses.pop(0)})
            if path.startswith("/nodes/pve-test-a/tasks/") and path.endswith("/status"):
                task_polls += 1
                return httpx.Response(
                    200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
                )
            return httpx.Response(404)

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
            task_poll_interval_s=0.01,
        )
        # Async UPID response waits for task completion
        await hv.rename_vm(_sample_node(), vmid=105, new_name="alice-new")
        assert calls[0] == (
            "PUT",
            "/nodes/pve-test-a/qemu/105/config",
            {"name": "alice-new"},
        )
        assert task_polls == 1

        # Synchronous null response completes without task polling
        await hv.rename_vm(_sample_node(), vmid=105, new_name="alice-sync")
        assert calls[-1] == (
            "PUT",
            "/nodes/pve-test-a/qemu/105/config",
            {"name": "alice-sync"},
        )
        assert task_polls == 1

    @pytest.mark.parametrize(
        ("status_code", "payload", "expected"),
        [
            (200, {"data": {"uptime": 3600}}, 3600),
            (200, {"data": {"uptime": 0}}, 0),
            (200, {"data": {}}, None),
            (200, {"data": {"uptime": -1}}, None),
            (200, {"data": {"uptime": True}}, None),
            (200, {"data": {"uptime": "3600"}}, None),
        ],
    )
    async def test_get_node_uptime_parses_int_or_none(
        self,
        tmp_path: Path,
        status_code: int,
        payload: dict[str, object],
        expected: int | None,
    ):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "GET"
            assert request.url.path == "/api2/json/nodes/pve-test-a/status"
            return httpx.Response(status_code, json=payload)

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        assert await hv.get_node_uptime(_sample_node()) == expected

    @pytest.mark.parametrize(
        ("status_code", "payload"),
        [
            (500, {"data": None}),
            (200, {"data": ["not-a-mapping"]}),
        ],
    )
    async def test_get_node_uptime_raises_external_error_on_failure(
        self,
        tmp_path: Path,
        status_code: int,
        payload: dict[str, object],
    ):
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json=payload)

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError):
            await hv.get_node_uptime(_sample_node())

    async def test_reboot_node_posts_reboot_command_and_propagates_errors(
        self,
        tmp_path: Path,
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append((request.method, request.url.path, body))
            assert request.headers["Authorization"].startswith("PVEAPIToken=")
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        await hv.reboot_node(_sample_node())
        assert calls == [
            ("POST", "/api2/json/nodes/pve-test-a/status", {"command": "reboot"})
        ]

        # HTTP 500 raises ExternalServiceError
        hv_err = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(500, text="internal error")
            ),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError):
            await hv_err.reboot_node(_sample_node())

        # Missing token raises ExternalServiceError
        empty_store = PveTokenStore(tmp_path / "empty-tokens.json")
        hv_no_tok = HttpxProxmoxHypervisor(
            empty_store,
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        with pytest.raises(ExternalServiceError, match="token"):
            await hv_no_tok.reboot_node(_sample_node())

    async def test_adaptive_polling_starts_short_and_backs_off_to_cap(
        self, tmp_path: Path
    ):
        sleeps: list[float] = []

        async def record_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        task_polls = 0
        qga_pings = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal task_polls, qga_pings
            path = request.url.path.removeprefix("/api2/json")
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/clone"):
                return httpx.Response(200, json={"data": "UPID:pve-test-a:clone"})
            if "/tasks/" in path:
                task_polls += 1
                if task_polls < 5:
                    return httpx.Response(200, json={"data": {"status": "running"}})
                return httpx.Response(
                    200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
                )
            if path.endswith("/agent/ping"):
                qga_pings += 1
                if qga_pings < 5:
                    return httpx.Response(500, json={"data": None})
                return httpx.Response(200, json={"data": {}})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=record_sleep,
            task_poll_interval_s=1.0,
            qga_poll_interval_s=1.0,
        )
        try:
            await hv.create_vm(
                _sample_node(),
                vmid=105,
                name="alice-1",
                template_vmid=9001,
                flavor=_sample_flavor(),
                image="default",
                ip_cidr="192.168.249.10/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAA"],
                assigned_gpus=[_sample_gpu(0)],
                extra_pools={},
                firewall_rules=[],
            )
        finally:
            await hv.aclose()

        # 4 sleeps for task polling + 4 sleeps for QGA polling: each backs off 0.2 -> 0.4 -> 0.8 -> 1.0
        assert sleeps == [0.2, 0.4, 0.8, 1.0, 0.2, 0.4, 0.8, 1.0]

    async def test_pci_mapping_cache_skips_redundant_probes_and_self_heals_on_config_error(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str]] = []
        fail_next_config_put = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal fail_next_config_put
            path = request.url.path.removeprefix("/api2/json")
            calls.append((request.method, path))
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if request.method == "GET" and path.endswith("/config"):
                return httpx.Response(200, json={"data": {}})
            if request.method == "PUT" and path.endswith("/config"):
                if fail_next_config_put:
                    fail_next_config_put = False
                    return httpx.Response(
                        400,
                        text="parameter verification failed: hostpci0 mapping does not exist",
                    )
                return httpx.Response(200, json={"data": None})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()
        try:
            # First call populates PCI mapping cache
            await hv.start_vm(
                node,
                vmid=105,
                flavor=_sample_flavor(),
                assigned_gpus=[_sample_gpu(0)],
            )
            assert ("GET", "/nodes/pve-test-a/hardware/pci") in calls
            assert ("GET", "/cluster/mapping/pci") in calls

            # Second call hits cache and skips hardware/pci & cluster/mapping/pci
            calls.clear()
            await hv.start_vm(
                node,
                vmid=105,
                flavor=_sample_flavor(),
                assigned_gpus=[_sample_gpu(0)],
            )
            assert ("GET", "/nodes/pve-test-a/hardware/pci") not in calls
            assert ("GET", "/cluster/mapping/pci") not in calls

            # If Proxmox rejects cached mapping on PUT /config, invalidate cache, resync, and retry once
            calls.clear()
            fail_next_config_put = True
            await hv.start_vm(
                node,
                vmid=105,
                flavor=_sample_flavor(),
                assigned_gpus=[_sample_gpu(0)],
            )
            assert ("GET", "/nodes/pve-test-a/hardware/pci") in calls
            assert ("GET", "/cluster/mapping/pci") in calls
            assert sum(1 for m, p in calls if m == "PUT" and p.endswith("/config")) == 2
        finally:
            await hv.aclose()

    async def test_reuses_http_client_per_node_refreshes_on_token_change_and_closes_on_aclose(
        self, tmp_path: Path
    ):
        auth_headers: list[str] = []
        close_count = 0

        class _CountingTransport(httpx.MockTransport):
            @override
            async def aclose(self) -> None:
                nonlocal close_count
                close_count += 1
                await super().aclose()

        def handler(request: httpx.Request) -> httpx.Response:
            auth_headers.append(request.headers.get("Authorization", ""))
            return httpx.Response(200, json={"data": {"status": "stopped"}})

        store = _token_store(tmp_path)
        hv = HttpxProxmoxHypervisor(
            store,
            transport=_CountingTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()

        await hv.get_vm_status(node, vmid=105)
        await hv.get_vm_status(node, vmid=105)
        assert close_count == 0
        assert auth_headers == [
            "PVEAPIToken=mlgate@pve!api=test-secret-token",
            "PVEAPIToken=mlgate@pve!api=test-secret-token",
        ]

        # Rotating the node token replaces and closes the stale client
        store.set(
            node.name,
            PveNodeToken(token_id="mlgate@pve!api", secret="rotated-secret"),
        )
        await hv.get_vm_status(node, vmid=105)
        assert close_count == 1
        assert auth_headers[-1] == "PVEAPIToken=mlgate@pve!api=rotated-secret"

        await hv.aclose()
        assert close_count == 2

    async def test_cpu_only_create_and_start_detaches_stale_hostpci(
        self, tmp_path: Path
    ):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if request.method == "GET" and path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if request.method == "GET" and path.endswith("/config"):
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "cores": 16,
                            "memory": 32768,
                            "hostpci0": "mapping=mlgate-gpu-0000-01-00-0,pcie=1",
                            "hostpci1": "mapping=mlgate-gpu-0000-02-00-0,pcie=1",
                        }
                    },
                )
            if path.endswith("/agent/ping"):
                return httpx.Response(200, json={"data": {}})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()
        cpu_flavor = FlavorDef(name="cpu-8", gpus={}, vcpus=12, ram_gb=24, disk_gb=120)
        try:
            await hv.create_vm(
                node,
                vmid=201,
                name="alice-cpu",
                template_vmid=9001,
                flavor=cpu_flavor,
                image="default",
                ip_cidr="192.168.249.20/22",
                gateway="192.168.250.1",
                username="alice",
                ssh_keys=["ssh-ed25519 AAAAkey1"],
                assigned_gpus=(),
                extra_pools={},
                firewall_rules=[],
            )
            create_cfg = next(
                b
                for m, p, b in calls
                if m == "PUT" and p == "/nodes/pve-test-a/qemu/201/config"
            )
            assert create_cfg["cores"] == 12
            assert create_cfg["memory"] == 24 * 1024
            assert not any(k.startswith("hostpci") for k in create_cfg)
            assert not any(p == "/cluster/mapping/pci" for _, p, _ in calls)

            calls.clear()
            await hv.start_vm(
                node,
                vmid=201,
                flavor=cpu_flavor,
                assigned_gpus=(),
            )
            start_cfg = next(
                b
                for m, p, b in calls
                if m == "PUT" and p == "/nodes/pve-test-a/qemu/201/config"
            )
            assert start_cfg["cores"] == 12
            assert start_cfg["memory"] == 24 * 1024
            assert start_cfg["delete"] == "hostpci0,hostpci1"
            assert not any(k.startswith("hostpci") for k in start_cfg)
        finally:
            await hv.aclose()

    async def test_sync_firewall_rules_inserts_before_delete_and_skips_when_identical(
        self, tmp_path: Path
    ):
        cfg = CoreConfig(
            ml_gate_ip="192.168.250.2",
            smb_ip="192.168.250.3",
            gateway_ip="192.168.250.1",
            vm_subnet_cidr="192.168.248.0/22",
            corp_subnet_cidr="192.168.100.0/23",
        )
        initial_rules = build_vm_firewall_rules(cfg)
        updated_rules = build_vm_firewall_rules(
            cfg, peer_ips=["192.168.249.20"], self_ip="192.168.249.10"
        )

        # Simulate stateful Proxmox rule list to verify final rule order & no fail-open gap
        proxmox_rules: list[dict[str, object]] = [
            {**r, "pos": idx, "digest": "abc"} for idx, r in enumerate(initial_rules)
        ]
        calls: list[tuple[str, str, dict[str, object]]] = []
        had_subnet_drop_at_every_step = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal had_subnet_drop_at_every_step
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if request.method == "GET" and path.endswith("/firewall/rules"):
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {**r, "pos": idx} for idx, r in enumerate(proxmox_rules)
                        ]
                    },
                )
            if request.method == "POST" and path.endswith("/firewall/rules"):
                pos = int(cast(int, body.get("pos", 0)))
                stored = {k: v for k, v in body.items() if k != "pos"}
                proxmox_rules.insert(pos, stored)
                if not any(
                    r.get("type") == "out"
                    and r.get("action") == "DROP"
                    and r.get("dest") == cfg.vm_subnet_cidr
                    for r in proxmox_rules
                ):
                    had_subnet_drop_at_every_step = False
                return httpx.Response(200, json={"data": None})
            if request.method == "DELETE" and "/firewall/rules/" in path:
                pos = int(path.rsplit("/", 1)[1])
                proxmox_rules.pop(pos)
                if not any(
                    r.get("type") == "out"
                    and r.get("action") == "DROP"
                    and r.get("dest") == cfg.vm_subnet_cidr
                    for r in proxmox_rules
                ):
                    had_subnet_drop_at_every_step = False
                return httpx.Response(200, json={"data": None})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        node = _sample_node()
        try:
            # 1. Updating to new peer rules inserts new rules first, then deletes old tail
            await hv.sync_firewall_rules(node, vmid=105, firewall_rules=updated_rules)
            assert had_subnet_drop_at_every_step is True
            assert len(proxmox_rules) == len(updated_rules)
            assert [
                (r.get("type"), r.get("action"), r.get("dest"), r.get("source"))
                for r in proxmox_rules
            ] == [
                (r.get("type"), r.get("action"), r.get("dest"), r.get("source"))
                for r in updated_rules
            ]
            post_indices = [
                i
                for i, (m, p, _) in enumerate(calls)
                if m == "POST" and p.endswith("/firewall/rules")
            ]
            delete_indices = [
                i
                for i, (m, p, _) in enumerate(calls)
                if m == "DELETE" and "/firewall/rules/" in p
            ]
            assert post_indices and delete_indices
            assert max(post_indices) < min(delete_indices)

            # 2. Re-syncing identical rules must be a no-op (no POST or DELETE)
            calls.clear()
            await hv.sync_firewall_rules(node, vmid=105, firewall_rules=updated_rules)
            assert not any(m in {"POST", "DELETE"} for m, _, _ in calls)
        finally:
            await hv.aclose()

    async def test_start_vm_applies_firewall_rules_before_boot(self, tmp_path: Path):
        calls: list[tuple[str, str, dict[str, object]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api2/json")
            body = _json_body(request)
            calls.append((request.method, path, body))
            if path.endswith("/status/current"):
                return httpx.Response(200, json={"data": {"status": "stopped"}})
            if path == "/nodes/pve-test-a/hardware/pci":
                return httpx.Response(200, json={"data": _sample_pci_hardware()})
            if request.method == "GET" and path == "/cluster/mapping/pci":
                return httpx.Response(200, json={"data": []})
            if request.method == "GET" and path.endswith("/105/config"):
                return httpx.Response(200, json={"data": {}})
            if request.method == "GET" and path.endswith("/105/firewall/rules"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"data": None})

        hv = HttpxProxmoxHypervisor(
            _token_store(tmp_path),
            transport=httpx.MockTransport(handler),
            sleep_fn=_instant_sleep,
        )
        cfg = CoreConfig(
            ml_gate_ip="192.168.250.2",
            smb_ip="192.168.250.3",
            gateway_ip="192.168.250.1",
            vm_subnet_cidr="192.168.248.0/22",
            corp_subnet_cidr="192.168.100.0/23",
        )
        fw_rules = build_vm_firewall_rules(
            cfg, peer_ips=["192.168.249.20"], self_ip="192.168.249.10"
        )
        try:
            await hv.start_vm(
                _sample_node(),
                vmid=105,
                flavor=_sample_flavor(),
                assigned_gpus=[_sample_gpu(0)],
                firewall_rules=fw_rules,
            )
        finally:
            await hv.aclose()

        idx_fw_post = max(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "POST" and p.endswith("/105/firewall/rules")
        )
        idx_start = next(
            i
            for i, (m, p, _) in enumerate(calls)
            if m == "POST" and p.endswith("/105/status/start")
        )
        assert idx_fw_post < idx_start
