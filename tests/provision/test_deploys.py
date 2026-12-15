"""Unit tests for pyinfra deploy modules and orchestration without live SSH."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

import provision.deploys as deploys_init
from mlgate_core.types import StorageConfigDef, StorageHomeDef, StorageVolumeDef
from provision.deploys import (
    ALL_DEPLOY_MODULES,
    MachineProvisionSpec,
    base as base_deploy,
    build_pyinfra_state,
    deploy_machine_modules,
    docker as docker_deploy,
    gpu_amd as amd_deploy,
    gpu_nvidia as nvidia_deploy,
    mlgate as mlgate_deploy,
    monitoring as monitoring_deploy,
    register_module_deploy,
    remote_desktop as rdp_deploy,
    resolve_modules_for_spec,
    storage as storage_deploy,
    tailscale as tailscale_deploy,
)


def _sample_spec(
    *,
    name: str = "t-ml-1",
    ip: str = "192.168.250.21",
    gpu: str = "nvidia",
    gpus: int = 2,
    tags: tuple[str, ...] = (),
    display: str = "nvidia",
    nas_export: str | None = "192.168.250.11:/srv/nfs/ml",
) -> MachineProvisionSpec:
    return MachineProvisionSpec(
        name=name,
        ip=ip,
        gpu=gpu,
        gpus=gpus,
        tags=tags,
        display=display,
        base_packages=("curl", "git", "jq"),
        nas_export=nas_export,
        ssh_public_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyForUnitTestsOnly mlgate-test",
        admins=("alice",),
        config_payload={
            "notify_expiring_before_s": 3600,
            "kill_term_grace_s": 10,
            "gpu": gpu,
            "remote_desktop": "remote-desktop" in tags,
        },
    )


class TestDeployPureHelpers:
    def test_base_helpers(self):
        assert base_deploy.deduplicate_packages(["git", "curl", "git", " ", "jq"]) == [
            "git",
            "curl",
            "jq",
        ]
        unattended = base_deploy.render_unattended_upgrades_config()
        assert '"nvidia-"' in unattended
        assert "Storage=persistent" in base_deploy.render_journald_persistent_config()

    def test_gpu_nvidia_package_selection_and_branch_validation(self):
        assert nvidia_deploy.select_nvidia_packages(branch="580") == [
            "nvidia-driver-pinning-580",
            "nvidia-driver-cuda",
            "nvidia-kernel-open-dkms",
        ]
        assert nvidia_deploy.select_nvidia_packages(
            branch="580", remote_desktop=True, display="nvidia"
        ) == [
            "nvidia-driver-pinning-580",
            "nvidia-driver",
        ]
        assert nvidia_deploy.select_nvidia_packages(
            branch="580", remote_desktop=True, display="igpu"
        ) == [
            "nvidia-driver-pinning-580",
            "nvidia-driver-cuda",
            "nvidia-kernel-open-dkms",
        ]
        with pytest.raises(ValueError, match="branch"):
            nvidia_deploy.nvidia_pinning_package("invalid")

    def test_gpu_amd_helpers(self):
        assert amd_deploy.select_amd_packages() == ["rocm-smi", "amd-smi"]
        repo = amd_deploy.render_rocm_sources_list(rocm_version="6.3.2")
        assert "repo.radeon.com/rocm/apt/6.3.2" in repo

    def test_docker_helpers(self):
        assert "nvidia-container-toolkit" in docker_deploy.select_docker_packages(
            gpu="nvidia"
        )
        assert "nvidia-container-toolkit" not in docker_deploy.select_docker_packages(
            gpu="amd"
        )
        daemon_json = json.loads(
            docker_deploy.render_docker_daemon_json(data_root="/var/lib/docker")
        )
        assert daemon_json == {"data-root": "/var/lib/docker"}

    def test_mlgate_helpers(self):
        state = json.loads(mlgate_deploy.initial_state_json())
        assert state["version"] == 1
        assert state["holder"] is None
        assert state["maintenance"] is False

        line = mlgate_deploy.build_forced_command_line("ssh-ed25519 AAAA test@host")
        assert line.startswith(
            'command="/usr/local/sbin/mlgate-ssh-dispatch",no-port-forwarding'
        )
        assert "ssh-ed25519 AAAA test@host" in line

        with pytest.raises(ValueError, match="single"):
            mlgate_deploy.build_forced_command_line("line1\nline2")

        assert "agent.cli" in mlgate_deploy.render_mlgate_wrapper()
        assert "agent.keys" in mlgate_deploy.render_mlgate_keys_wrapper()
        assert "SSH_ORIGINAL_COMMAND" in mlgate_deploy.render_ssh_dispatch_wrapper()

    def test_monitoring_and_tailscale_helpers(self):
        defaults = monitoring_deploy.render_node_exporter_defaults()
        assert (
            "--collector.textfile.directory=/var/lib/prometheus/node-exporter"
            in defaults
        )

        url = tailscale_deploy.parse_tailscale_login_url(
            "To authenticate, visit:\n\n\thttps://login.tailscale.com/a/0123456789abcdef\n"
        )
        assert url == "https://login.tailscale.com/a/0123456789abcdef"
        assert tailscale_deploy.parse_tailscale_login_url("Success.") is None

    def test_remote_desktop_edid_and_gl_helpers(self):
        edid = rdp_deploy.generate_1080p_edid()
        assert len(edid) == 128
        assert edid[:8] == b"\x00\xff\xff\xff\xff\xff\xff\x00"
        assert sum(edid) % 256 == 0
        assert rdp_deploy.select_32bit_gl_package("nvidia") == "nvidia-driver-libs:i386"
        assert rdp_deploy.select_32bit_gl_package("igpu") == "libgl1-mesa-dri:i386"
        assert "steam/question select I AGREE" in rdp_deploy.steam_debconf_preseed()

    def test_storage_helpers(self):
        empty_payload = json.loads(storage_deploy.render_storage_json(()))
        assert empty_payload == {"volumes": []}

        nas_only = json.loads(
            storage_deploy.render_storage_json((), include_nas_links=True)
        )
        assert nas_only == {
            "volumes": [
                {
                    "name": "nas",
                    "target": "/nas/users/{user}",
                    "managed_local": False,
                },
                {
                    "name": "datasets",
                    "target": "/nas/datasets",
                    "managed_local": False,
                },
            ]
        }

        vols = (
            StorageVolumeDef(
                name="archive", device="/dev/sdb", mountpoint="/mnt/archive/"
            ),
            StorageVolumeDef(
                name="scratch",
                device="/dev/nvme1n1",
                mountpoint="/data/scratch",
                fstype="xfs",
            ),
        )
        populated = json.loads(storage_deploy.render_storage_json(vols))
        assert populated == {
            "volumes": [
                {
                    "name": "archive",
                    "target": "/mnt/archive/users/{user}",
                    "managed_local": True,
                },
                {
                    "name": "scratch",
                    "target": "/data/scratch/users/{user}",
                    "managed_local": True,
                },
            ]
        }

        unified = json.loads(
            storage_deploy.render_storage_json(
                vols, include_nas_links=True, nas_mount_point="/nas/"
            )
        )
        assert unified == {
            "volumes": [
                {
                    "name": "nas",
                    "target": "/nas/users/{user}",
                    "managed_local": False,
                },
                {
                    "name": "datasets",
                    "target": "/nas/datasets",
                    "managed_local": False,
                },
                {
                    "name": "archive",
                    "target": "/mnt/archive/users/{user}",
                    "managed_local": True,
                },
                {
                    "name": "scratch",
                    "target": "/data/scratch/users/{user}",
                    "managed_local": True,
                },
            ]
        }

        for invalid_nas in (
            "",
            "/",
            "//",
            "//nas",
            "nas",
            "/nas/../etc",
            "/nas/.",
            "/nas\x00",
            "/nas/{user}",
            "/nas/}",
        ):
            with pytest.raises(ValueError, match="nas_mount_point"):
                storage_deploy.render_storage_json(
                    (), include_nas_links=True, nas_mount_point=invalid_nas
                )

        assert (
            storage_deploy.render_fstab_entry("1234-abcd", "/mnt/archive", "ext4")
            == "UUID=1234-abcd /mnt/archive ext4 defaults,nofail 0 2"
        )
        with pytest.raises(ValueError, match="fstype"):
            storage_deploy.render_fstab_entry("1234-abcd", "/mnt/archive", "ntfs")

        assert storage_deploy.select_storage_packages(None) == []
        assert storage_deploy.select_storage_packages(
            StorageConfigDef(
                home=StorageHomeDef(device="/dev/sdb", fstype="ext4"),
                volumes=vols,
            )
        ) == ["xfsprogs"]
        assert storage_deploy.select_storage_packages(
            StorageConfigDef(
                home=StorageHomeDef(device="/dev/sdb", fstype="btrfs"),
                volumes=vols,
            )
        ) == ["btrfs-progs", "xfsprogs"]

        home_script = storage_deploy.render_device_provision_script(
            device="/dev/sdb",
            mountpoint="/home",
            fstype="ext4",
            is_home=True,
            admin_user="gop",
        )
        assert "readlink -f" in home_script
        assert "findmnt -n -o SOURCE /" in home_script
        assert "findmnt -n -o SOURCE /boot" in home_script
        assert "findmnt -n -o SOURCE /boot/efi" in home_script
        assert "swapon --show=NAME --noheadings" in home_script
        assert "lsblk -nrpo NAME" in home_script
        assert "lsblk -nsrpo NAME" in home_script
        assert "Refusing to format or mount protected OS device" in home_script
        assert "blkid -o value -s TYPE" in home_script
        assert "mkfs.ext4 -F" in home_script
        assert "Filesystem mismatch" in home_script
        assert "findmnt -n -o UUID /home" in home_script
        assert "refusing to stack mounts" in home_script
        assert "/run/mlgate-home-stage" in home_script
        assert "cp -a --update=none /home/." in home_script
        assert 'test -s "/home/${ADMIN_USER}/.ssh/authorized_keys"' in home_script

        vol_script = storage_deploy.render_device_provision_script(
            device="/dev/sdc",
            mountpoint="/mnt/archive",
            fstype="xfs",
            is_home=False,
        )
        assert "mkfs.xfs -f" in vol_script
        assert 'mountpoint -q "$TARGET_MOUNTPOINT"' in vol_script
        assert 'mkdir -p "${TARGET_MOUNTPOINT}/users"' in vol_script
        assert "/run/mlgate-home-stage" not in vol_script

        for script in (home_script, vol_script):
            check = subprocess.run(
                ["/bin/sh", "-n"],
                input=script,
                text=True,
                capture_output=True,
                check=False,
            )
            assert check.returncode == 0, check.stderr

        with pytest.raises(ValueError, match="/dev/"):
            storage_deploy.render_device_provision_script(
                device="/tmp/loop",
                mountpoint="/mnt/archive",
                fstype="ext4",
                is_home=False,
            )


class TestDeployOrchestration:
    def test_resolve_modules_for_variants(self):
        assert resolve_modules_for_spec(_sample_spec(gpu="nvidia", tags=())) == [
            "base",
            "gpu_nvidia",
            "docker",
            "mlgate",
            "nas",
            "monitoring",
            "tailscale",
        ]
        assert resolve_modules_for_spec(
            _sample_spec(gpu="nvidia", tags=("remote-desktop",))
        ) == [
            "base",
            "gpu_nvidia",
            "docker",
            "mlgate",
            "nas",
            "monitoring",
            "tailscale",
            "remote_desktop",
        ]
        assert resolve_modules_for_spec(_sample_spec(gpu="amd", nas_export=None)) == [
            "base",
            "gpu_amd",
            "docker",
            "mlgate",
            "monitoring",
            "tailscale",
        ]

        storage_cfg = StorageConfigDef(
            home=StorageHomeDef(device="/dev/sdb", fstype="ext4"),
            volumes=(
                StorageVolumeDef(
                    name="archive", device="/dev/sdc", mountpoint="/mnt/archive"
                ),
            ),
        )
        spec_with_storage = MachineProvisionSpec(
            name="t-ml-2",
            ip="192.168.250.22",
            gpu="nvidia",
            gpus=1,
            nas_export="192.168.250.11:/srv/nas",
            storage=storage_cfg,
            storage_volumes=storage_cfg.volumes,
        )
        assert resolve_modules_for_spec(spec_with_storage) == [
            "base",
            "storage",
            "gpu_nvidia",
            "docker",
            "mlgate",
            "nas",
            "monitoring",
            "tailscale",
        ]

    def test_register_module_deploy_forwards_storage_and_mlgate_volumes(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        storage_cfg = StorageConfigDef(
            volumes=(
                StorageVolumeDef(
                    name="archive", device="/dev/sdb", mountpoint="/mnt/archive"
                ),
            )
        )
        captured: list[tuple[object, dict[str, object]]] = []

        def _fake_add_deploy(
            state: object, deploy_fn: object, *args: object, **kwargs: object
        ) -> None:
            captured.append((deploy_fn, dict(kwargs)))

        monkeypatch.setattr(deploys_init, "add_deploy", _fake_add_deploy)

        spec_no_nas = MachineProvisionSpec(
            name="t-ml-2",
            ip="192.168.250.22",
            admin_user="ops",
            ssh_public_key="ssh-ed25519 AAAA mlgate",
            admins=("ops",),
            config_payload={"gpu": "nvidia"},
            storage=storage_cfg,
            storage_volumes=storage_cfg.volumes,
        )
        state = build_pyinfra_state(spec_no_nas)
        register_module_deploy(state, "storage", spec_no_nas)
        register_module_deploy(state, "mlgate", spec_no_nas)

        assert captured == [
            (
                deploys_init.deploy_storage,
                {
                    "storage": storage_cfg,
                    "admin_user": "ops",
                    "include_nas_links": False,
                },
            ),
            (
                deploys_init.deploy_mlgate,
                {
                    "ssh_public_key": "ssh-ed25519 AAAA mlgate",
                    "admins": ("ops",),
                    "config_payload": {"gpu": "nvidia"},
                    "storage_volumes": storage_cfg.volumes,
                    "include_nas_links": False,
                },
            ),
        ]

        captured.clear()
        spec_with_nas = MachineProvisionSpec(
            name="t-ml-2",
            ip="192.168.250.22",
            admin_user="ops",
            nas_export="192.168.250.11:/srv/nas",
            ssh_public_key="ssh-ed25519 AAAA mlgate",
            admins=("ops",),
            config_payload={"gpu": "nvidia"},
            storage=storage_cfg,
            storage_volumes=storage_cfg.volumes,
        )
        state_nas = build_pyinfra_state(spec_with_nas)
        register_module_deploy(state_nas, "storage", spec_with_nas)
        register_module_deploy(state_nas, "mlgate", spec_with_nas)

        assert captured == [
            (
                deploys_init.deploy_storage,
                {
                    "storage": storage_cfg,
                    "admin_user": "ops",
                    "include_nas_links": True,
                },
            ),
            (
                deploys_init.deploy_mlgate,
                {
                    "ssh_public_key": "ssh-ed25519 AAAA mlgate",
                    "admins": ("ops",),
                    "config_payload": {"gpu": "nvidia"},
                    "storage_volumes": storage_cfg.volumes,
                    "include_nas_links": True,
                },
            ),
        ]

    def test_deploy_mlgate_writes_storage_json_only_when_storage_volumes_provided(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        written_dests: list[tuple[str, str]] = []

        def _fake_put(*, src: object, dest: str, **kwargs: object) -> None:
            body = src.getvalue() if isinstance(src, io.StringIO) else ""
            written_dests.append((dest, body))

        monkeypatch.setattr(mlgate_deploy.files, "put", _fake_put)
        monkeypatch.setattr(mlgate_deploy.files, "directory", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.files, "sync", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.server, "group", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.server, "user", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.server, "shell", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.systemd, "daemon_reload", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.systemd, "service", lambda **kw: None)

        state = build_pyinfra_state(_sample_spec())
        for host in state.inventory:
            state.activate_host(host)

        deploys_init.add_deploy(
            state,
            mlgate_deploy.deploy_mlgate,
            storage_volumes=None,
        )
        assert not any(dest == "/etc/mlgate/storage.json" for dest, _ in written_dests)

        written_dests.clear()
        deploys_init.add_deploy(
            state,
            mlgate_deploy.deploy_mlgate,
            storage_volumes=None,
            include_nas_links=True,
        )
        assert not any(dest == "/etc/mlgate/storage.json" for dest, _ in written_dests)

        written_dests.clear()
        deploys_init.add_deploy(
            state,
            mlgate_deploy.deploy_mlgate,
            storage_volumes=(),
        )
        matching = [
            body for dest, body in written_dests if dest == "/etc/mlgate/storage.json"
        ]
        assert len(matching) == 1
        assert json.loads(matching[0]) == {"volumes": []}

        written_dests.clear()
        deploys_init.add_deploy(
            state,
            mlgate_deploy.deploy_mlgate,
            storage_volumes=(),
            include_nas_links=True,
        )
        matching_nas = [
            body for dest, body in written_dests if dest == "/etc/mlgate/storage.json"
        ]
        assert len(matching_nas) == 1
        assert json.loads(matching_nas[0]) == {
            "volumes": [
                {
                    "name": "nas",
                    "target": "/nas/users/{user}",
                    "managed_local": False,
                },
                {
                    "name": "datasets",
                    "target": "/nas/datasets",
                    "managed_local": False,
                },
            ]
        }

    def test_deploy_mlgate_pins_mlusers_gid(self, monkeypatch: pytest.MonkeyPatch):
        assert mlgate_deploy.MLUSERS_GID == 19999
        group_calls: list[dict[str, object]] = []

        monkeypatch.setattr(
            mlgate_deploy.server,
            "group",
            lambda **kw: group_calls.append(dict(kw)),
        )
        monkeypatch.setattr(mlgate_deploy.server, "user", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.server, "shell", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.files, "directory", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.files, "put", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.files, "sync", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.systemd, "daemon_reload", lambda **kw: None)
        monkeypatch.setattr(mlgate_deploy.systemd, "service", lambda **kw: None)

        state = build_pyinfra_state(_sample_spec())
        for host in state.inventory:
            state.activate_host(host)

        deploys_init.add_deploy(state, mlgate_deploy.deploy_mlgate)
        assert group_calls == [{"group": "mlusers", "gid": 19999, "present": True}]

    def test_deploy_storage_writes_storage_json_even_when_storage_is_none(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        written_dests: list[tuple[str, str]] = []

        def _fake_put(*, src: object, dest: str, **kwargs: object) -> None:
            body = src.getvalue() if isinstance(src, io.StringIO) else ""
            written_dests.append((dest, body))

        monkeypatch.setattr(storage_deploy.files, "put", _fake_put)
        monkeypatch.setattr(storage_deploy.files, "directory", lambda **kw: None)

        state = build_pyinfra_state(_sample_spec())
        for host in state.inventory:
            state.activate_host(host)

        deploys_init.add_deploy(
            state,
            storage_deploy.deploy_storage,
            storage=None,
            include_nas_links=True,
            nas_mount_point="/nas/",
        )
        matching = [
            body for dest, body in written_dests if dest == "/etc/mlgate/storage.json"
        ]
        assert len(matching) == 1
        assert json.loads(matching[0]) == {
            "volumes": [
                {
                    "name": "nas",
                    "target": "/nas/users/{user}",
                    "managed_local": False,
                },
                {
                    "name": "datasets",
                    "target": "/nas/datasets",
                    "managed_local": False,
                },
            ]
        }

    def test_deploy_storage_registers_ops_with_home_and_xfs_volume(self):
        def fake_get_fact(fact_cls: object, *args: object, **kwargs: object) -> object:
            name = getattr(fact_cls, "__name__", str(fact_cls))
            if name in {"DebPackages", "FileDict"}:
                return {}
            if name in {"FindFiles", "FindDirectories", "FindLinks"}:
                return []
            if name == "Os":
                return "Linux"
            return None

        storage_cfg = StorageConfigDef(
            home=StorageHomeDef(device="/dev/sdb", fstype="ext4"),
            volumes=(
                StorageVolumeDef(
                    name="archive",
                    device="/dev/sdc",
                    mountpoint="/mnt/archive",
                    fstype="xfs",
                ),
            ),
        )
        spec = MachineProvisionSpec(
            name="t-ml-2",
            ip="192.168.250.22",
            storage=storage_cfg,
            storage_volumes=storage_cfg.volumes,
        )
        state = build_pyinfra_state(spec)
        for host in state.inventory:
            state.activate_host(host)
            host.get_fact = fake_get_fact  # type: ignore[method-assign]
        register_module_deploy(state, "storage", spec)
        assert len(state.get_op_order()) >= 4

    def test_skip_hardware_gpu_omits_gpu_and_remote_desktop_and_uses_docker_gpu_none(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        nv_spec = MachineProvisionSpec(
            name="t-ml-1",
            ip="192.168.250.21",
            gpu="nvidia",
            gpus=1,
            tags=("remote-desktop",),
            nas_export="192.168.250.11:/srv/nfs/ml",
            skip_hardware_gpu=True,
        )
        assert resolve_modules_for_spec(nv_spec) == [
            "base",
            "docker",
            "mlgate",
            "nas",
            "monitoring",
            "tailscale",
        ]

        amd_spec = MachineProvisionSpec(
            name="t-ml-3",
            ip="192.168.250.23",
            gpu="amd",
            gpus=1,
            tags=("remote-desktop",),
            skip_hardware_gpu=True,
        )
        assert resolve_modules_for_spec(amd_spec) == [
            "base",
            "docker",
            "mlgate",
            "monitoring",
            "tailscale",
        ]

        captured_calls: list[tuple[object, dict[str, object]]] = []

        def _fake_add_deploy(
            state: object, deploy_fn: object, *args: object, **kwargs: object
        ) -> None:
            captured_calls.append((deploy_fn, dict(kwargs)))

        monkeypatch.setattr(deploys_init, "add_deploy", _fake_add_deploy)
        state = build_pyinfra_state(nv_spec)
        register_module_deploy(state, "docker", nv_spec)
        assert captured_calls == [
            (
                deploys_init.deploy_docker,
                {"gpu": "none", "data_root": nv_spec.docker_data_root},
            )
        ]

    def test_build_pyinfra_state_known_hosts_handling(self, tmp_path: Path):
        kh_path = tmp_path / "known_hosts"
        spec_with_kh = MachineProvisionSpec(
            name="t-ml-1",
            ip="192.168.250.21",
            known_hosts_path=kh_path,
        )
        state_with_kh = build_pyinfra_state(spec_with_kh)
        host_data_with_kh = next(iter(state_with_kh.inventory)).data
        assert getattr(host_data_with_kh, "ssh_known_hosts_file") == str(kh_path)

        spec_without_kh = MachineProvisionSpec(
            name="t-ml-1",
            ip="192.168.250.21",
        )
        state_without_kh = build_pyinfra_state(spec_without_kh)
        host_data_without_kh = next(iter(state_without_kh.inventory)).data
        assert (
            getattr(host_data_without_kh, "ssh_strict_host_key_checking")
            == "accept-new"
        )

    def test_dry_run_and_validation(self):
        spec = _sample_spec(tags=("remote-desktop",))
        result = deploy_machine_modules(spec, dry_run=True)
        assert result["succeeded"] is True
        assert result["dry_run"] is True
        assert result["modules"] == resolve_modules_for_spec(spec)

        with pytest.raises(ValueError, match="Unknown deploy module"):
            deploy_machine_modules(spec, modules=["nonexistent"], dry_run=True)

        with pytest.raises(ValueError, match="nas_export"):
            deploy_machine_modules(
                _sample_spec(nas_export=None), modules=["nas"], dry_run=True
            )

    @pytest.mark.parametrize("module_name", ALL_DEPLOY_MODULES)
    def test_register_module_deploy_records_pyinfra_ops_without_ssh(
        self, module_name: str
    ):
        def fake_get_fact(fact_cls: object, *args: object, **kwargs: object) -> object:
            name = getattr(fact_cls, "__name__", str(fact_cls))
            if name in {
                "DebPackages",
                "Users",
                "SystemdStatus",
                "SystemdEnabled",
                "FileDict",
            }:
                return {}
            if name in {
                "Groups",
                "FindFiles",
                "FindDirectories",
                "FindLinks",
                "FindInFile",
                "AptPackageProvides",
            }:
                return []
            if name == "Hostname":
                return "old-host"
            if name == "Os":
                return "Linux"
            if name == "Which":
                cmd = kwargs.get("command", "cmd")
                return f"/usr/sbin/{cmd}"
            return None

        gpu = "amd" if module_name == "gpu_amd" else "nvidia"
        spec = _sample_spec(gpu=gpu, tags=("remote-desktop",))
        state = build_pyinfra_state(spec)
        for host in state.inventory:
            state.activate_host(host)
            host.get_fact = fake_get_fact  # type: ignore[method-assign]
        register_module_deploy(state, module_name, spec)
        op_order = state.get_op_order()
        assert len(op_order) >= 1
