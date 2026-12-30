"""IOMMU & VFIO configuration with explicit BMC/ASPEED/Matrox exclusion."""

import re
import shlex
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal

from mlgate_core.errors import StateError
from mlgate_core.machines import (
    GpuTypeDef,
    NodeDef,
    node_wants_gpu_unlock,
    normalize_pci_address,
)
from provision.node_onboard.gpu_unlock import (
    ensure_gpu_unlock_installed,
    select_gpu_unlock_targets,
)
from provision.node_onboard.ssh import SshRunner, run_checked, write_remote_file

_REQUIRED_MODULES: tuple[str, ...] = ("vfio", "vfio_iommu_type1", "vfio_pci")
_BLACKLIST_DRIVERS: tuple[str, ...] = (
    "nouveau",
    "nvidia",
    "nvidiafb",
    "amdgpu",
    "radeon",
)
_INTEL_BLACKLIST_DRIVERS: tuple[str, ...] = ("i915", "xe")
_IGPU_D3COLD_UDEV_RULE_PATH = "/etc/udev/rules.d/99-mlgate-igpu-d3cold.rules"
_EXCLUDED_VENDORS: frozenset[str] = frozenset({"1a03", "102b"})
_GPU_VENDORS: frozenset[str] = frozenset({"10de", "1002"})
_DISPLAY_CLASSES: frozenset[str] = frozenset({"0300", "0302", "0380"})
_AUDIO_CLASSES: frozenset[str] = frozenset({"0403"})

_LSPCI_LINE_RE = re.compile(
    r"^(?P<addr>[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+"
    r".*?\[(?P<cls>[0-9a-fA-F]{4})\]:\s+(?P<desc>.*?)\s+"
    r"\[(?P<ven>[0-9a-fA-F]{4}):(?P<dev>[0-9a-fA-F]{4})\](?:\s|$)"
)
_GRUB_CMDLINE_RE = re.compile(
    r'^(GRUB_CMDLINE_LINUX_DEFAULT=)(["\'])(.*?)\2(\s*)$',
    re.MULTILINE,
)


def _normalize_pci_addr(addr: str) -> str:
    cleaned = addr.strip().lower()
    if len(cleaned) >= 7 and cleaned[2] == ":":
        return f"0000:{cleaned}"
    return cleaned


def _pci_slot(addr: str) -> str:
    norm = _normalize_pci_addr(addr)
    return norm.rsplit(".", 1)[0] if "." in norm else norm


def detect_cpu_vendor(cpuinfo_text: str) -> Literal["intel", "amd"]:
    """Detect CPU vendor (``intel`` or ``amd``) from ``/proc/cpuinfo``."""
    lowered = cpuinfo_text.lower()
    if "genuineintel" in lowered:
        return "intel"
    if "authenticamd" in lowered:
        return "amd"
    raise StateError("Unsupported or unknown CPU vendor in /proc/cpuinfo")


def merge_kernel_cmdline(
    current: str,
    cpu_vendor: Literal["intel", "amd"],
    *,
    gpu_unlock_targets: Sequence[str] = (),
) -> tuple[str, bool]:
    """Ensure IOMMU flags and optional ``gpu_unlock.targets=`` in a kernel cmdline string."""
    iommu_flag = "intel_iommu=on" if cpu_vendor == "intel" else "amd_iommu=on"
    opposite_prefix = "amd_iommu=" if cpu_vendor == "intel" else "intel_iommu="
    tokens = [tok for tok in current.strip().split() if tok]
    filtered = [
        tok
        for tok in tokens
        if not tok.startswith(opposite_prefix)
        and not tok.startswith(f"{iommu_flag.split('=', 1)[0]}=")
        and not tok.startswith("iommu=")
        and not tok.startswith("gpu_unlock.targets=")
    ]
    desired = [*filtered, iommu_flag, "iommu=pt"]
    normalized_targets = [t.strip().lower() for t in gpu_unlock_targets if t.strip()]
    if normalized_targets:
        desired.append(f"gpu_unlock.targets={','.join(normalized_targets)}")
    new_line = " ".join(desired)
    old_norm = " ".join(tokens)
    return (new_line + "\n", new_line != old_norm)


def merge_grub_cmdline(
    grub_text: str,
    cpu_vendor: Literal["intel", "amd"],
    *,
    gpu_unlock_targets: Sequence[str] = (),
) -> tuple[str, bool]:
    """Update ``GRUB_CMDLINE_LINUX_DEFAULT`` idempotently."""
    match = _GRUB_CMDLINE_RE.search(grub_text)
    if match is None:
        new_cmdline, _ = merge_kernel_cmdline(
            "", cpu_vendor, gpu_unlock_targets=gpu_unlock_targets
        )
        appended = f'{grub_text.rstrip()}\nGRUB_CMDLINE_LINUX_DEFAULT="{new_cmdline.strip()}"\n'
        return appended.lstrip("\n"), True

    existing_val = match.group(3)
    merged_val, changed = merge_kernel_cmdline(
        existing_val, cpu_vendor, gpu_unlock_targets=gpu_unlock_targets
    )
    if not changed:
        return grub_text, False

    replacement = f'{match.group(1)}"{merged_val.strip()}"{match.group(4)}'
    updated = grub_text[: match.start()] + replacement + grub_text[match.end() :]
    return updated, True


def merge_etc_modules(current: str) -> tuple[str, bool]:
    """Ensure ``vfio``, ``vfio_iommu_type1``, and ``vfio_pci`` exist in ``/etc/modules``."""
    lines = current.splitlines()
    present = {
        line.strip().split("#", 1)[0].strip()
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    }
    missing = [mod for mod in _REQUIRED_MODULES if mod not in present]
    if not missing:
        return current, False
    updated_lines = list(lines)
    updated_lines.extend(missing)
    return "\n".join(updated_lines) + "\n", True


def render_blacklist_conf(*, include_intel: bool = False) -> str:
    """Render ``/etc/modprobe.d/mlgate-blacklist.conf`` blacklisting host GPU drivers."""
    lines = ["# Managed by ml-gate node onboarding"]
    for driver in _BLACKLIST_DRIVERS:
        lines.append(f"blacklist {driver}")
    if include_intel:
        for driver in _INTEL_BLACKLIST_DRIVERS:
            lines.append(f"blacklist {driver}")
    return "\n".join(lines) + "\n"


def render_igpu_d3cold_udev_rule(pci_address: str) -> str:
    """Render udev rule disabling PCI D3cold for an AMD iGPU to mitigate VFIO reset lockups."""
    norm = normalize_pci_address(pci_address, field_name="desktop_display_pci")
    return (
        "# Managed by ml-gate node onboarding: prevent AMD iGPU D3cold lockup across VM restarts\n"
        f'ACTION=="add", SUBSYSTEM=="pci", KERNEL=="{norm}", ATTR{{d3cold_allowed}}="0"\n'
    )


def _find_pci_vendor(lspci_dnn_output: str, pci_address: str | None) -> str | None:
    if not pci_address:
        return None
    target = _normalize_pci_addr(pci_address)
    for raw_line in lspci_dnn_output.splitlines():
        match = _LSPCI_LINE_RE.match(raw_line.strip())
        if match is None:
            continue
        if _normalize_pci_addr(match.group("addr")) == target:
            return match.group("ven").lower()
    return None


def select_vfio_pci_ids(
    lspci_dnn_output: str,
    *,
    pci_devices: tuple[str, ...] = (),
    desktop_display_pci: str | None = None,
) -> tuple[str, ...]:
    """Extract GPU PCI ``vendor:device`` IDs from ``lspci -Dnn`` excluding BMC/ASPEED."""
    allowed_addrs = {_normalize_pci_addr(p) for p in pci_devices}
    allowed_slots = {_pci_slot(p) for p in pci_devices}
    display_addr = (
        _normalize_pci_addr(desktop_display_pci) if desktop_display_pci else None
    )
    display_slot = _pci_slot(desktop_display_pci) if desktop_display_pci else None

    parsed_rows: list[tuple[str, str, str, str, str, str]] = []
    # Track (pci_slot, vendor) for each selected GPU so companion HDMI audio
    # functions of the same GPU are included while unrelated APU functions on
    # the same slot (e.g. Ryzen 8700G 1022:* USB xHCI / PSP / ACP) are never bound.
    gpu_slot_vendors: set[tuple[str, str]] = set()

    for raw_line in lspci_dnn_output.splitlines():
        match = _LSPCI_LINE_RE.match(raw_line.strip())
        if match is None:
            continue
        addr = _normalize_pci_addr(match.group("addr"))
        slot = _pci_slot(addr)
        cls = match.group("cls").lower()
        desc = match.group("desc").lower()
        vendor = match.group("ven").lower()
        device = match.group("dev").lower()

        if (
            vendor in _EXCLUDED_VENDORS
            or "aspeed" in desc
            or "matrox" in desc
            or "bmc" in desc
        ):
            continue

        parsed_rows.append((addr, slot, cls, desc, vendor, device))

        if cls in _DISPLAY_CLASSES:
            if display_addr is not None and (
                addr == display_addr or slot == display_slot
            ):
                gpu_slot_vendors.add((slot, vendor))
            elif allowed_addrs:
                if addr in allowed_addrs or slot in allowed_slots:
                    gpu_slot_vendors.add((slot, vendor))
            elif vendor in _GPU_VENDORS:
                gpu_slot_vendors.add((slot, vendor))

    if not gpu_slot_vendors and allowed_slots:
        # Fallback if a custom pci_devices entry used a non-standard class code
        for addr, slot, _cls, _desc, vendor, _device in parsed_rows:
            if (
                addr in allowed_addrs or slot in allowed_slots
            ) and vendor in _GPU_VENDORS:
                gpu_slot_vendors.add((slot, vendor))

    ids: list[str] = []
    for _addr, slot, cls, _desc, vendor, device in parsed_rows:
        if (slot, vendor) not in gpu_slot_vendors:
            continue
        if cls not in _DISPLAY_CLASSES and cls not in _AUDIO_CLASSES:
            continue
        pair = f"{vendor}:{device}"
        if pair not in ids:
            ids.append(pair)
    return tuple(ids)


def render_vfio_conf(
    pci_ids: Sequence[str],
    *,
    gpu_unlock: bool = False,
    include_intel: bool = False,
) -> str:
    """Render ``/etc/modprobe.d/mlgate-vfio.conf`` binding GPU IDs to ``vfio-pci``."""
    lines = ["# Managed by ml-gate node onboarding"]
    if pci_ids:
        lines.append(f"options vfio-pci ids={','.join(pci_ids)}")
    if gpu_unlock:
        lines.append("softdep vfio-pci pre: gpu_unlock")
    lines.extend(
        [
            "softdep nouveau pre: vfio-pci",
            "softdep nvidia pre: vfio-pci",
            "softdep amdgpu pre: vfio-pci",
            "softdep radeon pre: vfio-pci",
        ]
    )
    if include_intel:
        lines.extend(
            [
                "softdep i915 pre: vfio-pci",
                "softdep xe pre: vfio-pci",
            ]
        )
    return "\n".join(lines) + "\n"


async def _read_optional_remote_file(runner: SshRunner, path: str) -> str | None:
    res = await runner.run(f"test -f {path} && cat {path}")
    if res.exit_status != 0:
        return None
    return res.stdout


async def _verify_gpu_unlock_loaded(runner: SshRunner, node_name: str) -> None:
    res = await runner.run("test -d /sys/module/gpu_unlock")
    if res.exit_status != 0:
        raise StateError(
            f"Node '{node_name}' rebooted without loading kernel module 'gpu_unlock'; "
            "verify Secure Boot is disabled and initramfs includes gpu_unlock"
        )


async def configure_vfio(
    runner: SshRunner,
    node_def: NodeDef,
    *,
    wait_for_recovery: Callable[[str | None], Awaitable[None]],
    gpu_types: Mapping[str, GpuTypeDef] | None = None,
) -> bool:
    """Configure IOMMU, VFIO modules, blacklists, ``vfio-pci``, KSM disable, and optional host ``gpu_unlock``.

    Returns ``True`` if configuration changed and the host was rebooted.
    """
    cpuinfo_res = await run_checked(
        runner,
        "cat /proc/cpuinfo",
        error_context="Failed to read /proc/cpuinfo",
    )
    cpu_vendor = detect_cpu_vendor(cpuinfo_res.stdout)

    lspci_res = await run_checked(
        runner,
        "lspci -Dnn",
        error_context="Failed to enumerate PCI devices via lspci",
    )
    pci_ids = select_vfio_pci_ids(
        lspci_res.stdout,
        pci_devices=node_def.pci_devices,
        desktop_display_pci=node_def.desktop_display_pci,
    )
    display_vendor = _find_pci_vendor(lspci_res.stdout, node_def.desktop_display_pci)
    wants_unlock = (
        node_wants_gpu_unlock(node_def, gpu_types) if gpu_types is not None else False
    )
    unlock_targets = (
        select_gpu_unlock_targets(lspci_res.stdout, pci_devices=node_def.pci_devices)
        if wants_unlock
        else ()
    )
    changed_gpu_unlock = (
        await ensure_gpu_unlock_installed(runner) if unlock_targets else False
    )

    changed_cmdline = False
    used_systemd_boot = False
    cmdline_content = await _read_optional_remote_file(runner, "/etc/kernel/cmdline")
    if cmdline_content is not None:
        used_systemd_boot = True
        new_cmdline, changed_cmdline = merge_kernel_cmdline(
            cmdline_content, cpu_vendor, gpu_unlock_targets=unlock_targets
        )
        if changed_cmdline:
            await write_remote_file(runner, "/etc/kernel/cmdline", new_cmdline)
    else:
        grub_content = await _read_optional_remote_file(runner, "/etc/default/grub")
        if grub_content is None:
            raise StateError("Neither /etc/kernel/cmdline nor /etc/default/grub found")
        new_grub, changed_cmdline = merge_grub_cmdline(
            grub_content, cpu_vendor, gpu_unlock_targets=unlock_targets
        )
        if changed_cmdline:
            await write_remote_file(runner, "/etc/default/grub", new_grub)

    modules_content = await _read_optional_remote_file(runner, "/etc/modules") or ""
    new_modules, changed_modules = merge_etc_modules(modules_content)
    if changed_modules:
        await write_remote_file(runner, "/etc/modules", new_modules)

    include_intel = display_vendor == "8086"
    blacklist_content = render_blacklist_conf(include_intel=include_intel)
    existing_blacklist = await _read_optional_remote_file(
        runner, "/etc/modprobe.d/mlgate-blacklist.conf"
    )
    changed_blacklist = existing_blacklist != blacklist_content
    if changed_blacklist:
        await write_remote_file(
            runner, "/etc/modprobe.d/mlgate-blacklist.conf", blacklist_content
        )

    existing_d3cold = await _read_optional_remote_file(
        runner, _IGPU_D3COLD_UDEV_RULE_PATH
    )
    if node_def.desktop_display_pci and display_vendor == "1002":
        norm_display = normalize_pci_address(
            node_def.desktop_display_pci, field_name="desktop_display_pci"
        )
        d3cold_rule = render_igpu_d3cold_udev_rule(norm_display)
        if existing_d3cold != d3cold_rule:
            await write_remote_file(runner, _IGPU_D3COLD_UDEV_RULE_PATH, d3cold_rule)
            await runner.run("udevadm control --reload-rules >/dev/null 2>&1 || true")
        sysfs_d3cold = shlex.quote(
            f"/sys/bus/pci/devices/{norm_display}/d3cold_allowed"
        )
        await runner.run(
            f"test -w {sysfs_d3cold} && printf '0' > {sysfs_d3cold} || true"
        )
    elif existing_d3cold is not None:
        await runner.run(
            f"rm -f {shlex.quote(_IGPU_D3COLD_UDEV_RULE_PATH)} && "
            "udevadm control --reload-rules >/dev/null 2>&1 || true"
        )

    vfio_content = render_vfio_conf(
        pci_ids, gpu_unlock=bool(unlock_targets), include_intel=include_intel
    )
    existing_vfio = await _read_optional_remote_file(
        runner, "/etc/modprobe.d/mlgate-vfio.conf"
    )
    changed_vfio = existing_vfio != vfio_content
    if changed_vfio:
        await write_remote_file(
            runner, "/etc/modprobe.d/mlgate-vfio.conf", vfio_content
        )

    # VFIO pins guest RAM in host memory so KSM cannot merge pages and only
    # wastes slab memory (ksm_rmap_item) and CPU on GPU passthrough nodes.
    await runner.run("systemctl disable --now ksmtuned >/dev/null 2>&1 || true")
    await runner.run(
        "test -w /sys/kernel/mm/ksm/run && printf '2' > /sys/kernel/mm/ksm/run || true"
    )

    any_changed = (
        changed_cmdline
        or changed_modules
        or changed_blacklist
        or changed_vfio
        or changed_gpu_unlock
    )
    if not any_changed:
        if unlock_targets:
            await _verify_gpu_unlock_loaded(runner, node_def.name)
        return False

    await run_checked(
        runner,
        "update-initramfs -u -k all",
        error_context="Failed to rebuild initramfs after VFIO configuration",
    )
    if used_systemd_boot:
        await run_checked(
            runner,
            "proxmox-boot-tool refresh",
            error_context="Failed to refresh proxmox-boot-tool",
        )
    elif changed_cmdline:
        await run_checked(
            runner,
            "update-grub",
            error_context="Failed to update GRUB configuration",
        )

    boot_id_res = await runner.run("cat /proc/sys/kernel/random/boot_id")
    previous_boot_id = (
        boot_id_res.stdout.strip()
        if boot_id_res.exit_status == 0 and boot_id_res.stdout.strip()
        else None
    )

    await runner.run("nohup sh -c 'sleep 1 && systemctl reboot' >/dev/null 2>&1 &")
    await wait_for_recovery(previous_boot_id)
    if unlock_targets:
        await _verify_gpu_unlock_loaded(runner, node_def.name)
    return True
