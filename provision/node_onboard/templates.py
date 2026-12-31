"""Debian 13 (Trixie) Proxmox VM template selection, rotation, and idempotent builder."""

import logging
import re
import shlex
from collections.abc import Mapping, Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime

from mlgate_core.errors import ExternalServiceError, StateError, ValidationError
from mlgate_core.machines import GpuTypeDef, GpuVendor, NodeDef
from mlgate_core.types import (
    BuiltTemplateInfo,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
    VmImage,
)
from provision.node_onboard.scripts import (
    load_desktop_init_script,
    load_gpu_metrics_script,
    load_gpu_power_limit_script,
    load_guest_init_script,
    load_virtual_display_script,
    render_amdgpu_unbind_service,
    render_cloud_init_disable_default_user,
    render_desktop_dconf_defaults,
    render_desktop_dconf_profile,
    render_gdm_wait_config_dropin,
    render_gpu_metrics_service,
    render_gpu_metrics_timer,
    render_gpu_power_limit_service,
    render_guest_grub_boot_cfg,
    render_nvidia_modprobe_conf,
    render_sshd_dropin,
    render_virtual_display_service,
)
from provision.node_onboard.ssh import (
    SshRunner,
    run_checked,
    run_with_heartbeat,
    write_remote_file,
)

_LOGGER = logging.getLogger("provision.node_onboard")

TEMPLATE_VMID_MIN = 9000
TEMPLATE_VMID_MAX = 9099
ROTATION_VMID_START = 9020
TEMPLATE_NAME_PREFIX = "tpl-debian-"

_DEBIAN_13_IMG_FILENAME = "debian-13-generic-amd64.qcow2"
_DEBIAN_13_BASE_URL = "https://cloud.debian.org/images/cloud/trixie/latest"
_DEBIAN_13_IMG_URL = f"{_DEBIAN_13_BASE_URL}/{_DEBIAN_13_IMG_FILENAME}"
_DEBIAN_13_SHA512SUMS_URL = f"{_DEBIAN_13_BASE_URL}/SHA512SUMS"
_BASE_IMG_PATH = f"/var/lib/vz/template/iso/{_DEBIAN_13_IMG_FILENAME}"
_STAGE_DIR = "/var/lib/mlgate-templates"
_MAX_VIRT_CUSTOMIZE_SMP = 4
_DEFAULT_VIRT_CUSTOMIZE_SMP = 2

_ZFS_BASE_ORIGIN_RE = re.compile(r"(?:^|/)base-(\d+)-disk-\d+(?:@|$)")
_SHA512_HEX_RE = re.compile(r"^[0-9a-fA-F]{128}$")
_SAFE_LABEL_RE = re.compile(r"[^a-z0-9-]+")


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


def template_slot_key(spec: TemplateSpec) -> str:
    """Return canonical ``'<image>:<vendor>'`` slot key for ``spec``."""
    return f"{spec.image}:{spec.vendor}"


def format_template_revision_tag(revision: str) -> str:
    """Format an ISO-8601 or freeform revision string into a DNS-safe tag."""
    try:
        parsed = datetime.fromisoformat(revision)
    except ValueError:
        cleaned = _SAFE_LABEL_RE.sub("-", revision.lower()).strip("-")
        return cleaned[:16].rstrip("-") or "rev"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    return parsed.strftime("%Y%m%d-%H%M%S")


def render_generation_template_name(spec: TemplateSpec, revision: str) -> str:
    """Build a Proxmox DNS-label-safe template name for a rebuilt generation."""
    tag = format_template_revision_tag(revision)
    candidate = f"{spec.name}-{tag}"
    return candidate[:63].rstrip("-")


def parse_qm_list_vmids(qm_list_stdout: str) -> set[int]:
    """Parse existing VMIDs from ``qm list`` tabular output."""
    vmids: set[int] = set()
    for line in qm_list_stdout.splitlines():
        parts = line.strip().split()
        if parts and parts[0].isdigit():
            vmids.add(int(parts[0]))
    return vmids


def allocate_template_vmid(spec: TemplateSpec, used_vmids: AbstractSet[int]) -> int:
    """Allocate a free reserved VMID in ``9000..9099`` for ``spec``."""
    if spec.vmid not in used_vmids:
        return spec.vmid
    for candidate in range(ROTATION_VMID_START, TEMPLATE_VMID_MAX + 1):
        if candidate not in used_vmids:
            return candidate
    raise StateError(
        f"No free template VMID available in {TEMPLATE_VMID_MIN}..{TEMPLATE_VMID_MAX} "
        f"for {spec.name}"
    )


def is_managed_template_config(qm_config_stdout: str) -> bool:
    """Return whether ``qm config`` describes an ``ml-gate`` managed Debian template."""
    has_template = False
    has_managed_name = False
    for line in qm_config_stdout.splitlines():
        stripped = line.strip()
        if stripped == "template: 1":
            has_template = True
        elif stripped.startswith("name:"):
            name_val = stripped.removeprefix("name:").strip()
            if name_val.startswith(TEMPLATE_NAME_PREFIX):
                has_managed_name = True
    return has_template and has_managed_name


def find_template_vmids_with_clones(zfs_origins_stdout: str) -> set[int]:
    """Extract template VMIDs still referenced as ZFS clone origins."""
    referenced: set[int] = set()
    for line in zfs_origins_stdout.splitlines():
        origin = line.strip()
        if not origin or origin == "-":
            continue
        match = _ZFS_BASE_ORIGIN_RE.search(origin)
        if match is not None:
            referenced.add(int(match.group(1)))
    return referenced


def parse_sha512sums_entry(sums_text: str, filename: str) -> str | None:
    """Extract the expected SHA-512 hex digest for ``filename`` from ``SHA512SUMS``."""
    for line in sums_text.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) != 2:
            continue
        digest, raw_name = parts[0], parts[1].strip()
        clean_name = raw_name.lstrip("*").removeprefix("./")
        if clean_name == filename and _SHA512_HEX_RE.match(digest):
            return digest.lower()
    return None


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


def _render_desktop_layer_lines() -> list[str]:
    """Return shell commands adding desktop GUI, RDP, and Sunshine layers."""
    return [
        "dpkg --add-architecture i386",
        "apt-get update",
        "apt-get install -y --no-install-recommends "
        "gdm3 gnome-session gnome-shell nautilus gnome-terminal "
        "gnome-remote-desktop gnome-keyring firefox-esr openssl "
        "libcap2-bin dconf-cli libgl1:i386 "
        "firmware-amd-graphics mesa-va-drivers mesa-vulkan-drivers",
        'SUNSHINE_URL="$(curl -fsSL https://api.github.com/repos/LizardByte/Sunshine/releases/latest '
        "| jq -r '.assets[] | select(.name | test(\"debian[-]?trixie[_-]amd64\\\\.deb$\")) | .browser_download_url' "
        '| head -n 1)" '
        '&& [ -n "$SUNSHINE_URL" ] '
        '&& curl -fsSL -o /tmp/sunshine.deb "$SUNSHINE_URL" '
        "&& apt-get install -y /tmp/sunshine.deb && rm -f /tmp/sunshine.deb",
        'setcap cap_sys_admin,cap_sys_nice+p "$(readlink -f "$(command -v sunshine)")"',
        "dconf update || true",
        "systemctl enable mlgate-virtual-display.service mlgate-amdgpu-unbind.service",
    ]


def _render_customize_script(
    spec: TemplateSpec, *, base_already_customized: bool = False
) -> str:
    """Build inside-image customization shell script run via ``virt-customize``."""
    cleanup_lines = [
        "apt-get autoremove -y --purge",
        "apt-get clean",
        "cloud-init clean --logs || true",
        "truncate -s 0 /etc/machine-id",
        "rm -f /etc/ssh/ssh_host_*",
    ]

    if base_already_customized and spec.image == "desktop":
        lines = [
            "#!/bin/sh",
            "set -eu",
            "export DEBIAN_FRONTEND=noninteractive",
            *_render_desktop_layer_lines(),
            *cleanup_lines,
        ]
        return "\n".join(lines) + "\n"

    lines = [
        "#!/bin/sh",
        "set -eu",
        "export DEBIAN_FRONTEND=noninteractive",
        "if [ -f /etc/apt/sources.list.d/debian.sources ]; then "
        "sed -i -E 's/^Components:.*$/Components: main contrib non-free non-free-firmware/' "
        "/etc/apt/sources.list.d/debian.sources; "
        "elif [ -f /etc/apt/sources.list ]; then "
        "sed -i -E 's/(trixie(-updates|-security)?[[:space:]]+)main.*$/\\1main contrib non-free non-free-firmware/' "
        "/etc/apt/sources.list; fi",
        "apt-get update",
        'apt-get -y -o Dpkg::Options::="--force-confdef" '
        '-o Dpkg::Options::="--force-confold" dist-upgrade',
        "apt-get install -y qemu-guest-agent openssh-server cloud-init",
        "systemctl enable qemu-guest-agent",
        "systemctl enable ssh || systemctl enable sshd || true",
        "apt-get install -y --no-install-recommends "
        "ca-certificates curl wget git git-lfs gnupg lsb-release "
        "tmux vim htop nvtop jq rsync unzip build-essential "
        "cifs-utils prometheus-node-exporter python3",
        "install -d -m 0755 /var/lib/prometheus/node-exporter",
    ]
    if spec.vendor == "nvidia":
        lines.append("apt-get install -y linux-headers-amd64 dkms")

    lines.extend(
        [
            "curl -fsSL -o /tmp/uv-install.sh https://astral.sh/uv/install.sh "
            "&& env UV_INSTALL_DIR=/usr/local/bin sh /tmp/uv-install.sh "
            "&& rm -f /tmp/uv-install.sh",
            "install -d -m 0755 /etc/apt/keyrings /usr/share/keyrings",
            "curl -fsSL -o /tmp/docker.asc https://download.docker.com/linux/debian/gpg "
            "&& gpg --batch --yes --dearmor -o /etc/apt/keyrings/docker.gpg /tmp/docker.asc "
            "&& rm -f /tmp/docker.asc",
            'echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] '
            'https://download.docker.com/linux/debian trixie stable" '
            "> /etc/apt/sources.list.d/docker.list",
        ]
    )
    if spec.vendor == "nvidia":
        lines.extend(
            [
                "curl -fsSL -o /tmp/cuda-keyring.deb "
                "https://developer.download.nvidia.com/compute/cuda/repos/debian13/x86_64/cuda-keyring_1.1-1_all.deb "
                "&& dpkg -i /tmp/cuda-keyring.deb && rm -f /tmp/cuda-keyring.deb",
                "curl -fsSL -o /tmp/nvctk.asc https://nvidia.github.io/libnvidia-container/gpgkey "
                "&& gpg --batch --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg /tmp/nvctk.asc "
                "&& rm -f /tmp/nvctk.asc",
                "curl -fsSL -o /tmp/nvctk.list https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list "
                "&& sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' /tmp/nvctk.list "
                "> /etc/apt/sources.list.d/nvidia-container-toolkit.list "
                "&& rm -f /tmp/nvctk.list",
            ]
        )
    if spec.image == "desktop":
        lines.append("dpkg --add-architecture i386")

    lines.extend(
        [
            "apt-get update",
            "apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin",
            "systemctl enable docker prometheus-node-exporter mlgate-gpu-metrics.timer mlgate-gpu-power-limit.service",
        ]
    )
    if spec.vendor == "nvidia":
        lines.extend(
            [
                "apt-get install -y nvidia-open",
                'for kver in /lib/modules/*; do [ -d "$kver/build" ] && dkms autoinstall -k "$(basename "$kver")" || true; done',
                "systemctl enable nvidia-persistenced || true",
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
        # i386 architecture and apt-get update were already applied above.
        lines.extend(_render_desktop_layer_lines()[2:])

    lines.append("update-grub || true")
    lines.extend(cleanup_lines)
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
        f"{_STAGE_DIR}/mlgate-virtual-display",
        load_virtual_display_script(),
        mode="0755",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-virtual-display.service",
        render_virtual_display_service(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/mlgate-amdgpu-unbind.service",
        render_amdgpu_unbind_service(),
        mode="0644",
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
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/10-mlgate-wait-config.conf",
        render_gdm_wait_config_dropin(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/dconf-profile/user",
        render_desktop_dconf_profile(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/00-mlgate-desktop",
        render_desktop_dconf_defaults(),
        mode="0644",
    )
    await write_remote_file(
        runner,
        f"{_STAGE_DIR}/99-mlgate-boot.cfg",
        render_guest_grub_boot_cfg(),
        mode="0644",
    )


async def _detect_virt_customize_smp(runner: SshRunner) -> int:
    """Detect host CPU count to speed up DKMS/dpkg inside ``virt-customize``."""
    res = await runner.run("nproc")
    if res.exit_status == 0:
        raw = res.stdout.strip()
        if raw.isdigit():
            return max(1, min(int(raw), _MAX_VIRT_CUSTOMIZE_SMP))
    return _DEFAULT_VIRT_CUSTOMIZE_SMP


async def _build_single_template(
    runner: SshRunner,
    spec: TemplateSpec,
    *,
    smp: int = _DEFAULT_VIRT_CUSTOMIZE_SMP,
    base_work_img: str | None = None,
    preserve_work_img: bool = False,
) -> str | None:
    vmid = spec.vmid
    cfg_res = await runner.run(f"qm config {vmid}")
    if cfg_res.exit_status == 0:
        if _is_matching_template(cfg_res.stdout, spec):
            return None
        await runner.run(f"qm stop {vmid} || true")
        await run_checked(
            runner,
            f"qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 1",
            error_context=f"Failed to clean stale VM {vmid} before template build",
        )

    work_img = f"{_STAGE_DIR}/work-{vmid}.img"
    customize_script = f"{_STAGE_DIR}/customize-{vmid}.sh"
    virt_log = f"{_STAGE_DIR}/virt-customize-{vmid}.log"
    use_delta = base_work_img is not None and spec.image == "desktop"
    await write_remote_file(
        runner,
        customize_script,
        _render_customize_script(spec, base_already_customized=use_delta),
        mode="0755",
    )
    if use_delta and base_work_img is not None:
        await run_checked(
            runner,
            f"mv -f {shlex.quote(base_work_img)} {shlex.quote(work_img)}",
            error_context=f"Failed to reuse default work image for {spec.name}",
        )
    else:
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
        "-v",
        "--smp",
        str(max(1, smp)),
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
        "--mkdir",
        "/etc/default/grub.d",
        "--copy-in",
        f"{_STAGE_DIR}/99-mlgate-boot.cfg:/etc/default/grub.d",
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
                "--copy-in",
                f"{_STAGE_DIR}/mlgate-virtual-display:/usr/local/sbin",
                "--copy-in",
                f"{_STAGE_DIR}/mlgate-virtual-display.service:/etc/systemd/system",
                "--copy-in",
                f"{_STAGE_DIR}/mlgate-amdgpu-unbind.service:/etc/systemd/system",
                "--mkdir",
                "/etc/systemd/system/gdm3.service.d",
                "--copy-in",
                f"{_STAGE_DIR}/10-mlgate-wait-config.conf:/etc/systemd/system/gdm3.service.d",
                "--mkdir",
                "/etc/dconf/profile",
                "--copy-in",
                f"{_STAGE_DIR}/dconf-profile/user:/etc/dconf/profile",
                "--mkdir",
                "/etc/dconf/db/local.d",
                "--copy-in",
                f"{_STAGE_DIR}/00-mlgate-desktop:/etc/dconf/db/local.d",
            ]
        )
    virt_cmd.extend(["--run", shlex.quote(customize_script)])

    keep_work_img = False
    try:
        _LOGGER.info(
            "Template %d (%s): running virt-customize (smp=%d%s)...",
            vmid,
            spec.name,
            smp,
            ", incremental" if use_delta else "",
        )
        virt_shell_cmd = (
            f"{' '.join(virt_cmd)} > {shlex.quote(virt_log)} 2>&1 "
            f"|| (tail -n 60 {shlex.quote(virt_log)} >&2; exit 1)"
        )
        await run_with_heartbeat(
            run_checked(
                runner,
                virt_shell_cmd,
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
                "--memory 4096 --cores 2 --cpu host --machine q35 --bios ovmf "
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
        keep_work_img = preserve_work_img
        return work_img if keep_work_img else None
    finally:
        cleanup_paths = [shlex.quote(customize_script), shlex.quote(virt_log)]
        if not keep_work_img:
            cleanup_paths.append(shlex.quote(work_img))
        await runner.run(f"rm -f {' '.join(cleanup_paths)}")


async def _ensure_libguestfs(runner: SshRunner) -> None:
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


async def _ensure_base_image(runner: SshRunner, *, refresh: bool) -> None:
    await run_checked(
        runner,
        "install -d -m 0755 /var/lib/vz/template/iso",
        error_context="Failed to create ISO template directory",
    )
    if not refresh:
        exists_res = await runner.run(f"test -s {shlex.quote(_BASE_IMG_PATH)}")
        if exists_res.exit_status == 0:
            return

    expected_sha512: str | None = None
    sums_res = await runner.run(f"curl -fsSL {shlex.quote(_DEBIAN_13_SHA512SUMS_URL)}")
    if sums_res.exit_status == 0:
        expected_sha512 = parse_sha512sums_entry(
            sums_res.stdout, _DEBIAN_13_IMG_FILENAME
        )
    if expected_sha512 is None:
        _LOGGER.warning(
            "Unable to fetch Debian 13 SHA512SUMS; downloading image without checksum match."
        )

    if expected_sha512 is not None:
        local_sum_res = await runner.run(
            f"test -s {shlex.quote(_BASE_IMG_PATH)} && sha512sum {shlex.quote(_BASE_IMG_PATH)}"
        )
        if local_sum_res.exit_status == 0:
            local_parts = local_sum_res.stdout.strip().split()
            if local_parts and local_parts[0].lower() == expected_sha512:
                _LOGGER.info(
                    "Debian 13 Cloud Image (%s) already matches latest SHA-512.",
                    _BASE_IMG_PATH,
                )
                return

    tmp_img = f"{_BASE_IMG_PATH}.tmp"
    _LOGGER.info("Downloading Debian 13 Cloud Image (%s)...", _BASE_IMG_PATH)
    try:
        await run_with_heartbeat(
            run_checked(
                runner,
                f"curl -fsSL -o {shlex.quote(tmp_img)} {shlex.quote(_DEBIAN_13_IMG_URL)}",
                error_context="Failed to download Debian 13 Cloud Image",
            ),
            label="Downloading Debian 13 Cloud Image",
            logger=_LOGGER,
        )
        if expected_sha512 is not None:
            verify_res = await run_checked(
                runner,
                f"sha512sum {shlex.quote(tmp_img)}",
                error_context="Failed to compute SHA-512 of downloaded Debian 13 Cloud Image",
            )
            actual_parts = verify_res.stdout.strip().split()
            actual_sha = actual_parts[0].lower() if actual_parts else ""
            if actual_sha != expected_sha512:
                raise ExternalServiceError(
                    "Downloaded Debian 13 Cloud Image SHA-512 mismatch "
                    f"(expected {expected_sha512[:16]}..., got {actual_sha[:16]}...)"
                )
        await run_checked(
            runner,
            f"mv -f {shlex.quote(tmp_img)} {shlex.quote(_BASE_IMG_PATH)}",
            error_context="Failed to install downloaded Debian 13 Cloud Image",
        )
    except Exception:
        await runner.run(f"rm -f {shlex.quote(tmp_img)}")
        raise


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
    await _ensure_libguestfs(runner)
    await _ensure_base_image(runner, refresh=False)
    _LOGGER.info("Staging guest-init assets on Proxmox host...")
    await _stage_host_assets(runner)
    smp = await _detect_virt_customize_smp(runner)

    desktop_vendors = {s.vendor for s in missing_specs if s.image == "desktop"}
    preserved_bases: dict[GpuVendor, str] = {}
    try:
        for idx, spec in enumerate(missing_specs, start=1):
            _LOGGER.info(
                "Building template %d/%d: %d (%s)...",
                idx,
                len(missing_specs),
                spec.vmid,
                spec.name,
            )
            base_img = (
                preserved_bases.pop(spec.vendor, None)
                if spec.image == "desktop"
                else None
            )
            preserved = await _build_single_template(
                runner,
                spec,
                smp=smp,
                base_work_img=base_img,
                preserve_work_img=(
                    spec.image == "default" and spec.vendor in desktop_vendors
                ),
            )
            if preserved is not None:
                preserved_bases[spec.vendor] = preserved
    finally:
        for leftover in preserved_bases.values():
            await runner.run(f"rm -f {shlex.quote(leftover)}")

    return specs


async def cleanup_unused_templates(
    runner: SshRunner,
    *,
    active_vmids: Mapping[str, int],
    protected_vmids: AbstractSet[int] = frozenset(),
) -> TemplateCleanupOutcome:
    """Destroy old managed Debian templates in ``9000..9099`` with zero ZFS clones."""
    keep_vmids = set(active_vmids.values()) | set(protected_vmids)
    qm_list_res = await run_checked(
        runner,
        "qm list",
        error_context="Failed to list Proxmox VMs during template cleanup",
    )
    candidates = sorted(
        vmid
        for vmid in parse_qm_list_vmids(qm_list_res.stdout)
        if TEMPLATE_VMID_MIN <= vmid <= TEMPLATE_VMID_MAX and vmid not in keep_vmids
    )
    if not candidates:
        return TemplateCleanupOutcome()

    zfs_res = await run_checked(
        runner,
        "zfs list -H -o origin",
        error_context="Failed to inspect ZFS clone origins during template cleanup",
    )
    busy_vmids = find_template_vmids_with_clones(zfs_res.stdout)

    removed: list[int] = []
    retained: list[int] = []
    for vmid in candidates:
        cfg_res = await runner.run(f"qm config {vmid}")
        if cfg_res.exit_status != 0 or not is_managed_template_config(cfg_res.stdout):
            continue
        if vmid in busy_vmids:
            retained.append(vmid)
            continue
        destroy_res = await runner.run(
            f"qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 1"
        )
        if destroy_res.exit_status == 0:
            _LOGGER.info("Garbage-collected unused template VMID %d.", vmid)
            removed.append(vmid)
        else:
            _LOGGER.warning(
                "Retaining old template VMID %d (destroy failed: %s)",
                vmid,
                destroy_res.stderr.strip() or f"exit {destroy_res.exit_status}",
            )
            retained.append(vmid)

    return TemplateCleanupOutcome(
        removed_vmids=tuple(removed),
        retained_vmids=tuple(retained),
    )


async def rebuild_templates(
    runner: SshRunner,
    node_def: NodeDef,
    gpu_types: Mapping[str, GpuTypeDef],
    *,
    active_vmids: Mapping[str, int],
    revision: str,
) -> TemplateRebuildOutcome:
    """Build fresh Debian 13 templates on unused reserved VMIDs without disrupting active ones."""
    specs = select_required_templates(node_def, gpu_types)
    protected_vmids = set(active_vmids.values()) | {
        spec.vmid for spec in specs if template_slot_key(spec) not in active_vmids
    }

    # Reclaim unreferenced older generations before allocating new VMIDs.
    try:
        await cleanup_unused_templates(
            runner, active_vmids=active_vmids, protected_vmids=protected_vmids
        )
    except Exception as exc:
        _LOGGER.warning("Pre-rebuild template cleanup skipped: %s", exc)

    qm_list_res = await run_checked(
        runner,
        "qm list",
        error_context="Failed to list Proxmox VMs before template rebuild",
    )
    used_vmids = parse_qm_list_vmids(qm_list_res.stdout) | protected_vmids

    planned: list[TemplateSpec] = []
    for spec in specs:
        new_vmid = allocate_template_vmid(spec, used_vmids)
        used_vmids.add(new_vmid)
        planned.append(
            TemplateSpec(
                vmid=new_vmid,
                name=render_generation_template_name(spec, revision),
                image=spec.image,
                vendor=spec.vendor,
            )
        )

    await _ensure_libguestfs(runner)
    await _ensure_base_image(runner, refresh=True)
    _LOGGER.info("Staging guest-init assets on Proxmox host...")
    await _stage_host_assets(runner)
    smp = await _detect_virt_customize_smp(runner)

    created_vmids: list[int] = []
    built_infos: list[BuiltTemplateInfo] = []
    new_active: dict[str, int] = {}
    desktop_vendors = {s.vendor for s in planned if s.image == "desktop"}
    preserved_bases: dict[GpuVendor, str] = {}
    try:
        for idx, build_spec in enumerate(planned, start=1):
            _LOGGER.info(
                "Rebuilding template %d/%d: %d (%s)...",
                idx,
                len(planned),
                build_spec.vmid,
                build_spec.name,
            )
            created_vmids.append(build_spec.vmid)
            base_img = (
                preserved_bases.pop(build_spec.vendor, None)
                if build_spec.image == "desktop"
                else None
            )
            preserved = await _build_single_template(
                runner,
                build_spec,
                smp=smp,
                base_work_img=base_img,
                preserve_work_img=(
                    build_spec.image == "default"
                    and build_spec.vendor in desktop_vendors
                ),
            )
            if preserved is not None:
                preserved_bases[build_spec.vendor] = preserved
            new_active[template_slot_key(build_spec)] = build_spec.vmid
            built_infos.append(
                BuiltTemplateInfo(
                    vmid=build_spec.vmid,
                    name=build_spec.name,
                    image=build_spec.image,
                    vendor=build_spec.vendor,
                )
            )
    except Exception:
        for stale_vmid in created_vmids:
            await runner.run(f"qm stop {stale_vmid} >/dev/null 2>&1 || true")
            await runner.run(
                f"qm destroy {stale_vmid} --purge 1 --destroy-unreferenced-disks 1 >/dev/null 2>&1 || true"
            )
        raise
    finally:
        for leftover in preserved_bases.values():
            await runner.run(f"rm -f {shlex.quote(leftover)}")

    return TemplateRebuildOutcome(
        revision=revision,
        active_vmids=new_active,
        built_templates=tuple(built_infos),
    )
