"""``ProxmoxNodeProvisioner`` implementing ``mlgate_core.ports.NodeProvisioner``."""

import asyncio
import json
import logging
import re
import shlex
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import cast

from mlgate_adapters.proxmox.tokens import PveNodeToken, PveTokenStore
from mlgate_core.errors import ExternalServiceError, StateError
from mlgate_core.machines import ExtraPoolName, FlavorDef, GpuTypeDef, NodeDef
from mlgate_core.ports import Hypervisor
from mlgate_core.types import (
    CoreConfig,
    Node,
    NodeGpuInfo,
    NodeInventory,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
)
from provision.node_onboard.ssh import (
    AsyncSshRunner,
    SshRunner,
    run_checked,
    run_with_heartbeat,
    write_remote_file,
)
from provision.node_onboard.storage import ensure_extra_pools, wipe_extra_pool_disk
from provision.node_onboard.templates import (
    cleanup_unused_templates,
    ensure_templates,
    rebuild_templates,
)
from provision.node_onboard.vfio import configure_vfio

_LOGGER = logging.getLogger("provision.node_onboard")

type SshRunnerFactory = Callable[[Node], SshRunner]
type SleepFn = Callable[[float], Awaitable[None]]

_PVE_TOKEN_USER = "ml-gate@pam"
_PVE_TOKEN_NAME = "ml-gate"
_PVE_FULL_TOKEN_ID = f"{_PVE_TOKEN_USER}!{_PVE_TOKEN_NAME}"
_CODENAME_RE = re.compile(r"^VERSION_CODENAME=([a-z0-9_-]+)$", re.MULTILINE)
_TOKEN_VALUE_RE = re.compile(r"(?:value|token)\s*[:=]\s*([0-9a-fA-F-]{16,})")


def validate_node_inventory(
    inventory: NodeInventory,
    node_def: NodeDef,
    flavors: Mapping[str, FlavorDef],
) -> None:
    """Validate discovered GPU counts and IOMMU group isolation against ``node_def``."""
    if not inventory.iommu_isolated:
        raise StateError(
            f"Node '{node_def.name}' IOMMU groups are not isolated from unrelated PCI devices"
        )

    detected_counts = Counter(gpu.gpu_type for gpu in inventory.gpus)
    expected_counts = Counter(node_def.gpus)
    if detected_counts != expected_counts:
        raise StateError(
            f"Node '{node_def.name}' GPU count mismatch: "
            f"expected {dict(expected_counts)}, detected {dict(detected_counts)}"
        )

    if node_def.desktop_display_pci is not None:
        if inventory.desktop_display_gpu is None:
            raise StateError(
                f"Node '{node_def.name}' desktop_display_pci "
                f"'{node_def.desktop_display_pci}' was not detected"
            )
        if inventory.desktop_display_gpu.iommu_group < 0:
            raise StateError(
                f"Node '{node_def.name}' desktop_display_pci "
                f"'{inventory.desktop_display_gpu.pci_address}' has invalid IOMMU group "
                f"{inventory.desktop_display_gpu.iommu_group}"
            )
        display_addr = inventory.desktop_display_gpu.pci_address.strip().lower()
        is_auxiliary = all(
            g.pci_address.strip().lower() != display_addr for g in inventory.gpus
        )
        if is_auxiliary:
            compute_groups = {g.iommu_group for g in inventory.gpus}
            if inventory.desktop_display_gpu.iommu_group in compute_groups:
                raise StateError(
                    f"Node '{node_def.name}' auxiliary desktop_display_pci "
                    f"'{inventory.desktop_display_gpu.pci_address}' shares IOMMU group "
                    f"{inventory.desktop_display_gpu.iommu_group} with a compute GPU"
                )

    gpus_by_group: dict[int, list[NodeGpuInfo]] = defaultdict(list)
    for gpu in inventory.gpus:
        if gpu.iommu_group < 0:
            raise StateError(
                f"Node '{node_def.name}' GPU '{gpu.pci_address}' has invalid IOMMU group {gpu.iommu_group}"
            )
        gpus_by_group[gpu.iommu_group].append(gpu)

    candidate_flavors: list[FlavorDef]
    if node_def.allow_flavors:
        candidate_flavors = [
            flavors[name] for name in node_def.allow_flavors if name in flavors
        ]
    else:
        candidate_flavors = [
            fl
            for fl in flavors.values()
            if all(node_def.gpus.get(gt, 0) >= cnt for gt, cnt in fl.gpus.items())
        ]

    for group_id, group_gpus in gpus_by_group.items():
        if len(group_gpus) <= 1:
            continue
        group_type_counts = Counter(g.gpu_type for g in group_gpus)
        for flavor in candidate_flavors:
            # CPU-only flavors attach no GPUs and never split an IOMMU group.
            if not flavor.gpus:
                continue
            # A flavor slice cannot safely split GPUs that share the same IOMMU group.
            if any(
                flavor.gpus.get(gt, 0) < count
                for gt, count in group_type_counts.items()
            ):
                raise StateError(
                    f"Node '{node_def.name}' IOMMU group {group_id} shares {len(group_gpus)} "
                    f"GPUs, incompatible with flavor '{flavor.name}'"
                )


def _extract_codename(os_release_text: str) -> str:
    match = _CODENAME_RE.search(os_release_text)
    if match:
        return match.group(1)
    return "bookworm"


def _parse_pveum_token_secret(raw_output: str) -> str:
    stripped = raw_output.strip()
    if stripped.startswith("{"):
        try:
            loaded = cast(object, json.loads(stripped))
        except ValueError:
            loaded = None
        if isinstance(loaded, Mapping):
            val = cast(Mapping[object, object], loaded).get("value")
            if isinstance(val, str) and val.strip():
                return val.strip()
    match = _TOKEN_VALUE_RE.search(stripped)
    if match:
        return match.group(1)
    raise ExternalServiceError(
        "Unable to parse API token secret from `pveum user token add` output"
    )


def _merge_cluster_fw(existing: str) -> str:
    lines = existing.splitlines()
    if not lines:
        return "[OPTIONS]\nenable: 1\n"

    out: list[str] = []
    in_options = False
    saw_options = False
    wrote_enable = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_options and not wrote_enable:
                out.append("enable: 1")
                wrote_enable = True
            in_options = stripped.lower() == "[options]"
            if in_options:
                saw_options = True
            out.append(line)
            continue
        if in_options and stripped.startswith("enable:"):
            out.append("enable: 1")
            wrote_enable = True
            continue
        out.append(line)

    if in_options and not wrote_enable:
        out.append("enable: 1")
        wrote_enable = True
    if not saw_options:
        out = ["[OPTIONS]", "enable: 1", "", *out]
    return "\n".join(out) + "\n"


def _render_host_fw(config: CoreConfig) -> str:
    rules = [
        "[OPTIONS]",
        "enable: 1",
        "",
        "[RULES]",
        (
            f"IN ACCEPT -source {config.ml_gate_ip} -p tcp -dport 9100 "
            "-log nolog # ml-gate Prometheus node_exporter"
        ),
        (
            f"IN ACCEPT -source {config.ml_gate_ip} -p tcp -dport 8006 "
            "-log nolog # ml-gate Proxmox API"
        ),
        (
            f"IN ACCEPT -source {config.ml_gate_ip} -p tcp -dport 22 "
            "-log nolog # ml-gate SSH"
        ),
        (
            f"IN ACCEPT -source {config.ml_gate_ip} -p icmp "
            "-log nolog # ml-gate ICMP ping"
        ),
    ]
    if config.corp_subnet_cidr.strip():
        rules.extend(
            [
                (
                    f"IN ACCEPT -source {config.corp_subnet_cidr} -p tcp -dport 8006 "
                    "-log nolog # Admin corporate Proxmox UI/API"
                ),
                (
                    f"IN ACCEPT -source {config.corp_subnet_cidr} -p tcp -dport 22 "
                    "-log nolog # Admin corporate SSH"
                ),
                (
                    f"IN ACCEPT -source {config.corp_subnet_cidr} -p icmp "
                    "-log nolog # Admin corporate ICMP ping"
                ),
            ]
        )
    return "\n".join(rules) + "\n"


def _pick_smoke_vmid(qm_list_stdout: str) -> int:
    used: set[int] = set()
    for line in qm_list_stdout.splitlines():
        parts = line.strip().split()
        if parts and parts[0].isdigit():
            used.add(int(parts[0]))
    for candidate in range(8999, 8899, -1):
        if candidate not in used:
            return candidate
    raise StateError("No free temporary VMID available in 8900..8999 for smoke test")


async def wait_for_node_recovery(
    runner: SshRunner,
    node: Node,
    *,
    previous_boot_id: str | None = None,
    api_ready_check: Callable[[], Awaitable[object]] | None = None,
    sleep_fn: SleepFn = asyncio.sleep,
    poll_interval_s: float = 5.0,
    timeout_s: float = 300.0,
) -> None:
    """Wait until ``node`` boots into a new kernel ``boot_id`` and Proxmox API responds."""
    _LOGGER.info(
        "[%s] Waiting for node to reboot and Proxmox API to recover...", node.name
    )
    loop = asyncio.get_running_loop()
    start = loop.time()
    slept = 0.0
    last_error: str | None = None
    initial_wait = min(poll_interval_s, 5.0)
    await sleep_fn(initial_wait)
    slept += initial_wait
    while True:
        try:
            boot_res = await runner.run("cat /proc/sys/kernel/random/boot_id")
            if boot_res.exit_status == 0:
                current_boot_id = boot_res.stdout.strip()
                boot_changed = previous_boot_id is None or (
                    bool(current_boot_id) and current_boot_id != previous_boot_id
                )
                if boot_changed:
                    sys_state_res = await runner.run("systemctl is-system-running")
                    sys_state = sys_state_res.stdout.strip().lower()
                    if sys_state != "stopping":
                        api_res = await runner.run(
                            f"pvesh get /nodes/{shlex.quote(node.name)}/status"
                        )
                        if api_res.exit_status == 0:
                            if api_ready_check is not None:
                                await api_ready_check()
                            _LOGGER.info("[%s] Node recovered after reboot.", node.name)
                            return
        except ExternalServiceError as exc:
            last_error = str(exc)
            _LOGGER.debug("[%s] Recovery check not ready yet: %s", node.name, exc)
        elapsed = max(loop.time() - start, slept)
        if elapsed >= timeout_s:
            detail = f" (last error: {last_error})" if last_error else ""
            raise ExternalServiceError(
                f"Timed out waiting for node '{node.name}' to recover after reboot{detail}"
            )
        await sleep_fn(poll_interval_s)
        slept += poll_interval_s


class ProxmoxNodeProvisioner:
    """Automated standalone Proxmox VE node onboarding runner."""

    def __init__(
        self,
        *,
        hypervisor: Hypervisor,
        token_store: PveTokenStore,
        core_config: CoreConfig | None = None,
        ssh_runner_factory: SshRunnerFactory | None = None,
        ssh_user: str = "root",
        ssh_port: int = 22,
        private_key_path: Path | None = None,
        known_hosts_path: Path | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        reboot_timeout_s: float = 300.0,
        reboot_poll_interval_s: float = 5.0,
        smoke_qga_timeout_s: float = 120.0,
        smoke_poll_interval_s: float = 2.0,
    ) -> None:
        self._hypervisor = hypervisor
        self._token_store = token_store
        self._core_config = core_config if core_config is not None else CoreConfig()
        self._ssh_runner_factory = ssh_runner_factory
        self._ssh_user = ssh_user
        self._ssh_port = ssh_port
        self._private_key_path = private_key_path
        self._known_hosts_path = known_hosts_path
        self._sleep = sleep_fn
        self._reboot_timeout_s = reboot_timeout_s
        self._reboot_poll_interval_s = reboot_poll_interval_s
        self._smoke_qga_timeout_s = smoke_qga_timeout_s
        self._smoke_poll_interval_s = smoke_poll_interval_s

    def _runner_for(self, node: Node) -> SshRunner:
        if self._ssh_runner_factory is not None:
            return self._ssh_runner_factory(node)
        return AsyncSshRunner(
            host=node.ip,
            username=self._ssh_user,
            port=self._ssh_port,
            private_key_path=self._private_key_path,
            known_hosts_path=self._known_hosts_path,
        )

    async def _ensure_api_token_and_base(self, runner: SshRunner, node: Node) -> None:
        existing_token = self._token_store.get(node.name)
        token_exists_remotely = False
        tok_list_res = await runner.run(
            f"pveum user token list {shlex.quote(_PVE_TOKEN_USER)} --output-format json"
        )
        if tok_list_res.exit_status == 0 and _PVE_TOKEN_NAME in tok_list_res.stdout:
            token_exists_remotely = True

        if existing_token is None or not token_exists_remotely:
            await runner.run(
                f"pveum user add {shlex.quote(_PVE_TOKEN_USER)} "
                "--comment 'ml-gate automation' >/dev/null 2>&1 || true"
            )
            await run_checked(
                runner,
                f"pveum aclmod / -user {shlex.quote(_PVE_TOKEN_USER)} -role Administrator",
                error_context="Failed to grant Administrator ACL to ml-gate@pam",
            )
            await runner.run(
                f"pveum user token remove {shlex.quote(_PVE_TOKEN_USER)} "
                f"{shlex.quote(_PVE_TOKEN_NAME)} >/dev/null 2>&1 || true"
            )
            add_res = await run_checked(
                runner,
                f"pveum user token add {shlex.quote(_PVE_TOKEN_USER)} "
                f"{shlex.quote(_PVE_TOKEN_NAME)} --privsep 0 --output-format json",
                error_context="Failed to issue Proxmox API token for ml-gate",
            )
            secret = _parse_pveum_token_secret(add_res.stdout)
            self._token_store.set(
                node.name,
                PveNodeToken(token_id=_PVE_FULL_TOKEN_ID, secret=secret),
            )

        # Repositories & subscription nag suppression
        os_rel_res = await runner.run("cat /etc/os-release")
        codename = (
            _extract_codename(os_rel_res.stdout)
            if os_rel_res.exit_status == 0
            else "bookworm"
        )

        await runner.run(
            "for f in /etc/apt/sources.list.d/pve-enterprise.list "
            "/etc/apt/sources.list.d/pve-enterprise.sources "
            "/etc/apt/sources.list.d/ceph.list "
            "/etc/apt/sources.list.d/ceph.sources; do "
            'if [ -f "$f" ]; then mv -f "$f" "${f}.disabled"; fi; done'
        )
        if codename == "bookworm":
            no_sub_line = f"deb http://download.proxmox.com/debian/pve {codename} pve-no-subscription\n"
            await write_remote_file(
                runner,
                "/etc/apt/sources.list.d/pve-no-subscription.list",
                no_sub_line,
                mode="0644",
            )
        else:
            await runner.run("rm -f /etc/apt/sources.list.d/pve-no-subscription.list")
            no_sub_sources = (
                "Types: deb\n"
                "URIs: http://download.proxmox.com/debian/pve\n"
                f"Suites: {codename}\n"
                "Components: pve-no-subscription\n"
                "Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg\n"
            )
            await write_remote_file(
                runner,
                "/etc/apt/sources.list.d/pve-no-subscription.sources",
                no_sub_sources,
                mode="0644",
            )
        no_nag_apt = (
            'DPkg::Post-Invoke { "dpkg -V proxmox-widget-toolkit 2>/dev/null '
            "| grep -q '/proxmoxlib\\.js' || sed -i -E "
            "'s/(Ext\\.Msg\\.show\\(\\{[^}]*No valid subscription)/void({/g' "
            '/usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js || true"; };\n'
        )
        await write_remote_file(
            runner,
            "/etc/apt/apt.conf.d/99-mlgate-no-nag",
            no_nag_apt,
            mode="0644",
        )
        await runner.run(
            "test -f /usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js && "
            "sed -i -E 's/Ext\\.Msg\\.show\\(\\{/void({/g' "
            "/usr/share/javascript/proxmox-widget-toolkit/proxmoxlib.js || true"
        )

        # NTP via chrony
        await run_checked(
            runner,
            "command -v chronyd >/dev/null 2>&1 "
            "|| (apt-get update -o DPkg::Lock::Timeout=180 "
            "&& DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y chrony)",
            error_context="Failed to install chrony NTP service",
        )
        await run_checked(
            runner,
            "systemctl enable --now chrony || systemctl enable --now chronyd",
            error_context="Failed to enable chrony NTP service",
        )

    async def _wait_for_node_recovery(
        self,
        runner: SshRunner,
        node: Node,
        *,
        previous_boot_id: str | None = None,
    ) -> None:
        await wait_for_node_recovery(
            runner,
            node,
            previous_boot_id=previous_boot_id,
            api_ready_check=lambda: self._hypervisor.probe_node_inventory(node),
            sleep_fn=self._sleep,
            poll_interval_s=self._reboot_poll_interval_s,
            timeout_s=self._reboot_timeout_s,
        )

    async def _configure_firewall_and_monitoring(
        self, runner: SshRunner, node: Node
    ) -> None:
        # Write host.fw before enabling cluster.fw so pve-firewall never sees
        # cluster enable=1 without ml-gate's SSH/API allowlist in place.
        await write_remote_file(
            runner,
            f"/etc/pve/nodes/{node.name}/host.fw",
            _render_host_fw(self._core_config),
            mode="0644",
        )
        cluster_fw_res = await runner.run(
            "test -f /etc/pve/firewall/cluster.fw && cat /etc/pve/firewall/cluster.fw"
        )
        existing_cluster_fw = (
            cluster_fw_res.stdout if cluster_fw_res.exit_status == 0 else ""
        )
        await write_remote_file(
            runner,
            "/etc/pve/firewall/cluster.fw",
            _merge_cluster_fw(existing_cluster_fw),
            mode="0644",
        )
        await run_checked(
            runner,
            "systemctl enable --now pve-firewall",
            error_context="Failed to enable pve-firewall",
        )
        await run_with_heartbeat(
            run_checked(
                runner,
                "command -v prometheus-node-exporter >/dev/null 2>&1 "
                "|| (apt-get update -o DPkg::Lock::Timeout=180 "
                "&& DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y prometheus-node-exporter)",
                error_context="Failed to install prometheus-node-exporter",
            ),
            label=f"[{node.name}] Installing prometheus-node-exporter",
            logger=_LOGGER,
        )
        await run_checked(
            runner,
            "systemctl enable --now prometheus-node-exporter",
            error_context="Failed to enable prometheus-node-exporter",
        )

    async def _run_smoke_test(
        self,
        runner: SshRunner,
        node: Node,
        node_def: NodeDef,
        inventory: NodeInventory,
        template_vmids: tuple[int, ...],
    ) -> None:
        if not template_vmids:
            raise StateError(
                f"No VM templates available on node '{node.name}' for smoke test"
            )
        source_vmid = next(
            (v for v in template_vmids if v in {9001, 9011}),
            template_vmids[0],
        )
        qm_list = await run_checked(
            runner,
            "qm list",
            error_context="Failed to list Proxmox VMs before smoke test",
        )
        smoke_vmid = _pick_smoke_vmid(qm_list.stdout)
        smoke_name = f"mlgate-smoke-{node.name}"

        _LOGGER.info(
            "[%s] Smoke test: cloning VM %d from template %d...",
            node.name,
            smoke_vmid,
            source_vmid,
        )
        await run_checked(
            runner,
            (
                f"qm clone {source_vmid} {smoke_vmid} "
                f"--name {shlex.quote(smoke_name)} --full 0"
            ),
            error_context=f"Smoke test clone from template {source_vmid} failed",
        )
        try:
            set_args: list[str] = ["--memory 2048", "--cores 2", "--cpu host"]
            if "fast" in node_def.extra_pools:
                set_args.append("--scsi1 fast:1,discard=on,iothread=1")
            if "hdd" in node_def.extra_pools:
                set_args.append("--scsi2 hdd:1,discard=on,iothread=1")
            if inventory.gpus:
                set_args.append(f"--hostpci0 {inventory.gpus[0].pci_address},pcie=1")
            await run_checked(
                runner,
                f"qm set {smoke_vmid} {' '.join(set_args)}",
                error_context="Smoke test disk/GPU attachment failed",
            )
            _LOGGER.info(
                "[%s] Smoke test: starting VM %d and waiting for QEMU Guest Agent...",
                node.name,
                smoke_vmid,
            )
            await run_checked(
                runner,
                f"qm start {smoke_vmid}",
                error_context="Smoke test VM failed to start",
            )

            slept = 0.0
            while True:
                ping_res = await runner.run(f"qm guest cmd {smoke_vmid} ping")
                if ping_res.exit_status == 0:
                    _LOGGER.info(
                        "[%s] Smoke test: VM %d QGA ping succeeded; shutting down...",
                        node.name,
                        smoke_vmid,
                    )
                    break
                if slept >= self._smoke_qga_timeout_s:
                    raise ExternalServiceError(
                        f"Smoke test VM {smoke_vmid} QGA ping timed out on {node.name}"
                    )
                await self._sleep(self._smoke_poll_interval_s)
                slept += self._smoke_poll_interval_s

            shut_res = await runner.run(f"qm shutdown {smoke_vmid} --timeout 60")
            if shut_res.exit_status != 0:
                await run_checked(
                    runner,
                    f"qm stop {smoke_vmid}",
                    error_context="Smoke test VM failed to stop",
                )
        finally:
            await runner.run(f"qm stop {smoke_vmid} >/dev/null 2>&1 || true")
            await runner.run(
                f"qm destroy {smoke_vmid} --purge 1 --destroy-unreferenced-disks 1 >/dev/null 2>&1 || true"
            )

    async def onboard_node(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        flavors: Mapping[str, FlavorDef],
        *,
        on_step: Callable[[str], None] | None = None,
    ) -> NodeInventory:
        """Execute all 7 idempotent onboarding steps for a standalone Proxmox node."""
        runner = self._runner_for(node)

        def _emit(step: str) -> None:
            if on_step is not None:
                on_step(step)

        _LOGGER.info(
            "[%s] Step 1/7: api_token (API token, APT repos, chrony)", node.name
        )
        _emit("api_token")
        await self._ensure_api_token_and_base(runner, node)

        _LOGGER.info(
            "[%s] Step 2/7: storage (extra pools: %s)",
            node.name,
            ", ".join(sorted(node_def.extra_pools)) or "none",
        )
        _emit("storage")
        await ensure_extra_pools(runner, node_def)

        _LOGGER.info("[%s] Step 3/7: vfio (IOMMU, VFIO, gpu-unlock)", node.name)
        _emit("vfio")
        await configure_vfio(
            runner,
            node_def,
            wait_for_recovery=lambda prev_boot_id: self._wait_for_node_recovery(
                runner, node, previous_boot_id=prev_boot_id
            ),
            gpu_types=gpu_types,
        )

        _LOGGER.info(
            "[%s] Step 4/7: inventory (probing GPUs and IOMMU groups)", node.name
        )
        _emit("inventory")
        inventory = await self._hypervisor.probe_node_inventory(
            node,
            pci_devices=node_def.pci_devices,
            desktop_display_pci=node_def.desktop_display_pci,
            gpu_types=gpu_types,
        )
        validate_node_inventory(inventory, node_def, flavors)
        _LOGGER.info(
            "[%s] Inventory verified: %d CPU cores, %d GiB RAM, %d GPU(s)",
            node.name,
            inventory.cpu_cores,
            inventory.ram_gb,
            len(inventory.gpus),
        )

        _LOGGER.info("[%s] Step 5/7: firewall (pve-firewall, node_exporter)", node.name)
        _emit("firewall")
        await self._configure_firewall_and_monitoring(runner, node)

        _LOGGER.info("[%s] Step 6/7: templates (Debian 13 VM templates)", node.name)
        _emit("templates")
        built_templates = await ensure_templates(runner, node_def, gpu_types)

        _LOGGER.info(
            "[%s] Step 7/7: smoke_test (temporary VM boot & QGA ping)", node.name
        )
        _emit("smoke_test")
        await self._run_smoke_test(
            runner,
            node,
            node_def,
            inventory,
            tuple(spec.vmid for spec in built_templates),
        )
        _LOGGER.info("[%s] Onboarding completed successfully.", node.name)

        return inventory

    async def rebuild_templates(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        *,
        active_vmids: Mapping[str, int],
        revision: str,
    ) -> TemplateRebuildOutcome:
        """Build updated Debian 13 templates on unused reserved VMIDs for ``node``."""
        runner = self._runner_for(node)
        _LOGGER.info(
            "[%s] Rebuilding Debian 13 VM templates (rev: %s)...",
            node.name,
            revision,
        )
        outcome = await rebuild_templates(
            runner,
            node_def,
            gpu_types,
            active_vmids=active_vmids,
            revision=revision,
        )
        _LOGGER.info(
            "[%s] Rebuilt templates: %s",
            node.name,
            ", ".join(f"{t.vmid}({t.name})" for t in outcome.built_templates),
        )
        return outcome

    async def cleanup_unused_templates(
        self,
        node: Node,
        *,
        active_vmids: Mapping[str, int],
    ) -> TemplateCleanupOutcome:
        """Garbage-collect unreferenced old Debian 13 templates on ``node``."""
        runner = self._runner_for(node)
        return await cleanup_unused_templates(runner, active_vmids=active_vmids)

    async def wipe_extra_pool(
        self,
        node: Node,
        node_def: NodeDef,
        pool: ExtraPoolName,
    ) -> str:
        """Safely wipe stale filesystem/partition signatures on an extra-pool disk."""
        runner = self._runner_for(node)
        _LOGGER.info("[%s] Wiping extra pool '%s' disk...", node.name, pool)
        resolved = await wipe_extra_pool_disk(runner, node_def, pool)
        _LOGGER.info("[%s] Wiped extra pool '%s' disk (%s).", node.name, pool, resolved)
        return resolved
