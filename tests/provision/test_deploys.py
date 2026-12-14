"""Unit tests for pyinfra deploy modules and orchestration without live SSH."""

from __future__ import annotations

import json

import pytest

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
