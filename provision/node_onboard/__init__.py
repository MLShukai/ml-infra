"""Automated Proxmox VE standalone node onboarding package."""

from provision.node_onboard.gpu_unlock import (
    GPU_UNLOCK_COMMIT,
    GPU_UNLOCK_REPO_URL,
    ensure_gpu_unlock_installed,
    is_supported_gpu_unlock_device,
    select_gpu_unlock_targets,
)
from provision.node_onboard.onboard import (
    ProxmoxNodeProvisioner,
    SleepFn,
    SshRunnerFactory,
    validate_node_inventory,
)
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
from provision.node_onboard.ssh import AsyncSshRunner, SshResult, SshRunner
from provision.node_onboard.storage import (
    LvmThinLayout,
    RealpathFn,
    check_safe_extra_disk,
    compute_lvmthin_layout,
    ensure_extra_pools,
    parse_rpool_devices,
)
from provision.node_onboard.templates import (
    TemplateSpec,
    ensure_templates,
    select_required_templates,
)
from provision.node_onboard.vfio import (
    configure_vfio,
    detect_cpu_vendor,
    merge_etc_modules,
    merge_grub_cmdline,
    merge_kernel_cmdline,
    render_blacklist_conf,
    render_vfio_conf,
    select_vfio_pci_ids,
)

__all__ = [
    "AsyncSshRunner",
    "GPU_UNLOCK_COMMIT",
    "GPU_UNLOCK_REPO_URL",
    "LvmThinLayout",
    "ProxmoxNodeProvisioner",
    "RealpathFn",
    "SleepFn",
    "SshResult",
    "SshRunner",
    "SshRunnerFactory",
    "TemplateSpec",
    "check_safe_extra_disk",
    "compute_lvmthin_layout",
    "configure_vfio",
    "detect_cpu_vendor",
    "ensure_extra_pools",
    "ensure_gpu_unlock_installed",
    "ensure_templates",
    "is_supported_gpu_unlock_device",
    "load_desktop_init_script",
    "load_gpu_metrics_script",
    "load_gpu_power_limit_script",
    "load_guest_init_script",
    "merge_etc_modules",
    "merge_grub_cmdline",
    "merge_kernel_cmdline",
    "parse_rpool_devices",
    "render_blacklist_conf",
    "render_cloud_init_disable_default_user",
    "render_gpu_metrics_service",
    "render_gpu_metrics_timer",
    "render_gpu_power_limit_service",
    "render_nvidia_modprobe_conf",
    "render_sshd_dropin",
    "render_vfio_conf",
    "select_gpu_unlock_targets",
    "select_required_templates",
    "select_vfio_pci_ids",
    "validate_node_inventory",
]
