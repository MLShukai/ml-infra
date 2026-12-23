"""IOMMU & VFIO configuration with explicit BMC/ASPEED/Matrox exclusion."""

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal

from mlgate_core.errors import StateError
from mlgate_core.machines import GpuTypeDef, NodeDef, node_wants_gpu_unlock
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
_EXCLUDED_VENDORS: frozenset[str] = frozenset({"1a03", "102b"})
_GPU_VENDORS: frozenset[str] = frozenset({"10de", "1002"})
_DISPLAY_CLASSES: frozenset[str] = frozenset({"0300", "0302", "0380"})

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


def render_blacklist_conf() -> str:
    """Render ``/etc/modprobe.d/mlgate-blacklist.conf`` blacklisting host GPU drivers."""
    lines = ["# Managed by ml-gate node onboarding"]
    for driver in _BLACKLIST_DRIVERS:
        lines.append(f"blacklist {driver}")
    return "\n".join(lines) + "\n"


def select_vfio_pci_ids(
    lspci_dnn_output: str,
    *,
    pci_devices: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Extract GPU PCI ``vendor:device`` IDs from ``lspci -Dnn`` excluding BMC/ASPEED."""
    allowed_addrs = {_normalize_pci_addr(p) for p in pci_devices}
    allowed_slots = {_pci_slot(p) for p in pci_devices}

    parsed_rows: list[tuple[str, str, str, str, str, str]] = []
    gpu_slots: set[str] = set()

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
            if allowed_addrs:
                if addr in allowed_addrs or slot in allowed_slots:
                    gpu_slots.add(slot)
            elif vendor in _GPU_VENDORS:
                gpu_slots.add(slot)

    if not gpu_slots and allowed_slots:
        # Fallback if a custom pci_devices entry used a non-standard class code
        for addr, slot, _cls, _desc, vendor, _device in parsed_rows:
            if (
                addr in allowed_addrs or slot in allowed_slots
            ) and vendor in _GPU_VENDORS:
                gpu_slots.add(slot)

    ids: list[str] = []
    for _addr, slot, _cls, _desc, vendor, device in parsed_rows:
        if slot not in gpu_slots:
            continue
        pair = f"{vendor}:{device}"
        if pair not in ids:
            ids.append(pair)
    return tuple(ids)


def render_vfio_conf(pci_ids: Sequence[str], *, gpu_unlock: bool = False) -> str:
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
    wait_for_recovery: Callable[[], Awaitable[None]],
    gpu_types: Mapping[str, GpuTypeDef] | None = None,
) -> bool:
    """Configure IOMMU, VFIO modules, blacklists, ``vfio-pci``, and optional host ``gpu_unlock``.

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
    pci_ids = select_vfio_pci_ids(lspci_res.stdout, pci_devices=node_def.pci_devices)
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

    blacklist_content = render_blacklist_conf()
    existing_blacklist = await _read_optional_remote_file(
        runner, "/etc/modprobe.d/mlgate-blacklist.conf"
    )
    changed_blacklist = existing_blacklist != blacklist_content
    if changed_blacklist:
        await write_remote_file(
            runner, "/etc/modprobe.d/mlgate-blacklist.conf", blacklist_content
        )

    vfio_content = render_vfio_conf(pci_ids, gpu_unlock=bool(unlock_targets))
    existing_vfio = await _read_optional_remote_file(
        runner, "/etc/modprobe.d/mlgate-vfio.conf"
    )
    changed_vfio = existing_vfio != vfio_content
    if changed_vfio:
        await write_remote_file(
            runner, "/etc/modprobe.d/mlgate-vfio.conf", vfio_content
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

    await runner.run("nohup sh -c 'sleep 1 && systemctl reboot' >/dev/null 2>&1 &")
    await wait_for_recovery()
    if unlock_targets:
        await _verify_gpu_unlock_loaded(runner, node_def.name)
    return True
