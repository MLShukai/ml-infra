"""Debian 13 (Trixie) Proxmox VM template selection and idempotent builder."""

import logging
import shlex
from collections.abc import Mapping
from dataclasses import dataclass

from mlgate_core.errors import ValidationError
from mlgate_core.machines import GpuTypeDef, GpuVendor, NodeDef
from mlgate_core.types import VmImage
from provision.node_onboard.scripts import (
    load_desktop_init_script,
    load_gpu_metrics_script,
    load_gpu_power_limit_script,
    load_guest_init_script,
    render_cloud_init_disable_default_user,
    render_gpu_metrics_service,
    render_gpu_metrics_timer,
    render_gpu_power_limit_service,
    render_nvidia_modprobe_conf,
    render_sshd_dropin,
)
from provision.node_onboard.ssh import (
    SshRunner,
    run_checked,
    run_with_heartbeat,
    write_remote_file,
)

_LOGGER = logging.getLogger("provision.node_onboard")

_DEBIAN_13_IMG_URL = (
    "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-generic-amd64.qcow2"
)
_BASE_IMG_PATH = "/var/lib/vz/template/iso/debian-13-generic-amd64.qcow2"
_STAGE_DIR = "/var/lib/mlgate-templates"


@dataclass(frozen=True, slots=True)
class TemplateSpec:
    """Proxmox VM template definition."""

    vmid: int
    name: str
    image: VmImage
    vendor: GpuVendor


_VENDOR_TEMPLATES: dict[GpuVendor, tuple[TemplateSpec, TemplateSpec]] = {
    "nvidia": (
        TemplateSpec(
            vmid=9001,
            name="tpl-debian-default-nvidia",
            image="default",
            vendor="nvidia",
        ),
        TemplateSpec(
            vmid=9002,
            name="tpl-debian-desktop-nvidia",
            image="desktop",
            vendor="nvidia",
        ),
    ),
    "amd": (
        TemplateSpec(
            vmid=9011,
            name="tpl-debian-default-amd",
            image="default",
            vendor="amd",
        ),
        TemplateSpec(
            vmid=9012,
            name="tpl-debian-desktop-amd",
            image="desktop",
            vendor="amd",
        ),
    ),
}


def select_required_templates(
    node_def: NodeDef,
    gpu_types: Mapping[str, GpuTypeDef],
) -> tuple[TemplateSpec, ...]:
    """Return only the templates required by ``node_def``'s GPU vendor(s)."""
    vendors: set[GpuVendor] = set()
    for gpu_type in node_def.gpus:
        gdef = gpu_types.get(gpu_type)
        if gdef is None:
            raise ValidationError(
                f"Node '{node_def.name}' references undefined GPU type '{gpu_type}'"
            )
        vendors.add(gdef.vendor)

    specs: list[TemplateSpec] = []
    for vendor in ("nvidia", "amd"):
        if vendor in vendors:
            specs.extend(_VENDOR_TEMPLATES[vendor])
    specs.sort(key=lambda s: s.vmid)
    return tuple(specs)


def _is_matching_template(qm_config_stdout: str, spec: TemplateSpec) -> bool:
    has_template = False
    has_name = False
    for line in qm_config_stdout.splitlines():
        stripped = line.strip()
        if stripped == "template: 1":
            has_template = True
        elif stripped == f"name: {spec.name}":
            has_name = True
    return has_template and has_name


def _render_customize_script(spec: TemplateSpec) -> str:
    """Build inside-image customization shell script run via ``virt-customize``."""
    lines = [
        "#!/bin/sh",
        "set -eu",
        "export DEBIAN_FRONTEND=noninteractive",
        "apt-get update",
        "apt-get install -y qemu-guest-agent openssh-server cloud-init",
        "systemctl enable qemu-guest-agent",
        "systemctl enable ssh || systemctl enable sshd || true",
        "if [ -f /etc/apt/sources.list.d/debian.sources ]; then "
        "sed -i -E 's/^Components:.*$/Components: main contrib non-free non-free-firmware/' "
        "/etc/apt/sources.list.d/debian.sources; "
        "elif [ -f /etc/apt/sources.list ]; then "
        "sed -i -E 's/(trixie(-updates|-security)?[[:space:]]+)main.*$/\\1main contrib non-free non-free-firmware/' "
        "/etc/apt/sources.list; fi",
        "apt-get update",
        "apt-get install -y --no-install-recommends "
        "ca-certificates curl wget git git-lfs gnupg lsb-release "
        "tmux vim htop nvtop jq rsync unzip build-essential "
        "cifs-utils prometheus-node-exporter python3",
        "install -d -m 0755 /var/lib/prometheus/node-exporter",
        "curl -fsSL -o /tmp/uv-install.sh https://astral.sh/uv/install.sh "
        "&& env UV_INSTALL_DIR=/usr/local/bin sh /tmp/uv-install.sh "
        "&& rm -f /tmp/uv-install.sh",
        "install -d -m 0755 /etc/apt/keyrings",
        "curl -fsSL -o /tmp/docker.asc https://download.docker.com/linux/debian/gpg "
        "&& gpg --dearmor -o /etc/apt/keyrings/docker.gpg /tmp/docker.asc "
        "&& rm -f /tmp/docker.asc",
        'echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] '
        'https://download.docker.com/linux/debian trixie stable" '
        "> /etc/apt/sources.list.d/docker.list",
        "apt-get update",
        "apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin",
        "systemctl enable docker prometheus-node-exporter mlgate-gpu-metrics.timer mlgate-gpu-power-limit.service",
    ]
    if spec.vendor == "nvidia":
        lines.extend(
            [
                "apt-get install -y linux-headers-amd64 dkms",
                "curl -fsSL -o /tmp/cuda-keyring.deb "
                "https://developer.download.nvidia.com/compute/cuda/repos/debian13/x86_64/cuda-keyring_1.1-1_all.deb "
                "&& dpkg -i /tmp/cuda-keyring.deb && rm -f /tmp/cuda-keyring.deb",
                "apt-get update",
                "apt-get install -y nvidia-open",
                'for kver in /lib/modules/*; do [ -d "$kver/build" ] && dkms autoinstall -k "$(basename "$kver")" || true; done',
                "systemctl enable nvidia-persistenced || true",
                "curl -fsSL -o /tmp/nvctk.asc https://nvidia.github.io/libnvidia-container/gpgkey "
                "&& gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg /tmp/nvctk.asc "
                "&& rm -f /tmp/nvctk.asc",
                "curl -fsSL -o /tmp/nvctk.list https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list "
                "&& sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' /tmp/nvctk.list "
                "> /etc/apt/sources.list.d/nvidia-container-toolkit.list "
                "&& rm -f /tmp/nvctk.list",
                "apt-get update",
                "apt-get install -y nvidia-container-toolkit",
                "nvidia-ctk runtime configure --runtime=docker",
            ]
        )
    elif spec.vendor == "amd":
        lines.extend(
            [
                "apt-get install -y firmware-amd-graphics rocm-smi amd-smi || "
                "apt-get install -y firmware-amd-graphics rocm-smi",
            ]
        )
    if spec.image == "desktop":
        lines.extend(
            [
                "dpkg --add-architecture i386",
                "apt-get update",
                "apt-get install -y --no-install-recommends "
                "gdm3 gnome-session gnome-shell nautilus gnome-terminal "
                "gnome-remote-desktop firefox-esr openssl libgl1:i386",
                r'SUNSHINE_URL="$(curl -fsSL https://api.github.com/repos/LizardByte/Sunshine/releases/latest '
                r"| jq -r '.assets[] | select(.name | test(\"debian[-]?trixie[_-]amd64\\.deb$\")) | .browser_download_url' "
                r'| head -n 1)" '
                r'&& [ -n "$SUNSHINE_URL" ] '
                r'&& curl -fsSL -o /tmp/sunshine.deb "$SUNSHINE_URL" '
                r"&& apt-get install -y /tmp/sunshine.deb && rm -f /tmp/sunshine.deb "
                r"|| true",
            ]
        )

    lines.extend(
        [
            "apt-get clean",
            "cloud-init clean --logs || true",
            "truncate -s 0 /etc/machine-id",
            "rm -f /etc/ssh/ssh_host_*",
        ]
    )
    return "\n".join(lines) + "\n"


async def _stage_host_assets(runner: SshRunner) -> None:
    await write_remote_file(
        runner, f"{_STAGE_DIR}/mlgate-guest-init", load_guest_init_script(), mode="0755"
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-desktop-init",
        load_desktop_init_script(),
        mode="0755",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-gpu-metrics",
        load_gpu_metrics_script(),
        mode="0755",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-gpu-metrics.service",
        render_gpu_metrics_service(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-gpu-metrics.timer",
        render_gpu_metrics_timer(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-gpu-power-limit",
        load_gpu_power_limit_script(),
        mode="0755",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-gpu-power-limit.service",
        render_gpu_power_limit_service(),
        mode="0644",
    )
    await write_remote_file(
        runner, f"{_STAGE_DIR}/99-mlgate-sshd.conf", render_sshd_dropin(), mode="0644"
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/99-mlgate-cloud.cfg",
        render_cloud_init_disable_default_user(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/nvidia-mlgate.conf",
        render_nvidia_modprobe_conf(),
        mode="0644",
    )


async def _build_single_template(runner: SshRunner, spec: TemplateSpec) -> None:
    vmid = spec.vmid
    cfg_res = await runner.run(f"qm config {vmid}")
    if cfg_res.exit_status == 0:
        if _is_matching_template(cfg_res.stdout, spec):
            return
        await runner.run(f"qm stop {vmid} || true")
        await run_checked(
            runner,
            f"qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 1",
            error_context=f"Failed to clean stale VM {vmid} before template build",
        )

    work_img = f"{_STAGE_DIR}/work-{vmid}.img"
    customize_script = f"{_STAGE_DIR}/customize-{vmid}.sh"
    await write_remote_file(
        runner, customize_script, _render_customize_script(spec), mode="0755"
    )
    await run_checked(
        runner,
        (
            f"qemu-img create -f qcow2 {shlex.quote(work_img)} 20G && "
            f"virt-resize --expand /dev/sda1 {shlex.quote(_BASE_IMG_PATH)} "
            f"{shlex.quote(work_img)}"
        ),
        error_context=f"Failed to resize base Debian 13 cloud image for {spec.name}",
    )

    virt_cmd = [
        "virt-customize",
        "--memsize",
        "4096",
        "-a",
        shlex.quote(work_img),
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-guest-init:/usr/local/sbin",
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-gpu-metrics:/usr/local/sbin",
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-gpu-metrics.service:/etc/systemd/system",
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-gpu-metrics.timer:/etc/systemd/system",
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-gpu-power-limit:/usr/local/sbin",
        "--copy-in",
        f"{_STAGE_DIR}/mlgate-gpu-power-limit.service:/etc/systemd/system",
        "--copy-in",
        f"{_STAGE_DIR}/99-mlgate-cloud.cfg:/etc/cloud/cloud.cfg.d",
        "--copy-in",
        f"{_STAGE_DIR}/99-mlgate-sshd.conf:/etc/ssh/sshd_config.d",
    ]
    if spec.vendor == "nvidia":
        virt_cmd.extend(
            [
                "--copy-in",
                f"{_STAGE_DIR}/nvidia-mlgate.conf:/etc/modprobe.d",
            ]
        )
    if spec.image == "desktop":
        virt_cmd.extend(
            [
                "--copy-in",
                f"{_STAGE_DIR}/mlgate-desktop-init:/usr/local/sbin",
            ]
        )
    virt_cmd.extend(["--run", shlex.quote(customize_script)])

    try:
        _LOGGER.info("Template %d (%s): running virt-customize...", vmid, spec.name)
        await run_with_heartbeat(
            run_checked(
                runner,
                " ".join(virt_cmd),
                error_context=f"virt-customize failed for template {spec.name} ({vmid})",
            ),
            label=f"Template {vmid} ({spec.name}) virt-customize",
            logger=_LOGGER,
        )
        _LOGGER.info(
            "Template %d (%s): creating VM and importing disk...", vmid, spec.name
        )
        await run_checked(
            runner,
            (
                f"qm create {vmid} --name {shlex.quote(spec.name)} "
                "--memory 4096 --cores 2 --machine q35 --bios ovmf "
                "--scsihw virtio-scsi-single "
                "--net0 virtio,bridge=vmbr0,firewall=1 "
                "--serial0 socket --vga serial0 --agent enabled=1"
            ),
            error_context=f"qm create failed for template {spec.name} ({vmid})",
        )
        await run_with_heartbeat(
            run_checked(
                runner,
                f"qm importdisk {vmid} {shlex.quote(work_img)} local-zfs",
                error_context=f"qm importdisk failed for template {spec.name} ({vmid})",
            ),
            label=f"Template {vmid} ({spec.name}) qm importdisk",
            logger=_LOGGER,
        )
        await run_checked(
            runner,
            (
                f"qm set {vmid} "
                f"--scsi0 local-zfs:vm-{vmid}-disk-0,discard=on,iothread=1 "
                "--efidisk0 local-zfs:1,efitype=4m,pre-enrolled-keys=0 "
                "--ide2 local-zfs:cloudinit "
                "--boot order=scsi0"
            ),
            error_context=f"qm set failed for template {spec.name} ({vmid})",
        )
        await run_checked(
            runner,
            f"qm template {vmid}",
            error_context=f"qm template failed for {spec.name} ({vmid})",
        )
        _LOGGER.info("Template %d (%s): ready.", vmid, spec.name)
    finally:
        await runner.run(
            f"rm -f {shlex.quote(work_img)} {shlex.quote(customize_script)}"
        )


async def ensure_templates(
    runner: SshRunner,
    node_def: NodeDef,
    gpu_types: Mapping[str, GpuTypeDef],
) -> tuple[TemplateSpec, ...]:
    """Idempotently build Debian 13 VM templates required for ``node_def``."""
    specs = select_required_templates(node_def, gpu_types)

    missing_specs: list[TemplateSpec] = []
    for spec in specs:
        cfg_res = await runner.run(f"qm config {spec.vmid}")
        if cfg_res.exit_status == 0 and _is_matching_template(cfg_res.stdout, spec):
            continue
        missing_specs.append(spec)

    if not missing_specs:
        _LOGGER.info(
            "All required templates (%s) are already up to date.",
            ", ".join(str(s.vmid) for s in specs),
        )
        return specs

    _LOGGER.info(
        "Templates to build (%d/%d): %s",
        len(missing_specs),
        len(specs),
        ", ".join(f"{s.vmid}({s.name})" for s in missing_specs),
    )
    _LOGGER.info("Ensuring libguestfs-tools on Proxmox host...")
    await run_with_heartbeat(
        run_checked(
            runner,
            "command -v virt-customize >/dev/null 2>&1 "
            "|| (apt-get update -o DPkg::Lock::Timeout=180 "
            "&& DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y libguestfs-tools)",
            error_context="Failed to ensure libguestfs-tools on Proxmox host",
        ),
        label="Installing libguestfs-tools",
        logger=_LOGGER,
    )
    _LOGGER.info("Ensuring Debian 13 Cloud Image (%s)...", _BASE_IMG_PATH)
    await run_with_heartbeat(
        run_checked(
            runner,
            (
                f"install -d -m 0755 /var/lib/vz/template/iso && "
                f"(test -s {shlex.quote(_BASE_IMG_PATH)} "
                f"|| curl -fsSL -o {shlex.quote(_BASE_IMG_PATH)} {shlex.quote(_DEBIAN_13_IMG_URL)})"
            ),
            error_context="Failed to download Debian 13 Cloud Image",
        ),
        label="Downloading Debian 13 Cloud Image",
        logger=_LOGGER,
    )
    _LOGGER.info("Staging guest-init assets on Proxmox host...")
    await _stage_host_assets(runner)

    for idx, spec in enumerate(missing_specs, start=1):
        _LOGGER.info(
            "Building template %d/%d: %d (%s)...",
            idx,
            len(missing_specs),
            spec.vmid,
            spec.name,
        )
        await _build_single_template(runner, spec)

    return specs
