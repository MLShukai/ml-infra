"""Proxmox VE host-side ``Zagitta/gpu-unlock`` provisioning for RTX 3000/4000 GPUs."""

import logging
import re
import shlex

from provision.node_onboard.ssh import (
    SshRunner,
    run_checked,
    run_with_heartbeat,
    write_remote_file,
)

_LOGGER = logging.getLogger("provision.node_onboard")

GPU_UNLOCK_REPO_URL = "https://github.com/Zagitta/gpu-unlock.git"
# Pinned Zagitta/gpu-unlock v2.0.0 commit for reproducible Debian/Proxmox builds.
GPU_UNLOCK_COMMIT = "7eb51bccae0a0b7e599e084d971170e9a1e82d0c"

_NVIDIA_VENDOR_ID = "10de"
_EXCLUDED_VENDORS: frozenset[str] = frozenset({"1a03", "102b"})
_DISPLAY_CLASSES: frozenset[str] = frozenset({"0300", "0302", "0380"})
_STATE_DIR = "/var/lib/mlgate-gpu-unlock"
_SRC_DIR = f"{_STATE_DIR}/src"
_CACHE_DIR = f"{_STATE_DIR}/cache"
_COMMIT_STAMP_PATH = f"{_STATE_DIR}/installed-commit"

# PCI device IDs for Ampere (RTX 3000: GA102/GA103/GA104/GA106) and
# Ada Lovelace (RTX 4000: AD102/AD103/AD104/AD106/AD107) supported by
# Zagitta/gpu-unlock (kernel/gpu_unlock/recipes.c).
# Turing (TU10x) is intentionally excluded for host-side unlock because VFIO FLR
# clears Turing speed selectors on VM attach; Blackwell (RTX 5000) is unsupported.
_RTX_3000_DEVICE_IDS: frozenset[str] = frozenset(
    {
        # GA102 (RTX 3080, 3080 Ti, 3090, 3090 Ti, etc.)
        "2200",
        "2203",
        "2204",
        "2205",
        "2206",
        "2207",
        "2208",
        "220a",
        "220d",
        "2216",
        "222b",
        "222f",
        # GA103
        "2414",
        # GA104 (RTX 3060 Ti, 3070, 3070 Ti, mobile variants)
        "2480",
        "2482",
        "2483",
        "2484",
        "2486",
        "2487",
        "2488",
        "2489",
        "248a",
        "248c",
        "248d",
        "248e",
        "249c",
        "249d",
        "249f",
        "24a0",
        "24a4",
        "24ac",
        "24ad",
        "24af",
        "24bf",
        "24c0",
        "24c7",
        "24c8",
        "24c9",
        "24dc",
        "24dd",
        "24df",
        "24e0",
        # GA106 (RTX 3050, 3060)
        "2501",
        "2503",
        "2504",
        "2505",
        "2507",
        "2508",
        "2509",
        "252f",
        "2544",
    }
)
_RTX_4000_DEVICE_IDS: frozenset[str] = frozenset(
    {
        # AD102 (RTX 4090, 4090 D, 4070 Ti SUPER)
        "2684",
        "2685",
        "2689",
        # AD103 (RTX 4080, 4080 SUPER, 4070 Ti SUPER, 4070, 4090 Laptop)
        "2702",
        "2704",
        "2705",
        "2709",
        "2757",
        # AD104 (RTX 4070, 4070 SUPER, 4070 Ti)
        "2782",
        "2783",
        "2786",
        # AD106 (RTX 4060 Ti, 4060 Ti 16GB)
        "2803",
        "2805",
        # AD107 (RTX 4060, 4060 Laptop/Mobile, 4050 Mobile)
        "2882",
        "28a0",
        "28e0",
        "28e1",
    }
)
_SUPPORTED_DEVICE_IDS: frozenset[str] = _RTX_3000_DEVICE_IDS | _RTX_4000_DEVICE_IDS

_LSPCI_LINE_RE = re.compile(
    r"^(?P<addr>[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+"
    r".*?\[(?P<cls>[0-9a-fA-F]{4})\]:\s+(?P<desc>.*?)\s+"
    r"\[(?P<ven>[0-9a-fA-F]{4}):(?P<dev>[0-9a-fA-F]{4})\](?:\s|$)"
)


def _normalize_pci_addr(addr: str) -> str:
    cleaned = addr.strip().lower()
    if len(cleaned) >= 5 and cleaned[2] == ":":
        return f"0000:{cleaned}"
    return cleaned


def _pci_slot(addr: str) -> str:
    norm = _normalize_pci_addr(addr)
    return norm.rsplit(".", 1)[0] if "." in norm else norm


def is_supported_gpu_unlock_device(vendor_id: str, device_id: str) -> bool:
    """Return ``True`` if ``vendor_id:device_id`` is a supported RTX 3000/4000 GPU."""
    return (
        vendor_id.strip().lower() == _NVIDIA_VENDOR_ID
        and device_id.strip().lower() in _SUPPORTED_DEVICE_IDS
    )


def select_gpu_unlock_targets(
    lspci_dnn_output: str,
    *,
    pci_devices: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Extract sorted PCI addresses of supported RTX 3000/4000 GPUs from ``lspci -Dnn``."""
    allowed_addrs = {_normalize_pci_addr(p) for p in pci_devices}
    allowed_slots = {_pci_slot(p) for p in pci_devices}
    targets: set[str] = set()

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
            cls not in _DISPLAY_CLASSES
            or vendor in _EXCLUDED_VENDORS
            or "aspeed" in desc
            or "matrox" in desc
            or "bmc" in desc
        ):
            continue
        if allowed_addrs and addr not in allowed_addrs and slot not in allowed_slots:
            continue
        if is_supported_gpu_unlock_device(vendor, device):
            targets.add(addr)

    return tuple(sorted(targets))


async def _is_installed_at_commit(runner: SshRunner, commit: str) -> bool:
    dpkg_res = await runner.run(
        "dpkg-query -W -f='${Status}\\n' gpu-unlock-dkms gpu-unlock-firmware 2>/dev/null"
    )
    if dpkg_res.exit_status != 0:
        return False
    statuses = [line.strip() for line in dpkg_res.stdout.splitlines() if line.strip()]
    if len(statuses) != 2 or any(s != "install ok installed" for s in statuses):
        return False

    stamp_res = await runner.run(
        f"test -f {shlex.quote(_COMMIT_STAMP_PATH)} && cat {shlex.quote(_COMMIT_STAMP_PATH)}"
    )
    if stamp_res.exit_status != 0 or stamp_res.stdout.strip() != commit:
        return False

    modinfo_res = await runner.run("modinfo gpu_unlock >/dev/null 2>&1")
    return modinfo_res.exit_status == 0


async def ensure_gpu_unlock_installed(
    runner: SshRunner,
    *,
    repo_url: str = GPU_UNLOCK_REPO_URL,
    commit: str = GPU_UNLOCK_COMMIT,
) -> bool:
    """Build and install ``gpu-unlock`` Debian packages on a Proxmox host idempotently.

    Returns ``True`` if packages were built/installed, ``False`` if already up to date.
    """
    if await _is_installed_at_commit(runner, commit):
        _LOGGER.info("gpu-unlock already installed at %s; skipping build.", commit[:12])
        return False

    _LOGGER.info("Installing gpu-unlock build dependencies and kernel headers...")
    await run_with_heartbeat(
        run_checked(
            runner,
            "apt-get update -o DPkg::Lock::Timeout=180 "
            "&& DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y "
            "--no-install-recommends git make build-essential dpkg-dev debhelper "
            "dh-sequence-dkms dkms python3 zstd xz-utils ca-certificates",
            error_context="Failed to install gpu-unlock build dependencies on Proxmox host",
        ),
        label="Installing gpu-unlock build dependencies",
        logger=_LOGGER,
    )
    await run_with_heartbeat(
        run_checked(
            runner,
            "DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y --no-install-recommends "
            '"proxmox-headers-$(uname -r)" proxmox-default-headers '
            "|| DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y --no-install-recommends "
            '"pve-headers-$(uname -r)" pve-headers',
            error_context="Failed to install Proxmox kernel headers for gpu-unlock DKMS",
        ),
        label="Installing Proxmox kernel headers",
        logger=_LOGGER,
    )

    q_state = shlex.quote(_STATE_DIR)
    q_src = shlex.quote(_SRC_DIR)
    q_repo = shlex.quote(repo_url)
    q_commit = shlex.quote(commit)
    _LOGGER.info("Fetching gpu-unlock sources (%s)...", commit[:12])
    await run_checked(
        runner,
        f"install -d -m 0755 {q_state} && "
        f"if [ -d {q_src}/.git ]; then "
        f"git -C {q_src} remote set-url origin {q_repo} && "
        f"(git -C {q_src} fetch --depth 1 origin {q_commit} || git -C {q_src} fetch origin) && "
        f"git -C {q_src} checkout --force {q_commit} && "
        f"git -C {q_src} clean -fdx; "
        f"else "
        f"rm -rf {q_src} && "
        f"git clone {q_repo} {q_src} && "
        f"git -C {q_src} checkout --force {q_commit}; "
        f"fi",
        error_context=f"Failed to fetch gpu-unlock commit {commit}",
    )

    q_cache = shlex.quote(_CACHE_DIR)
    _LOGGER.info("Building gpu-unlock Debian packages...")
    await run_with_heartbeat(
        run_checked(
            runner,
            f"make -C {q_src} CACHE={q_cache} deb",
            error_context="Failed to build gpu-unlock Debian packages",
        ),
        label="Building gpu-unlock packages",
        logger=_LOGGER,
    )

    q_deb_dir = shlex.quote(f"{_SRC_DIR}/build/deb")
    _LOGGER.info("Installing gpu-unlock DKMS packages...")
    await run_with_heartbeat(
        run_checked(
            runner,
            f"DEBIAN_FRONTEND=noninteractive apt-get install -o DPkg::Lock::Timeout=180 -y --reinstall "
            f"{q_deb_dir}/gpu-unlock-firmware_*.deb {q_deb_dir}/gpu-unlock-dkms_*.deb",
            error_context="Failed to install gpu-unlock Debian packages",
        ),
        label="Installing gpu-unlock DKMS packages",
        logger=_LOGGER,
    )
    await run_checked(
        runner,
        "modinfo gpu_unlock >/dev/null 2>&1",
        error_context="gpu_unlock DKMS module was not built for the running Proxmox kernel",
    )
    await write_remote_file(runner, _COMMIT_STAMP_PATH, f"{commit}\n", mode="0644")
    return True
