"""Loaders and renderers for guest VM scripts and systemd unit files."""

from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent


def load_guest_init_script() -> str:
    """Return contents of ``mlgate-guest-init.sh``."""
    return (_SCRIPT_DIR / "mlgate-guest-init.sh").read_text(encoding="utf-8")


def load_desktop_init_script() -> str:
    """Return contents of ``mlgate-desktop-init.sh``."""
    return (_SCRIPT_DIR / "mlgate-desktop-init.sh").read_text(encoding="utf-8")


def load_virtual_display_script() -> str:
    """Return contents of ``mlgate-virtual-display.sh``."""
    return (_SCRIPT_DIR / "mlgate-virtual-display.sh").read_text(encoding="utf-8")


def render_virtual_display_service() -> str:
    """Return systemd oneshot service unit enabling the headless DRM virtual display."""
    return (
        "[Unit]\n"
        "Description=Configure ml-gate headless DRM virtual display\n"
        "After=sys-kernel-debug.mount systemd-udev-settle.service\n"
        "Before=display-manager.service gdm.service gdm3.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/local/sbin/mlgate-virtual-display\n"
        "RemainAfterExit=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=graphical.target\n"
    )


def render_amdgpu_unbind_service() -> str:
    """Return systemd unit that cleanly unbinds ``amdgpu`` on VM shutdown.

    Mitigates AMD Ryzen APU (e.g. 8700G Radeon 780M) VFIO reset lockups across
    repeated VM stop/start cycles; no-op when no ``amdgpu`` device is bound.
    ``Before=`` ensures systemd stops display-manager and user sessions first
    (reverse shutdown order) before running ``ExecStop``.
    """
    return (
        "[Unit]\n"
        "Description=Unbind amdgpu PCI devices cleanly before VM shutdown\n"
        "Before=display-manager.service gdm.service gdm3.service systemd-user-sessions.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        "ExecStart=/bin/true\n"
        'ExecStop=/bin/sh -c \'for d in /sys/bus/pci/drivers/amdgpu/0000:*; do [ -e "$d" ] && printf "%s" "$(basename "$d")" > /sys/bus/pci/drivers/amdgpu/unbind || true; done\'\n'
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def load_gpu_metrics_script() -> str:
    """Return contents of ``mlgate-gpu-metrics.sh``."""
    return (_SCRIPT_DIR / "mlgate-gpu-metrics.sh").read_text(encoding="utf-8")


def load_gpu_power_limit_script() -> str:
    """Return contents of ``mlgate-gpu-power-limit.sh``."""
    return (_SCRIPT_DIR / "mlgate-gpu-power-limit.sh").read_text(encoding="utf-8")


def render_gpu_power_limit_service() -> str:
    """Return systemd oneshot service unit re-applying GPU power limits at boot."""
    return (
        "[Unit]\n"
        "Description=Apply ml-gate GPU power limits\n"
        "After=local-fs.target nvidia-persistenced.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/local/sbin/mlgate-gpu-power-limit --apply\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def render_gpu_metrics_service() -> str:
    """Return systemd oneshot service unit for GPU metrics collection."""
    return (
        "[Unit]\n"
        "Description=ml-gate VM GPU metrics exporter\n"
        "After=network.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "ExecStart=/usr/local/sbin/mlgate-gpu-metrics\n"
    )


def render_gpu_metrics_timer() -> str:
    """Return systemd 1-minute timer unit for GPU metrics collection."""
    return (
        "[Unit]\n"
        "Description=Run ml-gate VM GPU metrics exporter every minute\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=30s\n"
        "OnUnitActiveSec=60s\n"
        "AccuracySec=5s\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_sshd_dropin() -> str:
    """Return SSH daemon drop-in enforcing public-key-only authentication."""
    return (
        "# Managed by ml-gate node onboarding\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "ChallengeResponseAuthentication no\n"
    )


def render_cloud_init_disable_default_user() -> str:
    """Return cloud-init drop-in configuring Proxmox NoCloud-only fast boot."""
    return (
        "#cloud-config\n"
        "# Managed by ml-gate: cloud-init uses ciuser from Proxmox API instead\n"
        "users: []\n"
        "disable_root: true\n"
        "# Preserve existing SSH host keys when Proxmox regenerates cloud-init instance-id\n"
        "ssh_deletekeys: false\n"
        "# Restrict datasources to Proxmox CD-ROM drives so boot never probes cloud metadata URLs\n"
        "datasource_list: [ NoCloud, ConfigDrive, None ]\n"
        "apt_preserve_sources_list: true\n"
        "package_update: false\n"
        "package_upgrade: false\n"
    )


def render_guest_grub_boot_cfg() -> str:
    """Return GRUB drop-in eliminating menu wait timeout for faster guest boots."""
    return (
        "# Managed by ml-gate: skip GRUB menu delay for faster VM startup\n"
        "GRUB_TIMEOUT=0\n"
        "GRUB_RECORDFAIL_TIMEOUT=0\n"
        "GRUB_TIMEOUT_STYLE=hidden\n"
    )


def render_nvidia_modprobe_conf() -> str:
    """Return NVIDIA modprobe options allowing non-root GPU profiling."""
    return (
        "# Managed by ml-gate: allow non-admin GPU profiling inside tenant VMs\n"
        "options nvidia NVreg_RestrictProfilingToAdminUsers=0\n"
    )


def render_gdm_wait_config_dropin() -> str:
    """Return systemd drop-in deferring first-boot GDM start until desktop-init runs."""
    return (
        "# Managed by ml-gate: skip unconfigured first-boot GDM start before desktop-init\n"
        "[Unit]\n"
        "ConditionPathExists=/etc/gdm3/mlgate-configured\n"
    )


def render_desktop_dconf_profile() -> str:
    """Return system-wide dconf user profile referencing local overrides."""
    return "user-db:user\nsystem-db:local\n"


def render_desktop_dconf_defaults() -> str:
    """Return dconf defaults disabling screen lock/blanking and mirroring primary RDP."""
    return (
        "[org/gnome/desktop/session]\n"
        "idle-delay=uint32 0\n"
        "\n"
        "[org/gnome/desktop/screensaver]\n"
        "lock-enabled=false\n"
        "idle-activation-enabled=false\n"
        "\n"
        "[org/gnome/settings-daemon/plugins/power]\n"
        "sleep-inactive-ac-type='nothing'\n"
        "sleep-inactive-battery-type='nothing'\n"
        "\n"
        "[org/gnome/desktop/remote-desktop/rdp]\n"
        "screen-share-mode='mirror-primary'\n"
    )
