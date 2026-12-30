"""Tests for ``mlgate_core.usecases.pve_install`` and ``mlgate_core.usecases.nodes``."""

import asyncio
from datetime import timedelta

import pytest

from mlgate_core.errors import NotFoundError, PermissionDeniedError, StateError
from mlgate_core.machines import parse_machines_data
from mlgate_core.ports import Registry
from mlgate_core.types import (
    Actor,
    AlertRuleFile,
    BuiltTemplateInfo,
    CoreConfig,
    NodeInventory,
    PveInstallDisk,
    PveInstallProbe,
    PveRescueDisk,
    PveRescueGpu,
    PveRescueNic,
    PveRescueReport,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
)
from mlgate_core.usecases._common import load_node_template_vmids
from mlgate_core.usecases.nodes import (
    maintenance_control,
    onboard_node,
    reboot_node,
    rebuild_node_templates,
    retire_node,
    sync_machines_from_yaml,
    wipe_node_extra_pool,
)
from mlgate_core.usecases.pve_install import (
    collect_admin_ssh_public_keys,
    handle_pve_firstboot,
    handle_pve_install,
    handle_pve_rescue_report,
    render_pve_answer_toml,
    unlock_node_install,
)
from mlgate_core.usecases.vms import request_vm
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeHypervisor,
    FakeMetricsClient,
    FakeNodeProvisioner,
    FakeNotifier,
    FakeSmbGateway,
    FakeTailscaleClient,
    make_node,
    seed_machines_config,
)


class TestPveInstallAndFirstboot:
    def test_render_pve_answer_toml_root_password_modes(self, core_config: CoreConfig):
        node = make_node(name="pve-pw", ip="192.168.250.30", mac="aa:bb:cc:dd:ee:02")

        plain_toml = render_pve_answer_toml(
            node, config=core_config, root_password="secret-password"
        )
        assert 'root-password = "secret-password"' in plain_toml
        assert "root-password-hashed" not in plain_toml

        hashed_toml = render_pve_answer_toml(
            node, config=core_config, root_password="$6$salt$hashvalue"
        )
        assert 'root-password-hashed = "$6$salt$hashvalue"' in hashed_toml
        assert "\nroot-password = " not in hashed_toml

        locked_toml = render_pve_answer_toml(node, config=core_config)
        assert 'root-password-hashed = "!"' in locked_toml

    @pytest.mark.parametrize(
        ("install_disk", "expected_line"),
        [
            (
                "/dev/disk/by-id/nvme-KIOXIA-EXCERIA_PLUS_G3_SSD_3GLKS1BUZ4KB",
                'filter.ID_SERIAL = "KIOXIA-EXCERIA_PLUS_G3_SSD_3GLKS1BUZ4KB*"',
            ),
            (
                "/dev/disk/by-id/nvme-KIOXIA-EXCERIA_PLUS_G3_SSD_3GLKS1BUZ4KB_1",
                'filter.ID_SERIAL = "KIOXIA-EXCERIA_PLUS_G3_SSD_3GLKS1BUZ4KB_1*"',
            ),
            (
                "/dev/disk/by-id/nvme-CSSD-M2L2KSFT6KE_2048GB_241500021261",
                'filter.ID_SERIAL = "CSSD-M2L2KSFT6KE_2048GB_241500021261*"',
            ),
            (
                "/dev/disk/by-id/nvme-eui.00000000000000008ce38e0300b8d011",
                'filter.ID_WWN = "eui.00000000000000008ce38e0300b8d011"',
            ),
            (
                "/dev/disk/by-id/ata-WDC_WD101EFBX-68B0AN0_VH13114M",
                'filter.ID_SERIAL = "WDC_WD101EFBX-68B0AN0_VH13114M"',
            ),
            (
                "/dev/disk/by-id/wwn-0x5000cca0d8cf7882",
                'filter.ID_WWN_WITH_EXTENSION = "0x5000cca0d8cf7882"',
            ),
            (
                "/dev/disk/by-path/pci-0000:06:00.0-nvme-1",
                'filter.ID_PATH = "pci-0000:06:00.0-nvme-1"',
            ),
            (
                "/dev/nvme1n1",
                'disk-list = ["/dev/nvme1n1"]',
            ),
        ],
    )
    def test_render_pve_answer_toml_disk_selectors(
        self,
        core_config: CoreConfig,
        install_disk: str,
        expected_line: str,
    ):
        node = make_node(
            name="pve-disk",
            ip="192.168.250.31",
            mac="aa:bb:cc:dd:ee:03",
            install_disk=install_disk,
        )
        toml_text = render_pve_answer_toml(node, config=core_config)
        assert expected_line in toml_text

    async def test_pve_install_200_403_404_and_unlock(
        self,
        registry: Registry,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        node = make_node(
            "gpu-01",
            ip="192.168.250.21",
            mac="aa:bb:cc:dd:ee:01",
            state="pending_install",
            install_locked=False,
            install_disk="/dev/nvme0n1",
            with_inventory=False,
        )
        registry.upsert_node(node)

        # 1. Unknown MAC -> 404 + #admin notice with MAC/DMI/disks
        res_unknown = await handle_pve_install(
            PveInstallProbe(
                macs=("ff:ee:dd:cc:bb:aa",),
                dmi_manufacturer="Supermicro",
                dmi_product="AS-4124GS",
                disks=(PveInstallDisk("/dev/nvme0n1", "Samsung PM9A3", 1024**4),),
            ),
            registry=registry,
            notifier=notifier,
            config=core_config,
        )
        assert res_unknown.status_code == 404
        assert any(
            n.destination == "channel:admin"
            and n.kind == "pve_install_unknown"
            and "ff:ee:dd:cc:bb:aa" in n.message.content
            and "/dev/nvme0n1" in n.message.content
            for n in notifier.sent
        )

        # 2. Known unlocked MAC -> 200 answer.toml + install_locked=1 + state='installing'
        res_ok = await handle_pve_install(
            PveInstallProbe(macs=("AA-BB-CC-DD-EE-01",)),
            registry=registry,
            notifier=notifier,
            config=core_config,
            root_password_hash="$6$hashed",
        )
        assert res_ok.status_code == 200
        assert res_ok.answer_toml is not None
        assert 'root-password-hashed = "$6$hashed"' in res_ok.answer_toml
        assert 'filter.ID_NET_NAME_MAC = "enxaabbccddee01"' in res_ok.answer_toml
        assert 'disk-list = ["/dev/nvme0n1"]' in res_ok.answer_toml
        assert "[first-boot]" in res_ok.answer_toml
        assert 'ordering = "fully-up"' in res_ok.answer_toml
        assert (
            f"http://{core_config.ml_gate_ip}:{core_config.http_install_port}"
            "/pve-firstboot?node=gpu-01" in res_ok.answer_toml
        )

        locked_node = registry.get_node("gpu-01")
        assert locked_node is not None
        assert locked_node.install_locked is True
        assert locked_node.state == "installing"

        # 3. Second POST while locked -> 403
        res_locked = await handle_pve_install(
            PveInstallProbe(macs=("aa:bb:cc:dd:ee:01",)),
            registry=registry,
            notifier=notifier,
            config=core_config,
        )
        assert res_locked.status_code == 403
        assert res_locked.locked_node == "gpu-01"

        # 4. Non-admin cannot unlock; admin can unlock back to pending_install
        non_admin = Actor("d-user", has_user_role=True, has_admin_role=False)
        with pytest.raises(PermissionDeniedError):
            await unlock_node_install(
                non_admin, "gpu-01", registry=registry, clock=clock
            )

        admin = Actor("d-admin", has_user_role=True, has_admin_role=True)
        unlocked = await unlock_node_install(
            admin, "gpu-01", registry=registry, clock=clock
        )
        assert unlocked.install_locked is False
        assert unlocked.state == "pending_install"

    async def test_pve_firstboot_only_triggers_when_installing(
        self,
        registry: Registry,
        provisioner: FakeNodeProvisioner,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        node = make_node(
            "gpu-01",
            mac="aa:bb:cc:dd:ee:01",
            state="pending_install",
            install_locked=False,
            with_inventory=False,
        )
        registry.upsert_node(node)

        # Ignored when pending_install
        ignored = await handle_pve_firstboot(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ignored.triggered is False
        assert provisioner.calls == []

        # Triggered when installing -> transitions to active
        registry.update_node_state("gpu-01", "installing")
        triggered = await handle_pve_firstboot(
            "AA:BB:CC:DD:EE:01",
            registry=registry,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert triggered.triggered is True
        assert triggered.onboard_result is not None
        assert triggered.node.state == "active"

        # Re-posting while active is idempotent no-op
        second = await handle_pve_firstboot(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert second.triggered is False
        assert len(provisioner.calls) == 1

    def test_collect_admin_ssh_public_keys_merges_and_filters(
        self,
        registry: Registry,
        clock: FakeClock,
    ):
        cfg = CoreConfig(
            onboard_ssh_public_key="ssh-ed25519 AAAAC3OnboardKey ml-gate@host",
            extra_admin_ssh_public_keys=(
                "ssh-ed25519 AAAAC3ExtraAdminKey ops@laptop",
                "ssh-ed25519 AAAAC3OnboardKey ml-gate@host",  # duplicate
            ),
        )
        admin = registry.create_user(
            discord_id="d-admin-1",
            username="admin1",
            uid=20001,
            ts_email="admin1@example.com",
            is_admin=True,
            created_at=clock.now(),
        )
        registry.add_ssh_key(
            user_id=admin.id,
            key="ssh-ed25519 AAAAC3SqlAdminKey admin1@work",
            comment="admin1@work",
            fingerprint="SHA256:fp-admin-1",
            added_at=clock.now(),
        )
        # Pending-deletion admin should be excluded
        pending_admin = registry.create_user(
            discord_id="d-admin-2",
            username="admin2",
            uid=20002,
            ts_email="admin2@example.com",
            is_admin=True,
            created_at=clock.now(),
        )
        registry.add_ssh_key(
            user_id=pending_admin.id,
            key="ssh-ed25519 AAAAC3PendingAdminKey admin2@work",
            comment="admin2@work",
            fingerprint="SHA256:fp-admin-2",
            added_at=clock.now(),
        )
        registry.schedule_user_deletion(
            pending_admin.id, clock.now() + timedelta(days=7)
        )
        # Regular non-admin user should be excluded
        regular = registry.create_user(
            discord_id="d-user-1",
            username="alice",
            uid=20003,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        registry.add_ssh_key(
            user_id=regular.id,
            key="ssh-ed25519 AAAAC3RegularUserKey alice@laptop",
            comment="alice@laptop",
            fingerprint="SHA256:fp-alice",
            added_at=clock.now(),
        )

        keys = collect_admin_ssh_public_keys(registry, cfg)
        assert keys == (
            "ssh-ed25519 AAAAC3OnboardKey ml-gate@host",
            "ssh-ed25519 AAAAC3ExtraAdminKey ops@laptop",
            "ssh-ed25519 AAAAC3SqlAdminKey admin1@work",
        )

    async def test_pve_install_injects_admin_ssh_keys_into_answer_toml(
        self,
        registry: Registry,
        notifier: FakeNotifier,
        clock: FakeClock,
    ):
        cfg = CoreConfig(
            env_tag="[test]",
            onboard_ssh_public_key="ssh-ed25519 AAAAC3OnboardKey ml-gate@host",
            extra_admin_ssh_public_keys=("ssh-ed25519 AAAAC3FileAdmin ops@box",),
        )
        admin = registry.create_user(
            discord_id="d-admin-1",
            username="gop",
            uid=20001,
            ts_email="gop@example.com",
            is_admin=True,
            created_at=clock.now(),
        )
        registry.add_ssh_key(
            user_id=admin.id,
            key="ssh-ed25519 AAAAC3AdminFromDb gop@laptop",
            comment="gop@laptop",
            fingerprint="SHA256:fp-gop",
            added_at=clock.now(),
        )
        registry.upsert_node(
            make_node(
                "gpu-keys",
                ip="192.168.250.41",
                mac="aa:bb:cc:dd:ee:41",
                state="pending_install",
                install_locked=False,
                install_disk="/dev/nvme0n1",
                with_inventory=False,
            )
        )

        res = await handle_pve_install(
            PveInstallProbe(macs=("aa:bb:cc:dd:ee:41",)),
            registry=registry,
            notifier=notifier,
            config=cfg,
        )
        assert res.status_code == 200
        assert res.answer_toml is not None
        assert "AAAAC3OnboardKey" in res.answer_toml
        assert "AAAAC3FileAdmin" in res.answer_toml
        assert "AAAAC3AdminFromDb" in res.answer_toml

    async def test_handle_pve_rescue_report_notifies_admin_with_ssh_disks_and_gpus(
        self,
        notifier: FakeNotifier,
        core_config: CoreConfig,
    ):
        report = PveRescueReport(
            ipv4_addresses=("192.168.250.221",),
            nics=(
                PveRescueNic(
                    name="enp3s0",
                    mac="aa:bb:cc:dd:ee:99",
                    ipv4="192.168.250.221",
                    link_up=True,
                ),
            ),
            dmi_manufacturer="ASRock",
            dmi_product="X670E Steel Legend",
            disks=(
                PveRescueDisk(
                    devpath="/dev/nvme0n1",
                    by_id_paths=("/dev/disk/by-id/nvme-WD_BLACK_SN850X_1000GB_12345",),
                    model="WD_BLACK SN850X 1000GB",
                    size_bytes=1000 * 1024**3,
                    fstypes=(),
                    has_partitions=False,
                ),
                PveRescueDisk(
                    devpath="/dev/sda",
                    by_id_paths=("/dev/disk/by-id/ata-WDC_WD101EFBX_VH13114M",),
                    model="WDC WD101EFBX",
                    size_bytes=10000 * 1024**3,
                    fstypes=("ext4",),
                    has_partitions=True,
                ),
            ),
            gpus=(
                PveRescueGpu(
                    pci_address="0000:01:00.0",
                    description="NVIDIA GeForce RTX 5070 Ti [10de:2c05]",
                    iommu_group=14,
                ),
                PveRescueGpu(
                    pci_address="0000:71:00.0",
                    description="AMD Raphael iGPU [1002:164e]",
                    iommu_group=22,
                ),
            ),
        )
        await handle_pve_rescue_report(
            report,
            notifier=notifier,
            config=core_config,
        )
        assert len(notifier.sent) == 1
        note = notifier.sent[0]
        assert note.destination == "channel:admin"
        assert note.kind == "pve_rescue_ready"
        content = note.message.content
        assert "ssh root@192.168.250.221" in content
        assert "aa:bb:cc:dd:ee:99" in content
        assert "/dev/disk/by-id/nvme-WD_BLACK_SN850X_1000GB_12345" in content
        assert "/dev/disk/by-id/ata-WDC_WD101EFBX_VH13114M" in content
        assert "ext4" in content
        assert "0000:71:00.0" in content
        assert "IOMMU 22" in content


class TestNodeLifecycleUseCases:
    async def test_sync_machines_from_yaml_add_update_retire_and_alerts(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        cfg1 = parse_machines_data(
            {
                "gpu_types": {"rtx4090": {"vendor": "nvidia", "vram_gb": 24}},
                "flavors": {
                    "4090-1": {
                        "gpus": {"rtx4090": 1},
                        "vcpus": 8,
                        "ram_gb": 32,
                        "disk_gb": 100,
                    }
                },
                "nodes": {
                    "gpu-01": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx4090": 1},
                    },
                    "gpu-02": {
                        "ip": "192.168.250.22",
                        "mac": "aa:bb:cc:dd:ee:02",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx4090": 1},
                    },
                },
            }
        )
        alerts = (AlertRuleFile("mlgate.rules.yml", "groups: []"),)
        res1 = await sync_machines_from_yaml(
            cfg1,
            alerts,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert set(res1.added) == {"gpu-01", "gpu-02"}
        assert res1.alerts_synced is True
        assert len(metrics.synced_alerts) == 1

        # Update gpu-01 pci_devices and remove/retire gpu-02
        cfg2 = parse_machines_data(
            {
                "gpu_types": {"rtx4090": {"vendor": "nvidia", "vram_gb": 24}},
                "flavors": {
                    "4090-1": {
                        "gpus": {"rtx4090": 1},
                        "vcpus": 8,
                        "ram_gb": 32,
                        "disk_gb": 100,
                    }
                },
                "nodes": {
                    "gpu-01": {
                        "ip": "192.168.250.21",
                        "mac": "aa:bb:cc:dd:ee:01",
                        "install_disk": "/dev/nvme0n1",
                        "gpus": {"rtx4090": 1},
                        "pci_devices": ["0000:01:00.0"],
                    },
                },
            }
        )
        res2 = await sync_machines_from_yaml(
            cfg2,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.updated == ("gpu-01",)
        assert res2.retiring == ("gpu-02",)
        assert registry.get_node("gpu-01").pci_devices == ("0000:01:00.0",)  # type: ignore[union-attr]
        assert registry.get_node("gpu-02").state == "retired"  # type: ignore[union-attr]

    async def test_onboard_node_passes_pci_filter_and_handles_failures(
        self,
        registry: Registry,
        provisioner: FakeNodeProvisioner,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_node(
            make_node(
                "gpu-01",
                state="pending_install",
                install_locked=False,
                gpus={"rtx4090": 2},
                pci_devices=("0000:01:00.0", "0000:02:00.0"),
                with_inventory=False,
            )
        )
        ok_res = await onboard_node(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ok_res.error is None
        assert ok_res.node.state == "active"
        assert ok_res.node.templates_rev == clock.now().isoformat()
        assert provisioner.calls[-1] == ("gpu-01", ("0000:01:00.0", "0000:02:00.0"))
        assert any(n.destination == "channel:activity" for n in notifier.sent)

        # Non-isolated IOMMU triggers failure alert to admin & alerts
        provisioner.inventories["gpu-01"] = NodeInventory(
            cpu_cores=32, ram_gb=128, gpus=(), iommu_isolated=False
        )
        notifier.sent.clear()
        fail_res = await onboard_node(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert fail_res.error is not None
        assert any(n.destination == "channel:alerts" for n in notifier.sent)

    async def test_retire_node_waits_for_vms_then_completes_and_maintenance(
        self,
        registry: Registry,
        metrics: FakeMetricsClient,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 1}))
        user = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        vm = registry.create_vm(
            name="alice-1",
            user_id=user.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.1",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu-0",),
            requested_duration_s=3600,
            queued_at=None,
            started_at=clock.now(),
            expires_at=clock.now() + timedelta(hours=1),
            created_at=clock.now(),
        )

        # Maintenance toggles and immediately syncs Prometheus targets
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gop"
        )
        targets_before = len(metrics.synced_targets)
        m_res = await maintenance_control(
            admin,
            "gpu-01",
            True,
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert m_res.maintenance is True
        assert len(metrics.synced_targets) == targets_before + 1

        # Retire while VM exists -> retiring, DM sent to alice
        notifier.sent.clear()
        ret1 = await retire_node(
            "gpu-01",
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ret1.completed is False
        assert ret1.waiting_for_destroy is True
        assert ret1.notified_users == ("alice",)
        assert any(n.destination == "dm:d-alice" for n in notifier.sent)

        # Once VM is destroyed, retire completes -> retired
        registry.update_vm(vm.id, state="destroyed", destroyed_at=clock.now())
        ret2 = await retire_node(
            "gpu-01",
            registry=registry,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ret2.completed is True
        assert ret2.node.state == "retired"

        with pytest.raises(NotFoundError):
            await retire_node(
                "missing-node",
                registry=registry,
                metrics=metrics,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

    async def test_rebuild_node_templates_rotates_vmids_releases_lock_and_handles_failures(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        smb: FakeSmbGateway,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        provisioner: FakeNodeProvisioner,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01", gpus={"rtx4090": 2}))
        registry.upsert_node(
            make_node("gpu-ret", state="retiring", gpus={"rtx4090": 2})
        )

        # Reject missing or non-active nodes
        with pytest.raises(NotFoundError):
            await rebuild_node_templates(
                "no-such-node",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        with pytest.raises(StateError):
            await rebuild_node_templates(
                "gpu-ret",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Verify state_lock is NOT held during slow provisioner.rebuild_templates
        lock = asyncio.Lock()
        lock_held_during_build: list[bool] = []
        provisioner.on_rebuild_hook = lambda _node: lock_held_during_build.append(
            lock.locked()
        )
        provisioner.rebuild_outcomes["gpu-01"] = TemplateRebuildOutcome(
            revision=clock.now().isoformat(),
            active_vmids={"default:nvidia": 9020, "desktop:nvidia": 9021},
            built_templates=(
                BuiltTemplateInfo(
                    9020, "tpl-debian-default-nvidia-20261216", "default", "nvidia"
                ),
                BuiltTemplateInfo(
                    9021, "tpl-debian-desktop-nvidia-20261216", "desktop", "nvidia"
                ),
            ),
        )
        provisioner.cleanup_outcomes["gpu-01"] = TemplateCleanupOutcome(
            removed_vmids=(9002,),
            retained_vmids=(9001,),
        )

        res = await rebuild_node_templates(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
            state_lock=lock,
        )
        assert res.error is None
        assert res.cleanup_error is None
        assert lock_held_during_build == [False]
        assert not lock.locked()
        assert res.active_vmids == {"default:nvidia": 9020, "desktop:nvidia": 9021}
        assert res.removed_vmids == (9002,)
        assert res.retained_vmids == (9001,)
        assert res.node.templates_rev == clock.now().isoformat()
        assert load_node_template_vmids(registry, "gpu-01") == {
            "default:nvidia": 9020,
            "desktop:nvidia": 9021,
        }
        assert provisioner.cleanup_calls == [
            ("gpu-01", {"default:nvidia": 9020, "desktop:nvidia": 9021})
        ]
        assert any(
            n.destination == "channel:admin" and n.kind == "templates_rebuilt"
            for n in notifier.sent
        )
        assert any(
            e.kind == "node_templates_rebuilt" and e.node == "gpu-01"
            for e in registry.list_events()
        )

        # Subsequent /request uses the newly rotated template VMID (9020)
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        registry.add_ssh_key(
            user_id=alice.id,
            key="ssh-ed25519 AAAAC3TestKey",
            comment="alice@host",
            fingerprint="SHA256:fp-alice",
            added_at=clock.now(),
        )
        await request_vm(
            Actor("d-alice", has_user_role=True, has_admin_role=False),
            "4090-1",
            "2h",
            "default",
            "box",
            registry=registry,
            hypervisor=hypervisor,
            smb=smb,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        create_call = next(c for c in hypervisor.calls if c[0] == "create_vm")
        assert create_call[2]["template_vmid"] == 9020

        # Cleanup failure is non-fatal: new templates remain active
        clock.advance(timedelta(days=7))
        notifier.sent.clear()
        provisioner.rebuild_outcomes["gpu-01"] = TemplateRebuildOutcome(
            revision=clock.now().isoformat(),
            active_vmids={"default:nvidia": 9022, "desktop:nvidia": 9023},
            built_templates=(
                BuiltTemplateInfo(
                    9022, "tpl-debian-default-nvidia-20261223", "default", "nvidia"
                ),
            ),
        )
        provisioner.fail_cleanup_nodes.add("gpu-01")
        res_gc_err = await rebuild_node_templates(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_gc_err.error is None
        assert res_gc_err.cleanup_error is not None
        assert load_node_template_vmids(registry, "gpu-01") == {
            "default:nvidia": 9022,
            "desktop:nvidia": 9023,
        }

        # Build failure preserves existing active VMIDs & alerts admin + alerts
        provisioner.fail_cleanup_nodes.discard("gpu-01")
        provisioner.fail_rebuild_nodes.add("gpu-01")
        notifier.sent.clear()
        prev_rev = registry.get_node("gpu-01").templates_rev  # type: ignore[union-attr]
        clock.advance(timedelta(days=7))
        res_fail = await rebuild_node_templates(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_fail.error is not None
        assert registry.get_node("gpu-01").templates_rev == prev_rev  # type: ignore[union-attr]
        assert load_node_template_vmids(registry, "gpu-01") == {
            "default:nvidia": 9022,
            "desktop:nvidia": 9023,
        }
        assert {
            n.destination for n in notifier.sent if n.kind == "templates_rebuild_failed"
        } == {"channel:admin", "channel:alerts"}

        # Node transitions to retiring mid-build -> commit aborted safely
        provisioner.fail_rebuild_nodes.discard("gpu-01")
        provisioner.on_rebuild_hook = lambda _n: registry.update_node_state(
            "gpu-01", "retiring"
        )
        res_mid_retire = await rebuild_node_templates(
            "gpu-01",
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_mid_retire.error is not None
        assert load_node_template_vmids(registry, "gpu-01") == {
            "default:nvidia": 9022,
            "desktop:nvidia": 9023,
        }

    async def test_wipe_node_extra_pool_guards_and_executes(
        self,
        registry: Registry,
        provisioner: FakeNodeProvisioner,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01", state="active"))
        registry.upsert_node(
            make_node(
                "gpu-02",
                ip="192.168.250.22",
                mac="aa:bb:cc:dd:ee:02",
                state="onboarding",
                with_inventory=False,
            )
        )
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gop"
        )
        non_admin = Actor(
            "d-user", has_user_role=True, has_admin_role=False, username="alice"
        )

        # Non-admin denied
        with pytest.raises(PermissionDeniedError):
            await wipe_node_extra_pool(
                non_admin,
                "gpu-02",
                "fast",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Active node rejected to protect live workloads
        with pytest.raises(StateError, match="active"):
            await wipe_node_extra_pool(
                admin,
                "gpu-01",
                "fast",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Unconfigured extra pool rejected (gpu-02 has no extra_pools in sample_machines_config)
        with pytest.raises(NotFoundError):
            await wipe_node_extra_pool(
                admin,
                "gpu-02",
                "fast",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Put gpu-01 in onboarding, but with a live VM -> rejected
        registry.update_node_state("gpu-01", "onboarding")
        alice = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        vm = registry.create_vm(
            name="alice-1",
            user_id=alice.id,
            node="gpu-01",
            vmid=100,
            ip="192.168.249.1",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=3600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )
        with pytest.raises(StateError, match="VM"):
            await wipe_node_extra_pool(
                admin,
                "gpu-01",
                "fast",
                registry=registry,
                provisioner=provisioner,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Once VM is destroyed, wiping fast succeeds, records event, notifies #admin
        registry.update_vm(vm.id, state="destroyed", destroyed_at=clock.now())
        provisioner.wipe_results[("gpu-01", "fast")] = "/dev/nvme1n1"
        notifier.sent.clear()
        res = await wipe_node_extra_pool(
            admin,
            "gpu-01",
            "fast",
            registry=registry,
            provisioner=provisioner,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.node.name == "gpu-01"
        assert res.pool == "fast"
        assert res.device == "/dev/nvme1n1"
        assert res.resolved_device == "/dev/nvme1n1"
        assert provisioner.wipe_calls == [("gpu-01", "fast")]
        assert any(
            e.kind == "node_extra_pool_wiped" and e.node == "gpu-01"
            for e in registry.list_events()
        )
        assert any(
            n.destination == "channel:admin"
            and n.kind == "node_extra_pool_wiped"
            and "/dev/nvme1n1" in n.message.content
            for n in notifier.sent
        )

    @pytest.mark.parametrize(
        "bad_state",
        ["pending_install", "installing", "onboarding", "retired"],
    )
    async def test_reboot_node_rejects_non_rebootable_states(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
        bad_state: str,
    ):
        admin = Actor(
            discord_id="99", has_user_role=True, has_admin_role=True, username="boss"
        )
        registry.upsert_node(make_node(name="gpu-01", state=bad_state))  # type: ignore[arg-type]

        with pytest.raises(StateError, match="再起動できません"):
            await reboot_node(
                admin,
                "gpu-01",
                registry=registry,
                hypervisor=hypervisor,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert [c for c in hypervisor.calls if c[0] == "reboot_node"] == []

    async def test_reboot_node_permission_not_found_and_hypervisor_failure(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_node(make_node(name="gpu-01", state="active"))

        # Non-admin (ml-user only) and no-role actors are rejected
        for actor in (
            Actor(discord_id="10", has_user_role=True, has_admin_role=False),
            Actor(discord_id="11", has_user_role=False, has_admin_role=False),
        ):
            with pytest.raises(PermissionDeniedError):
                await reboot_node(
                    actor,
                    "gpu-01",
                    registry=registry,
                    hypervisor=hypervisor,
                    notifier=notifier,
                    clock=clock,
                    config=core_config,
                )

        # Pending-deletion admin is also rejected
        pending_admin = registry.create_user(
            discord_id="98",
            username="oldadmin",
            uid=20098,
            ts_email="oldadmin@example.com",
            is_admin=True,
            created_at=clock.now(),
        )
        registry.schedule_user_deletion(
            pending_admin.id, clock.now() + timedelta(days=7)
        )
        with pytest.raises(PermissionDeniedError):
            await reboot_node(
                Actor(discord_id="98", has_user_role=True, has_admin_role=True),
                "gpu-01",
                registry=registry,
                hypervisor=hypervisor,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        admin = Actor(
            discord_id="99", has_user_role=True, has_admin_role=True, username="boss"
        )

        # Unknown node raises NotFoundError
        with pytest.raises(NotFoundError):
            await reboot_node(
                admin,
                "no-such-node",
                registry=registry,
                hypervisor=hypervisor,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Hypervisor failure propagates without recording event or notifications
        hypervisor.fail_methods.add(("reboot_node", "gpu-01"))
        with pytest.raises(RuntimeError, match="Simulated reboot_node failure"):
            await reboot_node(
                admin,
                "gpu-01",
                registry=registry,
                hypervisor=hypervisor,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert notifier.sent == []
        assert not any(
            e.kind == "node_reboot_requested" for e in registry.list_events()
        )

    async def test_reboot_node_preserves_running_vms_notifies_owners_and_supports_maintenance_and_retiring(
        self,
        registry: Registry,
        hypervisor: FakeHypervisor,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_node(make_node(name="gpu-01", state="active"))
        registry.upsert_node(make_node(name="gpu-02", state="retiring"))
        admin = Actor(
            discord_id="99", has_user_role=True, has_admin_role=True, username="boss"
        )
        alice = registry.create_user(
            discord_id="101",
            username="alice",
            uid=20001,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        bob = registry.create_user(
            discord_id="102",
            username="bob",
            uid=20002,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=clock.now(),
        )
        expires = clock.now() + timedelta(hours=6)
        vm1 = registry.create_vm(
            name="alice-1",
            user_id=alice.id,
            node="gpu-01",
            vmid=101,
            ip="192.168.251.1",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu0",),
            requested_duration_s=21600,
            queued_at=None,
            started_at=clock.now(),
            expires_at=expires,
            created_at=clock.now(),
        )
        vm2 = registry.create_vm(
            name="alice-2",
            user_id=alice.id,
            node="gpu-01",
            vmid=102,
            ip="192.168.251.2",
            flavor="4090-1",
            image="default",
            state="running",
            assigned_gpus=("gpu1",),
            requested_duration_s=21600,
            queued_at=None,
            started_at=clock.now(),
            expires_at=expires,
            created_at=clock.now(),
        )
        # Stopped VM owned by bob should NOT trigger DM or appear in running_vms
        registry.create_vm(
            name="bob-1",
            user_id=bob.id,
            node="gpu-01",
            vmid=103,
            ip="192.168.251.3",
            flavor="4090-1",
            image="default",
            state="stopped",
            assigned_gpus=None,
            requested_duration_s=21600,
            queued_at=None,
            started_at=None,
            expires_at=None,
            created_at=clock.now(),
        )

        res = await reboot_node(
            admin,
            "gpu-01",
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res.node.name == "gpu-01"
        assert res.running_vms == ("alice-1", "alice-2")
        assert res.notified_users == ("alice",)
        assert [c for c in hypervisor.calls if c[0] == "reboot_node"] == [
            ("reboot_node", "gpu-01", {})
        ]

        # Running VMs stay running with GPUs & expires_at intact for 1m auto-restart
        after_vm1 = registry.get_vm_by_id(vm1.id)
        after_vm2 = registry.get_vm_by_id(vm2.id)
        assert after_vm1 is not None and after_vm1.state == "running"
        assert after_vm1.assigned_gpus == ("gpu0",)
        assert after_vm1.expires_at == expires
        assert after_vm2 is not None and after_vm2.state == "running"

        # Single deduplicated DM to alice listing both running VMs; no DM to bob
        dms = [n for n in notifier.sent if n.kind == "node_rebooting"]
        assert len(dms) == 1
        assert dms[0].destination == "dm:101"
        assert "alice-1" in dms[0].message.content
        assert "alice-2" in dms[0].message.content
        assert any(
            n.destination == "channel:activity"
            and n.kind == "node_reboot_requested"
            and "gpu-01" in n.message.content
            for n in notifier.sent
        )
        assert any(
            n.destination == "channel:admin"
            and n.kind == "node_reboot_requested"
            and "gpu-01" in n.message.content
            for n in notifier.sent
        )
        assert any(
            e.kind == "node_reboot_requested"
            and e.node == "gpu-01"
            and e.payload
            == {"running_vms": ["alice-1", "alice-2"], "maintenance": False}
            for e in registry.list_events()
        )

        # Maintenance-mode node also allowed and mentions maintenance deferral in DM
        registry.set_node_maintenance("gpu-01", True)
        notifier.sent.clear()
        res_mnt = await reboot_node(
            admin,
            "gpu-01",
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_mnt.node.maintenance is True
        mnt_dm = next(n for n in notifier.sent if n.kind == "node_rebooting")
        assert "メンテナンス" in mnt_dm.message.content

        # Retiring node with 0 running VMs succeeds without sending any DM
        notifier.sent.clear()
        res_ret = await reboot_node(
            admin,
            "gpu-02",
            registry=registry,
            hypervisor=hypervisor,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_ret.node.name == "gpu-02"
        assert res_ret.running_vms == ()
        assert res_ret.notified_users == ()
        assert not any(n.kind == "node_rebooting" for n in notifier.sent)
