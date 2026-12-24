"""Tests for ``provision.node_onboard`` and guest helper shell scripts."""

import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

import pytest

from mlgate_adapters.proxmox.tokens import PveTokenStore
from mlgate_core.errors import StateError
from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    NodeDef,
)
from mlgate_core.types import (
    CoreConfig,
    DesktopCredentials,
    GpuPowerLimitCheckResult,
    Node,
    NodeGpuInfo,
    NodeInventory,
    NodeStorageMetric,
    VmDiskUsage,
    VmImage,
)
from provision.node_onboard import (
    GPU_UNLOCK_COMMIT,
    GPU_UNLOCK_REPO_URL,
    ProxmoxNodeProvisioner,
    SshResult,
    check_safe_extra_disk,
    configure_vfio,
    detect_cpu_vendor,
    ensure_extra_pools,
    ensure_gpu_unlock_installed,
    ensure_templates,
    is_supported_gpu_unlock_device,
    load_desktop_init_script,
    load_gpu_metrics_script,
    load_gpu_power_limit_script,
    load_guest_init_script,
    merge_etc_modules,
    merge_grub_cmdline,
    merge_kernel_cmdline,
    parse_rpool_devices,
    render_blacklist_conf,
    render_cloud_init_disable_default_user,
    render_vfio_conf,
    select_gpu_unlock_targets,
    select_required_templates,
    select_vfio_pci_ids,
    validate_node_inventory,
)


def _gpu_types() -> dict[str, GpuTypeDef]:
    return {
        "rtx-4090": GpuTypeDef(name="rtx-4090", vendor="nvidia", vram_gb=24),
        "rtx-4060": GpuTypeDef(name="rtx-4060", vendor="nvidia", vram_gb=8),
        "radeon-pro-r9700": GpuTypeDef(
            name="radeon-pro-r9700", vendor="amd", vram_gb=32
        ),
        "rx-9060xt": GpuTypeDef(name="rx-9060xt", vendor="amd", vram_gb=16),
    }


def _flavors() -> dict[str, FlavorDef]:
    return {
        "4090-1": FlavorDef(
            name="4090-1",
            gpus={"rtx-4090": 1},
            vcpus=8,
            ram_gb=64,
            disk_gb=150,
        ),
        "4090-2": FlavorDef(
            name="4090-2",
            gpus={"rtx-4090": 2},
            vcpus=16,
            ram_gb=128,
            disk_gb=200,
        ),
        "4060-2": FlavorDef(
            name="4060-2",
            gpus={"rtx-4060": 2},
            vcpus=20,
            ram_gb=96,
            disk_gb=150,
        ),
        "radeon-set": FlavorDef(
            name="radeon-set",
            gpus={"radeon-pro-r9700": 1, "rx-9060xt": 1},
            vcpus=20,
            ram_gb=96,
            disk_gb=150,
        ),
    }


def _sample_node(
    name: str = "gpu-01",
    *,
    gpus: dict[str, int] | None = None,
    extra_pools: dict[Literal["fast", "hdd"], ExtraPoolDef] | None = None,
    allow_flavors: tuple[str, ...] = (),
    pci_devices: tuple[str, ...] = (),
) -> tuple[Node, NodeDef]:
    resolved_gpus = {"rtx-4090": 2} if gpus is None else gpus
    resolved_pools: dict[ExtraPoolName, ExtraPoolDef] = (
        {
            "fast": ExtraPoolDef(
                name="fast",
                device="/dev/disk/by-id/nvme-fast-2tb",
                kind="zfs",
                vm_quota_gb=500,
            ),
            "hdd": ExtraPoolDef(
                name="hdd",
                device="/dev/disk/by-id/ata-hdd-10tb",
                kind="lvmthin",
                vm_quota_gb=2000,
            ),
        }
        if extra_pools is None
        else dict(extra_pools)
    )
    node = Node(
        name=name,
        ip="192.168.250.21",
        mac="aa:bb:cc:dd:ee:01",
        state="installing",
        install_locked=True,
        maintenance=False,
        onboard_step=None,
        inventory=None,
        templates_rev=None,
        install_disk="/dev/disk/by-id/nvme-os-1tb",
        gpus=dict(resolved_gpus),
        extra_pools=dict(resolved_pools),
        allow_flavors=allow_flavors,
        pci_devices=pci_devices,
    )
    node_def = NodeDef(
        name=name,
        ip="192.168.250.21",
        mac="aa:bb:cc:dd:ee:01",
        install_disk="/dev/disk/by-id/nvme-os-1tb",
        gpus=dict(resolved_gpus),
        extra_pools=dict(resolved_pools),
        allow_flavors=allow_flavors,
        pci_devices=pci_devices,
    )
    return node, node_def


def _sample_lsblk() -> dict[str, object]:
    return {
        "blockdevices": [
            {
                "name": "nvme0n1",
                "kname": "nvme0n1",
                "pkname": None,
                "path": "/dev/nvme0n1",
                "type": "disk",
                "mountpoint": None,
                "mountpoints": [None],
                "fstype": None,
                "children": [
                    {
                        "name": "nvme0n1p1",
                        "kname": "nvme0n1p1",
                        "pkname": "nvme0n1",
                        "path": "/dev/nvme0n1p1",
                        "type": "part",
                        "mountpoint": "/boot/efi",
                        "mountpoints": ["/boot/efi"],
                        "fstype": "vfat",
                    },
                    {
                        "name": "nvme0n1p2",
                        "kname": "nvme0n1p2",
                        "pkname": "nvme0n1",
                        "path": "/dev/nvme0n1p2",
                        "type": "part",
                        "mountpoint": None,
                        "mountpoints": [None],
                        "fstype": "zfs_member",
                    },
                ],
            },
            {
                "name": "nvme1n1",
                "kname": "nvme1n1",
                "pkname": None,
                "path": "/dev/nvme1n1",
                "type": "disk",
                "mountpoint": None,
                "mountpoints": [None],
                "fstype": None,
            },
            {
                "name": "sda",
                "kname": "sda",
                "pkname": None,
                "path": "/dev/sda",
                "type": "disk",
                "mountpoint": None,
                "mountpoints": [None],
                "fstype": None,
            },
            {
                "name": "sdb",
                "kname": "sdb",
                "pkname": None,
                "path": "/dev/sdb",
                "type": "disk",
                "mountpoint": "/mnt/existing",
                "mountpoints": ["/mnt/existing"],
                "fstype": "ext4",
            },
        ]
    }


async def _instant_sleep(_seconds: float) -> None:
    return None


class FakeSshRunner:
    """Stateful fake Proxmox host SSH runner simulating onboarding commands."""

    def __init__(
        self,
        *,
        cpu_vendor: Literal["intel", "amd"] = "intel",
        lspci_output: str | None = None,
    ) -> None:
        self.commands: list[tuple[str, str | None]] = []
        self.files: dict[str, str] = {
            "/etc/os-release": "VERSION_CODENAME=bookworm\nID=debian\n",
            "/etc/kernel/cmdline": "root=ZFS=rpool/ROOT/pve-1 boot=zfs\n",
            "/etc/modules": "# /etc/modules\n",
            "/etc/apt/sources.list.d/pve-enterprise.list": "deb https://enterprise.proxmox.com/...\n",
            "/usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js": "Ext.Msg.show({ title: 'No valid subscription' });\n",
        }
        self.cpu_vendor = cpu_vendor
        self.lspci_output = lspci_output or (
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio Controller [10de:22ba] (rev a1)\n"
            "0000:02:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:02:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio Controller [10de:22ba] (rev a1)\n"
            "0000:05:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000] (rev 52)\n"
        )
        self.symlinks: dict[str, str] = {
            "/dev/disk/by-id/nvme-os-1tb": "/dev/nvme0n1",
            "/dev/disk/by-id/nvme-fast-2tb": "/dev/nvme1n1",
            "/dev/disk/by-id/ata-hdd-10tb": "/dev/sda",
            "/dev/disk/by-id/ata-mounted": "/dev/sdb",
        }
        self.lsblk_data: dict[str, object] = _sample_lsblk()
        self.rpool_status = (
            "  pool: rpool\n"
            " config:\n"
            "    NAME            STATE     READ WRITE CKSUM\n"
            "    rpool           ONLINE       0     0     0\n"
            "      /dev/nvme0n1p2 ONLINE      0     0     0\n"
        )
        self.blkid_output = (
            '/dev/nvme0n1p1: UUID="1234-ABCD" TYPE="vfat"\n'
            '/dev/nvme0n1p2: LABEL="rpool" TYPE="zfs_member"\n'
        )
        self.zfs_pools: dict[str, str] = {}
        self.lvm_vgs: dict[str, str] = {}
        self.pvesm_pools: set[str] = {"local-zfs"}
        self.token_created = False
        self.token_secret = "11111111-2222-3333-4444-555555555555"
        self.vms: dict[int, dict[str, object]] = {}
        self.reboot_count = 0
        self.gpu_unlock_packages_installed = False
        self.gpu_unlock_modinfo_ok = False
        self.gpu_unlock_module_loads = True
        self.gpu_unlock_module_loaded = False
        self.gpu_unlock_fail_modinfo = False

    async def run(self, command: str, *, input_data: str | None = None) -> SshResult:
        self.commands.append((command, input_data))

        # File write pattern from write_remote_file
        if "mktemp " in command and 'mv -f "$tmp" ' in command:
            dest = shlex.split(command.split('mv -f "$tmp" ', 1)[1])[0]
            self.files[dest] = input_data or ""
            return SshResult(0)

        if command.startswith("test -f ") and " && cat " in command:
            path = command.split(" && cat ", 1)[1].strip()
            if path in self.files:
                return SshResult(0, stdout=self.files[path])
            return SshResult(1)

        if command == "cat /etc/os-release":
            return SshResult(0, stdout=self.files.get("/etc/os-release", ""))

        if command == "cat /proc/cpuinfo":
            vendor_str = (
                "GenuineIntel" if self.cpu_vendor == "intel" else "AuthenticAMD"
            )
            return SshResult(0, stdout=f"processor\t: 0\nvendor_id\t: {vendor_str}\n")

        if command == "lspci -Dnn":
            return SshResult(0, stdout=self.lspci_output)

        if command.startswith("pveum user token list "):
            if self.token_created:
                return SshResult(0, stdout=json.dumps([{"tokenid": "ml-gate"}]))
            return SshResult(0, stdout="[]")

        if command.startswith("pveum user token add "):
            self.token_created = True
            return SshResult(0, stdout=json.dumps({"value": self.token_secret}))

        if command.startswith("readlink -f "):
            raw_dev = shlex.split(command)[2]
            return SshResult(0, stdout=self.symlinks.get(raw_dev, raw_dev) + "\n")

        if command.startswith("lsblk -J "):
            return SshResult(0, stdout=json.dumps(self.lsblk_data))

        if command == "zpool status -P rpool":
            return SshResult(0, stdout=self.rpool_status)

        if command == "blkid":
            return SshResult(0, stdout=self.blkid_output)

        if command == "zpool list -H -o name fast":
            return (
                SshResult(0, stdout="fast\n")
                if "fast" in self.zfs_pools
                else SshResult(1)
            )

        if command == "zpool status -P fast":
            dev = self.zfs_pools.get("fast", "")
            if not dev:
                return SshResult(1)
            return SshResult(
                0,
                stdout=f"  pool: fast\n config:\n\tNAME        STATE\n\tfast        ONLINE\n\t  {dev}  ONLINE\n",
            )

        if command.startswith("zpool create "):
            dev = shlex.split(command)[-1]
            self.zfs_pools["fast"] = dev
            return SshResult(0)

        if command == "lvs --noheadings -o lv_name hdd/hdd":
            return (
                SshResult(0, stdout="  hdd\n")
                if "hdd" in self.lvm_vgs
                else SshResult(1)
            )

        if command == "pvs --noheadings -o pv_name -S vg_name=hdd":
            dev = self.lvm_vgs.get("hdd", "")
            return SshResult(0, stdout=f"  {dev}\n") if dev else SshResult(1)

        if command.startswith("vgcreate hdd "):
            dev = shlex.split(command)[-1]
            self.lvm_vgs["hdd"] = dev
            return SshResult(0)

        if command.startswith("pvesm status --storage "):
            pool = shlex.split(command)[-1]
            return SshResult(0) if pool in self.pvesm_pools else SshResult(1)

        if command.startswith("pvesm add "):
            pool = shlex.split(command)[3]
            self.pvesm_pools.add(pool)
            return SshResult(0)

        if command.startswith("pvesm set "):
            return SshResult(0)

        if "systemctl reboot" in command:
            self.reboot_count += 1
            cmdline_text = self.files.get(
                "/etc/kernel/cmdline", self.files.get("/etc/default/grub", "")
            )
            self.gpu_unlock_module_loaded = (
                self.gpu_unlock_module_loads
                and self.gpu_unlock_modinfo_ok
                and "gpu_unlock.targets=" in cmdline_text
            )
            return SshResult(0)

        if "dpkg-query" in command and "gpu-unlock-dkms" in command:
            if self.gpu_unlock_packages_installed:
                return SshResult(
                    0, stdout="install ok installed\ninstall ok installed\n"
                )
            return SshResult(1, stderr="dpkg-query: no packages found")

        if "gpu-unlock-dkms_" in command and "apt-get install" in command:
            self.gpu_unlock_packages_installed = True
            self.gpu_unlock_modinfo_ok = not self.gpu_unlock_fail_modinfo
            return SshResult(0)

        if command.startswith("modinfo gpu_unlock"):
            return SshResult(0 if self.gpu_unlock_modinfo_ok else 1)

        if command == "test -d /sys/module/gpu_unlock":
            return SshResult(0 if self.gpu_unlock_module_loaded else 1)

        if command == "qm list":
            lines = [
                "      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID"
            ]
            for vmid, info in sorted(self.vms.items()):
                lines.append(
                    f"      {vmid} {info['name']}        {info.get('status', 'stopped')}   2048               32.00 0"
                )
            return SshResult(0, stdout="\n".join(lines) + "\n")

        if command.startswith("qm config "):
            vmid = int(command.split()[2])
            if vmid not in self.vms:
                return SshResult(
                    2,
                    stderr=f"Configuration file 'nodes/pve/qemu-server/{vmid}.conf' does not exist",
                )
            info = self.vms[vmid]
            out = [f"name: {info['name']}"]
            if info.get("template"):
                out.append("template: 1")
            return SshResult(0, stdout="\n".join(out) + "\n")

        if command.startswith("qm create "):
            parts = shlex.split(command)
            vmid = int(parts[2])
            name_idx = parts.index("--name") + 1
            self.vms[vmid] = {
                "name": parts[name_idx],
                "template": False,
                "status": "stopped",
            }
            return SshResult(0)

        if command.startswith("qm template "):
            vmid = int(command.split()[2])
            if vmid in self.vms:
                self.vms[vmid]["template"] = True
            return SshResult(0)

        if command.startswith("qm clone "):
            parts = shlex.split(command)
            new_vmid = int(parts[3])
            name_idx = parts.index("--name") + 1
            self.vms[new_vmid] = {
                "name": parts[name_idx],
                "template": False,
                "status": "stopped",
            }
            return SshResult(0)

        if command.startswith("qm start "):
            vmid = int(command.split()[2])
            if vmid in self.vms:
                self.vms[vmid]["status"] = "running"
            return SshResult(0)

        if command.startswith("qm guest cmd ") and command.endswith(" ping"):
            return SshResult(0, stdout="{}\n")

        if command.startswith("qm shutdown ") or command.startswith("qm stop "):
            vmid = int(command.split()[2])
            if vmid in self.vms:
                self.vms[vmid]["status"] = "stopped"
            return SshResult(0)

        if command.startswith("qm destroy "):
            vmid = int(command.split()[2])
            self.vms.pop(vmid, None)
            return SshResult(0)

        return SshResult(0)


class FakeHypervisor:
    """Minimal ``Hypervisor`` fake recording ``probe_node_inventory`` calls."""

    def __init__(self, inventory: NodeInventory) -> None:
        self.inventory = inventory
        self.probe_calls: list[tuple[str, tuple[str, ...]]] = []

    async def create_vm(
        self,
        node: Node,
        *,
        vmid: int,
        name: str,
        template_vmid: int,
        flavor: FlavorDef,
        image: VmImage,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        assigned_gpus: Sequence[NodeGpuInfo],
        extra_pools: Mapping[Literal["fast", "hdd"], ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        _ = (
            node,
            vmid,
            name,
            template_vmid,
            flavor,
            image,
            ip_cidr,
            gateway,
            username,
            ssh_keys,
            assigned_gpus,
            extra_pools,
            firewall_rules,
        )

    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
    ) -> None:
        _ = (node, vmid, flavor, assigned_gpus)

    async def shutdown_vm(self, node: Node, *, vmid: int, timeout_s: int) -> None:
        _ = (node, vmid, timeout_s)

    async def clone_vm(
        self,
        node: Node,
        *,
        source_vmid: int,
        new_vmid: int,
        new_name: str,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        extra_pools: Mapping[Literal["fast", "hdd"], ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        _ = (
            node,
            source_vmid,
            new_vmid,
            new_name,
            ip_cidr,
            gateway,
            username,
            ssh_keys,
            extra_pools,
            firewall_rules,
        )

    async def destroy_vm(self, node: Node, *, vmid: int) -> None:
        _ = (node, vmid)

    async def get_vm_status(
        self, node: Node, *, vmid: int
    ) -> Literal["running", "stopped", "missing"]:
        _ = (node, vmid)
        return "stopped"

    async def sync_ssh_keys(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        ssh_keys: Sequence[str],
        is_running: bool,
    ) -> None:
        _ = (node, vmid, username, ssh_keys, is_running)

    async def configure_guest(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        uid: int,
        image: VmImage,
        smb_ip: str,
        smb_secret: str | None,
        regenerate_identity: bool = False,
        gpu_power_limits: Mapping[str, int] | None = None,
    ) -> None:
        _ = (
            node,
            vmid,
            username,
            uid,
            image,
            smb_ip,
            smb_secret,
            regenerate_identity,
            gpu_power_limits,
        )

    async def enforce_gpu_power_limits(
        self,
        node: Node,
        *,
        vmid: int,
        gpu_power_limits: Mapping[str, int],
    ) -> GpuPowerLimitCheckResult:
        _ = (node, vmid, gpu_power_limits)
        return GpuPowerLimitCheckResult()

    async def setup_desktop(
        self, node: Node, *, vmid: int, username: str
    ) -> DesktopCredentials:
        _ = (node, vmid, username)
        return DesktopCredentials(username=username, ip="192.168.249.10", password="pw")

    async def get_node_storage(self, node: Node) -> tuple[NodeStorageMetric, ...]:
        _ = node
        return ()

    async def get_node_vm_disks(self, node: Node) -> dict[int, VmDiskUsage]:
        _ = node
        return {}

    async def probe_node_inventory(
        self, node: Node, *, pci_devices: tuple[str, ...] = ()
    ) -> NodeInventory:
        self.probe_calls.append((node.name, pci_devices))
        return self.inventory


class TestStorageSafetyGuard:
    def test_rejects_install_disk_direct_and_symlink(self):
        lsblk = _sample_lsblk()
        with pytest.raises(StateError) as exc1:
            check_safe_extra_disk(
                "/dev/disk/by-id/nvme-os-1tb",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                resolved_target="/dev/nvme0n1",
                resolved_install="/dev/nvme0n1",
            )
        assert "install_disk" in str(exc1.value)

        with pytest.raises(StateError) as exc2:
            check_safe_extra_disk(
                "/dev/nvme0n1",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                resolved_target="/dev/nvme0n1",
                resolved_install="/dev/nvme0n1",
            )
        assert "install_disk" in str(exc2.value)

    def test_rejects_partition_of_install_disk_and_rpool_disk(self):
        lsblk = _sample_lsblk()
        with pytest.raises(StateError) as exc_part:
            check_safe_extra_disk(
                "/dev/nvme0n1p1",
                "/dev/nvme0n1",
                lsblk,
            )
        assert "install_disk" in str(exc_part.value)

        rpool_status = (
            "  pool: rpool\n"
            " config:\n"
            "    NAME            STATE\n"
            "    rpool           ONLINE\n"
            "      /dev/nvme0n1p2 ONLINE\n"
        )
        with pytest.raises(StateError) as exc_rpool:
            check_safe_extra_disk(
                "/dev/nvme0n1",
                "/dev/sdz",
                lsblk,
                rpool_status_text=rpool_status,
            )
        assert "rpool" in str(exc_rpool.value)

    def test_rejects_rpool_by_id_symlink_resolved_to_canonical_disk(self):
        lsblk = _sample_lsblk()
        by_id_rpool = (
            "  pool: rpool\n"
            " config:\n"
            "    NAME                                       STATE\n"
            "    rpool                                      ONLINE\n"
            "      /dev/disk/by-id/nvme-mirror-disk-part3   ONLINE\n"
        )
        symlinks = {
            "/dev/disk/by-id/nvme-mirror-disk-part3": "/dev/nvme1n1p3",
            "/dev/disk/by-id/nvme-fast-2tb": "/dev/nvme1n1",
            "/dev/disk/by-id/nvme-os-1tb": "/dev/nvme0n1",
        }

        def _realpath(path: str) -> str:
            return symlinks.get(path, path)

        resolved_devs = parse_rpool_devices(by_id_rpool, realpath_fn=_realpath)
        assert resolved_devs == {"/dev/nvme1n1p3"}

        with pytest.raises(StateError) as exc_rpool_symlink:
            check_safe_extra_disk(
                "/dev/disk/by-id/nvme-fast-2tb",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                rpool_status_text=by_id_rpool,
                realpath_fn=_realpath,
            )
        assert "rpool" in str(exc_rpool_symlink.value)

    async def test_ensure_extra_pools_resolves_rpool_by_id_symlinks(self):
        runner = FakeSshRunner()
        runner.rpool_status = (
            "  pool: rpool\n"
            " config:\n"
            "    NAME                                   STATE\n"
            "    rpool                                  ONLINE\n"
            "      /dev/disk/by-id/nvme-fast-2tb-part3  ONLINE\n"
        )
        runner.symlinks["/dev/disk/by-id/nvme-fast-2tb-part3"] = "/dev/nvme1n1p3"
        _, node_def = _sample_node()
        with pytest.raises(StateError) as exc_rpool:
            await ensure_extra_pools(runner, node_def)
        assert "rpool" in str(exc_rpool.value)

    def test_rejects_mounted_or_formatted_disk(self):
        lsblk = _sample_lsblk()
        with pytest.raises(StateError) as exc_mount:
            check_safe_extra_disk(
                "/dev/disk/by-id/ata-mounted",
                "/dev/nvme0n1",
                lsblk,
                resolved_target="/dev/sdb",
                resolved_install="/dev/nvme0n1",
            )
        assert "mountpoint" in str(exc_mount.value)

        with pytest.raises(StateError) as exc_blkid:
            check_safe_extra_disk(
                "/dev/nvme1n1",
                "/dev/nvme0n1",
                lsblk,
                blkid_output='/dev/nvme1n1: LABEL="old" TYPE="ext4"\n',
            )
        assert "blkid" in str(exc_blkid.value)

    def test_allows_clean_secondary_nvme_and_hdd(self):
        lsblk = _sample_lsblk()
        fast_dev = check_safe_extra_disk(
            "/dev/disk/by-id/nvme-fast-2tb",
            "/dev/disk/by-id/nvme-os-1tb",
            lsblk,
            resolved_target="/dev/nvme1n1",
            resolved_install="/dev/nvme0n1",
        )
        hdd_dev = check_safe_extra_disk(
            "/dev/disk/by-id/ata-hdd-10tb",
            "/dev/disk/by-id/nvme-os-1tb",
            lsblk,
            resolved_target="/dev/sda",
            resolved_install="/dev/nvme0n1",
        )
        assert fast_dev == "/dev/nvme1n1"
        assert hdd_dev == "/dev/sda"

    async def test_ensure_extra_pools_is_idempotent_and_detects_mismatch(self):
        runner = FakeSshRunner()
        _, node_def = _sample_node()

        await ensure_extra_pools(runner, node_def)
        assert runner.zfs_pools == {"fast": "/dev/nvme1n1"}
        assert runner.lvm_vgs == {"hdd": "/dev/sda"}
        assert {"fast", "hdd"} <= runner.pvesm_pools

        cmds_before = len(runner.commands)
        await ensure_extra_pools(runner, node_def)
        second_run_cmds = [cmd for cmd, _ in runner.commands[cmds_before:]]
        assert not any(cmd.startswith("zpool create") for cmd in second_run_cmds)
        assert not any(cmd.startswith("pvcreate") for cmd in second_run_cmds)
        assert not any(cmd.startswith("pvesm add") for cmd in second_run_cmds)

        # If existing 'fast' pool points to a different device, fail safely
        runner.zfs_pools["fast"] = "/dev/nvme9n1"
        with pytest.raises(StateError) as exc_mismatch:
            await ensure_extra_pools(runner, node_def)
        assert "fast" in str(exc_mismatch.value)

    async def test_ensure_extra_pools_enforces_local_zfs_sparse_without_extra_pools(
        self,
    ):
        runner = FakeSshRunner()
        node_def = NodeDef(
            name="gpu-01",
            ip="192.168.250.20",
            mac="aa:bb:cc:dd:ee:01",
            install_disk="/dev/nvme0n1",
            gpus={"rtx-4090": 1},
            extra_pools={},
        )
        await ensure_extra_pools(runner, node_def)
        cmds = [cmd for cmd, _ in runner.commands]
        assert "pvesm set local-zfs --sparse 1" in cmds


class TestVfioConfiguration:
    def test_cpu_vendor_and_cmdline_and_modules_merge(self):
        assert detect_cpu_vendor("vendor_id : GenuineIntel") == "intel"
        assert detect_cpu_vendor("vendor_id : AuthenticAMD") == "amd"

        cmd1, changed1 = merge_kernel_cmdline(
            "root=ZFS=rpool/ROOT/pve-1 quiet", "intel"
        )
        assert changed1 is True
        assert "intel_iommu=on" in cmd1
        assert "iommu=pt" in cmd1

        cmd2, changed2 = merge_kernel_cmdline(cmd1, "intel")
        assert changed2 is False
        assert cmd2 == cmd1

        cmd_amd, changed_amd = merge_kernel_cmdline("quiet", "amd")
        assert changed_amd is True
        assert "amd_iommu=on iommu=pt" in cmd_amd

        mods1, mchanged1 = merge_etc_modules("# comment\n")
        assert mchanged1 is True
        assert "vfio\nvfio_iommu_type1\nvfio_pci\n" in mods1
        mods2, mchanged2 = merge_etc_modules(mods1)
        assert mchanged2 is False
        assert mods2 == mods1

    def test_vfio_pci_selection_excludes_aspeed_and_matrox_bmc(self):
        lspci_out = (
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio [10de:22ba] (rev a1)\n"
            "0000:05:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000] (rev 52)\n"
            "0000:06:00.0 VGA compatible controller [0300]: Matrox Electronics Systems Ltd. MGA G200eW3 [102b:0536]\n"
            "0000:08:00.0 Display controller [0380]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 48 [1002:744c]\n"
        )
        ids = select_vfio_pci_ids(lspci_out)
        assert ids == ("10de:2684", "10de:22ba", "1002:744c")
        assert "1a03:2000" not in ids
        assert "102b:0536" not in ids

        filtered = select_vfio_pci_ids(lspci_out, pci_devices=("0000:01:00.0",))
        assert filtered == ("10de:2684", "10de:22ba")

        vfio_conf = render_vfio_conf(filtered)
        assert "options vfio-pci ids=10de:2684,10de:22ba" in vfio_conf
        blacklist_conf = render_blacklist_conf()
        for drv in ("nouveau", "nvidia", "amdgpu", "radeon"):
            assert f"blacklist {drv}" in blacklist_conf

    async def test_configure_vfio_reboots_once_and_is_idempotent(self):
        runner = FakeSshRunner(cpu_vendor="amd")
        _, node_def = _sample_node()
        recovered = 0

        async def _wait_rec() -> None:
            nonlocal recovered
            recovered += 1

        rebooted1 = await configure_vfio(runner, node_def, wait_for_recovery=_wait_rec)
        assert rebooted1 is True
        assert runner.reboot_count == 1
        assert recovered == 1
        assert "amd_iommu=on" in runner.files["/etc/kernel/cmdline"]
        assert "vfio_pci" in runner.files["/etc/modules"]
        assert "1a03:2000" not in runner.files["/etc/modprobe.d/mlgate-vfio.conf"]

        rebooted2 = await configure_vfio(runner, node_def, wait_for_recovery=_wait_rec)
        assert rebooted2 is False
        assert runner.reboot_count == 1


class TestGpuUnlockConfiguration:
    @pytest.mark.parametrize(
        ("vendor", "device", "expected"),
        [
            # Ampere (RTX 3000 series)
            ("10de", "2484", True),  # RTX 3070
            ("10de", "2488", True),  # RTX 3070 LHR
            ("10de", "2482", True),  # RTX 3070 Ti
            ("10de", "2206", True),  # RTX 3080
            ("10de", "2204", True),  # RTX 3090
            ("10de", "2203", True),  # RTX 3090 Ti
            ("10de", "2504", True),  # RTX 3060 LHR
            ("10de", "2507", True),  # RTX 3050
            # Ada Lovelace (RTX 4000 series)
            ("10de", "2882", True),  # RTX 4060
            ("10de", "2803", True),  # RTX 4060 Ti
            ("10de", "2786", True),  # RTX 4070
            ("10de", "2783", True),  # RTX 4070 SUPER
            ("10de", "2782", True),  # RTX 4070 Ti
            ("10de", "2705", True),  # RTX 4070 Ti SUPER
            ("10de", "2704", True),  # RTX 4080
            ("10de", "2702", True),  # RTX 4080 SUPER
            ("10de", "2684", True),  # RTX 4090
            ("10DE", "2685", True),  # RTX 4090 D (case-insensitive)
            # Unsupported / excluded generations & vendors
            ("10de", "1e07", False),  # Turing RTX 2080 Ti (FLR clears selectors)
            ("10de", "1e84", False),  # Turing RTX 2070 SUPER
            ("10de", "2c05", False),  # Blackwell RTX 5070 Ti
            ("10de", "2b85", False),  # Blackwell RTX 5090
            ("10de", "20b0", False),  # GA100 datacenter
            ("1002", "744c", False),  # AMD Radeon
            ("1a03", "2000", False),  # ASPEED BMC
        ],
    )
    def test_is_supported_gpu_unlock_device(self, vendor, device, expected):
        assert is_supported_gpu_unlock_device(vendor, device) is expected

    def test_select_gpu_unlock_targets_filters_generation_audio_bmc_and_pci_devices(
        self,
    ):
        lspci_out = (
            "0000:08:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484] (rev a1)\n"
            "0000:08:00.1 Audio device [0403]: NVIDIA Corporation GA104 High Definition Audio [10de:228b] (rev a1)\n"
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio [10de:22ba] (rev a1)\n"
            "0000:02:00.0 VGA compatible controller [0300]: NVIDIA Corporation TU104 [GeForce RTX 2070 SUPER] [10de:1e84] (rev a1)\n"
            "0000:03:00.0 VGA compatible controller [0300]: NVIDIA Corporation GB203 [GeForce RTX 5070 Ti] [10de:2c05] (rev a1)\n"
            "0000:04:00.0 Display controller [0380]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 48 [1002:744c]\n"
            "0000:05:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000]\n"
        )
        targets = select_gpu_unlock_targets(lspci_out)
        assert targets == ("0000:01:00.0", "0000:08:00.0")

        filtered_addr = select_gpu_unlock_targets(
            lspci_out, pci_devices=("0000:08:00.0",)
        )
        assert filtered_addr == ("0000:08:00.0",)

        filtered_slot = select_gpu_unlock_targets(lspci_out, pci_devices=("01:00",))
        assert filtered_slot == ("0000:01:00.0",)

    def test_kernel_cmdline_and_grub_and_vfio_conf_with_gpu_unlock(self):
        cmd1, changed1 = merge_kernel_cmdline(
            "root=ZFS=rpool/ROOT/pve-1 quiet",
            "intel",
            gpu_unlock_targets=("0000:01:00.0", "0000:02:00.0"),
        )
        assert changed1 is True
        assert "intel_iommu=on iommu=pt" in cmd1
        assert "gpu_unlock.targets=0000:01:00.0,0000:02:00.0" in cmd1

        # Idempotent re-merge
        cmd2, changed2 = merge_kernel_cmdline(
            cmd1,
            "intel",
            gpu_unlock_targets=("0000:01:00.0", "0000:02:00.0"),
        )
        assert changed2 is False
        assert cmd2 == cmd1

        # Opt-out removes stale gpu_unlock.targets=
        cmd3, changed3 = merge_kernel_cmdline(cmd1, "intel", gpu_unlock_targets=())
        assert changed3 is True
        assert "gpu_unlock.targets=" not in cmd3

        grub_in = 'GRUB_DEFAULT=0\nGRUB_CMDLINE_LINUX_DEFAULT="quiet"\n'
        grub_out, grub_changed = merge_grub_cmdline(
            grub_in, "amd", gpu_unlock_targets=("0000:01:00.0",)
        )
        assert grub_changed is True
        assert "gpu_unlock.targets=0000:01:00.0" in grub_out

        conf_with = render_vfio_conf(("10de:2684",), gpu_unlock=True)
        assert "softdep vfio-pci pre: gpu_unlock" in conf_with
        assert conf_with.index("softdep vfio-pci pre: gpu_unlock") < conf_with.index(
            "softdep nvidia pre: vfio-pci"
        )

        conf_without = render_vfio_conf(("10de:2684",), gpu_unlock=False)
        assert "gpu_unlock" not in conf_without

    async def test_ensure_gpu_unlock_installed_builds_without_sudo_and_is_idempotent(
        self,
    ):
        runner = FakeSshRunner()
        changed1 = await ensure_gpu_unlock_installed(runner)
        assert changed1 is True
        cmds = [cmd for cmd, _ in runner.commands]
        assert not any("sudo " in cmd for cmd in cmds)
        assert any("proxmox-default-headers" in cmd for cmd in cmds)
        assert any(GPU_UNLOCK_REPO_URL in cmd for cmd in cmds)
        assert any(GPU_UNLOCK_COMMIT in cmd for cmd in cmds)
        assert any("make -C" in cmd and " deb" in cmd for cmd in cmds)
        assert any("gpu-unlock-dkms_" in cmd for cmd in cmds)
        assert (
            runner.files["/var/lib/mlgate-gpu-unlock/installed-commit"].strip()
            == GPU_UNLOCK_COMMIT
        )

        # Second call with same commit skips rebuild/reinstall
        cmds_before = len(runner.commands)
        changed2 = await ensure_gpu_unlock_installed(runner)
        assert changed2 is False
        second_cmds = [cmd for cmd, _ in runner.commands[cmds_before:]]
        assert not any("make -C" in cmd for cmd in second_cmds)
        assert not any("apt-get install" in cmd for cmd in second_cmds)

        # Updating pinned commit triggers rebuild and refreshes stamp
        new_commit = "0123456789abcdef0123456789abcdef01234567"
        changed3 = await ensure_gpu_unlock_installed(runner, commit=new_commit)
        assert changed3 is True
        assert (
            runner.files["/var/lib/mlgate-gpu-unlock/installed-commit"].strip()
            == new_commit
        )

    async def test_configure_vfio_enables_gpu_unlock_for_rtx_3000_4000_in_single_reboot(
        self,
    ):
        runner = FakeSshRunner(cpu_vendor="intel")
        gpu_types = {
            "rtx-4090": GpuTypeDef(
                name="rtx-4090", vendor="nvidia", vram_gb=24, gpu_unlock=True
            ),
        }
        _, node_def = _sample_node(gpus={"rtx-4090": 2})
        recovered = 0

        async def _wait_rec() -> None:
            nonlocal recovered
            recovered += 1

        rebooted1 = await configure_vfio(
            runner, node_def, wait_for_recovery=_wait_rec, gpu_types=gpu_types
        )
        assert rebooted1 is True
        assert runner.reboot_count == 1
        assert recovered == 1
        assert (
            "gpu_unlock.targets=0000:01:00.0,0000:02:00.0"
            in runner.files["/etc/kernel/cmdline"]
        )
        assert (
            "softdep vfio-pci pre: gpu_unlock"
            in runner.files["/etc/modprobe.d/mlgate-vfio.conf"]
        )
        assert runner.gpu_unlock_module_loaded is True

        # Idempotent re-run does not reboot or rebuild
        cmds_before = len(runner.commands)
        rebooted2 = await configure_vfio(
            runner, node_def, wait_for_recovery=_wait_rec, gpu_types=gpu_types
        )
        assert rebooted2 is False
        assert runner.reboot_count == 1
        second_cmds = [cmd for cmd, _ in runner.commands[cmds_before:]]
        assert not any("make -C" in cmd for cmd in second_cmds)

    async def test_configure_vfio_skips_and_strips_gpu_unlock_on_non_target_node(self):
        runner = FakeSshRunner(
            cpu_vendor="intel",
            lspci_output=(
                "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GB203 [GeForce RTX 5070 Ti] [10de:2c05] (rev a1)\n"
                "0000:01:00.1 Audio device [0403]: NVIDIA Corporation Audio [10de:22e8] (rev a1)\n"
            ),
        )
        runner.files["/etc/kernel/cmdline"] = (
            "root=ZFS=rpool/ROOT/pve-1 boot=zfs intel_iommu=on iommu=pt gpu_unlock.targets=all\n"
        )
        gpu_types = {
            "rtx-5070ti": GpuTypeDef(
                name="rtx-5070ti", vendor="nvidia", vram_gb=16, gpu_unlock=False
            ),
        }
        _, node_def = _sample_node(gpus={"rtx-5070ti": 1})

        async def _wait_rec() -> None:
            return None

        rebooted = await configure_vfio(
            runner, node_def, wait_for_recovery=_wait_rec, gpu_types=gpu_types
        )
        assert rebooted is True
        assert "gpu_unlock.targets=" not in runner.files["/etc/kernel/cmdline"]
        assert "gpu_unlock" not in runner.files["/etc/modprobe.d/mlgate-vfio.conf"]
        assert runner.gpu_unlock_packages_installed is False

    async def test_configure_vfio_raises_when_gpu_unlock_module_fails_to_load(self):
        runner = FakeSshRunner(cpu_vendor="intel")
        runner.gpu_unlock_module_loads = False
        gpu_types = {
            "rtx-4090": GpuTypeDef(
                name="rtx-4090", vendor="nvidia", vram_gb=24, gpu_unlock=True
            ),
        }
        _, node_def = _sample_node(gpus={"rtx-4090": 2})

        async def _wait_rec() -> None:
            return None

        with pytest.raises(StateError) as exc:
            await configure_vfio(
                runner, node_def, wait_for_recovery=_wait_rec, gpu_types=gpu_types
            )
        assert "gpu_unlock" in str(exc.value)
        assert "Secure Boot" in str(exc.value)


class TestInventoryValidation:
    def test_accepts_valid_isolated_inventory(self):
        _, node_def = _sample_node(gpus={"rtx-4090": 2})
        inv = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 15, 24),
            ),
            iommu_isolated=True,
        )
        validate_node_inventory(inv, node_def, _flavors())

    def test_rejects_gpu_count_mismatch(self):
        _, node_def = _sample_node(gpus={"rtx-4090": 2})
        inv = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),),
            iommu_isolated=True,
        )
        with pytest.raises(StateError) as exc:
            validate_node_inventory(inv, node_def, _flavors())
        assert "mismatch" in str(exc.value)

    def test_rejects_non_isolated_or_split_iommu_group(self):
        _, node_def = _sample_node(
            gpus={"rtx-4090": 2}, allow_flavors=("4090-1", "4090-2")
        )
        unisolated = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 15, 24),
            ),
            iommu_isolated=False,
        )
        with pytest.raises(StateError) as exc_uniso:
            validate_node_inventory(unisolated, node_def, _flavors())
        assert "isolated" in str(exc_uniso.value)

        shared_group = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 14, 24),
            ),
            iommu_isolated=True,
        )
        with pytest.raises(StateError) as exc_split:
            validate_node_inventory(shared_group, node_def, _flavors())
        assert "IOMMU group 14" in str(exc_split.value)

        # Whole-node set flavor (allow_flavors=["4060-2"]) does not split the group
        _, dual_def = _sample_node(gpus={"rtx-4060": 2}, allow_flavors=("4060-2",))
        dual_inv = NodeInventory(
            cpu_cores=24,
            ram_gb=128,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4060", "0000:01:00.0", 10, 8),
                NodeGpuInfo("gpu-1", "rtx-4060", "0000:02:00.0", 10, 8),
            ),
            iommu_isolated=True,
        )
        validate_node_inventory(dual_inv, dual_def, _flavors())


class TestTemplateSelectionAndBuild:
    def test_render_cloud_init_disable_default_user(self):
        cfg = render_cloud_init_disable_default_user()
        assert "users: []" in cfg
        assert "disable_root: true" in cfg

    @pytest.mark.parametrize(
        ("gpus", "expected_ids", "expected_names"),
        [
            (
                {"rtx-4090": 2},
                (9001, 9002),
                (
                    "tpl-debian-default-nvidia",
                    "tpl-debian-desktop-nvidia",
                ),
            ),
            (
                {"radeon-pro-r9700": 1, "rx-9060xt": 1},
                (9011, 9012),
                (
                    "tpl-debian-default-amd",
                    "tpl-debian-desktop-amd",
                ),
            ),
        ],
    )
    def test_select_required_templates_by_vendor(
        self, gpus, expected_ids, expected_names
    ):
        _, node_def = _sample_node(gpus=gpus)
        specs = select_required_templates(node_def, _gpu_types())
        assert tuple(s.vmid for s in specs) == expected_ids
        assert tuple(s.name for s in specs) == expected_names

    async def test_ensure_templates_builds_and_is_idempotent(self):
        sh_bin = shutil.which("sh")
        assert sh_bin is not None
        runner = FakeSshRunner()
        _, node_def = _sample_node(gpus={"rtx-4090": 1})

        specs = await ensure_templates(runner, node_def, _gpu_types())
        assert [s.vmid for s in specs] == [9001, 9002]
        assert set(runner.vms) == {9001, 9002}
        assert all(runner.vms[v]["template"] is True for v in (9001, 9002))

        download_cmds = [
            cmd for cmd, _ in runner.commands if "debian-13-generic-amd64.qcow2" in cmd
        ]
        assert any(
            "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
            in cmd
            for cmd in download_cmds
        )

        vc_cmds = [
            cmd for cmd, _ in runner.commands if cmd.startswith("virt-customize ")
        ]
        assert len(vc_cmds) == 2
        assert all("--memsize 4096" in cmd for cmd in vc_cmds)

        resize_cmds = [
            cmd for cmd, _ in runner.commands if "virt-resize --expand /dev/sda1" in cmd
        ]
        assert len(resize_cmds) == 2
        assert all(
            "qemu-img create -f qcow2" in cmd and "20G" in cmd for cmd in resize_cmds
        )

        for vmid in (9001, 9002):
            script = runner.files[f"/var/lib/mlgate-templates/customize-{vmid}.sh"]
            assert "apt-get clean" in script
            assert "ubuntu" not in script.lower()
            assert "noble" not in script.lower()
            proc = subprocess.run(
                [sh_bin, "-n"],
                input=script,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"sh -n failed for {vmid}: {proc.stderr}"

        default_nvidia = runner.files["/var/lib/mlgate-templates/customize-9001.sh"]
        assert "main contrib non-free non-free-firmware" in default_nvidia
        assert "https://download.docker.com/linux/debian/gpg" in default_nvidia
        assert (
            "https://download.docker.com/linux/debian trixie stable" in default_nvidia
        )
        assert "linux-headers-amd64" in default_nvidia
        assert "debian13/x86_64/cuda-keyring_1.1-1_all.deb" in default_nvidia
        assert "nvidia-open" in default_nvidia
        assert "dkms autoinstall" in default_nvidia
        assert "nvidia-container-toolkit" in default_nvidia

        desktop_nvidia = runner.files["/var/lib/mlgate-templates/customize-9002.sh"]
        assert "firefox-esr" in desktop_nvidia
        assert "libgl1:i386" in desktop_nvidia
        assert "LizardByte/Sunshine/releases/latest" in desktop_nvidia
        assert "trixie" in desktop_nvidia

        create_cmds = [
            cmd for cmd, _ in runner.commands if cmd.startswith("qm create ")
        ]
        assert len(create_cmds) == 2
        assert all(
            "--machine q35" in cmd and "--bios ovmf" in cmd for cmd in create_cmds
        )
        set_cmds = [cmd for cmd, _ in runner.commands if cmd.startswith("qm set ")]
        assert all("discard=on" in cmd for cmd in set_cmds)
        # GPU power-limit helper and service are staged and enabled
        assert "/var/lib/mlgate-templates/mlgate-gpu-power-limit" in runner.files
        assert (
            "/var/lib/mlgate-templates/mlgate-gpu-power-limit.service" in runner.files
        )
        virt_cmds = [
            cmd for cmd, _ in runner.commands if cmd.startswith("virt-customize ")
        ]
        assert all("mlgate-gpu-power-limit" in cmd for cmd in virt_cmds)

        # Second run skips existing templates
        cmds_before = len(runner.commands)
        await ensure_templates(runner, node_def, _gpu_types())
        second_cmds = [cmd for cmd, _ in runner.commands[cmds_before:]]
        assert not any(cmd.startswith("qm create ") for cmd in second_cmds)

    async def test_ensure_templates_builds_amd_debian_packages(self):
        sh_bin = shutil.which("sh")
        assert sh_bin is not None
        runner = FakeSshRunner()
        _, node_def = _sample_node(gpus={"radeon-pro-r9700": 1, "rx-9060xt": 1})

        specs = await ensure_templates(runner, node_def, _gpu_types())
        assert [s.vmid for s in specs] == [9011, 9012]

        default_amd = runner.files["/var/lib/mlgate-templates/customize-9011.sh"]
        assert "firmware-amd-graphics" in default_amd
        assert "rocm-smi" in default_amd
        assert "amd-smi" in default_amd
        assert "rocm-smi-lib" not in default_amd
        assert "amdgpu-dkms" not in default_amd
        assert "ubuntu" not in default_amd.lower()

        for vmid in (9011, 9012):
            script = runner.files[f"/var/lib/mlgate-templates/customize-{vmid}.sh"]
            proc = subprocess.run(
                [sh_bin, "-n"],
                input=script,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"sh -n failed for {vmid}: {proc.stderr}"

    async def test_ensure_templates_rebuilds_legacy_ubuntu_templates(self):
        runner = FakeSshRunner()
        runner.vms = {
            9001: {
                "name": "tpl-ubuntu-default-nvidia",
                "template": True,
                "status": "stopped",
            },
            9002: {
                "name": "tpl-ubuntu-desktop-nvidia",
                "template": True,
                "status": "stopped",
            },
        }
        _, node_def = _sample_node(gpus={"rtx-4090": 1})

        await ensure_templates(runner, node_def, _gpu_types())

        assert runner.vms[9001]["name"] == "tpl-debian-default-nvidia"
        assert runner.vms[9002]["name"] == "tpl-debian-desktop-nvidia"
        assert all(runner.vms[v]["template"] is True for v in (9001, 9002))


class TestProxmoxNodeProvisioner:
    async def test_full_onboard_node_flow_and_idempotency(self, tmp_path: Path):
        node, node_def = _sample_node(
            gpus={"rtx-4090": 2},
            pci_devices=("0000:01:00.0", "0000:02:00.0"),
        )
        inv = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 15, 24),
            ),
            iommu_isolated=True,
        )
        runner = FakeSshRunner()
        hv = FakeHypervisor(inv)
        token_store = PveTokenStore(tmp_path / "pve-tokens.json")
        cfg = CoreConfig(
            ml_gate_ip="192.168.250.2",
            smb_ip="192.168.250.3",
            gateway_ip="192.168.250.1",
            vm_subnet_cidr="192.168.248.0/22",
            corp_subnet_cidr="192.168.100.0/23",
        )
        provisioner = ProxmoxNodeProvisioner(
            hypervisor=hv,
            token_store=token_store,
            core_config=cfg,
            ssh_runner_factory=lambda _n: runner,
            sleep_fn=_instant_sleep,
        )

        steps: list[str] = []
        result = await provisioner.onboard_node(
            node,
            node_def,
            _gpu_types(),
            _flavors(),
            on_step=steps.append,
        )

        assert result == inv
        assert steps == [
            "api_token",
            "storage",
            "vfio",
            "inventory",
            "firewall",
            "templates",
            "smoke_test",
        ]
        # Token persisted with 0600
        tok = token_store.get(node.name)
        assert tok is not None
        assert tok.token_id == "ml-gate@pam!ml-gate"
        assert (tmp_path / "pve-tokens.json").stat().st_mode & 0o777 == 0o600
        # pci_devices filter forwarded to probe_node_inventory
        assert hv.probe_calls == [("gpu-01", ("0000:01:00.0", "0000:02:00.0"))]
        # Pools & templates & firewall created; smoke VM cleaned up
        assert runner.zfs_pools == {"fast": "/dev/nvme1n1"}
        assert runner.lvm_vgs == {"hdd": "/dev/sda"}
        assert set(runner.vms) == {9001, 9002}
        assert "enable: 1" in runner.files["/etc/pve/firewall/cluster.fw"]
        assert (
            "192.168.250.2 -p tcp -dport 9100"
            in runner.files[f"/etc/pve/nodes/{node.name}/host.fw"]
        )
        assert runner.reboot_count == 1

        # Second run is idempotent: token reused, no reboot, no template rebuild
        steps2: list[str] = []
        await provisioner.onboard_node(
            node,
            node_def,
            _gpu_types(),
            _flavors(),
            on_step=steps2.append,
        )
        assert steps2 == steps
        assert runner.reboot_count == 1
        assert set(runner.vms) == {9001, 9002}

    async def test_full_onboard_node_with_gpu_unlock_enabled(self, tmp_path: Path):
        node, node_def = _sample_node(
            gpus={"rtx-3070": 2},
            pci_devices=("0000:01:00.0", "0000:02:00.0"),
        )
        inv = NodeInventory(
            cpu_cores=32,
            ram_gb=128,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-3070", "0000:01:00.0", 14, 8),
                NodeGpuInfo("gpu-1", "rtx-3070", "0000:02:00.0", 15, 8),
            ),
            iommu_isolated=True,
        )
        runner = FakeSshRunner(
            lspci_output=(
                "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484] (rev a1)\n"
                "0000:01:00.1 Audio device [0403]: NVIDIA Corporation GA104 Audio [10de:228b] (rev a1)\n"
                "0000:02:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484] (rev a1)\n"
                "0000:02:00.1 Audio device [0403]: NVIDIA Corporation GA104 Audio [10de:228b] (rev a1)\n"
            )
        )
        hv = FakeHypervisor(inv)
        token_store = PveTokenStore(tmp_path / "pve-tokens.json")
        gpu_types = {
            "rtx-3070": GpuTypeDef(
                name="rtx-3070", vendor="nvidia", vram_gb=8, gpu_unlock=True
            ),
        }
        flavors = {
            "3070-2": FlavorDef(
                name="3070-2",
                gpus={"rtx-3070": 2},
                vcpus=8,
                ram_gb=48,
                disk_gb=120,
            ),
        }
        provisioner = ProxmoxNodeProvisioner(
            hypervisor=hv,
            token_store=token_store,
            ssh_runner_factory=lambda _n: runner,
            sleep_fn=_instant_sleep,
        )

        result = await provisioner.onboard_node(node, node_def, gpu_types, flavors)
        assert result == inv
        assert runner.reboot_count == 1
        assert (
            "gpu_unlock.targets=0000:01:00.0,0000:02:00.0"
            in runner.files["/etc/kernel/cmdline"]
        )
        assert (
            "softdep vfio-pci pre: gpu_unlock"
            in runner.files["/etc/modprobe.d/mlgate-vfio.conf"]
        )
        assert runner.gpu_unlock_module_loaded is True

        # Idempotent re-run
        await provisioner.onboard_node(node, node_def, gpu_types, flavors)
        assert runner.reboot_count == 1


class TestShellHelpers:
    @pytest.mark.parametrize(
        "filename",
        [
            "mlgate-guest-init.sh",
            "mlgate-desktop-init.sh",
            "mlgate-gpu-metrics.sh",
            "mlgate-gpu-power-limit.sh",
        ],
    )
    def test_shell_scripts_pass_bash_syntax_check(self, filename):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None
        script_path = (
            Path(__file__).resolve().parents[2]
            / "provision"
            / "node_onboard"
            / filename
        )
        proc = subprocess.run(
            [bash_bin, "-n", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    def test_guest_init_script_covers_uid_mounts_power_limit_and_identity(self):
        content = load_guest_init_script()
        assert "20000 <= uid <= 59999" in content
        assert "NOPASSWD: ALL" in content
        assert "for grp in docker render video" in content
        assert '"raw"' not in content
        assert "gpu_power_limits" in content
        assert "mlgate-gpu-power-limit" in content
        assert "mkfs.ext4" in content
        assert "chmod 0555" in content
        assert "/root/.nas-credentials" in content
        assert "0o600" in content
        assert "_netdev,nofail,x-systemd.automount" in content
        assert "systemd-machine-id-setup" in content
        assert "ssh-keygen -A" in content

    def test_desktop_init_script_covers_edid_gdm_grdctl_and_sunshine(self):
        content = load_desktop_init_script()
        assert "--json-stdin" in content
        assert "MLGateVirtualMonitor" in content
        assert "WaylandEnable=true" in content
        assert "AutomaticLoginEnable=true" in content
        assert "grdctl" in content
        assert "sunshine" in content
        assert "docker0" in content
        assert "virbr" in content
        assert "ip -4 route show default" in content

    def test_gpu_metrics_script_writes_prom_atomically(self):
        content = load_gpu_metrics_script()
        assert "/var/lib/prometheus/node-exporter/mlgate_vm.prom" in content
        assert 'mv -f "$TMP_FILE" "$OUT_FILE"' in content
        for metric in (
            "mlgate_gpu_info",
            "mlgate_gpu_utilization_ratio",
            "mlgate_gpu_memory_used_bytes",
            "mlgate_gpu_memory_total_bytes",
            "mlgate_gpu_temperature_celsius",
            "mlgate_gpu_power_watts",
            "mlgate_gpu_power_limit_watts",
            "mlgate_gpu_power_limit_target_watts",
        ):
            assert metric in content

    def test_gpu_power_limit_script_enforce_detects_drift_config_update_and_tamper(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        script_path = tmp_path / "mlgate-gpu-power-limit"
        script_path.write_text(load_gpu_power_limit_script(), encoding="utf-8")
        script_path.chmod(0o755)

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        state_file = tmp_path / "fake-nvidia.json"
        state_file.write_text(
            json.dumps(
                {
                    "gpus": [
                        {
                            "index": 0,
                            "name": "NVIDIA GeForce RTX 4090",
                            "power_limit_w": 450.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        fake_nv = fake_bin / "nvidia-smi"
        fake_nv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "state_path = Path(os.environ['FAKE_NV_STATE'])\n"
            "data = json.loads(state_path.read_text())\n"
            "args = sys.argv[1:]\n"
            "if '-pm' in args:\n"
            "    sys.exit(0)\n"
            "if '-pl' in args:\n"
            "    pl = float(args[args.index('-pl') + 1])\n"
            "    idx = int(args[args.index('-i') + 1]) if '-i' in args else None\n"
            "    for g in data['gpus']:\n"
            "        if idx is None or g['index'] == idx:\n"
            "            g['power_limit_w'] = pl\n"
            "    state_path.write_text(json.dumps(data))\n"
            "    sys.exit(0)\n"
            "if any(a.startswith('--query-gpu=') for a in args):\n"
            "    for g in data['gpus']:\n"
            "        print(f\"{g['index']}, {g['name']}, {g['power_limit_w']:.2f}\")\n"
            "    sys.exit(0)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        fake_nv.chmod(0o755)

        cfg_file = tmp_path / "power-limit.json"
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["FAKE_NV_STATE"] = str(state_file)
        env["MLGATE_POWER_LIMIT_CONFIG"] = str(cfg_file)

        # 1. Initial apply from config file
        cfg_file.write_text(json.dumps({"limits": {"rtx-4090": 350}}), encoding="utf-8")
        proc_apply = subprocess.run(
            [bash_bin, str(script_path), "--apply"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_apply.returncode == 0, proc_apply.stderr
        assert json.loads(state_file.read_text())["gpus"][0]["power_limit_w"] == 350.0

        # 2. Enforce with matching limit -> changed=False
        proc_ok = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350}}),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_ok.returncode == 0, proc_ok.stderr
        out_ok = json.loads(proc_ok.stdout)
        assert out_ok["config_tampered"] is False
        assert out_ok["gpus"][0]["changed"] is False
        assert out_ok["gpus"][0]["applied_watts"] == 350.0

        # 3. User raises GPU power limit back to 450W -> detected, reset to 350W, changed=True
        state_file.write_text(
            json.dumps(
                {
                    "gpus": [
                        {
                            "index": 0,
                            "name": "NVIDIA GeForce RTX 4090",
                            "power_limit_w": 450.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        proc_drift = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350}}),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_drift.returncode == 0, proc_drift.stderr
        out_drift = json.loads(proc_drift.stdout)
        assert out_drift["gpus"][0]["changed"] is True
        assert out_drift["gpus"][0]["previous_watts"] == 450.0
        assert out_drift["gpus"][0]["applied_watts"] == 350.0
        assert out_drift["gpus"][0]["reset_ok"] is True
        assert json.loads(state_file.read_text())["gpus"][0]["power_limit_w"] == 350.0

        # 4. User tampers BOTH config file (350 -> 450) and GPU power limit (350 -> 450)
        #    -> script MUST report both config_tampered=True and changed=True and reset to 350W
        cfg_file.write_text(json.dumps({"limits": {"rtx-4090": 450}}), encoding="utf-8")
        state_file.write_text(
            json.dumps(
                {
                    "gpus": [
                        {
                            "index": 0,
                            "name": "NVIDIA GeForce RTX 4090",
                            "power_limit_w": 450.0,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        proc_both = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350}}),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_both.returncode == 0, proc_both.stderr
        out_both = json.loads(proc_both.stdout)
        assert out_both["config_tampered"] is True
        assert out_both["gpus"][0]["changed"] is True
        assert out_both["gpus"][0]["applied_watts"] == 350.0
        assert json.loads(cfg_file.read_text())["limits"] == {"rtx-4090": 350}

        # 5. User deletes config file -> config_tampered=True and file restored
        cfg_file.unlink()
        proc_tamper = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350}}),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_tamper.returncode == 0, proc_tamper.stderr
        out_tamper = json.loads(proc_tamper.stdout)
        assert out_tamper["config_tampered"] is True
        assert cfg_file.is_file()

        # 6. Zero GPUs detected -> non-zero exit so host raises alert
        state_file.write_text(json.dumps({"gpus": []}), encoding="utf-8")
        proc_zero = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350}}),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_zero.returncode != 0

    def test_gpu_power_limit_script_heterogeneous_amd_and_nvidia_matching(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None
        script_path = tmp_path / "mlgate-gpu-power-limit"
        script_path.write_text(load_gpu_power_limit_script(), encoding="utf-8")
        script_path.chmod(0o755)

        # 1. Heterogeneous AMD (Radeon AI PRO R9700 + RX 9060 XT) via fake rocm-smi
        # Isolate PATH so a real host nvidia-smi cannot shadow the fake rocm-smi.
        python3_bin = shutil.which("python3")
        assert python3_bin is not None
        amd_bin = tmp_path / "amd_bin"
        amd_bin.mkdir()
        (amd_bin / "python3").symlink_to(python3_bin)
        amd_state = tmp_path / "fake-rocm.json"
        amd_args_log = tmp_path / "rocm-args.log"
        amd_state.write_text(
            json.dumps(
                {
                    "card0": {
                        "Card series": "AMD Radeon AI PRO R9700",
                        "Max Graphics Package Power (W)": "300.0",
                    },
                    "card1": {
                        "Card series": "AMD Radeon RX 9060 XT",
                        "Max Graphics Package Power (W)": "160.0",
                    },
                }
            ),
            encoding="utf-8",
        )
        fake_rocm = amd_bin / "rocm-smi"
        fake_rocm.write_text(
            f"#!{python3_bin}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "state_path = Path(os.environ['FAKE_ROCM_STATE'])\n"
            "log_path = Path(os.environ['FAKE_ROCM_LOG'])\n"
            "args = sys.argv[1:]\n"
            "with log_path.open('a') as fh:\n"
            "    fh.write(' '.join(args) + '\\n')\n"
            "data = json.loads(state_path.read_text())\n"
            "if '--setpoweroverdrive' in args:\n"
            "    assert '--autorespond' in args and 'YES' in args\n"
            "    w = float(args[args.index('--setpoweroverdrive') + 1])\n"
            "    d = args[args.index('-d') + 1]\n"
            "    data[f'card{d}']['Max Graphics Package Power (W)'] = f'{w:.1f}'\n"
            "    state_path.write_text(json.dumps(data))\n"
            "    sys.exit(0)\n"
            "print(json.dumps(data))\n",
            encoding="utf-8",
        )
        fake_rocm.chmod(0o755)

        amd_cfg = tmp_path / "amd-power-limit.json"
        amd_env = dict(os.environ)
        amd_env["PATH"] = str(amd_bin)
        amd_env["FAKE_ROCM_STATE"] = str(amd_state)
        amd_env["FAKE_ROCM_LOG"] = str(amd_args_log)
        amd_env["MLGATE_POWER_LIMIT_CONFIG"] = str(amd_cfg)

        proc_amd = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"radeon-pro-r9700": 250, "rx-9060xt": 150}}),
            env=amd_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_amd.returncode == 0, proc_amd.stderr
        amd_out = json.loads(proc_amd.stdout)
        by_idx = {g["index"]: g for g in amd_out["gpus"]}
        assert by_idx[0]["target_watts"] == 250
        assert by_idx[0]["applied_watts"] == 250.0
        assert by_idx[1]["target_watts"] == 150
        assert by_idx[1]["applied_watts"] == 150.0

        # 2. Heterogeneous NVIDIA (RTX 4090 + RTX 5070 Ti) must not misclassify 5070 Ti as 4090
        nv_bin = tmp_path / "nv_bin"
        nv_bin.mkdir()
        nv_state = tmp_path / "fake-nv-het.json"
        nv_state.write_text(
            json.dumps(
                {
                    "gpus": [
                        {
                            "index": 0,
                            "name": "NVIDIA GeForce RTX 4090",
                            "power_limit_w": 450.0,
                        },
                        {
                            "index": 1,
                            "name": "NVIDIA GeForce RTX 5070 Ti",
                            "power_limit_w": 300.0,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        fake_nv = nv_bin / "nvidia-smi"
        fake_nv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "state_path = Path(os.environ['FAKE_NV_STATE'])\n"
            "data = json.loads(state_path.read_text())\n"
            "args = sys.argv[1:]\n"
            "if '-pm' in args:\n"
            "    sys.exit(0)\n"
            "if '-pl' in args:\n"
            "    pl = float(args[args.index('-pl') + 1])\n"
            "    idx = int(args[args.index('-i') + 1])\n"
            "    for g in data['gpus']:\n"
            "        if g['index'] == idx:\n"
            "            g['power_limit_w'] = pl\n"
            "    state_path.write_text(json.dumps(data))\n"
            "    sys.exit(0)\n"
            "for g in data['gpus']:\n"
            "    print(f\"{g['index']}, {g['name']}, {g['power_limit_w']:.2f}\")\n",
            encoding="utf-8",
        )
        fake_nv.chmod(0o755)

        nv_cfg = tmp_path / "nv-power-limit.json"
        nv_env = dict(os.environ)
        nv_env["PATH"] = f"{nv_bin}:/usr/bin:/bin"
        nv_env["FAKE_NV_STATE"] = str(nv_state)
        nv_env["MLGATE_POWER_LIMIT_CONFIG"] = str(nv_cfg)

        proc_nv = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"rtx-4090": 350, "rtx-5070ti": 250}}),
            env=nv_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_nv.returncode == 0, proc_nv.stderr
        nv_out = json.loads(proc_nv.stdout)
        nv_by_idx = {g["index"]: g for g in nv_out["gpus"]}
        assert nv_by_idx[0]["target_watts"] == 350
        assert nv_by_idx[0]["applied_watts"] == 350.0
        assert nv_by_idx[1]["target_watts"] == 250
        assert nv_by_idx[1]["applied_watts"] == 250.0

    def test_json_stdin_heredoc_preserves_outer_stdin(self, tmp_path: Path):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        # Extract the exact exec 3<&0 ... PYEOF block from both scripts and run via bash
        guest_content = load_guest_init_script()
        guest_block = guest_content[
            guest_content.index("exec 3<&0") : guest_content.index("\nPYEOF\n")
            + len("\nPYEOF\n")
        ]
        env_out = tmp_path / "guest.env"
        pl_cfg_out = tmp_path / "power-limit.json"
        guest_runner = tmp_path / "run_guest_parse.sh"
        guest_runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"export MLGATE_POWER_LIMIT_CONFIG={shlex.quote(str(pl_cfg_out))}\n"
            f"TMP_ENV={shlex.quote(str(env_out))}\n{guest_block}",
            encoding="utf-8",
        )
        proc1 = subprocess.run(
            [bash_bin, str(guest_runner)],
            input=json.dumps(
                {
                    "username": "alice",
                    "uid": 20001,
                    "image": "default",
                    "smb_ip": "192.168.250.11",
                    "smb_secret": None,
                    "regenerate_identity": True,
                    "gpu_power_limits": {"rtx-4090": 350},
                }
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc1.returncode == 0, proc1.stderr
        parsed_env = env_out.read_text(encoding="utf-8")
        assert "USERNAME=alice" in parsed_env
        assert "TARGET_UID=20001" in parsed_env
        assert "REGENERATE_IDENTITY=1" in parsed_env
        assert "HAS_GPU_POWER_LIMITS=1" in parsed_env
        assert json.loads(pl_cfg_out.read_text(encoding="utf-8")) == {
            "limits": {"rtx-4090": 350}
        }

        # raw image must be rejected by guest-init
        proc_raw = subprocess.run(
            [bash_bin, str(guest_runner)],
            input=json.dumps(
                {
                    "username": "alice",
                    "uid": 20001,
                    "image": "raw",
                    "smb_ip": "192.168.250.11",
                    "smb_secret": None,
                }
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_raw.returncode != 0

        desk_content = load_desktop_init_script()
        desk_block = desk_content[
            desk_content.index("exec 3<&0") : desk_content.index("\nPYEOF\n")
            + len("\nPYEOF\n")
        ]
        user_file = tmp_path / "user"
        pass_file = tmp_path / "pass"
        desk_runner = tmp_path / "run_desk_parse.sh"
        desk_runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"USER_FILE={shlex.quote(str(user_file))}\n"
            f"PASS_FILE={shlex.quote(str(pass_file))}\n"
            f"{desk_block}",
            encoding="utf-8",
        )
        proc2 = subprocess.run(
            [bash_bin, str(desk_runner)],
            input=json.dumps({"username": "alice", "password": "temp-password-1234"}),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert user_file.read_text(encoding="utf-8") == "alice"
        assert pass_file.read_text(encoding="utf-8") == "temp-password-1234"
