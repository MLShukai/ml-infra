"""Orchestration entrypoint and module selection helpers for pyinfra deploys."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from pyinfra.api.config import Config
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.deploy import add_deploy
from pyinfra.api.inventory import Inventory
from pyinfra.api.operations import run_ops
from pyinfra.api.state import State

from mlgate_core.types import StorageConfigDef, StorageVolumeDef

from .base import DEFAULT_TIMEZONE, deploy_base
from .docker import DEFAULT_DOCKER_DATA_ROOT, deploy_docker
from .gpu_amd import DEFAULT_ROCM_VERSION, deploy_gpu_amd
from .gpu_nvidia import DEFAULT_NVIDIA_DRIVER_BRANCH, deploy_gpu_nvidia
from .mlgate import deploy_mlgate
from .monitoring import DEFAULT_TEXTFILE_DIR, deploy_monitoring
from .nas import deploy_nas
from .remote_desktop import deploy_remote_desktop
from .storage import deploy_storage
from .tailscale import deploy_tailscale

ALL_DEPLOY_MODULES: tuple[str, ...] = (
    "base",
    "storage",
    "gpu_nvidia",
    "gpu_amd",
    "docker",
    "mlgate",
    "nas",
    "monitoring",
    "tailscale",
    "remote_desktop",
)


@dataclass(frozen=True)
class MachineProvisionSpec:
    """Typed specification describing a machine to provision via pyinfra."""

    name: str
    ip: str
    os: str = "debian"
    gpu: str = "none"
    gpus: int = 0
    tags: tuple[str, ...] = ()
    display: str = "nvidia"
    admin_user: str = "gop"
    ssh_port: int = 22
    ssh_private_key: Path | None = None
    known_hosts_path: Path | None = None
    base_packages: tuple[str, ...] = ()
    nvidia_driver_branch: str = DEFAULT_NVIDIA_DRIVER_BRANCH
    rocm_version: str = DEFAULT_ROCM_VERSION
    docker_data_root: str = DEFAULT_DOCKER_DATA_ROOT
    nas_export: str | None = None
    ssh_public_key: str = ""
    admins: tuple[str, ...] = ()
    config_payload: Mapping[str, object] | None = None
    timezone: str = DEFAULT_TIMEZONE
    textfile_dir: str = DEFAULT_TEXTFILE_DIR
    sunshine_deb_url: str | None = None
    skip_hardware_gpu: bool = False
    storage: StorageConfigDef | None = None
    storage_volumes: Sequence[StorageVolumeDef] | None = None
    extra_vars: Mapping[str, object] = field(default_factory=dict)


def resolve_modules_for_spec(spec: MachineProvisionSpec) -> list[str]:
    """Determine the ordered list of deploy modules applicable to ``spec``."""
    modules = ["base"]
    if spec.storage is not None:
        modules.append("storage")
    if not spec.skip_hardware_gpu:
        if spec.gpu == "nvidia":
            modules.append("gpu_nvidia")
        elif spec.gpu == "amd":
            modules.append("gpu_amd")
    modules.extend(["docker", "mlgate"])
    if spec.nas_export:
        modules.append("nas")
    modules.extend(["monitoring", "tailscale"])
    if not spec.skip_hardware_gpu and "remote-desktop" in spec.tags:
        modules.append("remote_desktop")
    return modules


def build_pyinfra_state(spec: MachineProvisionSpec) -> State:
    """Construct a configured ``pyinfra.api.State`` targeting ``spec.ip``."""
    host_data: dict[str, object] = {
        "ssh_user": spec.admin_user,
        "ssh_port": spec.ssh_port,
        "ssh_allow_agent": False,
        "ssh_look_for_keys": True,
    }
    if spec.ssh_private_key is not None:
        host_data["ssh_key"] = str(spec.ssh_private_key)
    if spec.known_hosts_path is not None:
        host_data["ssh_known_hosts_file"] = str(spec.known_hosts_path)
    else:
        host_data["ssh_strict_host_key_checking"] = "accept-new"

    inventory = Inventory(
        ([cast(tuple[str, dict[str, object]], (spec.ip, host_data))], {})
    )
    config = Config(SUDO=True)
    return State(inventory=inventory, config=config)


def register_module_deploy(
    state: State,
    module_name: str,
    spec: MachineProvisionSpec,
) -> None:
    """Register a single deploy module onto ``state`` using ``spec``."""
    remote_desktop = "remote-desktop" in spec.tags
    match module_name:
        case "base":
            add_deploy(
                state,
                deploy_base,
                spec.name,
                base_packages=spec.base_packages,
                timezone=spec.timezone,
            )
        case "storage":
            add_deploy(
                state,
                deploy_storage,
                storage=spec.storage,
                admin_user=spec.admin_user,
                include_nas_links=bool(spec.nas_export),
            )
        case "gpu_nvidia":
            add_deploy(
                state,
                deploy_gpu_nvidia,
                branch=spec.nvidia_driver_branch,
                remote_desktop=remote_desktop,
                display=spec.display,
            )
        case "gpu_amd":
            add_deploy(
                state,
                deploy_gpu_amd,
                rocm_version=spec.rocm_version,
            )
        case "docker":
            add_deploy(
                state,
                deploy_docker,
                gpu="none" if spec.skip_hardware_gpu else spec.gpu,
                data_root=spec.docker_data_root,
            )
        case "mlgate":
            add_deploy(
                state,
                deploy_mlgate,
                ssh_public_key=spec.ssh_public_key,
                admins=spec.admins,
                config_payload=spec.config_payload,
                storage_volumes=spec.storage_volumes,
                include_nas_links=bool(spec.nas_export),
            )
        case "nas":
            if not spec.nas_export:
                raise ValueError(
                    "nas_export is required to run the 'nas' deploy module"
                )
            add_deploy(state, deploy_nas, nas_export=spec.nas_export)
        case "monitoring":
            add_deploy(state, deploy_monitoring, textfile_dir=spec.textfile_dir)
        case "tailscale":
            add_deploy(state, deploy_tailscale, hostname=spec.name)
        case "remote_desktop":
            add_deploy(
                state,
                deploy_remote_desktop,
                display=spec.display,
                sunshine_deb_url=spec.sunshine_deb_url,
            )
        case _:
            raise ValueError(f"Unknown deploy module: {module_name!r}")


def deploy_machine_modules(
    spec: MachineProvisionSpec,
    *,
    modules: Sequence[str] | None = None,
    on_step: Callable[[str], None] | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Execute selected pyinfra deploy modules against ``spec`` (or plan if ``dry_run``)."""
    selected = list(modules) if modules is not None else resolve_modules_for_spec(spec)
    for mod in selected:
        if mod not in ALL_DEPLOY_MODULES:
            raise ValueError(f"Unknown deploy module: {mod!r}")
    if "nas" in selected and not spec.nas_export:
        raise ValueError("nas_export is required to run the 'nas' deploy module")

    if dry_run:
        return {
            "machine": spec.name,
            "ip": spec.ip,
            "modules": selected,
            "dry_run": True,
            "succeeded": True,
        }

    state = build_pyinfra_state(spec)
    connect_all(state)
    executed: list[str] = []
    try:
        for mod in selected:
            if on_step is not None:
                on_step(mod)
            register_module_deploy(state, mod, spec)
            executed.append(mod)
        run_ops(state)
    finally:
        disconnect_all(state)

    return {
        "machine": spec.name,
        "ip": spec.ip,
        "modules": executed,
        "dry_run": False,
        "succeeded": True,
    }


__all__ = [
    "ALL_DEPLOY_MODULES",
    "MachineProvisionSpec",
    "build_pyinfra_state",
    "deploy_base",
    "deploy_docker",
    "deploy_gpu_amd",
    "deploy_gpu_nvidia",
    "deploy_machine_modules",
    "deploy_mlgate",
    "deploy_monitoring",
    "deploy_nas",
    "deploy_remote_desktop",
    "deploy_storage",
    "deploy_tailscale",
    "register_module_deploy",
    "resolve_modules_for_spec",
]
