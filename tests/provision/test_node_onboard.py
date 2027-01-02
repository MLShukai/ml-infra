"""Tests for pure logic in ``provision.node_onboard`` and executable guest scripts."""

import base64
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Literal

import pytest

from mlgate_adapters.proxmox.tokens import PveNodeToken, PveTokenStore
from mlgate_core.errors import ExternalServiceError, StateError
from mlgate_core.machines import (
    ExtraPoolDef,
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    NodeDef,
)
from mlgate_core.types import CoreConfig, Node, NodeGpuInfo, NodeInventory
from provision.node_onboard import (
    LvmThinLayout,
    ProxmoxNodeProvisioner,
    SshResult,
    TemplateSpec,
    allocate_template_vmid,
    check_safe_extra_disk,
    check_wipeable_extra_disk,
    compute_lvmthin_layout,
    configure_vfio,
    detect_cpu_vendor,
    ensure_templates,
    find_template_vmids_with_clones,
    format_template_revision_tag,
    is_managed_template_config,
    is_supported_gpu_unlock_device,
    load_desktop_init_script,
    load_gpu_power_limit_script,
    load_guest_init_script,
    load_virtual_display_script,
    merge_etc_modules,
    merge_grub_cmdline,
    merge_kernel_cmdline,
    parse_qm_list_vmids,
    parse_rpool_devices,
    parse_sha512sums_entry,
    render_amdgpu_unbind_service,
    render_blacklist_conf,
    render_generation_template_name,
    render_igpu_d3cold_udev_rule,
    render_vfio_conf,
    select_gpu_unlock_targets,
    select_required_templates,
    select_vfio_pci_ids,
    validate_node_inventory,
    wait_for_node_recovery,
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
            name="4090-1", gpus={"rtx-4090": 1}, vcpus=8, ram_gb=64, disk_gb=150
        ),
        "4090-2": FlavorDef(
            name="4090-2", gpus={"rtx-4090": 2}, vcpus=16, ram_gb=128, disk_gb=200
        ),
        "4060-2": FlavorDef(
            name="4060-2", gpus={"rtx-4060": 2}, vcpus=20, ram_gb=96, disk_gb=150
        ),
        "radeon-set": FlavorDef(
            name="radeon-set",
            gpus={"radeon-pro-r9700": 1, "rx-9060xt": 1},
            vcpus=20,
            ram_gb=96,
            disk_gb=150,
        ),
    }


def _sample_node_def(
    name: str = "gpu-01",
    *,
    gpus: dict[str, int] | None = None,
    extra_pools: dict[Literal["fast", "hdd"], ExtraPoolDef] | None = None,
    allow_flavors: tuple[str, ...] = (),
    pci_devices: tuple[str, ...] = (),
) -> NodeDef:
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
    return NodeDef(
        name=name,
        ip="192.168.250.21",
        mac="aa:bb:cc:dd:ee:01",
        install_disk="/dev/disk/by-id/nvme-os-1tb",
        gpus={"rtx-4090": 2} if gpus is None else dict(gpus),
        extra_pools=resolved_pools,
        allow_flavors=allow_flavors,
        pci_devices=pci_devices,
    )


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
            check_safe_extra_disk("/dev/nvme0n1p1", "/dev/nvme0n1", lsblk)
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

        assert parse_rpool_devices(by_id_rpool, realpath_fn=_realpath) == {
            "/dev/nvme1n1p3"
        }

        with pytest.raises(StateError) as exc_rpool_symlink:
            check_safe_extra_disk(
                "/dev/disk/by-id/nvme-fast-2tb",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                rpool_status_text=by_id_rpool,
                realpath_fn=_realpath,
            )
        assert "rpool" in str(exc_rpool_symlink.value)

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
        assert (
            check_safe_extra_disk(
                "/dev/disk/by-id/nvme-fast-2tb",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                resolved_target="/dev/nvme1n1",
                resolved_install="/dev/nvme0n1",
            )
            == "/dev/nvme1n1"
        )
        assert (
            check_safe_extra_disk(
                "/dev/disk/by-id/ata-hdd-10tb",
                "/dev/disk/by-id/nvme-os-1tb",
                lsblk,
                resolved_target="/dev/sda",
                resolved_install="/dev/nvme0n1",
            )
            == "/dev/sda"
        )

    def test_check_wipeable_extra_disk_protects_os_and_allows_unmounted_dirty_secondary(
        self,
    ):
        lsblk = _sample_lsblk()
        # Add an unmounted dirty secondary disk with an old ext4 partition
        dirty_lsblk: dict[str, object] = {
            "blockdevices": [
                *lsblk["blockdevices"],  # type: ignore[misc]
                {
                    "name": "sdc",
                    "kname": "sdc",
                    "pkname": None,
                    "path": "/dev/sdc",
                    "type": "disk",
                    "mountpoint": None,
                    "mountpoints": [None],
                    "fstype": None,
                    "children": [
                        {
                            "name": "sdc1",
                            "kname": "sdc1",
                            "pkname": "sdc",
                            "path": "/dev/sdc1",
                            "type": "part",
                            "mountpoint": None,
                            "mountpoints": [None],
                            "fstype": "ext4",
                        }
                    ],
                },
            ]
        }

        # Still rejects install_disk, rpool, other imported ZFS pools, and mounted disks
        with pytest.raises(StateError, match="install_disk"):
            check_wipeable_extra_disk(
                "/dev/nvme0n1",
                "/dev/disk/by-id/nvme-os-1tb",
                dirty_lsblk,
                resolved_install="/dev/nvme0n1",
            )
        with pytest.raises(StateError, match="mountpoint"):
            check_wipeable_extra_disk("/dev/sdb", "/dev/nvme0n1", dirty_lsblk)
        imported_zfs = (
            "  pool: rpool\n"
            " config:\n"
            "    NAME            STATE\n"
            "    rpool           ONLINE\n"
            "      /dev/nvme0n1p2 ONLINE\n"
            "\n"
            "  pool: fast\n"
            " config:\n"
            "    NAME            STATE\n"
            "    fast            ONLINE\n"
            "      /dev/nvme1n1  ONLINE\n"
        )
        with pytest.raises(StateError, match="ZFS pool"):
            check_wipeable_extra_disk(
                "/dev/nvme1n1",
                "/dev/nvme0n1",
                dirty_lsblk,
                zpool_status_text=imported_zfs,
            )

        # Allows unmounted secondary disk that still holds an old ext4 partition
        assert (
            check_wipeable_extra_disk(
                "/dev/disk/by-id/ata-old-hdd",
                "/dev/disk/by-id/nvme-os-1tb",
                dirty_lsblk,
                zpool_status_text=imported_zfs,
                resolved_target="/dev/sdc",
                resolved_install="/dev/nvme0n1",
            )
            == "/dev/sdc"
        )


class TestVfioAndGpuUnlockLogic:
    def test_cpu_vendor_cmdline_grub_and_modules_merge_are_idempotent(self):
        assert detect_cpu_vendor("vendor_id : GenuineIntel") == "intel"
        assert detect_cpu_vendor("vendor_id : AuthenticAMD") == "amd"

        cmd1, changed1 = merge_kernel_cmdline(
            "root=ZFS=rpool/ROOT/pve-1 quiet",
            "intel",
            gpu_unlock_targets=("0000:01:00.0", "0000:02:00.0"),
        )
        assert changed1 is True
        assert "intel_iommu=on iommu=pt" in cmd1
        assert "gpu_unlock.targets=0000:01:00.0,0000:02:00.0" in cmd1

        cmd2, changed2 = merge_kernel_cmdline(
            cmd1, "intel", gpu_unlock_targets=("0000:01:00.0", "0000:02:00.0")
        )
        assert changed2 is False and cmd2 == cmd1

        # Opt-out removes stale gpu_unlock.targets=
        cmd3, changed3 = merge_kernel_cmdline(cmd1, "intel", gpu_unlock_targets=())
        assert changed3 is True
        assert "gpu_unlock.targets=" not in cmd3

        grub_out, grub_changed = merge_grub_cmdline(
            'GRUB_DEFAULT=0\nGRUB_CMDLINE_LINUX_DEFAULT="quiet"\n',
            "amd",
            gpu_unlock_targets=("0000:01:00.0",),
        )
        assert grub_changed is True
        assert "amd_iommu=on iommu=pt" in grub_out
        assert "gpu_unlock.targets=0000:01:00.0" in grub_out

        mods1, mchanged1 = merge_etc_modules("# comment\n")
        assert mchanged1 is True
        assert "vfio\nvfio_iommu_type1\nvfio_pci\n" in mods1
        assert merge_etc_modules(mods1) == (mods1, False)

    def test_vfio_pci_selection_excludes_bmc_and_orders_gpu_unlock_softdep(self):
        lspci_out = (
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio [10de:22ba] (rev a1)\n"
            "0000:05:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000] (rev 52)\n"
            "0000:06:00.0 VGA compatible controller [0300]: Matrox Electronics Systems Ltd. MGA G200eW3 [102b:0536]\n"
            "0000:08:00.0 Display controller [0380]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 48 [1002:744c]\n"
        )
        ids = select_vfio_pci_ids(lspci_out)
        assert ids == ("10de:2684", "10de:22ba", "1002:744c")

        filtered = select_vfio_pci_ids(lspci_out, pci_devices=("0000:01:00.0",))
        assert filtered == ("10de:2684", "10de:22ba")

        conf_with = render_vfio_conf(filtered, gpu_unlock=True)
        assert "options vfio-pci ids=10de:2684,10de:22ba" in conf_with
        assert conf_with.index("softdep vfio-pci pre: gpu_unlock") < conf_with.index(
            "softdep nvidia pre: vfio-pci"
        )
        assert "gpu_unlock" not in render_vfio_conf(filtered, gpu_unlock=False)
        blacklist_conf = render_blacklist_conf()
        for drv in ("nouveau", "nvidia", "amdgpu", "radeon"):
            assert f"blacklist {drv}" in blacklist_conf
        assert "blacklist i915" not in blacklist_conf

        # desktop_display_pci includes auxiliary iGPU + companion HDMI audio while
        # excluding unrelated APU functions on the same slot (Ryzen 8700G 1022:* PSP/USB/ACP).
        lspci_igpu = (
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GB203 [GeForce RTX 5070 Ti] [10de:2c05]\n"
            "0000:01:00.1 Audio device [0403]: NVIDIA Corporation High Definition Audio [10de:22e9]\n"
            "0000:c6:00.0 VGA compatible controller [0300]: Advanced Micro Devices, Inc. [AMD/ATI] Phoenix3 [1002:15bf]\n"
            "0000:c6:00.1 Audio device [0403]: Advanced Micro Devices, Inc. [AMD/ATI] Rembrandt Audio [1002:1640]\n"
            "0000:c6:00.2 Encryption controller [1080]: Advanced Micro Devices, Inc. [AMD] Phoenix CCP/PSP [1022:15c7]\n"
            "0000:c6:00.3 USB controller [0c03]: Advanced Micro Devices, Inc. [AMD] Phoenix USB 3.1 xHCI [1022:15b9]\n"
            "0000:c6:00.6 Audio device [0403]: Advanced Micro Devices, Inc. [AMD] Family 17h/19h HD Audio [1022:15e3]\n"
            "0000:00:02.0 VGA compatible controller [0300]: Intel Corporation UHD Graphics [8086:a780]\n"
        )
        amd_igpu_ids = select_vfio_pci_ids(
            lspci_igpu,
            pci_devices=("0000:01:00.0",),
            desktop_display_pci="0000:c6:00.0",
        )
        assert amd_igpu_ids == ("10de:2c05", "10de:22e9", "1002:15bf", "1002:1640")

        intel_igpu_ids = select_vfio_pci_ids(
            lspci_igpu,
            pci_devices=("0000:01:00.0",),
            desktop_display_pci="0000:00:02.0",
        )
        assert intel_igpu_ids == ("10de:2c05", "10de:22e9", "8086:a780")

        intel_bl = render_blacklist_conf(include_intel=True)
        assert "blacklist i915" in intel_bl
        assert "blacklist xe" in intel_bl
        intel_vfio = render_vfio_conf(intel_igpu_ids, include_intel=True)
        assert "softdep i915 pre: vfio-pci" in intel_vfio
        assert "softdep xe pre: vfio-pci" in intel_vfio

        d3cold_rule = render_igpu_d3cold_udev_rule("0000:c6:00.0")
        assert 'KERNEL=="0000:c6:00.0"' in d3cold_rule
        assert 'ATTR{d3cold_allowed}="0"' in d3cold_rule

    @pytest.mark.parametrize(
        ("vendor", "device", "expected"),
        [
            ("10de", "2484", True),  # Ampere RTX 3070
            ("10de", "2204", True),  # Ampere RTX 3090
            ("10de", "2882", True),  # Ada RTX 4060
            ("10DE", "2684", True),  # Ada RTX 4090 (case-insensitive)
            ("10de", "1e07", False),  # Turing RTX 2080 Ti (FLR clears selectors)
            ("10de", "2c05", False),  # Blackwell RTX 5070 Ti
            ("10de", "20b0", False),  # GA100 datacenter
            ("1002", "744c", False),  # AMD Radeon
            ("1a03", "2000", False),  # ASPEED BMC
        ],
    )
    def test_is_supported_gpu_unlock_device(
        self, vendor: str, device: str, expected: bool
    ):
        assert is_supported_gpu_unlock_device(vendor, device) is expected

    def test_select_gpu_unlock_targets_filters_generation_audio_bmc_and_pci_devices(
        self,
    ):
        lspci_out = (
            "0000:08:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484] (rev a1)\n"
            "0000:08:00.1 Audio device [0403]: NVIDIA Corporation GA104 High Definition Audio [10de:228b] (rev a1)\n"
            "0000:01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684] (rev a1)\n"
            "0000:02:00.0 VGA compatible controller [0300]: NVIDIA Corporation TU104 [GeForce RTX 2070 SUPER] [10de:1e84] (rev a1)\n"
            "0000:03:00.0 VGA compatible controller [0300]: NVIDIA Corporation GB203 [GeForce RTX 5070 Ti] [10de:2c05] (rev a1)\n"
            "0000:04:00.0 Display controller [0380]: Advanced Micro Devices, Inc. [AMD/ATI] Navi 48 [1002:744c]\n"
            "0000:05:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. ASPEED Graphics Family [1a03:2000]\n"
        )
        assert select_gpu_unlock_targets(lspci_out) == (
            "0000:01:00.0",
            "0000:08:00.0",
        )
        assert select_gpu_unlock_targets(lspci_out, pci_devices=("0000:08:00.0",)) == (
            "0000:08:00.0",
        )
        assert select_gpu_unlock_targets(lspci_out, pci_devices=("01:00",)) == (
            "0000:01:00.0",
        )

    async def test_wait_for_node_recovery_requires_new_boot_id_and_non_stopping_state(
        self,
    ):
        class _ScriptedRunner:
            def __init__(self) -> None:
                self.boot_responses: list[SshResult | Exception] = [
                    # Pre-reboot SSH still responds with old boot_id
                    SshResult(exit_status=0, stdout="old-boot-uuid\n", stderr=""),
                    # Host goes down during reboot
                    ExternalServiceError("Connection refused"),
                    # New boot_id comes up, but systemd reports stopping (edge guard)
                    SshResult(exit_status=0, stdout="new-boot-uuid\n", stderr=""),
                    # New boot_id + running + pvesh ready
                    SshResult(exit_status=0, stdout="new-boot-uuid\n", stderr=""),
                ]
                self.sys_states = ["stopping\n", "running\n"]
                self.pvesh_calls = 0

            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                _ = input_data
                if "boot_id" in command:
                    item = self.boot_responses.pop(0)
                    if isinstance(item, Exception):
                        raise item
                    return item
                if "is-system-running" in command:
                    state = self.sys_states.pop(0)
                    return SshResult(exit_status=1, stdout=state, stderr="")
                if command.startswith("pvesh get "):
                    self.pvesh_calls += 1
                    return SshResult(exit_status=0, stdout="{}", stderr="")
                raise AssertionError(f"Unexpected command: {command}")

        async def _no_sleep(_s: float) -> None:
            return None

        runner = _ScriptedRunner()
        node = Node(
            name="pve-test",
            ip="192.168.250.25",
            mac="aa:bb:cc:dd:ee:05",
            state="onboarding",
            install_locked=True,
            maintenance=False,
            onboard_step="vfio",
            inventory=None,
            templates_rev=None,
        )
        await wait_for_node_recovery(
            runner,
            node,
            previous_boot_id="old-boot-uuid",
            sleep_fn=_no_sleep,
            poll_interval_s=1.0,
            timeout_s=30.0,
        )
        assert runner.boot_responses == []
        assert runner.sys_states == []
        assert runner.pvesh_calls == 1

    async def test_wait_for_node_recovery_waits_for_external_api_and_reports_last_error(
        self,
    ):
        class _ReadySshRunner:
            def __init__(self) -> None:
                self.pvesh_calls = 0

            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                _ = input_data
                if "boot_id" in command:
                    return SshResult(exit_status=0, stdout="new-boot-uuid\n", stderr="")
                if "is-system-running" in command:
                    return SshResult(exit_status=0, stdout="running\n", stderr="")
                if command.startswith("pvesh get "):
                    self.pvesh_calls += 1
                    return SshResult(exit_status=0, stdout="{}", stderr="")
                raise AssertionError(f"Unexpected command: {command}")

        async def _no_sleep(_s: float) -> None:
            return None

        node = Node(
            name="pve-test",
            ip="192.168.250.25",
            mac="aa:bb:cc:dd:ee:05",
            state="onboarding",
            install_locked=True,
            maintenance=False,
            onboard_step="vfio",
            inventory=None,
            templates_rev=None,
        )

        # Even after pvesh succeeds locally, wait until external HTTPS API responds.
        attempts = 0

        async def _flaky_api_check() -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise ExternalServiceError(
                    "Proxmox API GET /nodes/pve-test/status failed: All connection attempts failed"
                )

        runner = _ReadySshRunner()
        await wait_for_node_recovery(
            runner,
            node,
            previous_boot_id="old-boot-uuid",
            api_ready_check=_flaky_api_check,
            sleep_fn=_no_sleep,
            poll_interval_s=1.0,
            timeout_s=30.0,
        )
        assert attempts == 3
        assert runner.pvesh_calls == 3

        # Timeout preserves the last external API error for operator diagnostics.
        async def _always_refused() -> None:
            raise ExternalServiceError(
                "Proxmox API GET /nodes/pve-test/status failed: All connection attempts failed"
            )

        with pytest.raises(ExternalServiceError) as exc_info:
            await wait_for_node_recovery(
                _ReadySshRunner(),
                node,
                previous_boot_id="old-boot-uuid",
                api_ready_check=_always_refused,
                sleep_fn=_no_sleep,
                poll_interval_s=1.0,
                timeout_s=2.0,
            )
        assert "Timed out" in str(exc_info.value)
        assert "All connection attempts failed" in str(exc_info.value)

    async def test_onboard_waits_for_hypervisor_api_after_reboot_and_allows_mgmt_icmp(
        self, tmp_path: Path
    ):
        class _FakeOnboardingHypervisor:
            def __init__(self, inv: NodeInventory) -> None:
                self._inv = inv
                self.probe_calls = 0

            async def probe_node_inventory(
                self,
                node: Node,
                *,
                pci_devices: tuple[str, ...] = (),
                desktop_display_pci: str | None = None,
                gpu_types: dict[str, GpuTypeDef] | None = None,
            ) -> NodeInventory:
                _ = (node, pci_devices, desktop_display_pci, gpu_types)
                self.probe_calls += 1
                if self.probe_calls <= 2:
                    raise ExternalServiceError(
                        "Proxmox API GET /nodes/pve-test/status failed: All connection attempts failed"
                    )
                return self._inv

        class _MinimalOnboardRunner:
            def __init__(self) -> None:
                self.rebooted = False
                self.written_files: dict[str, str] = {}
                self.commands: list[str] = []

            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                self.commands.append(command)
                if input_data is not None and 'mv -f "$tmp" ' in command:
                    dest = command.rsplit('mv -f "$tmp" ', 1)[1].strip().strip("'")
                    self.written_files[dest] = input_data
                    return SshResult(exit_status=0, stdout="", stderr="")
                if "pveum user token list" in command:
                    return SshResult(
                        exit_status=0, stdout='[{"tokenid":"ml-gate"}]', stderr=""
                    )
                if command == "cat /etc/os-release":
                    return SshResult(
                        exit_status=0, stdout="VERSION_CODENAME=bookworm\n", stderr=""
                    )
                if command == "cat /proc/cpuinfo":
                    return SshResult(
                        exit_status=0, stdout="vendor_id : AuthenticAMD\n", stderr=""
                    )
                if command == "lspci -Dnn":
                    return SshResult(
                        exit_status=0,
                        stdout=(
                            "0000:01:00.0 VGA compatible controller [0300]: "
                            "NVIDIA Corporation GA104 [GeForce RTX 3070] [10de:2484]\n"
                        ),
                        stderr="",
                    )
                if "cat /etc/kernel/cmdline" in command:
                    return SshResult(
                        exit_status=0,
                        stdout="root=ZFS=rpool/ROOT/pve-1 boot=zfs\n",
                        stderr="",
                    )
                if "cat /etc/modules" in command or "cat /etc/modprobe.d/" in command:
                    return SshResult(exit_status=1, stdout="", stderr="")
                if "systemctl reboot" in command:
                    self.rebooted = True
                    return SshResult(exit_status=0, stdout="", stderr="")
                if "boot_id" in command:
                    boot = "boot-after\n" if self.rebooted else "boot-before\n"
                    return SshResult(exit_status=0, stdout=boot, stderr="")
                if "is-system-running" in command:
                    return SshResult(exit_status=0, stdout="running\n", stderr="")
                if command.startswith("pvesh get "):
                    return SshResult(exit_status=0, stdout="{}", stderr="")
                if command.startswith("qm config 9001"):
                    return SshResult(
                        exit_status=0,
                        stdout="template: 1\nname: tpl-debian-nvidia-default\n",
                        stderr="",
                    )
                if command.startswith("qm config 9002"):
                    return SshResult(
                        exit_status=0,
                        stdout="template: 1\nname: tpl-debian-nvidia-desktop\n",
                        stderr="",
                    )
                if command == "qm list":
                    return SshResult(
                        exit_status=0, stdout="VMID NAME STATUS\n", stderr=""
                    )
                return SshResult(exit_status=0, stdout="", stderr="")

        async def _no_sleep(_s: float) -> None:
            return None

        node = Node(
            name="pve-test",
            ip="192.168.250.25",
            mac="aa:bb:cc:dd:ee:05",
            state="onboarding",
            install_locked=True,
            maintenance=False,
            onboard_step="starting",
            inventory=None,
            templates_rev=None,
            gpus={"rtx-3070": 1},
        )
        node_def = NodeDef(
            name="pve-test",
            ip="192.168.250.25",
            mac="aa:bb:cc:dd:ee:05",
            install_disk="/dev/disk/by-id/nvme-os",
            gpus={"rtx-3070": 1},
        )
        gpu_types = {
            "rtx-3070": GpuTypeDef(
                name="rtx-3070", vendor="nvidia", vram_gb=8, gpu_unlock=False
            )
        }
        flavors = {
            "3070-1": FlavorDef(
                name="3070-1", gpus={"rtx-3070": 1}, vcpus=8, ram_gb=8, disk_gb=120
            )
        }
        expected_inv = NodeInventory(
            cpu_cores=16,
            ram_gb=64,
            gpus=(NodeGpuInfo("gpu-0", "rtx-3070", "0000:01:00.0", 10, 8),),
            iommu_isolated=True,
        )
        token_store = PveTokenStore(tmp_path / "pve-tokens.json")
        token_store.set(
            "pve-test",
            PveNodeToken(token_id="ml-gate@pam!ml-gate", secret="test-secret-value"),
        )
        fake_hv = _FakeOnboardingHypervisor(expected_inv)
        runner = _MinimalOnboardRunner()
        core_cfg = CoreConfig(
            ml_gate_ip="192.168.250.2",
            corp_subnet_cidr="192.168.251.0/24",
            vm_subnet_cidr="192.168.250.0/22",
        )
        provisioner = ProxmoxNodeProvisioner(
            hypervisor=fake_hv,  # type: ignore[arg-type]  # Minimal onboarding Hypervisor stub
            token_store=token_store,
            core_config=core_cfg,
            ssh_runner_factory=lambda _n: runner,
            sleep_fn=_no_sleep,
            reboot_poll_interval_s=1.0,
            reboot_timeout_s=30.0,
            smoke_poll_interval_s=0.1,
        )

        inv = await provisioner.onboard_node(node, node_def, gpu_types, flavors)
        assert inv == expected_inv
        assert runner.rebooted is True
        # 2 failed recovery probes + 1 successful recovery probe + 1 Step 4 inventory probe
        assert fake_hv.probe_calls == 4

        host_fw = runner.written_files["/etc/pve/nodes/pve-test/host.fw"]
        assert "IN ACCEPT -source 192.168.250.2 -p icmp" in host_fw
        assert "IN ACCEPT -source 192.168.251.0/24 -p icmp" in host_fw
        assert "192.168.250.0/22" not in host_fw

        smoke_set_cmds = [
            c for c in runner.commands if c.startswith("qm set ") and "--memory " in c
        ]
        assert len(smoke_set_cmds) == 1
        assert "--cpu host" in smoke_set_cmds[0]

    async def test_configure_vfio_disables_ksmtuned_and_stops_ksm_without_reboot(self):
        existing_cmdline = "root=ZFS=rpool/ROOT/pve-1 boot=zfs amd_iommu=on iommu=pt\n"
        existing_modules = "vfio\nvfio_iommu_type1\nvfio_pci\n"
        existing_blacklist = render_blacklist_conf(include_intel=False)
        existing_vfio = render_vfio_conf(("10de:2882", "10de:22be"))

        class _AlreadyConfiguredRunner:
            def __init__(self) -> None:
                self.commands: list[str] = []

            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                _ = input_data
                self.commands.append(command)
                if command == "cat /proc/cpuinfo":
                    return SshResult(
                        exit_status=0, stdout="vendor_id : AuthenticAMD\n", stderr=""
                    )
                if command == "lspci -Dnn":
                    return SshResult(
                        exit_status=0,
                        stdout=(
                            "0000:01:00.0 VGA compatible controller [0300]: "
                            "NVIDIA Corporation AD107 [GeForce RTX 4060] [10de:2882]\n"
                            "0000:01:00.1 Audio device [0403]: "
                            "NVIDIA Corporation High Definition Audio [10de:22be]\n"
                        ),
                        stderr="",
                    )
                if "cat /etc/kernel/cmdline" in command:
                    return SshResult(exit_status=0, stdout=existing_cmdline, stderr="")
                if "cat /etc/modules" in command:
                    return SshResult(exit_status=0, stdout=existing_modules, stderr="")
                if "cat /etc/modprobe.d/mlgate-blacklist.conf" in command:
                    return SshResult(
                        exit_status=0, stdout=existing_blacklist, stderr=""
                    )
                if "cat /etc/modprobe.d/mlgate-vfio.conf" in command:
                    return SshResult(exit_status=0, stdout=existing_vfio, stderr="")
                if "cat /etc/udev/rules.d/99-mlgate-igpu-d3cold.rules" in command:
                    return SshResult(exit_status=1, stdout="", stderr="")
                return SshResult(exit_status=0, stdout="", stderr="")

        reboot_called = False

        async def _unexpected_recovery(_prev: str | None) -> None:
            nonlocal reboot_called
            reboot_called = True

        runner = _AlreadyConfiguredRunner()
        node_def = _sample_node_def(gpus={"rtx-4060": 1}, extra_pools={})
        changed = await configure_vfio(
            runner,
            node_def,
            wait_for_recovery=_unexpected_recovery,
        )

        assert changed is False
        assert reboot_called is False
        assert not any("update-initramfs" in c for c in runner.commands)
        assert not any("systemctl reboot" in c for c in runner.commands)
        assert any("systemctl disable --now ksmtuned" in c for c in runner.commands)
        assert any(
            "/sys/kernel/mm/ksm/run" in c and "printf '2'" in c for c in runner.commands
        )


class TestInventoryValidationAndTemplates:
    def test_validate_node_inventory_checks_count_isolation_and_group_splitting(self):
        node_def = _sample_node_def(
            gpus={"rtx-4090": 2}, allow_flavors=("4090-1", "4090-2")
        )
        valid = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 15, 24),
            ),
            iommu_isolated=True,
        )
        validate_node_inventory(valid, node_def, _flavors())

        with pytest.raises(StateError, match="mismatch"):
            validate_node_inventory(
                NodeInventory(64, 256, valid.gpus[:1], iommu_isolated=True),
                node_def,
                _flavors(),
            )

        with pytest.raises(StateError, match="isolated"):
            validate_node_inventory(
                NodeInventory(64, 256, valid.gpus, iommu_isolated=False),
                node_def,
                _flavors(),
            )

        # Shared IOMMU group rejected when a flavor can split the GPUs
        shared_group = NodeInventory(
            cpu_cores=64,
            ram_gb=256,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),
                NodeGpuInfo("gpu-1", "rtx-4090", "0000:02:00.0", 14, 24),
            ),
            iommu_isolated=True,
        )
        with pytest.raises(StateError, match="IOMMU group 14"):
            validate_node_inventory(shared_group, node_def, _flavors())

        # Whole-node set flavor (allow_flavors=["4060-2"]) does not split the group
        dual_def = _sample_node_def(gpus={"rtx-4060": 2}, allow_flavors=("4060-2",))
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

        # Node with desktop_display_pci requires desktop_display_gpu with valid IOMMU group
        display_def = NodeDef(
            name="pve-5070ti",
            ip="192.168.250.25",
            mac="aa:bb:cc:dd:ee:05",
            install_disk="/dev/disk/by-id/nvme-os",
            gpus={"rtx-4090": 1},
            desktop_display_pci="0000:c6:00.0",
        )
        missing_display_inv = NodeInventory(
            cpu_cores=16,
            ram_gb=64,
            gpus=(NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),),
            iommu_isolated=True,
        )
        with pytest.raises(StateError, match="desktop_display_pci"):
            validate_node_inventory(missing_display_inv, display_def, _flavors())

        valid_display_inv = NodeInventory(
            cpu_cores=16,
            ram_gb=64,
            gpus=(NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),),
            iommu_isolated=True,
            desktop_display_gpu=NodeGpuInfo(
                "display-0", "amd-igpu", "0000:c6:00.0", 25, 0
            ),
        )
        validate_node_inventory(valid_display_inv, display_def, _flavors())

        shared_aux_inv = NodeInventory(
            cpu_cores=16,
            ram_gb=64,
            gpus=(NodeGpuInfo("gpu-0", "rtx-4090", "0000:01:00.0", 14, 24),),
            iommu_isolated=True,
            desktop_display_gpu=NodeGpuInfo(
                "display-0", "amd-igpu", "0000:c6:00.0", 14, 0
            ),
        )
        with pytest.raises(StateError, match="shares IOMMU group 14"):
            validate_node_inventory(shared_aux_inv, display_def, _flavors())

    @pytest.mark.parametrize(
        ("gpus", "expected_ids"),
        [
            ({"rtx-4090": 2}, (9001, 9002)),
            ({"radeon-pro-r9700": 1, "rx-9060xt": 1}, (9011, 9012)),
        ],
    )
    def test_select_required_templates_by_vendor(
        self, gpus: dict[str, int], expected_ids: tuple[int, ...]
    ):
        specs = select_required_templates(_sample_node_def(gpus=gpus), _gpu_types())
        assert tuple(s.vmid for s in specs) == expected_ids

    def test_template_rotation_vmid_allocation_names_and_clone_detection(self):
        spec = TemplateSpec(
            vmid=9001,
            name="tpl-debian-default-nvidia",
            image="default",
            vendor="nvidia",
        )
        # Reuses default VMID when free, otherwise allocates from 9020..9099
        assert allocate_template_vmid(spec, {100, 9002}) == 9001
        assert allocate_template_vmid(spec, {9001, 9002}) == 9020
        assert allocate_template_vmid(spec, {9001, 9020, 9021}) == 9022

        exhausted = {9001, *range(9020, 9100)}
        with pytest.raises(StateError, match="9000"):
            allocate_template_vmid(spec, exhausted)

        tag = format_template_revision_tag("2026-12-24T19:05:30+00:00")
        assert tag == "20261224-190530"
        gen_name = render_generation_template_name(spec, "2026-12-24T19:05:30+00:00")
        assert gen_name == "tpl-debian-default-nvidia-20261224-190530"
        assert len(gen_name) <= 63

        qm_list = (
            "      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID\n"
            "       100 alice-1              running    32768      100.00       12345\n"
            "      9001 tpl-debian-default-nvidia stopped 4096      20.00       0\n"
            "      9020 tpl-debian-default-nvidia-20261224 stopped 4096 20.00   0\n"
        )
        assert parse_qm_list_vmids(qm_list) == {100, 9001, 9020}

        assert is_managed_template_config(
            "name: tpl-debian-default-nvidia-20261224\ntemplate: 1\n"
        )
        assert not is_managed_template_config("name: custom-tpl\ntemplate: 1\n")
        assert not is_managed_template_config(
            "name: tpl-debian-default-nvidia\nboot: order=scsi0\n"
        )

        zfs_origins = (
            "-\n"
            "rpool/data/base-9001-disk-0@__base__\n"
            "rpool/data/base-9020-disk-0@__base__\n"
            "rpool/data/vm-100-disk-0@snap1\n"
            "local-zfs/base-9012-disk-1@__base__\n"
        )
        assert find_template_vmids_with_clones(zfs_origins) == {9001, 9020, 9012}

        sums_text = (
            f"{'a' * 128}  debian-13-generic-arm64.qcow2\n"
            f"{'b' * 128}  debian-13-generic-amd64.qcow2\n"
            f"{'c' * 128}  debian-13-genericcloud-amd64.qcow2\n"
        )
        assert (
            parse_sha512sums_entry(sums_text, "debian-13-generic-amd64.qcow2")
            == "b" * 128
        )
        assert parse_sha512sums_entry(sums_text, "missing.qcow2") is None

    async def test_ensure_templates_creates_templates_with_host_cpu(self):
        commands: list[str] = []

        class _RecordingRunner:
            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                _ = input_data
                commands.append(command)
                if command.startswith("qm config "):
                    return SshResult(exit_status=1, stdout="", stderr="not found")
                return SshResult(exit_status=0, stdout="", stderr="")

        specs = await ensure_templates(
            _RecordingRunner(),
            _sample_node_def(gpus={"rtx-4090": 1}),
            _gpu_types(),
        )
        assert tuple(s.vmid for s in specs) == (9001, 9002)

        qm_create_cmds = [c for c in commands if c.startswith("qm create ")]
        assert len(qm_create_cmds) == 2
        assert all("--cpu host" in cmd for cmd in qm_create_cmds)


class TestExecutableGuestScripts:
    @pytest.mark.parametrize(
        "filename",
        [
            "mlgate-guest-init.sh",
            "mlgate-desktop-init.sh",
            "mlgate-virtual-display.sh",
            "mlgate-gpu-metrics.sh",
            "mlgate-gpu-power-limit.sh",
        ],
    )
    def test_shell_scripts_pass_bash_syntax_check(self, filename: str):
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

    def test_json_stdin_heredoc_preserves_outer_stdin(self, tmp_path: Path):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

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
        assert json.loads(pl_cfg_out.read_text(encoding="utf-8")) == {
            "limits": {"rtx-4090": 350}
        }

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

        # Omitted or null password is accepted to preserve existing VM credentials
        for payload in ({"username": "alice"}, {"username": "alice", "password": None}):
            proc_preserve = subprocess.run(
                [bash_bin, str(desk_runner)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc_preserve.returncode == 0, proc_preserve.stderr
            assert user_file.read_text(encoding="utf-8") == "alice"
            assert pass_file.read_text(encoding="utf-8") == ""

        # Explicitly passed empty or short passwords are still rejected
        for bad_pw in ("", "short77", 12345678):
            proc_bad = subprocess.run(
                [bash_bin, str(desk_runner)],
                input=json.dumps({"username": "alice", "password": bad_pw}),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc_bad.returncode != 0

        # Credential update helpers only update RDP/Sunshine credentials when PASSWORD is non-empty
        grd_start = desk_content.index("configure_rdp_service() {")
        grd_end = desk_content.index("\n}\n", grd_start) + len("\n}\n")
        grd_fn = desk_content[grd_start:grd_end]

        sun_start = desk_content.index("configure_sunshine_service() {")
        sun_end = desk_content.index("\n}\n", sun_start) + len("\n}\n")
        sun_fn = desk_content[sun_start:sun_end]

        fake_user_bin = tmp_path / "fake_user_bin"
        fake_user_bin.mkdir()
        call_log = tmp_path / "creds_calls.log"
        for tool in ("grdctl", "sunshine", "systemctl", "gsettings"):
            stub = fake_user_bin / tool
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s %s\\n" {shlex.quote(tool)} "$*" >> "$CALL_LOG"\n'
                'if [[ "$1" == "--user" && "$2" == "is-active" ]]; then\n'
                '    [[ "${FAKE_ACTIVE:-0}" == "1" ]]\n'
                "    exit $?\n"
                "fi\n"
                'if [[ "$1" == "--user" && "$2" == "is-enabled" ]]; then exit 1; fi\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)

        user_pass_file = tmp_path / "user-pass"
        creds_runner = tmp_path / "run_desk_creds.sh"
        creds_runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"export CALL_LOG={shlex.quote(str(call_log))}\n"
            f'export PATH="{fake_user_bin}:$PATH"\n'
            'USERNAME="alice"\n'
            'PASSWORD="${1:-}"\n'
            'export FAKE_ACTIVE="${2:-0}"\n'
            f"USER_PASS_FILE={shlex.quote(str(user_pass_file))}\n"
            'printf "%s" "$PASSWORD" > "$USER_PASS_FILE"\n'
            'TLS_CERT="/tmp/rdp-tls.crt"\n'
            'TLS_KEY="/tmp/rdp-tls.key"\n'
            'GRD_USER_UNIT="gnome-remote-desktop.service"\n'
            'GRD_HEADLESS_UNIT="gnome-remote-desktop-headless.service"\n'
            'SUNSHINE_UNIT="app-dev.lizardbyte.app.Sunshine.service"\n'
            "NEED_GDM_RESTART=0\n"
            "KEYRING_CREATED=0\n"
            "TLS_CREATED=0\n"
            'SUNSHINE_CONF_BEFORE="same"\n'
            'SUNSHINE_CONF_AFTER="same"\n'
            'port_listening() { [[ "${FAKE_ACTIVE:-0}" == "1" ]]; }\n'
            'run_as_user() { "$@"; }\n'
            f"{grd_fn}\n"
            f"{sun_fn}\n"
            "configure_rdp_service\n"
            "configure_sunshine_service\n",
            encoding="utf-8",
        )

        # Preserve mode (empty PASSWORD) when services are stopped: skips creds, enables & restarts
        call_log.write_text("", encoding="utf-8")
        proc_keep = subprocess.run(
            [bash_bin, str(creds_runner), "", "0"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_keep.returncode == 0, proc_keep.stderr
        keep_lines = call_log.read_text(encoding="utf-8").splitlines()
        assert not any("set-credentials" in line for line in keep_lines)
        assert not any("--creds" in line for line in keep_lines)
        assert "grdctl rdp enable" in keep_lines
        assert "systemctl --user restart gnome-remote-desktop.service" in keep_lines
        assert (
            "systemctl --user restart app-dev.lizardbyte.app.Sunshine.service"
            in keep_lines
        )

        # Preserve mode when already running and unchanged: skips redundant restarts
        call_log.write_text("", encoding="utf-8")
        proc_steady = subprocess.run(
            [bash_bin, str(creds_runner), "", "1"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_steady.returncode == 0, proc_steady.stderr
        steady_lines = call_log.read_text(encoding="utf-8").splitlines()
        assert not any(
            "restart gnome-remote-desktop.service" in line for line in steady_lines
        )
        assert not any(
            "restart app-dev.lizardbyte.app.Sunshine.service" in line
            for line in steady_lines
        )

        # Reset mode (non-empty PASSWORD): applies both RDP and Sunshine credentials and restarts
        call_log.write_text("", encoding="utf-8")
        proc_set = subprocess.run(
            [bash_bin, str(creds_runner), "new-secret-1234", "1"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_set.returncode == 0, proc_set.stderr
        set_lines = call_log.read_text(encoding="utf-8").splitlines()
        assert "grdctl rdp set-credentials alice new-secret-1234" in set_lines
        assert "sunshine --creds alice new-secret-1234" in set_lines
        assert "systemctl --user restart gnome-remote-desktop.service" in set_lines
        assert (
            "systemctl --user restart app-dev.lizardbyte.app.Sunshine.service"
            in set_lines
        )

    def test_gpu_power_limit_script_detects_drift_tamper_zero_gpus_and_heterogeneous_models(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        python3_bin = shutil.which("python3")
        assert bash_bin is not None and python3_bin is not None

        script_path = tmp_path / "mlgate-gpu-power-limit"
        script_path.write_text(load_gpu_power_limit_script(), encoding="utf-8")
        script_path.chmod(0o755)

        # 1. NVIDIA: apply, drift reset, simultaneous config+GPU tamper, config deletion, 0-GPU fail-closed
        nv_bin = tmp_path / "nv_bin"
        nv_bin.mkdir()
        nv_state = tmp_path / "fake-nv.json"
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
            f"#!{python3_bin}\n"
            "import fcntl, json, os, sys\n"
            "from pathlib import Path\n"
            "p = Path(os.environ['FAKE_NV_STATE'])\n"
            "args = sys.argv[1:]\n"
            "if '-pm' in args: sys.exit(0)\n"
            "with p.open('r+', encoding='utf-8') as fh:\n"
            "    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
            "    data = json.load(fh)\n"
            "    if '-pl' in args:\n"
            "        pl = float(args[args.index('-pl') + 1])\n"
            "        idx = int(args[args.index('-i') + 1]) if '-i' in args else None\n"
            "        for g in data['gpus']:\n"
            "            if idx is None or g['index'] == idx: g['power_limit_w'] = pl\n"
            "        fh.seek(0); fh.truncate(); json.dump(data, fh); fh.flush(); sys.exit(0)\n"
            "for g in data['gpus']:\n"
            "    print(f\"{g['index']}, {g['name']}, {g['power_limit_w']:.2f}\")\n",
            encoding="utf-8",
        )
        fake_nv.chmod(0o755)

        cfg_file = tmp_path / "power-limit.json"
        nv_env = {
            **os.environ,
            "PATH": f"{nv_bin}:/usr/bin:/bin",
            "FAKE_NV_STATE": str(nv_state),
            "MLGATE_POWER_LIMIT_CONFIG": str(cfg_file),
        }
        limits = {"rtx-4090": 350, "rtx-5070ti": 250}

        # Initial apply via config file matches each heterogeneous GPU model accurately
        cfg_file.write_text(json.dumps({"limits": limits}), encoding="utf-8")
        assert (
            subprocess.run(
                [bash_bin, str(script_path), "--apply"],
                env=nv_env,
                capture_output=True,
                text=True,
                check=False,
            ).returncode
            == 0
        )
        assert [
            g["power_limit_w"] for g in json.loads(nv_state.read_text())["gpus"]
        ] == [
            350.0,
            250.0,
        ]

        # Simultaneous tamper of config file + GPU power limit -> reports both and resets
        cfg_file.write_text(
            json.dumps({"limits": {"rtx-4090": 450, "rtx-5070ti": 250}}),
            encoding="utf-8",
        )
        nv_data = json.loads(nv_state.read_text())
        nv_data["gpus"][0]["power_limit_w"] = 450.0
        nv_state.write_text(json.dumps(nv_data), encoding="utf-8")

        proc_tamper = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": limits}),
            env=nv_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_tamper.returncode == 0, proc_tamper.stderr
        out = json.loads(proc_tamper.stdout)
        assert out["config_tampered"] is True
        by_idx = {g["index"]: g for g in out["gpus"]}
        assert by_idx[0]["changed"] is True and by_idx[0]["applied_watts"] == 350.0
        assert by_idx[1]["changed"] is False and by_idx[1]["applied_watts"] == 250.0
        assert json.loads(cfg_file.read_text())["limits"] == limits

        # Zero GPUs -> non-zero exit (fail-closed)
        nv_state.write_text(json.dumps({"gpus": []}), encoding="utf-8")
        assert (
            subprocess.run(
                [bash_bin, str(script_path), "--enforce", "--json-stdin"],
                input=json.dumps({"limits": limits}),
                env=nv_env,
                capture_output=True,
                text=True,
                check=False,
            ).returncode
            != 0
        )

        # 2. Heterogeneous AMD matching (Radeon AI PRO R9700 + RX 9060 XT)
        amd_bin = tmp_path / "amd_bin"
        amd_bin.mkdir()
        (amd_bin / "python3").symlink_to(python3_bin)
        amd_state = tmp_path / "fake-rocm.json"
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
            "import fcntl, json, os, sys\n"
            "from pathlib import Path\n"
            "p = Path(os.environ['FAKE_ROCM_STATE'])\n"
            "args = sys.argv[1:]\n"
            "with p.open('r+', encoding='utf-8') as fh:\n"
            "    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
            "    data = json.load(fh)\n"
            "    if '--setpoweroverdrive' in args:\n"
            "        w = float(args[args.index('--setpoweroverdrive') + 1])\n"
            "        d = args[args.index('-d') + 1]\n"
            "        data[f'card{d}']['Max Graphics Package Power (W)'] = f'{w:.1f}'\n"
            "        fh.seek(0); fh.truncate(); json.dump(data, fh); fh.flush(); sys.exit(0)\n"
            "print(json.dumps(data))\n",
            encoding="utf-8",
        )
        fake_rocm.chmod(0o755)

        proc_amd = subprocess.run(
            [bash_bin, str(script_path), "--enforce", "--json-stdin"],
            input=json.dumps({"limits": {"radeon-pro-r9700": 250, "rx-9060xt": 150}}),
            env={
                **os.environ,
                "PATH": str(amd_bin),
                "FAKE_ROCM_STATE": str(amd_state),
                "MLGATE_POWER_LIMIT_CONFIG": str(tmp_path / "amd-pl.json"),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_amd.returncode == 0, proc_amd.stderr
        amd_by_idx = {g["index"]: g for g in json.loads(proc_amd.stdout)["gpus"]}
        assert amd_by_idx[0]["applied_watts"] == 250.0
        assert amd_by_idx[1]["applied_watts"] == 150.0

    def test_guest_init_script_fits_proxmox_qga_file_write_limit(self):
        # Proxmox VE /agent/file-write enforces a 60 KiB maxLength on content;
        # we pre-encode as base64 (encode=0) to avoid Perl wide-character errors.
        for script in (
            load_guest_init_script(),
            load_desktop_init_script(),
            load_virtual_display_script(),
        ):
            encoded = base64.b64encode(script.encode("utf-8"))
            assert len(encoded) <= 60 * 1024

    def test_virtual_display_script_prefers_boot_vga_and_is_idempotent(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        script_path = tmp_path / "mlgate-virtual-display"
        script_path.write_text(load_virtual_display_script(), encoding="utf-8")
        script_path.chmod(0o755)

        drm_sysfs = tmp_path / "sys" / "class" / "drm"
        dri_debugfs = tmp_path / "debug" / "dri"
        edid_path = tmp_path / "firmware" / "edid" / "mlgate-1920x1080.bin"

        # card0 (boot_vga=0) with DP-1, card1 (boot_vga=1) with DP-4
        (drm_sysfs / "card0" / "device").mkdir(parents=True)
        (drm_sysfs / "card0" / "device" / "boot_vga").write_text(
            "0\n", encoding="utf-8"
        )
        (drm_sysfs / "card0-DP-1").mkdir(parents=True)
        (drm_sysfs / "card0-DP-1" / "status").write_text(
            "disconnected\n", encoding="utf-8"
        )
        (dri_debugfs / "0" / "DP-1").mkdir(parents=True)
        (dri_debugfs / "0" / "DP-1" / "edid_override").write_bytes(b"")

        (drm_sysfs / "card1" / "device").mkdir(parents=True)
        (drm_sysfs / "card1" / "device" / "boot_vga").write_text(
            "1\n", encoding="utf-8"
        )
        (drm_sysfs / "card1-DP-4").mkdir(parents=True)
        (drm_sysfs / "card1-DP-4" / "status").write_text(
            "disconnected\n", encoding="utf-8"
        )
        (dri_debugfs / "1" / "DP-4").mkdir(parents=True)
        (dri_debugfs / "1" / "DP-4" / "edid_override").write_bytes(b"")

        env = {
            **os.environ,
            "MLGATE_DRM_SYSFS": str(drm_sysfs),
            "MLGATE_DRI_DEBUGFS": str(dri_debugfs),
            "MLGATE_EDID_PATH": str(edid_path),
        }
        proc1 = subprocess.run(
            [bash_bin, str(script_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc1.returncode == 0, proc1.stderr
        assert proc1.stdout.strip() == "forced:card1-DP-4"

        edid = (dri_debugfs / "1" / "DP-4" / "edid_override").read_bytes()
        assert len(edid) == 128
        assert edid[:8] == b"\x00\xff\xff\xff\xff\xff\xff\x00"
        assert sum(edid) % 256 == 0
        assert (drm_sysfs / "card1-DP-4" / "status").read_text(
            encoding="utf-8"
        ) == "on\n"
        assert (drm_sysfs / "card0-DP-1" / "status").read_text(
            encoding="utf-8"
        ) == "disconnected\n"

        # Once connected, re-running is a no-op.
        (drm_sysfs / "card1-DP-4" / "status").write_text(
            "connected\n", encoding="utf-8"
        )
        proc2 = subprocess.run(
            [bash_bin, str(script_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert proc2.stdout.strip() == "already_connected:card1-DP-4"

    def test_virtual_display_script_honors_display_gpu_config_pci_address(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        script_path = tmp_path / "mlgate-virtual-display"
        script_path.write_text(load_virtual_display_script(), encoding="utf-8")
        script_path.chmod(0o755)

        pci_root = tmp_path / "sys" / "bus" / "pci" / "devices"
        (pci_root / "0000:01:00.0").mkdir(parents=True)
        (pci_root / "0000:02:00.0").mkdir(parents=True)

        drm_sysfs = tmp_path / "sys" / "class" / "drm"
        dri_debugfs = tmp_path / "debug" / "dri"
        edid_path = tmp_path / "firmware" / "edid" / "mlgate-1920x1080.bin"
        display_cfg = tmp_path / "display-gpu.json"

        # card0 -> 0000:01:00.0 (boot_vga=1, compute GPU with stale forced status)
        (drm_sysfs / "card0").mkdir(parents=True)
        (drm_sysfs / "card0" / "device").symlink_to(pci_root / "0000:01:00.0")
        (pci_root / "0000:01:00.0" / "boot_vga").write_text("1\n", encoding="utf-8")
        (drm_sysfs / "card0-DP-1").mkdir(parents=True)
        (drm_sysfs / "card0-DP-1" / "status").write_text(
            "connected\n", encoding="utf-8"
        )
        (dri_debugfs / "0" / "DP-1").mkdir(parents=True)
        (dri_debugfs / "0" / "DP-1" / "edid_override").write_bytes(b"")

        # card1 -> 0000:02:00.0 (boot_vga=0, designated display GPU)
        (drm_sysfs / "card1").mkdir(parents=True)
        (drm_sysfs / "card1" / "device").symlink_to(pci_root / "0000:02:00.0")
        (pci_root / "0000:02:00.0" / "boot_vga").write_text("0\n", encoding="utf-8")
        (drm_sysfs / "card1-HDMI-A-1").mkdir(parents=True)
        (drm_sysfs / "card1-HDMI-A-1" / "status").write_text(
            "disconnected\n", encoding="utf-8"
        )
        (dri_debugfs / "1" / "HDMI-A-1").mkdir(parents=True)
        (dri_debugfs / "1" / "HDMI-A-1" / "edid_override").write_bytes(b"")

        display_cfg.write_text(
            json.dumps({"pci_address": "0000:02:00.0"}), encoding="utf-8"
        )

        env = {
            **os.environ,
            "MLGATE_DRM_SYSFS": str(drm_sysfs),
            "MLGATE_DRI_DEBUGFS": str(dri_debugfs),
            "MLGATE_EDID_PATH": str(edid_path),
            "MLGATE_DISPLAY_GPU_CONFIG": str(display_cfg),
        }
        proc = subprocess.run(
            [bash_bin, str(script_path)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "forced:card1-HDMI-A-1"
        assert (drm_sysfs / "card1-HDMI-A-1" / "status").read_text(
            encoding="utf-8"
        ) == "on\n"
        # Non-target card's stale forced connection is reset back to hardware detect
        assert (drm_sysfs / "card0-DP-1" / "status").read_text(
            encoding="utf-8"
        ) == "detect\n"

    def test_desktop_init_display_gpu_policy_supports_igpu_and_dual_nvidia(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        desk_content = load_desktop_init_script()
        fn_start = desk_content.index("configure_display_gpu_policy() {")
        fn_end = desk_content.index("\n}\n", fn_start) + len("\n}\n")
        policy_fn = desk_content[fn_start:fn_end]

        def _make_pci_dev(
            pci_root: Path,
            addr: str,
            vendor: str,
            pci_class: str = "0x030000",
            render_node: str | None = None,
        ) -> None:
            dev_dir = pci_root / addr
            dev_dir.mkdir(parents=True, exist_ok=True)
            (dev_dir / "vendor").write_text(f"{vendor}\n", encoding="utf-8")
            (dev_dir / "class").write_text(f"{pci_class}\n", encoding="utf-8")
            if render_node is not None:
                (dev_dir / "drm" / render_node).mkdir(parents=True, exist_ok=True)

        def _run_policy(
            case_dir: Path,
            *,
            display_gpu_index: str,
            devices: list[tuple[str, str, str | None]],
        ) -> dict[str, str]:
            pci_root = case_dir / "pci"
            for addr, vendor, render_node in devices:
                _make_pci_dev(pci_root, addr, vendor, render_node=render_node)
            # Non-display device must be ignored
            _make_pci_dev(pci_root, "0000:00:01.0", "0x1022", pci_class="0x060400")

            etc_dir = case_dir / "etc"
            home_dir = case_dir / "home" / "alice"
            home_dir.mkdir(parents=True)
            mesa_egl = case_dir / "50_mesa.json"
            mesa_egl.write_text("{}\n", encoding="utf-8")

            runner = case_dir / "run_policy.sh"
            runner.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                f"DISPLAY_GPU_INDEX={shlex.quote(display_gpu_index)}\n"
                f"HOME_DIR={shlex.quote(str(home_dir))}\n"
                "TARGET_UID=20001\n"
                "TARGET_GID=20001\n"
                f"MLGATE_PCI_SYSFS={shlex.quote(str(pci_root))}\n"
                f"MLGATE_DISPLAY_GPU_CONFIG={shlex.quote(str(etc_dir / 'mlgate' / 'display-gpu.json'))}\n"
                f"MLGATE_MUTTER_UDEV_RULES={shlex.quote(str(etc_dir / 'udev' / 'rules.d' / '61-mlgate-mutter-gpu.rules'))}\n"
                f"MLGATE_DRM_MODPROBE_CONF={shlex.quote(str(etc_dir / 'modprobe.d' / 'mlgate-drm.conf'))}\n"
                f"MLGATE_MESA_EGL_VENDOR_JSON={shlex.quote(str(mesa_egl))}\n"
                "MLGATE_SKIP_RUNTIME_RELOAD=1\n"
                "chown() { :; }\n"
                "NEED_GDM_RESTART=0\n"
                'TARGET_DISPLAY_VENDOR=""\n'
                'TARGET_DISPLAY_RENDER_NODE=""\n'
                f"{policy_fn}"
                "configure_display_gpu_policy\n"
                'printf "VENDOR=%s\\nRENDER=%s\\nRESTART=%s\\n" '
                '"$TARGET_DISPLAY_VENDOR" "$TARGET_DISPLAY_RENDER_NODE" "$NEED_GDM_RESTART"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [bash_bin, str(runner)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            out: dict[str, str] = {}
            for line in proc.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    out[k] = v
            return out

        # Case 1: RTX 5070 Ti (01:00.0) + AMD Ryzen 8700G iGPU (02:00.0), display_gpu_index=1
        c1 = tmp_path / "case_igpu"
        res1 = _run_policy(
            c1,
            display_gpu_index="1",
            devices=[
                ("0000:01:00.0", "0x10de", "renderD128"),
                ("0000:02:00.0", "0x1002", "renderD129"),
            ],
        )
        assert res1["VENDOR"] == "0x1002"
        assert res1["RENDER"] == "/dev/dri/renderD129"
        assert res1["RESTART"] == "1"
        assert json.loads(
            (c1 / "etc" / "mlgate" / "display-gpu.json").read_text(encoding="utf-8")
        ) == {"pci_address": "0000:02:00.0"}
        udev1 = (
            c1 / "etc" / "udev" / "rules.d" / "61-mlgate-mutter-gpu.rules"
        ).read_text(encoding="utf-8")
        assert (
            'KERNELS=="0000:02:00.0", TAG+="mutter-device-preferred-primary"' in udev1
        )
        assert 'KERNELS=="0000:01:00.0", TAG+="mutter-device-ignore"' in udev1
        drm1 = (c1 / "etc" / "modprobe.d" / "mlgate-drm.conf").read_text(
            encoding="utf-8"
        )
        assert "options nvidia-drm modeset=0" in drm1
        env1 = (
            c1
            / "home"
            / "alice"
            / ".config"
            / "environment.d"
            / "60-mlgate-display-gpu.conf"
        ).read_text(encoding="utf-8")
        assert "__GLX_VENDOR_LIBRARY_NAME=mesa" in env1
        assert "__EGL_VENDOR_LIBRARY_FILENAMES=" in env1

        # Case 2: Dual RTX 4060 (x8 at 01:00.0, x4 at 02:00.0), display_gpu_index=1
        c2 = tmp_path / "case_dual_4060"
        res2 = _run_policy(
            c2,
            display_gpu_index="1",
            devices=[
                ("0000:01:00.0", "0x10de", "renderD128"),
                ("0000:02:00.0", "0x10de", "renderD129"),
            ],
        )
        assert res2["VENDOR"] == "0x10de"
        udev2 = (
            c2 / "etc" / "udev" / "rules.d" / "61-mlgate-mutter-gpu.rules"
        ).read_text(encoding="utf-8")
        assert (
            'KERNELS=="0000:02:00.0", TAG+="mutter-device-preferred-primary"' in udev2
        )
        assert 'KERNELS=="0000:01:00.0", TAG+="mutter-device-ignore"' in udev2
        drm2 = (c2 / "etc" / "modprobe.d" / "mlgate-drm.conf").read_text(
            encoding="utf-8"
        )
        assert "options nvidia-drm modeset=1" in drm2
        assert not (
            c2
            / "home"
            / "alice"
            / ".config"
            / "environment.d"
            / "60-mlgate-display-gpu.conf"
        ).exists()

        # Case 3: No display_gpu_index -> default modeset=1 and no udev pin file
        c3 = tmp_path / "case_default"
        res3 = _run_policy(
            c3,
            display_gpu_index="",
            devices=[("0000:01:00.0", "0x10de", "renderD128")],
        )
        assert res3["VENDOR"] == ""
        assert not (c3 / "etc" / "mlgate" / "display-gpu.json").exists()
        assert not (
            c3 / "etc" / "udev" / "rules.d" / "61-mlgate-mutter-gpu.rules"
        ).exists()
        assert "options nvidia-drm modeset=1" in (
            c3 / "etc" / "modprobe.d" / "mlgate-drm.conf"
        ).read_text(encoding="utf-8")

    def test_desktop_init_sunshine_conf_merges_csrf_allowed_origins(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        desk_content = load_desktop_init_script()
        start_marker = 'SUNSHINE_CONF="${HOME_DIR}/.config/sunshine/sunshine.conf"\n'
        block_start = desk_content.index(start_marker) + len(start_marker)
        block_end = desk_content.index("\nPYEOF\n", block_start) + len("\nPYEOF\n")
        conf_block = desk_content[block_start:block_end]

        conf_file = tmp_path / "sunshine.conf"
        runner = tmp_path / "run_sunshine_conf.sh"
        runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"SUNSHINE_CONF={shlex.quote(str(conf_file))}\n"
            'VM_IP="$1"\n'
            'TARGET_DISPLAY_VENDOR="${2:-}"\n'
            'TARGET_DISPLAY_RENDER_NODE="${3:-}"\n'
            f"{conf_block}",
            encoding="utf-8",
        )

        # Fresh config gets defaults + VM IP CSRF origin
        proc1 = subprocess.run(
            [bash_bin, str(runner), "192.168.201.2"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc1.returncode == 0, proc1.stderr
        text1 = conf_file.read_text(encoding="utf-8")
        assert "capture = kms" in text1
        assert "origin_web_ui_allowed = lan" in text1
        assert "system_tray = disabled" in text1
        assert "packetsize = 1200" in text1
        assert "csrf_allowed_origins = https://192.168.201.2:47990" in text1

        # Re-running with a new IP (e.g. after /clone) appends without duplicating
        proc2 = subprocess.run(
            [bash_bin, str(runner), "192.168.201.9"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc2.returncode == 0, proc2.stderr
        text2 = conf_file.read_text(encoding="utf-8")
        assert (
            "csrf_allowed_origins = https://192.168.201.2:47990, https://192.168.201.9:47990"
            in text2
        )

        # Idempotent re-run with same IP does not duplicate
        proc3 = subprocess.run(
            [bash_bin, str(runner), "192.168.201.9"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc3.returncode == 0, proc3.stderr
        assert conf_file.read_text(encoding="utf-8") == text2

        # Existing custom packetsize is preserved rather than overwritten
        conf_file.write_text(
            text2.replace("packetsize = 1200", "packetsize = 1024"),
            encoding="utf-8",
        )
        proc_custom_pkt = subprocess.run(
            [bash_bin, str(runner), "192.168.201.9"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_custom_pkt.returncode == 0, proc_custom_pkt.stderr
        custom_pkt_text = conf_file.read_text(encoding="utf-8")
        assert "packetsize = 1024" in custom_pkt_text
        assert "packetsize = 1200" not in custom_pkt_text

        # Non-NVIDIA display GPU (e.g. AMD 8700G iGPU) configures VAAPI + VBR +
        # adapter_name + Tailscale-safe packetsize, and switching back to NVIDIA
        # removes stale VAAPI entries while retaining packetsize.
        vaapi_conf = tmp_path / "sunshine-vaapi.conf"
        vaapi_runner = tmp_path / "run_sunshine_vaapi.sh"
        vaapi_runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"SUNSHINE_CONF={shlex.quote(str(vaapi_conf))}\n"
            'VM_IP="$1"\n'
            'TARGET_DISPLAY_VENDOR="${2:-}"\n'
            'TARGET_DISPLAY_RENDER_NODE="${3:-}"\n'
            f"{conf_block}",
            encoding="utf-8",
        )
        proc_vaapi = subprocess.run(
            [
                bash_bin,
                str(vaapi_runner),
                "192.168.249.12",
                "0x1002",
                "/dev/dri/renderD129",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_vaapi.returncode == 0, proc_vaapi.stderr
        vaapi_text = vaapi_conf.read_text(encoding="utf-8")
        assert "encoder = vaapi" in vaapi_text
        assert "adapter_name = /dev/dri/renderD129" in vaapi_text
        assert "vaapi_rc = vbr" in vaapi_text
        assert "vaapi_strict_rc_buffer = enabled" in vaapi_text
        assert "packetsize = 1200" in vaapi_text

        proc_back_nv = subprocess.run(
            [bash_bin, str(vaapi_runner), "192.168.249.12", "0x10de", ""],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_back_nv.returncode == 0, proc_back_nv.stderr
        nv_text = vaapi_conf.read_text(encoding="utf-8")
        assert "encoder = vaapi" not in nv_text
        assert "adapter_name = /dev/dri/renderD129" not in nv_text
        assert "vaapi_rc = vbr" not in nv_text
        assert "vaapi_strict_rc_buffer = enabled" not in nv_text
        assert "packetsize = 1200" in nv_text

    def test_desktop_template_customize_script_valid_shell_and_sunshine_jq_filter(
        self, tmp_path: Path
    ):
        from provision.node_onboard import templates as tpl_mod

        sh_bin = shutil.which("sh")
        assert sh_bin is not None
        spec = TemplateSpec(
            vmid=9002,
            name="tpl-debian-desktop-nvidia",
            image="desktop",
            vendor="nvidia",
        )
        script_text = tpl_mod._render_customize_script(spec)  # pyright: ignore[reportPrivateUsage]
        script_file = tmp_path / "customize-9002.sh"
        script_file.write_text(script_text, encoding="utf-8")

        syntax = subprocess.run(
            [sh_bin, "-n", str(script_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert syntax.returncode == 0, syntax.stderr

        sunshine_line = next(
            line for line in script_text.splitlines() if "SUNSHINE_URL=" in line
        )
        assert "|| true" not in sunshine_line
        assert "gnome-keyring" in script_text
        assert "firmware-amd-graphics" in script_text
        assert "mesa-va-drivers" in script_text
        assert "mlgate-amdgpu-unbind.service" in script_text
        unbind_unit = render_amdgpu_unbind_service()
        assert "/sys/bus/pci/drivers/amdgpu/unbind" in unbind_unit
        assert "Before=display-manager.service" in unbind_unit

        jq_bin = shutil.which("jq")
        if jq_bin is not None:
            # Extract the jq invocation from the SUNSHINE_URL pipeline and run it
            # against a real LizardByte/Sunshine release asset listing.
            release_json = json.dumps(
                {
                    "assets": [
                        {
                            "name": "sunshine_2026.914.233613-1+ubuntu24.04_amd64.deb",
                            "browser_download_url": "https://example.invalid/ubuntu.deb",
                        },
                        {
                            "name": "sunshine_2026.914.233613-1+debiantrixie_arm64.deb",
                            "browser_download_url": "https://example.invalid/arm64.deb",
                        },
                        {
                            "name": "sunshine_2026.914.233613-1+debiantrixie_amd64.deb",
                            "browser_download_url": "https://example.invalid/trixie-amd64.deb",
                        },
                    ]
                }
            )
            jq_segment = sunshine_line.split("| jq ", 1)[1].split("| head", 1)[0]
            proc = subprocess.run(
                [sh_bin, "-c", f"jq {jq_segment}"],
                input=release_json,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout.strip() == "https://example.invalid/trixie-amd64.deb"

    def test_guest_init_ext4_format_limits_thin_chunk_amplification(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        sbin_path = f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin"
        mkfs_bin = shutil.which("mkfs.ext4", path=sbin_path)
        fsck_bin = shutil.which("e2fsck", path=sbin_path)
        blkid_bin = shutil.which("blkid", path=sbin_path)
        assert bash_bin is not None
        if mkfs_bin is None or fsck_bin is None or blkid_bin is None:
            pytest.skip("e2fsprogs/blkid binaries are required")

        # Extract the real mount_extra_ext4 function from mlgate-guest-init.sh and
        # run its mkfs.ext4 path against an 8.5 TiB sparse image (matching an
        # LVM-thin pool with 8 MiB chunks).
        guest_content = load_guest_init_script()
        fn_start = guest_content.index("mount_extra_ext4() {")
        fn_end = guest_content.index("\n}\n", fn_start) + len("\n}\n")
        mount_fn = guest_content[fn_start:fn_end]

        img = tmp_path / "hdd-8500g.img"
        size_bytes = 8500 * 1024**3
        with img.open("wb") as fh:
            fh.truncate(size_bytes)

        runner = tmp_path / "run_format.sh"
        runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"HOME_DIR={shlex.quote(str(tmp_path / 'home'))}\n"
            "TARGET_UID=20001\n"
            f"find_scsi_disk() {{ echo {shlex.quote(str(img))}; }}\n"
            "mountpoint() { return 0; }\n"
            "upsert_fstab() { :; }\n"
            "mount() { :; }\n"
            "chown() { :; }\n"
            "chmod() { :; }\n"
            f"{mount_fn}"
            'mount_extra_ext4 2 "hdd"\n',
            encoding="utf-8",
        )
        proc = subprocess.run(
            [bash_bin, str(runner)],
            env={**os.environ, "PATH": sbin_path},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

        # Count distinct 8 MiB chunks touched via SEEK_DATA / SEEK_HOLE.
        chunk_bytes = 8 * 1024 * 1024
        touched_chunks: set[int] = set()
        fd = os.open(img, os.O_RDONLY)
        try:
            pos = 0
            while pos < size_bytes:
                try:
                    data_start = os.lseek(fd, pos, os.SEEK_DATA)
                except OSError:
                    break
                try:
                    hole_start = os.lseek(fd, data_start, os.SEEK_HOLE)
                except OSError:
                    hole_start = size_bytes
                for chunk in range(
                    data_start // chunk_bytes, (hole_start - 1) // chunk_bytes + 1
                ):
                    touched_chunks.add(chunk)
                pos = hole_start
        finally:
            os.close(fd)

        assert len(touched_chunks) <= 64, (
            f"mkfs.ext4 touched {len(touched_chunks)} 8 MiB chunks "
            f"({len(touched_chunks) * 8} MiB on LVM-thin)"
        )
        fsck = subprocess.run(
            [fsck_bin, "-fn", str(img)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert fsck.returncode == 0, fsck.stderr

    def test_guest_init_write_home_guide_reflects_mounts_image_and_idempotency(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        guest_content = load_guest_init_script()
        fn_start = guest_content.index("write_home_guide() {")
        fn_end = guest_content.index("\n}\n", fn_start) + len("\n}\n")
        guide_fn = guest_content[fn_start:fn_end]

        home_dir = tmp_path / "home" / "alice"
        home_dir.mkdir(parents=True)
        chown_log = tmp_path / "chown.log"

        def _run_guide(
            *,
            image: str,
            mounted: tuple[str, ...],
            smb_ip: str,
            has_smb_secret: int,
            has_gpu_power_limits: int,
        ) -> str:
            chown_log.write_text("", encoding="utf-8")
            mounted_cases = " | ".join(
                shlex.quote(str(home_dir / name)) for name in mounted
            )
            mountpoint_body = (
                f'case "$2" in {mounted_cases}) return 0 ;; *) return 1 ;; esac'
                if mounted_cases
                else "return 1"
            )
            runner = tmp_path / "run_guide.sh"
            runner.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                "USERNAME=alice\n"
                "TARGET_UID=20001\n"
                f"HOME_DIR={shlex.quote(str(home_dir))}\n"
                f"IMAGE={shlex.quote(image)}\n"
                f"SMB_IP={shlex.quote(smb_ip)}\n"
                f"HAS_SMB_SECRET={has_smb_secret}\n"
                f"HAS_GPU_POWER_LIMITS={has_gpu_power_limits}\n"
                f"mountpoint() {{ {mountpoint_body}; }}\n"
                f'chown() {{ printf "%s\\n" "$*" >> {shlex.quote(str(chown_log))}; }}\n'
                f"{guide_fn}"
                "write_home_guide\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [bash_bin, str(runner)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stderr == ""
            guide_path = home_dir / "README.txt"
            assert guide_path.is_file()
            assert (guide_path.stat().st_mode & 0o777) == 0o644
            assert list(home_dir.glob(".README.txt.*")) == []
            assert "20001:20001" in chown_log.read_text(encoding="utf-8")
            return guide_path.read_text(encoding="utf-8")

        # 1. default image, ~/fast + SMB mounted, no ~/hdd, no power limits
        default_text = _run_guide(
            image="default",
            mounted=("fast", "nas", "datasets"),
            smb_ip="192.168.250.3",
            has_smb_secret=1,
            has_gpu_power_limits=0,
        )
        assert "alice" in default_text
        assert "default" in default_text
        for path_label in ("~/fast", "~/hdd", "~/nas", "~/datasets"):
            assert path_label in default_text
        fast_line = next(line for line in default_text.splitlines() if "~/fast" in line)
        hdd_line = next(line for line in default_text.splitlines() if "~/hdd" in line)
        nas_line = next(line for line in default_text.splitlines() if "~/nas" in line)
        assert "[利用可能]" in fast_line
        assert "[なし]" in hdd_line
        assert "[利用可能]" in nas_line
        assert "/desktop" not in default_text
        assert "GPU 電力制限" not in default_text
        assert "#readme" in default_text
        assert "docs/user-guide.md" in default_text

        # 2. Re-run on same home dir with desktop image, ~/hdd mounted, SMB automount
        #    configured (not yet mounted), and GPU power limits enabled
        desktop_text = _run_guide(
            image="desktop",
            mounted=("hdd",),
            smb_ip="192.168.250.3",
            has_smb_secret=1,
            has_gpu_power_limits=1,
        )
        assert "desktop" in desktop_text
        fast_line_2 = next(
            line for line in desktop_text.splitlines() if "~/fast" in line
        )
        hdd_line_2 = next(line for line in desktop_text.splitlines() if "~/hdd" in line)
        nas_line_2 = next(line for line in desktop_text.splitlines() if "~/nas" in line)
        assert "[なし]" in fast_line_2
        assert "[利用可能]" in hdd_line_2
        assert "[自動マウント設定済み]" in nas_line_2
        assert "/desktop" in desktop_text
        assert "GPU 電力制限" in desktop_text

        # 3. SMB unconfigured -> ~/nas & ~/datasets reported as not configured
        no_smb_text = _run_guide(
            image="default",
            mounted=(),
            smb_ip="",
            has_smb_secret=0,
            has_gpu_power_limits=0,
        )
        nas_line_3 = next(line for line in no_smb_text.splitlines() if "~/nas" in line)
        ds_line_3 = next(
            line for line in no_smb_text.splitlines() if "~/datasets" in line
        )
        assert "未設定" in nas_line_3
        assert "未設定" in ds_line_3

    def test_guest_init_upsert_fstab_skips_unchanged_and_tracks_changes(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        guest_content = load_guest_init_script()
        fn_start = guest_content.index("upsert_fstab() {")
        fn_end = guest_content.index("\n}\n", fn_start) + len("\n}\n")
        upsert_fn = guest_content[fn_start:fn_end]

        fstab = tmp_path / "fstab"
        fstab.write_text("# header\nUUID=root / ext4 defaults 0 1\n", encoding="utf-8")

        runner = tmp_path / "run_fstab.sh"
        runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"MLGATE_FSTAB_PATH={shlex.quote(str(fstab))}\n"
            "FSTAB_CHANGED=0\n"
            f"{upsert_fn}"
            'upsert_fstab "$1" "$2"\n'
            'printf "changed=%s\\n" "$FSTAB_CHANGED"\n',
            encoding="utf-8",
        )

        # 1. Adding a new mount entry marks FSTAB_CHANGED=1
        entry_v1 = "UUID=fast-1 /home/alice/fast ext4 defaults,nofail,discard 0 2"
        p1 = subprocess.run(
            [bash_bin, str(runner), "/home/alice/fast", entry_v1],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p1.returncode == 0, p1.stderr
        assert p1.stdout.strip() == "changed=1"
        assert entry_v1 in fstab.read_text(encoding="utf-8")
        inode_after_first = fstab.stat().st_ino

        # 2. Re-applying the identical entry skips rewrite (same inode, changed=0)
        p2 = subprocess.run(
            [bash_bin, str(runner), "/home/alice/fast", entry_v1],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p2.returncode == 0, p2.stderr
        assert p2.stdout.strip() == "changed=0"
        assert fstab.stat().st_ino == inode_after_first

        # 3. Updating the same mountpoint with a new entry rewrites and marks changed=1
        entry_v2 = "UUID=fast-2 /home/alice/fast ext4 defaults,nofail,discard 0 2"
        p3 = subprocess.run(
            [bash_bin, str(runner), "/home/alice/fast", entry_v2],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p3.returncode == 0, p3.stderr
        assert p3.stdout.strip() == "changed=1"
        final_text = fstab.read_text(encoding="utf-8")
        assert entry_v1 not in final_text
        assert entry_v2 in final_text

    def test_guest_init_home_ownership_skips_find_when_already_aligned(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        guest_content = load_guest_init_script()
        fn_start = guest_content.index("sync_home_ownership() {")
        fn_end = guest_content.index("\n}\n", fn_start) + len("\n}\n")
        sync_fn = guest_content[fn_start:fn_end]

        home_dir = tmp_path / "home" / "alice"
        home_dir.mkdir(parents=True)
        my_uid = os.getuid()
        my_gid = os.getgid()
        find_log = tmp_path / "find.log"

        def _run_sync(
            *, identity_changed: int, target_uid: int, target_gid: int
        ) -> str:
            find_log.write_text("", encoding="utf-8")
            runner = tmp_path / "run_sync.sh"
            runner.write_text(
                "#!/usr/bin/env bash\nset -euo pipefail\n"
                f"HOME_DIR={shlex.quote(str(home_dir))}\n"
                f"TARGET_UID={target_uid}\n"
                f"TARGET_GID={target_gid}\n"
                f"IDENTITY_CHANGED={identity_changed}\n"
                "chown() { :; }\n"
                f'find() {{ printf "%s\\n" "$*" >> {shlex.quote(str(find_log))}; }}\n'
                f"{sync_fn}"
                "sync_home_ownership\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [bash_bin, str(runner)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            return find_log.read_text(encoding="utf-8")

        # Already aligned (no UID/GID change and home owner matches) -> skips find
        assert _run_sync(identity_changed=0, target_uid=my_uid, target_gid=my_gid) == ""
        # UID/GID changed on first boot -> runs find
        assert (
            _run_sync(identity_changed=1, target_uid=my_uid, target_gid=my_gid).strip()
            != ""
        )
        # Home dir owner mismatch even when identity_changed=0 -> runs find
        assert (
            _run_sync(
                identity_changed=0, target_uid=my_uid + 1, target_gid=my_gid
            ).strip()
            != ""
        )

    def test_guest_init_ensure_preserve_ssh_hostkeys_is_idempotent(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        guest_content = load_guest_init_script()
        fn_start = guest_content.index("ensure_preserve_ssh_hostkeys() {")
        fn_end = guest_content.index("\n}\n", fn_start) + len("\n}\n")
        preserve_fn = guest_content[fn_start:fn_end]

        cloud_cfg_dir = tmp_path / "cloud.cfg.d"
        cloud_cfg_dir.mkdir()
        target_cfg = cloud_cfg_dir / "99-mlgate-ssh-hostkeys.cfg"

        runner = tmp_path / "run_preserve_hostkeys.sh"
        runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'export MLGATE_CLOUD_CFG_DIR="$1"\n'
            f"{preserve_fn}"
            "ensure_preserve_ssh_hostkeys\n",
            encoding="utf-8",
        )

        # 1. Fresh cloud.cfg.d receives 99-mlgate-ssh-hostkeys.cfg (mode 0644)
        p1 = subprocess.run(
            [bash_bin, str(runner), str(cloud_cfg_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p1.returncode == 0, p1.stderr
        assert target_cfg.is_file()
        assert (target_cfg.stat().st_mode & 0o777) == 0o644
        assert list(cloud_cfg_dir.glob(".99-mlgate-ssh-hostkeys.*")) == []
        cfg_text = target_cfg.read_text(encoding="utf-8")
        assert cfg_text.startswith("#cloud-config\n")
        assert "ssh_deletekeys: false\n" in cfg_text
        inode_after_first = target_cfg.stat().st_ino

        # 2. Re-run with matching content and permissions skips rewrite (same inode)
        p2 = subprocess.run(
            [bash_bin, str(runner), str(cloud_cfg_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p2.returncode == 0, p2.stderr
        assert target_cfg.stat().st_ino == inode_after_first

        # 3. Drifted content or mode is repaired atomically
        target_cfg.write_text("#cloud-config\nssh_deletekeys: true\n", encoding="utf-8")
        target_cfg.chmod(0o600)
        p3 = subprocess.run(
            [bash_bin, str(runner), str(cloud_cfg_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p3.returncode == 0, p3.stderr
        assert (target_cfg.stat().st_mode & 0o777) == 0o644
        assert "ssh_deletekeys: false\n" in target_cfg.read_text(encoding="utf-8")

        # 4. Missing cloud.cfg.d directory is a safe no-op
        missing_dir = tmp_path / "nonexistent-cloud-cfg-d"
        p4 = subprocess.run(
            [bash_bin, str(runner), str(missing_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p4.returncode == 0, p4.stderr
        assert not missing_dir.exists()

    def test_gpu_power_limit_apply_skips_already_matching_gpus(self, tmp_path: Path):
        bash_bin = shutil.which("bash")
        python3_bin = shutil.which("python3")
        assert bash_bin is not None and python3_bin is not None

        script_path = tmp_path / "mlgate-gpu-power-limit"
        script_path.write_text(load_gpu_power_limit_script(), encoding="utf-8")
        script_path.chmod(0o755)

        nv_bin = tmp_path / "nv_bin"
        nv_bin.mkdir()
        pl_log = tmp_path / "pl.log"
        nv_state = tmp_path / "fake-nv.json"
        nv_state.write_text(
            json.dumps(
                {
                    "gpus": [
                        {
                            "index": 0,
                            "name": "NVIDIA GeForce RTX 3070",
                            "power_limit_w": 180.0,
                        },
                        {
                            "index": 1,
                            "name": "NVIDIA GeForce RTX 3070",
                            "power_limit_w": 220.0,
                        },
                        {
                            "index": 2,
                            "name": "NVIDIA GeForce RTX 3070",
                            "power_limit_w": 180.5,
                        },
                        {
                            "index": 3,
                            "name": "NVIDIA GeForce RTX 3070",
                            "power_limit_w": 240.0,
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        fake_nv = nv_bin / "nvidia-smi"
        fake_nv.write_text(
            f"#!{python3_bin}\n"
            "import fcntl, json, os, sys\n"
            "from pathlib import Path\n"
            "p = Path(os.environ['FAKE_NV_STATE'])\n"
            "log = Path(os.environ['FAKE_PL_LOG'])\n"
            "args = sys.argv[1:]\n"
            "if '-pm' in args: sys.exit(0)\n"
            "if '-pl' in args:\n"
            "    idx = int(args[args.index('-i') + 1])\n"
            "    pl = float(args[args.index('-pl') + 1])\n"
            "    with log.open('a', encoding='utf-8') as fh:\n"
            "        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
            "        fh.write(f'{idx}:{int(pl)}\\n')\n"
            "        fh.flush()\n"
            "    sys.exit(0)\n"
            "data = json.loads(p.read_text())\n"
            "for g in data['gpus']:\n"
            "    print(f\"{g['index']}, {g['name']}, {g['power_limit_w']:.2f}\")\n",
            encoding="utf-8",
        )
        fake_nv.chmod(0o755)

        cfg_file = tmp_path / "power-limit.json"
        cfg_file.write_text(json.dumps({"limits": {"rtx-3070": 180}}), encoding="utf-8")
        pl_log.write_text("", encoding="utf-8")

        proc = subprocess.run(
            [bash_bin, str(script_path), "--apply"],
            env={
                **os.environ,
                "PATH": f"{nv_bin}:/usr/bin:/bin",
                "FAKE_NV_STATE": str(nv_state),
                "FAKE_PL_LOG": str(pl_log),
                "MLGATE_POWER_LIMIT_CONFIG": str(cfg_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        applied = sorted(line for line in pl_log.read_text().splitlines() if line)
        # GPUs 0 (180.0W) and 2 (180.5W within 1W tolerance) are skipped; only 1 and 3 are set
        assert applied == ["1:180", "3:180"]

    def test_desktop_init_ensure_dconf_skips_update_when_unchanged(
        self, tmp_path: Path
    ):
        bash_bin = shutil.which("bash")
        assert bash_bin is not None

        desk_content = load_desktop_init_script()
        fn_start = desk_content.index("ensure_desktop_dconf() {")
        fn_end = desk_content.index("\n}\n", fn_start) + len("\n}\n")
        dconf_fn = desk_content[fn_start:fn_end]

        dconf_root = tmp_path / "dconf"
        dconf_log = tmp_path / "dconf.log"
        dconf_log.write_text("", encoding="utf-8")

        runner = tmp_path / "run_dconf.sh"
        runner.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"MLGATE_DCONF_ROOT={shlex.quote(str(dconf_root))}\n"
            f'dconf() {{ printf "%s\\n" "$*" >> {shlex.quote(str(dconf_log))}; }}\n'
            f"{dconf_fn}"
            "ensure_desktop_dconf\n",
            encoding="utf-8",
        )

        # First call writes profile & local DB and invokes `dconf update` once
        p1 = subprocess.run(
            [bash_bin, str(runner)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p1.returncode == 0, p1.stderr
        assert (dconf_root / "profile" / "user").is_file()
        assert (dconf_root / "db" / "local.d" / "00-mlgate-desktop").is_file()
        assert dconf_log.read_text(encoding="utf-8").splitlines() == ["update"]

        # Second call sees identical files and skips `dconf update`
        p2 = subprocess.run(
            [bash_bin, str(runner)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p2.returncode == 0, p2.stderr
        assert dconf_log.read_text(encoding="utf-8").splitlines() == ["update"]

    async def test_desktop_template_preconfigures_gdm_wait_dropin_dconf_and_setcap(
        self,
    ):
        from provision.node_onboard.scripts import render_gdm_wait_config_dropin

        dropin = render_gdm_wait_config_dropin()
        assert "ConditionPathExists=/etc/gdm3/mlgate-configured" in dropin

        commands: list[tuple[str, str | None]] = []

        class _RecordingRunner:
            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                commands.append((command, input_data))
                if command.startswith("qm config "):
                    return SshResult(exit_status=1, stdout="", stderr="not found")
                return SshResult(exit_status=0, stdout="", stderr="")

        await ensure_templates(
            _RecordingRunner(),
            _sample_node_def(gpus={"rtx-4090": 1}),
            _gpu_types(),
        )
        desktop_virt_cmds = [
            cmd
            for cmd, _ in commands
            if cmd.startswith("virt-customize ") and "customize-9002.sh" in cmd
        ]
        assert len(desktop_virt_cmds) == 1
        assert "10-mlgate-wait-config.conf" in desktop_virt_cmds[0]
        assert "00-mlgate-desktop" in desktop_virt_cmds[0]

        desktop_scripts = [
            data
            for cmd, data in commands
            if "customize-9002.sh" in cmd and data is not None
        ]
        assert len(desktop_scripts) == 1
        assert "dconf update" in desktop_scripts[0]
        assert "setcap cap_sys_admin,cap_sys_nice+p" in desktop_scripts[0]

    async def test_template_build_uses_smp_reuses_default_image_for_desktop_and_tunes_guest_boot(
        self, tmp_path: Path
    ):
        from provision.node_onboard.scripts import (
            render_cloud_init_disable_default_user,
            render_guest_grub_boot_cfg,
        )

        cloud_cfg = render_cloud_init_disable_default_user()
        assert "NoCloud" in cloud_cfg
        assert "ConfigDrive" in cloud_cfg
        assert "ssh_deletekeys: false" in cloud_cfg

        grub_cfg = render_guest_grub_boot_cfg()
        assert "GRUB_TIMEOUT=0" in grub_cfg
        assert "GRUB_RECORDFAIL_TIMEOUT=0" in grub_cfg

        sh_bin = shutil.which("sh")
        assert sh_bin is not None

        commands: list[tuple[str, str | None]] = []

        class _RecordingRunner:
            def __init__(self, *, existing_default: bool = False) -> None:
                self._existing_default = existing_default

            async def run(
                self, command: str, *, input_data: str | None = None
            ) -> SshResult:
                commands.append((command, input_data))
                if command == "nproc":
                    return SshResult(exit_status=0, stdout="32\n", stderr="")
                if command == "qm config 9001" and self._existing_default:
                    return SshResult(
                        exit_status=0,
                        stdout="name: tpl-debian-default-nvidia\ntemplate: 1\n",
                        stderr="",
                    )
                if command.startswith("qm config "):
                    return SshResult(exit_status=1, stdout="", stderr="not found")
                return SshResult(exit_status=0, stdout="", stderr="")

        # 1. Both default (9001) and desktop (9002) missing -> 1 virt-resize, incremental desktop build
        await ensure_templates(
            _RecordingRunner(existing_default=False),
            _sample_node_def(gpus={"rtx-4090": 1}),
            _gpu_types(),
        )
        virt_cmds = [cmd for cmd, _ in commands if cmd.startswith("virt-customize ")]
        assert len(virt_cmds) == 2
        assert all("--smp 4" in cmd for cmd in virt_cmds)
        assert all("-v" in cmd.split() for cmd in virt_cmds)
        assert all("99-mlgate-boot.cfg" in cmd for cmd in virt_cmds)
        assert all("tail -n 60" in cmd for cmd in virt_cmds)

        resize_cmds = [cmd for cmd, _ in commands if "virt-resize " in cmd]
        assert len(resize_cmds) == 1
        assert any(
            "work-9001.img" in cmd and "work-9002.img" in cmd for cmd, _ in commands
        )

        default_script = next(
            data
            for cmd, data in commands
            if "customize-9001.sh" in cmd and data is not None
        )
        desktop_delta_script = next(
            data
            for cmd, data in commands
            if "customize-9002.sh" in cmd and data is not None
        )
        assert default_script.count("apt-get update") <= 2
        assert "update-grub" in default_script
        assert "nvidia-open" in default_script
        # Base dist-upgrade and kernel headers/DKMS must complete before adding external repos
        assert default_script.index("dist-upgrade") < default_script.index(
            "docker.list"
        )
        assert default_script.index(
            "apt-get install -y linux-headers-amd64 dkms"
        ) < default_script.index("cuda-keyring.deb")
        assert "apt-get install -y nvidia-open" in default_script
        assert "nvidia-open" not in desktop_delta_script
        assert "docker-ce" not in desktop_delta_script
        assert "gdm3" in desktop_delta_script
        assert desktop_delta_script.count("apt-get update") == 1

        for name, content in (
            ("default.sh", default_script),
            ("desktop-delta.sh", desktop_delta_script),
        ):
            p = tmp_path / name
            p.write_text(content, encoding="utf-8")
            syntax = subprocess.run(
                [sh_bin, "-n", str(p)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert syntax.returncode == 0, f"{name}: {syntax.stderr}"

        # 2. Only desktop (9002) missing -> falls back to full build with virt-resize
        commands.clear()
        await ensure_templates(
            _RecordingRunner(existing_default=True),
            _sample_node_def(gpus={"rtx-4090": 1}),
            _gpu_types(),
        )
        assert sum(1 for cmd, _ in commands if "virt-resize " in cmd) == 1
        desktop_full_script = next(
            data
            for cmd, data in commands
            if "customize-9002.sh" in cmd and data is not None
        )
        assert "nvidia-open" in desktop_full_script
        assert "gdm3" in desktop_full_script
        assert desktop_full_script.count("apt-get update") <= 2


class TestLvmThinLayout:
    @pytest.mark.parametrize(
        ("vg_free_gib", "expected_meta_mib"),
        [
            (9313, 16 * 1024),  # 10 TB HDD (~9.1 TiB): clamped to 16 GiB LVM max
            (20000, 16 * 1024),  # 20 TiB HDD: clamped to 16 GiB LVM max
            (500, 5116),  # 500 GiB: ~1% of (500 GiB - 128 MiB), 4 MiB aligned
            (50, 1024),  # 50 GiB: clamped to 1 GiB minimum on production disks
            (4, 40),  # 4 GiB test/E2E disk: 1% without tripping 1 GiB floor
        ],
    )
    def test_computes_proxmox_compatible_metadata_and_data_layout(
        self, vg_free_gib: int, expected_meta_mib: int
    ):
        vg_free_bytes = vg_free_gib * 1024**3
        layout = compute_lvmthin_layout(vg_free_bytes)
        assert isinstance(layout, LvmThinLayout)
        assert layout.metadata_mib == expected_meta_mib
        assert layout.data_mib > 0
        assert layout.metadata_mib % 4 == 0
        assert layout.data_mib % 4 == 0
        # Reserve space for tmeta + pmspare + lvconvert --repair (3x metadata).
        assert layout.data_mib + 3 * layout.metadata_mib <= vg_free_bytes // (1024**2)

    @pytest.mark.parametrize(
        "vg_free_bytes",
        [0, -1, 8 * 1024 * 1024, 15 * 1024 * 1024],
    )
    def test_rejects_vg_too_small_for_thin_pool(self, vg_free_bytes: int):
        with pytest.raises(StateError) as exc:
            compute_lvmthin_layout(vg_free_bytes)
        assert "too small" in str(exc.value)


class TestValidateInventoryWithCpuOnlyFlavor:
    def test_cpu_only_flavor_does_not_fail_shared_iommu_group_check(self):
        flavors = {
            **_flavors(),
            "cpu-4": FlavorDef(name="cpu-4", gpus={}, vcpus=4, ram_gb=8, disk_gb=120),
        }
        node_def = _sample_node_def(
            gpus={"rtx-4060": 2}, allow_flavors=("4060-2", "cpu-4")
        )
        inv = NodeInventory(
            cpu_cores=32,
            ram_gb=64,
            gpus=(
                NodeGpuInfo("gpu-0", "rtx-4060", "0000:01:00.0", 12, 8),
                NodeGpuInfo("gpu-1", "rtx-4060", "0000:05:00.0", 12, 8),
            ),
            iommu_isolated=True,
        )
        validate_node_inventory(inv, node_def, flavors)
