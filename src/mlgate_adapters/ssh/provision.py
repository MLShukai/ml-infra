"""Pyinfra and inventory-probe runner implementing ``mlgate_core.ports.ProvisionRunner``."""

import asyncio
import json
import shlex
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import cast

import asyncssh

from mlgate_adapters.config import SshConfig
from mlgate_core.types import (
    BasePackages,
    Machine,
    MachineDef,
    OnboardProvisionResult,
    StorageConfigDef,
    StorageVolumeDef,
)
from provision.deploys import (
    MachineProvisionSpec,
    deploy_machine_modules,
    resolve_modules_for_spec,
)
from provision.deploys.tailscale import parse_tailscale_login_url
from provision.inventory_probe import probe_host

type ProbeHostFn = Callable[..., dict[str, object]]
type DeployModulesFn = Callable[..., dict[str, object]]
type AdminCommandFn = Callable[
    [str, str, int, Path | None, Sequence[str]],
    Awaitable[tuple[int, str, str]],
]

_SUPPORTED_OS: frozenset[str] = frozenset({"debian"})

_MODULE_STEP_MAP: dict[str, str] = {
    "base": "4_base",
    "storage": "4_base",
    "gpu_nvidia": "5_gpu_driver",
    "gpu_amd": "5_gpu_driver",
    "docker": "6_software",
    "nas": "6_software",
    "monitoring": "6_software",
    "mlgate": "7_mlgate_agent",
    "tailscale": "8_tailscale",
    "remote_desktop": "11_remote_desktop",
}


class PyinfraProvisionRunner:
    """Execute onboarding, agent deploy, and GPU driver upgrades via pyinfra."""

    def __init__(
        self,
        ssh_config: SshConfig,
        *,
        nas_export: str | None = None,
        probe_fn: ProbeHostFn | None = None,
        deploy_fn: DeployModulesFn | None = None,
        admin_cmd_fn: AdminCommandFn | None = None,
        timeout_s: float = 30.0,
        tailscale_enabled: bool = True,
        skip_hardware_gpu_when_absent: bool = False,
    ) -> None:
        self._ssh_config = ssh_config
        self._nas_export = nas_export
        self._probe_fn = probe_fn or probe_host
        self._deploy_fn = deploy_fn or deploy_machine_modules
        self._admin_cmd_fn = admin_cmd_fn
        self._timeout_s = timeout_s
        self._tailscale_enabled = tailscale_enabled
        self._skip_hardware_gpu_when_absent = skip_hardware_gpu_when_absent

    async def _run_admin_cmd(
        self, ip: str, admin_user: str, argv: Sequence[str]
    ) -> tuple[int, str, str]:
        if self._admin_cmd_fn is not None:
            return await self._admin_cmd_fn(
                ip,
                admin_user,
                self._ssh_config.port,
                self._ssh_config.private_key_path,
                argv,
            )
        client_keys = (
            [str(self._ssh_config.private_key_path)]
            if self._ssh_config.private_key_path is not None
            else None
        )
        known_hosts = (
            str(self._ssh_config.known_hosts_path)
            if self._ssh_config.known_hosts_path is not None
            else None
        )
        async with asyncssh.connect(
            host=ip,
            port=self._ssh_config.port,
            username=admin_user,
            client_keys=client_keys,
            known_hosts=known_hosts,
            connect_timeout=self._timeout_s,
        ) as conn:
            proc = await asyncio.wait_for(
                conn.run(shlex.join(argv), check=False),
                timeout=self._timeout_s,
            )
            stdout = proc.stdout if isinstance(proc.stdout, str) else ""
            stderr = proc.stderr if isinstance(proc.stderr, str) else ""
            code = proc.exit_status if proc.exit_status is not None else 1
            return code, stdout, stderr

    def _build_spec(
        self,
        *,
        name: str,
        ip: str,
        os_name: str,
        gpu: str,
        gpus: int,
        tags: tuple[str, ...],
        display: str,
        admin_user: str,
        base_packages: tuple[str, ...] = (),
        nvidia_driver_branch: str = "580",
        ssh_public_key: str = "",
        admins: tuple[str, ...] = (),
        config_payload: dict[str, object] | None = None,
        skip_hardware_gpu: bool = False,
        storage: StorageConfigDef | None = None,
        storage_volumes: Sequence[StorageVolumeDef] | None = None,
    ) -> MachineProvisionSpec:
        return MachineProvisionSpec(
            name=name,
            ip=ip,
            os=os_name,
            gpu=gpu,
            gpus=gpus,
            tags=tags,
            display=display,
            admin_user=admin_user,
            ssh_port=self._ssh_config.port,
            ssh_private_key=self._ssh_config.private_key_path,
            known_hosts_path=self._ssh_config.known_hosts_path,
            base_packages=base_packages,
            nvidia_driver_branch=nvidia_driver_branch,
            nas_export=self._nas_export,
            ssh_public_key=ssh_public_key,
            admins=admins,
            config_payload=config_payload,
            skip_hardware_gpu=skip_hardware_gpu,
            storage=storage,
            storage_volumes=storage_volumes,
        )

    async def run_onboard_steps(
        self,
        machine: MachineDef,
        *,
        admin_user: str,
        base_packages: BasePackages,
        nvidia_driver_branch: str,
        ssh_public_key: str,
        admins: tuple[str, ...],
        config_payload: dict[str, object],
        on_step: Callable[[str], None] | None = None,
    ) -> OnboardProvisionResult:
        """Run onboarding steps 1-8 (connect, OS check, probe, pyinfra, Tailscale URL)."""
        # Step 1: verify admin SSH + passwordless sudo
        rc, _, stderr = await self._run_admin_cmd(
            machine.ip, admin_user, ["sudo", "-n", "true"]
        )
        if rc != 0:
            detail = stderr.strip() or f"exit status {rc}"
            raise RuntimeError(
                f"Admin SSH/sudo check failed for {admin_user}@{machine.ip}: {detail}"
            )
        if on_step is not None:
            on_step("1_connect")

        # Step 2 & 3: probe hardware/OS inventory
        ssh_key_str = (
            str(self._ssh_config.private_key_path)
            if self._ssh_config.private_key_path is not None
            else None
        )
        raw_inventory = await asyncio.to_thread(
            self._probe_fn,
            machine.ip,
            admin_user=admin_user,
            port=self._ssh_config.port,
            ssh_key=ssh_key_str,
            timeout=int(self._timeout_s),
        )
        inventory = _normalize_inventory(raw_inventory)

        os_match, os_detail = _check_os_match(machine.os, inventory)
        if not os_match:
            return OnboardProvisionResult(
                inventory=inventory,
                os_match=False,
                os_detail=os_detail,
            )

        if on_step is not None:
            on_step("2_os_check")
            on_step("3_inventory")

        # Step 4-8 (+11 remote-desktop if tagged): pyinfra deploys
        base_pkgs = _resolve_base_packages(machine.all_tags, base_packages)
        skip_hardware_gpu = (
            self._skip_hardware_gpu_when_absent and not _has_hardware_pci_gpu(inventory)
        )
        spec = self._build_spec(
            name=machine.name,
            ip=machine.ip,
            os_name=machine.os,
            gpu=machine.gpu,
            gpus=machine.gpus,
            tags=machine.all_tags,
            display=machine.display,
            admin_user=admin_user,
            base_packages=base_pkgs,
            nvidia_driver_branch=nvidia_driver_branch,
            ssh_public_key=ssh_public_key,
            admins=admins,
            config_payload=config_payload,
            skip_hardware_gpu=skip_hardware_gpu,
            storage=machine.storage,
            storage_volumes=(
                machine.storage.volumes if machine.storage is not None else ()
            ),
        )
        modules = resolve_modules_for_spec(spec)
        if not self._tailscale_enabled:
            modules = [m for m in modules if m != "tailscale"]

        reported_steps: set[str] = set()

        def _forward_step(module_name: str) -> None:
            mapped = _MODULE_STEP_MAP.get(module_name)
            if mapped and mapped not in reported_steps and on_step is not None:
                reported_steps.add(mapped)
                on_step(mapped)

        deploy_res = await asyncio.to_thread(
            self._deploy_fn,
            spec,
            modules=modules,
            on_step=_forward_step,
        )

        # Extract Tailscale login URL from deploy output or tailscale status/up check
        ts_login_url: str | None = None
        if self._tailscale_enabled:
            raw_url = deploy_res.get("ts_login_url")
            if isinstance(raw_url, str) and raw_url.strip():
                ts_login_url = raw_url.strip()
            elif isinstance(deploy_res.get("stdout"), str):
                ts_login_url = parse_tailscale_login_url(
                    cast(str, deploy_res["stdout"])
                )

            if ts_login_url is None:
                ts_login_url = await self._probe_tailscale_login_url(
                    machine.ip, admin_user, machine.name
                )

        return OnboardProvisionResult(
            inventory=inventory,
            ts_login_url=ts_login_url,
            os_match=True,
        )

    async def _probe_tailscale_login_url(
        self, ip: str, admin_user: str, hostname: str
    ) -> str | None:
        st_rc, st_out, _ = await self._run_admin_cmd(
            ip, admin_user, ["tailscale", "status", "--json"]
        )
        if st_rc == 0 and st_out.strip():
            backend_state = _extract_tailscale_backend_state(st_out)
            if backend_state == "Running":
                return None
        _, up_out, up_err = await self._run_admin_cmd(
            ip,
            admin_user,
            [
                "timeout",
                "10",
                "sudo",
                "-n",
                "tailscale",
                "up",
                f"--hostname={hostname}",
            ],
        )
        return parse_tailscale_login_url(f"{up_out}\n{up_err}")

    async def deploy_agent(
        self, machines: Sequence[Machine], *, admin_user: str
    ) -> dict[str, bool]:
        """Deploy the ``mlgate`` module only across ``machines``."""
        results: dict[str, bool] = {}
        for machine in machines:
            spec = self._build_spec(
                name=machine.name,
                ip=machine.ip,
                os_name=machine.os,
                gpu=machine.gpu,
                gpus=machine.gpus,
                tags=machine.tags,
                display=machine.display,
                admin_user=admin_user,
            )
            try:
                res = await asyncio.to_thread(
                    self._deploy_fn,
                    spec,
                    modules=["mlgate"],
                )
                results[machine.name] = bool(res.get("succeeded", True))
            except Exception:
                results[machine.name] = False
        return results

    async def upgrade_driver(
        self,
        machine: Machine,
        *,
        admin_user: str,
        nvidia_driver_branch: str,
    ) -> bool:
        """Upgrade NVIDIA driver via ``gpu_nvidia`` deploy module and reboot."""
        spec = self._build_spec(
            name=machine.name,
            ip=machine.ip,
            os_name=machine.os,
            gpu=machine.gpu,
            gpus=machine.gpus,
            tags=machine.tags,
            display=machine.display,
            admin_user=admin_user,
            nvidia_driver_branch=nvidia_driver_branch,
        )
        res = await asyncio.to_thread(
            self._deploy_fn,
            spec,
            modules=["gpu_nvidia"],
        )
        if not res.get("succeeded", True):
            return False
        await self._run_admin_cmd(
            machine.ip, admin_user, ["sudo", "-n", "systemctl", "reboot"]
        )
        return True


def _resolve_base_packages(
    tags: tuple[str, ...], base_packages: BasePackages
) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for pkg in base_packages.all:
        if pkg not in seen:
            seen.add(pkg)
            ordered.append(pkg)
    for tag in tags:
        for pkg in base_packages.tags.get(tag, ()):
            if pkg not in seen:
                seen.add(pkg)
                ordered.append(pkg)
    return tuple(ordered)


def _normalize_inventory(raw_inventory: dict[str, object]) -> dict[str, object]:
    normalized = dict(raw_inventory)
    if "gpu" not in normalized and "inferred_gpu" in normalized:
        normalized["gpu"] = normalized["inferred_gpu"]
    if "gpus" not in normalized and "inferred_gpus" in normalized:
        normalized["gpus"] = normalized["inferred_gpus"]
    return normalized


def _check_os_match(
    expected_os: str, inventory: dict[str, object]
) -> tuple[bool, str | None]:
    raw_os = inventory.get("os")
    detected_id: str | None = None
    pretty: str | None = None
    if isinstance(raw_os, dict):
        os_map = cast(dict[str, object], raw_os)
        raw_id = os_map.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            detected_id = raw_id.strip().lower()
        raw_pretty = os_map.get("pretty_name")
        if isinstance(raw_pretty, str) and raw_pretty.strip():
            pretty = raw_pretty.strip()
    elif isinstance(raw_os, str) and raw_os.strip():
        detected_id = raw_os.strip().lower()

    expected = expected_os.strip().lower()
    if detected_id is None:
        return False, "Could not detect OS from /etc/os-release"
    if detected_id not in _SUPPORTED_OS:
        label = pretty or detected_id
        return (
            False,
            f"Unsupported OS detected: {label} (only Debian is automated in v1)",
        )
    if detected_id != expected:
        return (
            False,
            f"OS mismatch: machines.yaml declares {expected_os!r}, detected {detected_id!r}",
        )
    return True, None


def _has_hardware_pci_gpu(inventory: dict[str, object]) -> bool:
    raw_pci_gpus = inventory.get("pci_gpus")
    if not isinstance(raw_pci_gpus, Sequence) or isinstance(raw_pci_gpus, str | bytes):
        return False
    for entry in cast(Sequence[object], raw_pci_gpus):
        if isinstance(entry, dict):
            vendor = cast(dict[str, object], entry).get("vendor")
            if isinstance(vendor, str) and vendor.lower() in {"nvidia", "amd"}:
                return True
    return False


def _extract_tailscale_backend_state(raw_json: str) -> str | None:
    try:
        loaded = json.loads(raw_json)
    except ValueError:
        return None
    if isinstance(loaded, dict):
        state = cast(dict[str, object], loaded).get("BackendState")
        if isinstance(state, str):
            return state
    return None
