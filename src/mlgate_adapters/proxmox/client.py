"""Proxmox VE REST API v2 and QEMU Guest Agent implementation of ``Hypervisor``."""

import asyncio
import base64
import json
import re
import secrets
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Literal, cast

import httpx

from mlgate_adapters.proxmox.tokens import PveNodeToken, PveTokenStore
from mlgate_core.errors import ExternalServiceError
from mlgate_core.machines import ExtraPoolDef, ExtraPoolName, FlavorDef, GpuTypeDef
from mlgate_core.types import (
    DesktopCredentials,
    GpuPowerLimitCheckResult,
    GpuPowerLimitEntry,
    Node,
    NodeGpuInfo,
    NodeInventory,
    NodeStorageMetric,
    VmDiskPoolUsage,
    VmDiskUsage,
    VmImage,
)
from provision.node_onboard.scripts import (
    load_desktop_init_script,
    load_guest_init_script,
    load_virtual_display_script,
)

type ClientFactory = Callable[[Node, PveNodeToken], httpx.AsyncClient]
type SleepFn = Callable[[float], Awaitable[None]]

_HOSTPCI_KEY_RE = re.compile(r"^hostpci\d+$")
_INITIAL_POLL_INTERVAL_S = 0.2
_PCI_MAPPING_ID_UNSAFE_RE = re.compile(r"[^a-z0-9]+")
_TRACKED_STORAGE_POOLS: frozenset[str] = frozenset({"local-zfs", "fast", "hdd"})
_PCI_BRIDGE_CLASS_PREFIX = "0x0604"
_PCI_DISPLAY_CLASS_PREFIX = "0x03"
_PCI_AUDIO_CLASS_PREFIX = "0x0403"
_EXCLUDED_VGA_VENDORS: frozenset[str] = frozenset({"0x1a03", "0x102b"})
_GPU_VENDORS: frozenset[str] = frozenset({"0x10de", "0x1002"})
_VENDOR_HEX_BY_NAME: dict[str, str] = {"nvidia": "0x10de", "amd": "0x1002"}
_CLOUD_INIT_SSH_SCRIPT = (
    'u="$1"\n'
    'home=$(getent passwd "$u" | cut -d: -f6)\n'
    '[ -n "$home" ] || exit 1\n'
    'uid=$(id -u "$u")\n'
    'gid=$(id -g "$u")\n'
    'install -d -m 0700 -o "$uid" -g "$gid" "$home/.ssh"\n'
    'tmp=$(mktemp "$home/.ssh/.authorized_keys.XXXXXX")\n'
    'cat > "$tmp"\n'
    'chown "$uid:$gid" "$tmp"\n'
    'chmod 0600 "$tmp"\n'
    'mv -f "$tmp" "$home/.ssh/authorized_keys"\n'
)


def _encode_sshkeys(ssh_keys: Sequence[str]) -> str:
    joined = "\n".join(k.strip() for k in ssh_keys if k.strip())
    return urllib.parse.quote(joined, safe="")


def _normalize_pci_addr(addr: str) -> str:
    cleaned = addr.strip().lower()
    if len(cleaned) >= 7 and cleaned[2] == ":":
        return f"0000:{cleaned}"
    return cleaned


def _pci_slot(addr: str) -> str:
    norm = _normalize_pci_addr(addr)
    return norm.rsplit(".", 1)[0] if "." in norm else norm


def _pci_mapping_id(pci_address: str) -> str:
    sanitized = _PCI_MAPPING_ID_UNSAFE_RE.sub(
        "-", _normalize_pci_addr(pci_address)
    ).strip("-")
    return f"mlgate-gpu-{sanitized}"


def _strip_hex_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower().removeprefix("0x")
    if not cleaned or not all(ch in "0123456789abcdef" for ch in cleaned):
        return None
    return cleaned


def _parse_pci_map_entry(raw: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for token in raw.split(","):
        if "=" not in token:
            continue
        key, val = token.split("=", 1)
        k = key.strip()
        if k:
            parsed[k] = val.strip()
    return parsed


_GPU_COMPANION_CLASS_PREFIXES: tuple[str, ...] = (
    "0x03",  # Display controller (VGA / 3D)
    "0x0403",  # Companion HD Audio controller
    "0x0c03",  # Discrete GPU USB-C / VirtualLink controller
    "0x0c80",  # Discrete GPU UCSI serial bus controller
)


def _resolve_pci_mapping_path(
    norm_addr: str,
    pci_entry: Mapping[str, object],
    pci_by_addr: Mapping[str, Mapping[str, object]],
) -> str:
    """Return whole-slot PCI path when all siblings are same-group GPU companions.

    Proxmox ``PVE::Mapping::PCI`` maps all functions of a device when the
    ``.0`` suffix is omitted (e.g. ``0000:01:00``), which is required by
    multi-function GPUs such as NVIDIA Blackwell (VGA ``.0`` + HD Audio ``.1``) for
    clean GSP initialization and power-state transitions. APU slots that share
    non-GPU host functions (e.g. Ryzen PSP/USB) or separate IOMMU groups keep
    the single-function ``norm_addr``.
    """
    if not norm_addr.endswith(".0"):
        return norm_addr
    slot = _pci_slot(norm_addr)
    siblings = [
        entry
        for addr, entry in pci_by_addr.items()
        if addr != norm_addr and _pci_slot(addr) == slot
    ]
    if not siblings:
        return norm_addr

    primary_vendor = _strip_hex_id(pci_entry.get("vendor"))
    primary_iommu = pci_entry.get("iommugroup")
    if (
        primary_vendor is None
        or not isinstance(primary_iommu, int)
        or isinstance(primary_iommu, bool)
        or primary_iommu < 0
    ):
        return norm_addr

    for sibling in siblings:
        sib_vendor = _strip_hex_id(sibling.get("vendor"))
        sib_iommu = sibling.get("iommugroup")
        sib_class = sibling.get("class")
        if (
            sib_vendor != primary_vendor
            or sib_iommu != primary_iommu
            or isinstance(sib_iommu, bool)
            or not isinstance(sib_class, str)
            or not sib_class.strip().lower().startswith(_GPU_COMPANION_CLASS_PREFIXES)
        ):
            return norm_addr
    return slot


def _build_pci_map_entry(
    node_name: str,
    pci_address: str,
    pci_entry: Mapping[str, object],
    *,
    fallback_iommu_group: int,
    map_path: str | None = None,
) -> tuple[str, dict[str, str]]:
    vendor = _strip_hex_id(pci_entry.get("vendor"))
    device = _strip_hex_id(pci_entry.get("device"))
    if vendor is None or device is None:
        raise ExternalServiceError(
            f"Proxmox PCI hardware entry for '{pci_address}' on '{node_name}' "
            "is missing vendor/device IDs"
        )
    raw_iommu = pci_entry.get("iommugroup")
    iommu_group = (
        raw_iommu
        if isinstance(raw_iommu, int)
        and not isinstance(raw_iommu, bool)
        and raw_iommu >= 0
        else fallback_iommu_group
    )
    sub_vendor = _strip_hex_id(pci_entry.get("subsystem_vendor"))
    sub_device = _strip_hex_id(pci_entry.get("subsystem_device"))

    fields: dict[str, str] = {
        "node": node_name,
        "path": map_path or pci_address,
        "id": f"{vendor}:{device}",
    }
    if iommu_group >= 0:
        fields["iommugroup"] = str(iommu_group)
    if sub_vendor is not None and sub_device is not None:
        fields["subsystem-id"] = f"{sub_vendor}:{sub_device}"
    return ",".join(f"{k}={v}" for k, v in fields.items()), fields


def _is_missing_vm_response(response: httpx.Response) -> bool:
    if response.status_code == 404:
        return True
    if response.status_code >= 500 and "does not exist" in response.text.lower():
        return True
    return False


def _extract_ip_from_ipconfig(ipconfig: object) -> str | None:
    if not isinstance(ipconfig, str):
        return None
    for part in ipconfig.split(","):
        stripped = part.strip()
        if stripped.startswith("ip="):
            raw_ip = stripped.removeprefix("ip=").split("/", 1)[0].strip()
            if raw_ip and raw_ip != "dhcp":
                return raw_ip
    return None


def _match_gpu_type(
    device_name: str,
    vendor_hex: str,
    expected_gpus: Mapping[str, int],
    assigned_counts: dict[str, int],
) -> str:
    if not expected_gpus:
        return "amd-gpu" if vendor_hex == "0x1002" else "nvidia-gpu"
    if len(expected_gpus) == 1:
        return next(iter(expected_gpus))

    lowered = device_name.lower()
    best_match: str | None = None
    best_score = -1
    for gpu_type in expected_gpus:
        tokens = [tok for tok in re.split(r"[^a-z0-9]+", gpu_type.lower()) if tok]
        score = sum(len(tok) for tok in tokens if tok in lowered)
        if score > best_score:
            best_score = score
            best_match = gpu_type

    if best_match is not None and best_score > 0:
        return best_match

    for gpu_type, quota in expected_gpus.items():
        if assigned_counts.get(gpu_type, 0) < quota:
            return gpu_type
    return next(iter(expected_gpus))


def _normalize_firewall_rule(rule: Mapping[str, object]) -> tuple[str, ...]:
    """Normalize a Proxmox VM firewall rule mapping for idempotent comparison."""

    def _str_field(key: str, *, lower: bool = False, upper: bool = False) -> str:
        raw = rule.get(key)
        if raw is None:
            return ""
        text = str(raw).strip()
        if lower:
            return text.lower()
        if upper:
            return text.upper()
        return text

    raw_enable = rule.get("enable")
    if isinstance(raw_enable, bool):
        enable_str = "1" if raw_enable else "0"
    elif isinstance(raw_enable, int):
        enable_str = "1" if raw_enable != 0 else "0"
    elif isinstance(raw_enable, str) and raw_enable.strip():
        enable_str = "1" if raw_enable.strip() != "0" else "0"
    else:
        enable_str = "0"

    return (
        _str_field("type", lower=True),
        _str_field("action", upper=True),
        _str_field("source"),
        _str_field("dest"),
        _str_field("proto", lower=True),
        _str_field("dport"),
        _str_field("sport"),
        enable_str,
        _str_field("comment"),
    )


def _firewall_rules_match(
    existing_rules: Sequence[Mapping[str, object]],
    desired_rules: Sequence[Mapping[str, object]],
) -> bool:
    """Return True if ``existing_rules`` already match ``desired_rules`` in order."""
    if len(existing_rules) != len(desired_rules):
        return False
    return all(
        _normalize_firewall_rule(ext) == _normalize_firewall_rule(want)
        for ext, want in zip(existing_rules, desired_rules, strict=True)
    )


class HttpxProxmoxHypervisor:
    """``Hypervisor`` adapter backed by Proxmox VE REST API v2 via ``httpx``."""

    def __init__(
        self,
        token_store: PveTokenStore,
        *,
        verify_ssl: bool = False,
        timeout_s: float = 30.0,
        task_poll_interval_s: float = 1.0,
        task_timeout_s: float = 600.0,
        qga_poll_timeout_s: float = 120.0,
        qga_poll_interval_s: float = 1.0,
        destroy_shutdown_timeout_s: int = 60,
        transport: httpx.AsyncBaseTransport | None = None,
        client_factory: ClientFactory | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
    ) -> None:
        self._token_store = token_store
        self._verify_ssl = verify_ssl
        self._timeout_s = timeout_s
        self._task_poll_interval_s = task_poll_interval_s
        self._task_timeout_s = task_timeout_s
        self._qga_poll_timeout_s = qga_poll_timeout_s
        self._qga_poll_interval_s = qga_poll_interval_s
        self._destroy_shutdown_timeout_s = destroy_shutdown_timeout_s
        self._transport = transport
        self._client_factory = client_factory
        self._sleep = sleep_fn
        self._clients: dict[str, tuple[tuple[str, str, str], httpx.AsyncClient]] = {}
        self._pci_mapping_cache: dict[tuple[str, str], str] = {}

    async def aclose(self) -> None:
        """Close all pooled per-node ``httpx.AsyncClient`` instances."""
        clients = list(self._clients.values())
        self._clients.clear()
        for _, client in clients:
            await client.aclose()

    @asynccontextmanager
    async def _open_client(self, node: Node):
        token = self._token_store.get(node.name)
        if token is None:
            raise ExternalServiceError(
                f"Proxmox API token is not configured for node '{node.name}'"
            )

        if self._client_factory is not None:
            client = self._client_factory(node, token)
            async with client:
                yield client
            return

        base_url = f"https://{node.ip}:8006/api2/json"
        cache_key = (base_url, token.token_id, token.secret)
        existing = self._clients.get(node.name)
        if (
            existing is not None
            and existing[0] == cache_key
            and not existing[1].is_closed
        ):
            yield existing[1]
            return

        if existing is not None:
            self._clients.pop(node.name, None)
            await existing[1].aclose()

        headers = {"Authorization": f"PVEAPIToken={token.token_id}={token.secret}"}
        if self._transport is not None:
            client = httpx.AsyncClient(
                base_url=base_url,
                headers=headers,
                timeout=self._timeout_s,
                transport=self._transport,
            )
        else:
            client = httpx.AsyncClient(
                base_url=base_url,
                headers=headers,
                verify=self._verify_ssl,
                timeout=self._timeout_s,
            )
        self._clients[node.name] = (cache_key, client)
        yield client

    async def _request_raw(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> httpx.Response:
        query_params: dict[str, str | int | float] | None = None
        if params is not None:
            query_params = {
                k: v
                for k, v in params.items()
                if isinstance(v, str | int | float) and not isinstance(v, bool)
            }
        try:
            return await client.request(
                method,
                path,
                json=dict(json_body) if json_body is not None else None,
                params=query_params,
            )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Proxmox API {method} {path} failed: {exc}"
            ) from exc

    def _unwrap_data(self, response: httpx.Response, context: str) -> object:
        if response.status_code >= 400:
            raise ExternalServiceError(
                f"Proxmox API {context} failed ({response.status_code}): {response.text}"
            )
        try:
            payload = cast(object, response.json())
        except ValueError as exc:
            raise ExternalServiceError(
                f"Proxmox API {context} returned invalid JSON: {exc}"
            ) from exc
        if not isinstance(payload, Mapping) or "data" not in payload:
            raise ExternalServiceError(
                f"Proxmox API {context} response missing 'data' field"
            )
        return cast(Mapping[str, object], payload)["data"]

    async def _request_data(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, object] | None = None,
        params: Mapping[str, object] | None = None,
    ) -> object:
        response = await self._request_raw(
            client, method, path, json_body=json_body, params=params
        )
        return self._unwrap_data(response, f"{method} {path}")

    async def _wait_for_task(
        self, client: httpx.AsyncClient, node_name: str, upid: str
    ) -> None:
        encoded_upid = urllib.parse.quote(upid, safe="")
        path = f"/nodes/{node_name}/tasks/{encoded_upid}/status"
        loop = asyncio.get_running_loop()
        start = loop.time()
        slept = 0.0
        delay = min(_INITIAL_POLL_INTERVAL_S, self._task_poll_interval_s)

        while True:
            data = await self._request_data(client, "GET", path)
            if not isinstance(data, Mapping):
                raise ExternalServiceError(
                    f"Proxmox task status for {upid} returned unexpected payload"
                )
            task_map = cast(Mapping[str, object], data)
            if task_map.get("status") == "stopped":
                exitstatus = task_map.get("exitstatus")
                if exitstatus == "OK":
                    return
                raise ExternalServiceError(
                    f"Proxmox task {upid} failed with exitstatus={exitstatus!r}"
                )

            elapsed = max(loop.time() - start, slept)
            if elapsed >= self._task_timeout_s:
                raise ExternalServiceError(
                    f"Proxmox task {upid} timed out after {self._task_timeout_s}s"
                )
            await self._sleep(delay)
            slept += delay
            delay = min(delay * 2.0, self._task_poll_interval_s)

    async def _wait_if_upid(
        self, client: httpx.AsyncClient, node_name: str, data: object
    ) -> None:
        if isinstance(data, str) and data.startswith("UPID:"):
            await self._wait_for_task(client, node_name, data)

    async def _wait_for_qga(
        self, client: httpx.AsyncClient, node_name: str, vmid: int
    ) -> None:
        path = f"/nodes/{node_name}/qemu/{vmid}/agent/ping"
        loop = asyncio.get_running_loop()
        start = loop.time()
        slept = 0.0
        delay = min(_INITIAL_POLL_INTERVAL_S, self._qga_poll_interval_s)

        while True:
            try:
                response = await client.request("POST", path)
            except httpx.HTTPError as exc:
                last_err = str(exc)
            else:
                if 200 <= response.status_code < 300:
                    return
                if response.status_code in {401, 403, 404}:
                    raise ExternalServiceError(
                        f"QGA ping rejected ({response.status_code}) for VM {vmid}: "
                        f"{response.text}"
                    )
                last_err = f"HTTP {response.status_code}: {response.text}"

            elapsed = max(loop.time() - start, slept)
            if elapsed >= self._qga_poll_timeout_s:
                raise ExternalServiceError(
                    f"QEMU Guest Agent ping timed out for VM {vmid} on {node_name}: "
                    f"{last_err}"
                )
            await self._sleep(delay)
            slept += delay
            delay = min(delay * 2.0, self._qga_poll_interval_s)

    async def _qga_write_file(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        vmid: int,
        file_path: str,
        content: str,
    ) -> None:
        # Pre-encode UTF-8 bytes as ASCII base64 (encode=0) because Proxmox's
        # PVE/API2/Qemu/Agent.pm calls MIME::Base64::encode_base64 on decoded
        # JSON strings when encode=1, failing with 500 on non-ASCII characters.
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        await self._request_data(
            client,
            "POST",
            f"/nodes/{node_name}/qemu/{vmid}/agent/file-write",
            json_body={
                "file": file_path,
                "content": encoded,
                "encode": 0,
            },
        )

    async def _qga_exec(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        vmid: int,
        command: str,
        *,
        extra_args: Sequence[str] = (),
        input_data: str | None = None,
        timeout_s: float | None = None,
    ) -> tuple[str, str]:
        poll_timeout = (
            self._qga_poll_timeout_s if timeout_s is None else max(1.0, timeout_s)
        )
        body: dict[str, object] = {"command": [command, *extra_args]}
        if input_data is not None:
            body["input-data"] = input_data

        exec_data = await self._request_data(
            client,
            "POST",
            f"/nodes/{node_name}/qemu/{vmid}/agent/exec",
            json_body=body,
        )
        if not isinstance(exec_data, Mapping):
            raise ExternalServiceError("QGA agent/exec returned unexpected payload")
        pid = cast(Mapping[str, object], exec_data).get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool):
            raise ExternalServiceError("QGA agent/exec response missing integer 'pid'")

        loop = asyncio.get_running_loop()
        start = loop.time()
        slept = 0.0
        delay = min(_INITIAL_POLL_INTERVAL_S, self._qga_poll_interval_s)
        status_path = f"/nodes/{node_name}/qemu/{vmid}/agent/exec-status"

        while True:
            status_data = await self._request_data(
                client, "GET", status_path, params={"pid": pid}
            )
            if not isinstance(status_data, Mapping):
                raise ExternalServiceError(
                    "QGA exec-status returned unexpected payload"
                )
            status_map = cast(Mapping[str, object], status_data)
            if status_map.get("exited"):
                exitcode = status_map.get("exitcode")
                signal_num = status_map.get("signal")
                out_raw = status_map.get("out-data")
                err_raw = status_map.get("err-data")
                out_str = out_raw if isinstance(out_raw, str) else ""
                err_str = err_raw if isinstance(err_raw, str) else ""
                if signal_num is not None or exitcode != 0:
                    raise ExternalServiceError(
                        f"QGA command '{command}' failed on VM {vmid} "
                        f"(exitcode={exitcode!r}, signal={signal_num!r}): "
                        f"{err_str or out_str}"
                    )
                return out_str, err_str

            elapsed = max(loop.time() - start, slept)
            if elapsed >= poll_timeout:
                raise ExternalServiceError(
                    f"QGA command '{command}' timed out on VM {vmid}"
                )
            await self._sleep(delay)
            slept += delay
            delay = min(delay * 2.0, self._qga_poll_interval_s)

    async def _get_vm_config(
        self, client: httpx.AsyncClient, node_name: str, vmid: int
    ) -> dict[str, object]:
        data = await self._request_data(
            client, "GET", f"/nodes/{node_name}/qemu/{vmid}/config"
        )
        if not isinstance(data, Mapping):
            raise ExternalServiceError(
                f"Proxmox VM {vmid} config returned unexpected payload"
            )
        return dict(cast(Mapping[str, object], data))

    async def _get_vm_status_with_client(
        self, client: httpx.AsyncClient, node_name: str, vmid: int
    ) -> Literal["running", "stopped", "missing"]:
        response = await self._request_raw(
            client, "GET", f"/nodes/{node_name}/qemu/{vmid}/status/current"
        )
        if _is_missing_vm_response(response):
            return "missing"
        data = self._unwrap_data(response, f"GET /nodes/{node_name}/qemu/{vmid}/status")
        if not isinstance(data, Mapping):
            raise ExternalServiceError(
                f"Proxmox VM {vmid} status returned unexpected payload"
            )
        raw_status = cast(Mapping[str, object], data).get("status")
        return "running" if raw_status == "running" else "stopped"

    async def _apply_firewall(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        vmid: int,
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        existing_raw = await self._request_data(
            client,
            "GET",
            f"/nodes/{node_name}/qemu/{vmid}/firewall/rules",
        )
        existing_entries: list[tuple[int, Mapping[str, object]]] = []
        if isinstance(existing_raw, list):
            for idx, entry in enumerate(cast(list[object], existing_raw)):
                if isinstance(entry, Mapping):
                    mapping_entry = cast(Mapping[str, object], entry)
                    raw_pos = mapping_entry.get("pos")
                    pos = (
                        raw_pos
                        if isinstance(raw_pos, int) and not isinstance(raw_pos, bool)
                        else idx
                    )
                    existing_entries.append((pos, mapping_entry))
        existing_entries.sort(key=lambda pair: pair[0])
        existing_sorted = [entry for _, entry in existing_entries]

        await self._request_data(
            client,
            "PUT",
            f"/nodes/{node_name}/qemu/{vmid}/firewall/options",
            json_body={"enable": 1},
        )
        if _firewall_rules_match(existing_sorted, firewall_rules):
            return

        # Insert new rules at pos=0 BEFORE deleting stale tail rules so a live VM
        # never experiences a fail-open window (the new rules include the subnet
        # DROP rules ahead of the pushed-down legacy rules).
        for rule in reversed(firewall_rules):
            rule_payload = dict(rule)
            rule_payload["pos"] = 0
            await self._request_data(
                client,
                "POST",
                f"/nodes/{node_name}/qemu/{vmid}/firewall/rules",
                json_body=rule_payload,
            )

        new_count = len(firewall_rules)
        old_count = len(existing_sorted)
        for pos in range(new_count + old_count - 1, new_count - 1, -1):
            await self._request_data(
                client,
                "DELETE",
                f"/nodes/{node_name}/qemu/{vmid}/firewall/rules/{pos}",
            )

    async def sync_firewall_rules(
        self,
        node: Node,
        *,
        vmid: int,
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        """Idempotently replace Proxmox VM firewall rules without a fail-open gap."""
        async with self._open_client(node) as client:
            await self._apply_firewall(client, node.name, vmid, firewall_rules)

    def _build_extra_pool_disks(
        self, extra_pools: Mapping[ExtraPoolName, ExtraPoolDef]
    ) -> dict[str, object]:
        disks: dict[str, object] = {}
        if "fast" in extra_pools:
            quota = extra_pools["fast"].vm_quota_gb
            disks["scsi1"] = f"fast:{quota},discard=on,iothread=1"
        if "hdd" in extra_pools:
            quota = extra_pools["hdd"].vm_quota_gb
            disks["scsi2"] = f"hdd:{quota},discard=on,iothread=1"
        return disks

    async def _ensure_pci_mappings(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        assigned_gpus: Sequence[NodeGpuInfo],
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, str], bool]:
        """Ensure Proxmox PCI resource mappings exist for all ``assigned_gpus``.

        Proxmox VE 8+ restricts non-mapped ``hostpci*`` entries to interactive
        ``root@pam`` sessions; API tokens must reference ``/cluster/mapping/pci``
        entries via ``mapping=<id>``. Returns ``(mapping_ids, used_cache)``.
        """
        if not assigned_gpus:
            return {}, False

        norm_addrs = [_normalize_pci_addr(gpu.pci_address) for gpu in assigned_gpus]
        if not force_refresh and all(
            (node_name, addr) in self._pci_mapping_cache for addr in norm_addrs
        ):
            return {
                addr: self._pci_mapping_cache[(node_name, addr)] for addr in norm_addrs
            }, True

        pci_data = await self._request_data(
            client, "GET", f"/nodes/{node_name}/hardware/pci"
        )
        if not isinstance(pci_data, list):
            raise ExternalServiceError(
                f"Proxmox /nodes/{node_name}/hardware/pci returned unexpected payload"
            )
        pci_by_addr: dict[str, Mapping[str, object]] = {}
        for item in cast(list[object], pci_data):
            if not isinstance(item, Mapping):
                continue
            entry = cast(Mapping[str, object], item)
            raw_id = entry.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                pci_by_addr[_normalize_pci_addr(raw_id)] = entry

        mappings_data = await self._request_data(client, "GET", "/cluster/mapping/pci")
        if not isinstance(mappings_data, list):
            raise ExternalServiceError(
                "Proxmox /cluster/mapping/pci returned unexpected payload"
            )
        existing_by_id: dict[str, list[dict[str, str]]] = {}
        for item in cast(list[object], mappings_data):
            if not isinstance(item, Mapping):
                continue
            entry = cast(Mapping[str, object], item)
            mid = entry.get("id")
            raw_maps = entry.get("map")
            if not isinstance(mid, str) or not mid.strip():
                continue
            parsed_maps: list[dict[str, str]] = []
            if isinstance(raw_maps, list):
                for raw_map in cast(list[object], raw_maps):
                    if isinstance(raw_map, str):
                        parsed_maps.append(_parse_pci_map_entry(raw_map))
            existing_by_id[mid] = parsed_maps

        mapping_ids: dict[str, str] = {}
        for gpu in assigned_gpus:
            norm_addr = _normalize_pci_addr(gpu.pci_address)
            mapping_id = _pci_mapping_id(norm_addr)
            pci_entry = pci_by_addr.get(norm_addr)
            if pci_entry is None:
                raise ExternalServiceError(
                    f"PCI device '{norm_addr}' not found on Proxmox node '{node_name}'"
                )
            resolved_path = _resolve_pci_mapping_path(norm_addr, pci_entry, pci_by_addr)
            map_str, expected_fields = _build_pci_map_entry(
                node_name,
                norm_addr,
                pci_entry,
                fallback_iommu_group=gpu.iommu_group,
                map_path=resolved_path,
            )
            description = f"ml-gate managed GPU {norm_addr}"
            existing_maps = existing_by_id.get(mapping_id)
            if existing_maps is None:
                await self._request_data(
                    client,
                    "POST",
                    "/cluster/mapping/pci",
                    json_body={
                        "id": mapping_id,
                        "map": [map_str],
                        "description": description,
                    },
                )
                existing_by_id[mapping_id] = [expected_fields]
            elif existing_maps != [expected_fields]:
                await self._request_data(
                    client,
                    "PUT",
                    f"/cluster/mapping/pci/{mapping_id}",
                    json_body={
                        "map": [map_str],
                        "description": description,
                    },
                )
                existing_by_id[mapping_id] = [expected_fields]
            mapping_ids[norm_addr] = mapping_id
            self._pci_mapping_cache[(node_name, norm_addr)] = mapping_id

        return mapping_ids, False

    async def _put_vm_config_with_pci_retry(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        vmid: int,
        cfg_body: dict[str, object],
        assigned_gpus: Sequence[NodeGpuInfo],
        *,
        used_pci_cache: bool,
    ) -> None:
        try:
            cfg_res = await self._request_data(
                client,
                "PUT",
                f"/nodes/{node_name}/qemu/{vmid}/config",
                json_body=cfg_body,
            )
            await self._wait_if_upid(client, node_name, cfg_res)
        except ExternalServiceError:
            if not used_pci_cache or not assigned_gpus:
                raise
            for gpu in assigned_gpus:
                self._pci_mapping_cache.pop(
                    (node_name, _normalize_pci_addr(gpu.pci_address)), None
                )
            refreshed_ids, _ = await self._ensure_pci_mappings(
                client, node_name, assigned_gpus, force_refresh=True
            )
            retry_body = dict(cfg_body)
            for idx, gpu in enumerate(assigned_gpus):
                mapping_id = refreshed_ids[_normalize_pci_addr(gpu.pci_address)]
                retry_body[f"hostpci{idx}"] = f"mapping={mapping_id},pcie=1"
            cfg_res = await self._request_data(
                client,
                "PUT",
                f"/nodes/{node_name}/qemu/{vmid}/config",
                json_body=retry_body,
            )
            await self._wait_if_upid(client, node_name, cfg_res)

    async def create_vm(
        self,
        node: Node,
        *,
        vmid: int,
        name: str,
        template_vmid: int,
        flavor: FlavorDef,
        image: VmImage,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        assigned_gpus: Sequence[NodeGpuInfo],
        extra_pools: Mapping[ExtraPoolName, ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        """Create a Linked Clone VM, resize ``scsi0``, attach disks/GPUs/FW, and boot."""
        _ = image
        async with self._open_client(node) as client:
            mapping_ids, used_pci_cache = await self._ensure_pci_mappings(
                client, node.name, assigned_gpus
            )

            clone_res = await self._request_data(
                client,
                "POST",
                f"/nodes/{node.name}/qemu/{template_vmid}/clone",
                json_body={"newid": vmid, "name": name, "full": 0},
            )
            await self._wait_if_upid(client, node.name, clone_res)

            resize_res = await self._request_data(
                client,
                "PUT",
                f"/nodes/{node.name}/qemu/{vmid}/resize",
                json_body={"disk": "scsi0", "size": f"{flavor.disk_gb}G"},
            )
            await self._wait_if_upid(client, node.name, resize_res)

            cfg_body: dict[str, object] = {
                "cpu": "host",
                "cores": flavor.vcpus,
                "memory": flavor.ram_gb * 1024,
                "ciuser": username,
                "sshkeys": _encode_sshkeys(ssh_keys),
                "ipconfig0": f"ip={ip_cidr},gw={gateway}",
                "nameserver": gateway,
            }
            cfg_body.update(self._build_extra_pool_disks(extra_pools))
            for idx, gpu in enumerate(assigned_gpus):
                mapping_id = mapping_ids[_normalize_pci_addr(gpu.pci_address)]
                cfg_body[f"hostpci{idx}"] = f"mapping={mapping_id},pcie=1"

            await self._put_vm_config_with_pci_retry(
                client,
                node.name,
                vmid,
                cfg_body,
                assigned_gpus,
                used_pci_cache=used_pci_cache,
            )

            await self._apply_firewall(client, node.name, vmid, firewall_rules)

            start_res = await self._request_data(
                client,
                "POST",
                f"/nodes/{node.name}/qemu/{vmid}/status/start",
            )
            await self._wait_if_upid(client, node.name, start_res)
            await self._wait_for_qga(client, node.name, vmid)

    async def start_vm(
        self,
        node: Node,
        *,
        vmid: int,
        flavor: FlavorDef,
        assigned_gpus: Sequence[NodeGpuInfo],
        firewall_rules: Sequence[dict[str, object]] | None = None,
    ) -> None:
        """Update compute/GPU config (and optional firewall) on a stopped VM, start it, and poll QGA."""
        async with self._open_client(node) as client:
            if (
                await self._get_vm_status_with_client(client, node.name, vmid)
                == "running"
            ):
                # Recover cleanly if a prior failed start left the VM running on Proxmox.
                await self._graceful_stop_vm(
                    client,
                    node.name,
                    vmid,
                    timeout_s=self._destroy_shutdown_timeout_s,
                )
            mapping_ids, used_pci_cache = await self._ensure_pci_mappings(
                client, node.name, assigned_gpus
            )
            current_cfg = await self._get_vm_config(client, node.name, vmid)
            stale_hostpci = sorted(
                k
                for k in current_cfg
                if _HOSTPCI_KEY_RE.match(k)
                and int(k.removeprefix("hostpci")) >= len(assigned_gpus)
            )
            cfg_body: dict[str, object] = {
                "cpu": "host",
                "cores": flavor.vcpus,
                "memory": flavor.ram_gb * 1024,
            }
            for idx, gpu in enumerate(assigned_gpus):
                mapping_id = mapping_ids[_normalize_pci_addr(gpu.pci_address)]
                cfg_body[f"hostpci{idx}"] = f"mapping={mapping_id},pcie=1"
            if stale_hostpci:
                cfg_body["delete"] = ",".join(stale_hostpci)

            await self._put_vm_config_with_pci_retry(
                client,
                node.name,
                vmid,
                cfg_body,
                assigned_gpus,
                used_pci_cache=used_pci_cache,
            )

            if firewall_rules is not None:
                await self._apply_firewall(client, node.name, vmid, firewall_rules)

            start_res = await self._request_data(
                client,
                "POST",
                f"/nodes/{node.name}/qemu/{vmid}/status/start",
            )
            await self._wait_if_upid(client, node.name, start_res)
            await self._wait_for_qga(client, node.name, vmid)

    async def _graceful_stop_vm(
        self,
        client: httpx.AsyncClient,
        node_name: str,
        vmid: int,
        *,
        timeout_s: int,
    ) -> None:
        """Request ACPI/QGA shutdown and fall back to forced stop on error or timeout."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        slept = 0.0
        forced_needed = False

        try:
            shut_res = await self._request_data(
                client,
                "POST",
                f"/nodes/{node_name}/qemu/{vmid}/status/shutdown",
                json_body={"timeout": timeout_s},
            )
            await self._wait_if_upid(client, node_name, shut_res)
        except ExternalServiceError:
            forced_needed = True

        if not forced_needed:
            delay = min(_INITIAL_POLL_INTERVAL_S, self._task_poll_interval_s)
            while True:
                cur = await self._get_vm_status_with_client(client, node_name, vmid)
                if cur != "running":
                    break
                elapsed = max(loop.time() - start, slept)
                if elapsed >= timeout_s:
                    forced_needed = True
                    break
                await self._sleep(delay)
                slept += delay
                delay = min(delay * 2.0, self._task_poll_interval_s)

        if forced_needed:
            stop_res = await self._request_data(
                client,
                "POST",
                f"/nodes/{node_name}/qemu/{vmid}/status/stop",
            )
            await self._wait_if_upid(client, node_name, stop_res)

    async def shutdown_vm(
        self,
        node: Node,
        *,
        vmid: int,
        timeout_s: int,
    ) -> None:
        """Gracefully shut down VM (with forced stop fallback) and detach GPUs."""
        async with self._open_client(node) as client:
            status = await self._get_vm_status_with_client(client, node.name, vmid)
            if status == "missing":
                return

            if status == "running":
                await self._graceful_stop_vm(
                    client, node.name, vmid, timeout_s=timeout_s
                )

            cfg = await self._get_vm_config(client, node.name, vmid)
            hostpci_keys = sorted(k for k in cfg if _HOSTPCI_KEY_RE.match(k))
            if hostpci_keys:
                detach_res = await self._request_data(
                    client,
                    "PUT",
                    f"/nodes/{node.name}/qemu/{vmid}/config",
                    json_body={"delete": ",".join(hostpci_keys)},
                )
                await self._wait_if_upid(client, node.name, detach_res)

    async def clone_vm(
        self,
        node: Node,
        *,
        source_vmid: int,
        new_vmid: int,
        new_name: str,
        ip_cidr: str,
        gateway: str,
        username: str,
        ssh_keys: Sequence[str],
        extra_pools: Mapping[ExtraPoolName, ExtraPoolDef],
        firewall_rules: Sequence[dict[str, object]],
    ) -> None:
        """Full-clone ``scsi0`` only on ``local-zfs`` and allocate fresh extra disks.

        In Proxmox VE, ``PUT .../config`` with ``delete=scsi1,scsi2`` detaches
        secondary disks without deleting their backing volumes (leaving them as
        ``unused*`` entries, which ``QemuServer::clone_vm`` skips). We temporarily
        detach ``scsi1``/``scsi2`` around the ``full=1`` clone and re-attach them
        in a ``finally`` block so multi-terabyte ``fast``/``hdd`` data is never copied.
        """
        async with self._open_client(node) as client:
            src_cfg = await self._get_vm_config(client, node.name, source_vmid)
            detached: dict[str, object] = {}
            for key in ("scsi1", "scsi2"):
                if key in src_cfg and src_cfg[key] is not None:
                    detached[key] = src_cfg[key]

            if detached:
                detach_res = await self._request_data(
                    client,
                    "PUT",
                    f"/nodes/{node.name}/qemu/{source_vmid}/config",
                    json_body={"delete": ",".join(sorted(detached))},
                )
                await self._wait_if_upid(client, node.name, detach_res)

            try:
                clone_res = await self._request_data(
                    client,
                    "POST",
                    f"/nodes/{node.name}/qemu/{source_vmid}/clone",
                    json_body={
                        "newid": new_vmid,
                        "name": new_name,
                        "full": 1,
                        "storage": "local-zfs",
                    },
                )
                await self._wait_if_upid(client, node.name, clone_res)
            finally:
                if detached:
                    reattach_res = await self._request_data(
                        client,
                        "PUT",
                        f"/nodes/{node.name}/qemu/{source_vmid}/config",
                        json_body=detached,
                    )
                    await self._wait_if_upid(client, node.name, reattach_res)

            cfg_body: dict[str, object] = {
                "ciuser": username,
                "sshkeys": _encode_sshkeys(ssh_keys),
                "ipconfig0": f"ip={ip_cidr},gw={gateway}",
                "nameserver": gateway,
            }
            cfg_body.update(self._build_extra_pool_disks(extra_pools))
            cfg_res = await self._request_data(
                client,
                "PUT",
                f"/nodes/{node.name}/qemu/{new_vmid}/config",
                json_body=cfg_body,
            )
            await self._wait_if_upid(client, node.name, cfg_res)
            await self._apply_firewall(client, node.name, new_vmid, firewall_rules)

    async def destroy_vm(self, node: Node, *, vmid: int) -> None:
        """Gracefully shut down VM if running (with forced-stop fallback) and purge disks."""
        async with self._open_client(node) as client:
            status = await self._get_vm_status_with_client(client, node.name, vmid)
            if status == "missing":
                return
            if status == "running":
                await self._graceful_stop_vm(
                    client,
                    node.name,
                    vmid,
                    timeout_s=self._destroy_shutdown_timeout_s,
                )

            response = await self._request_raw(
                client,
                "DELETE",
                f"/nodes/{node.name}/qemu/{vmid}",
                params={"purge": 1, "destroy-unreferenced-disks": 1},
            )
            if _is_missing_vm_response(response):
                return
            data = self._unwrap_data(response, f"DELETE /nodes/{node.name}/qemu/{vmid}")
            await self._wait_if_upid(client, node.name, data)

    async def rename_vm(
        self,
        node: Node,
        *,
        vmid: int,
        new_name: str,
    ) -> None:
        """Update the Proxmox VM configuration name."""
        async with self._open_client(node) as client:
            cfg_res = await self._request_data(
                client,
                "PUT",
                f"/nodes/{node.name}/qemu/{vmid}/config",
                json_body={"name": new_name},
            )
            await self._wait_if_upid(client, node.name, cfg_res)

    async def get_vm_status(
        self, node: Node, *, vmid: int
    ) -> Literal["running", "stopped", "missing"]:
        """Return current Proxmox VM runtime state or ``missing``."""
        async with self._open_client(node) as client:
            return await self._get_vm_status_with_client(client, node.name, vmid)

    async def get_node_uptime(self, node: Node) -> int | None:
        """Return current Proxmox node uptime in seconds, or ``None`` if unavailable."""
        async with self._open_client(node) as client:
            status_data = await self._request_data(
                client, "GET", f"/nodes/{node.name}/status"
            )
        if not isinstance(status_data, Mapping):
            raise ExternalServiceError(
                f"Proxmox /nodes/{node.name}/status returned unexpected payload"
            )
        raw_uptime = cast(Mapping[str, object], status_data).get("uptime")
        if (
            isinstance(raw_uptime, int)
            and not isinstance(raw_uptime, bool)
            and raw_uptime >= 0
        ):
            return raw_uptime
        return None

    async def reboot_node(self, node: Node) -> None:
        """Request a physical Proxmox VE node reboot via ``POST /nodes/{node}/status``."""
        async with self._open_client(node) as client:
            await self._request_data(
                client,
                "POST",
                f"/nodes/{node.name}/status",
                json_body={"command": "reboot"},
            )

    async def sync_ssh_keys(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        ssh_keys: Sequence[str],
        is_running: bool,
    ) -> None:
        """Push SSH public keys via QGA when running or Cloud-Init when stopped."""
        async with self._open_client(node) as client:
            if is_running:
                await self._wait_for_qga(client, node.name, vmid)
                keys_payload = "\n".join(k.strip() for k in ssh_keys if k.strip())
                if keys_payload:
                    keys_payload += "\n"
                await self._qga_exec(
                    client,
                    node.name,
                    vmid,
                    "/bin/sh",
                    extra_args=["-c", _CLOUD_INIT_SSH_SCRIPT, "_", username],
                    input_data=keys_payload,
                )
            else:
                cfg_res = await self._request_data(
                    client,
                    "PUT",
                    f"/nodes/{node.name}/qemu/{vmid}/config",
                    json_body={"sshkeys": _encode_sshkeys(ssh_keys)},
                )
                await self._wait_if_upid(client, node.name, cfg_res)

    async def configure_guest(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        uid: int,
        image: VmImage,
        smb_ip: str,
        smb_secret: str | None,
        regenerate_identity: bool = False,
        gpu_power_limits: Mapping[str, int] | None = None,
    ) -> None:
        """Sync and run ``mlgate-guest-init`` via QGA with secrets passed over stdin."""
        body: dict[str, object] = {
            "username": username,
            "uid": uid,
            "image": image,
            "smb_ip": smb_ip,
            "smb_secret": smb_secret,
            "regenerate_identity": regenerate_identity,
        }
        if gpu_power_limits is not None:
            body["gpu_power_limits"] = dict(gpu_power_limits)
        payload = json.dumps(body, sort_keys=True)
        async with self._open_client(node) as client:
            await self._wait_for_qga(client, node.name, vmid)
            await self._qga_write_file(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-guest-init",
                load_guest_init_script(),
            )
            await self._qga_exec(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-guest-init",
                extra_args=["--json-stdin"],
                input_data=payload,
            )

    async def enforce_gpu_power_limits(
        self,
        node: Node,
        *,
        vmid: int,
        gpu_power_limits: Mapping[str, int],
    ) -> GpuPowerLimitCheckResult:
        """Check and re-apply GPU power limits via QGA without long ping waits."""
        payload = json.dumps({"limits": dict(gpu_power_limits)}, sort_keys=True)
        async with self._open_client(node) as client:
            out_data, _ = await self._qga_exec(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-gpu-power-limit",
                extra_args=["--enforce", "--json-stdin"],
                input_data=payload,
                timeout_s=min(self._qga_poll_timeout_s, 15.0),
            )
        if not out_data.strip():
            raise ExternalServiceError(
                f"mlgate-gpu-power-limit returned empty output on VM {vmid}"
            )
        try:
            parsed_obj = cast(object, json.loads(out_data))
        except ValueError as exc:
            raise ExternalServiceError(
                f"mlgate-gpu-power-limit returned invalid JSON on VM {vmid}: {exc}"
            ) from exc
        if not isinstance(parsed_obj, Mapping):
            raise ExternalServiceError(
                f"mlgate-gpu-power-limit returned non-object payload on VM {vmid}"
            )
        parsed = cast(Mapping[str, object], parsed_obj)
        raw_tampered = parsed.get("config_tampered")
        if not isinstance(raw_tampered, bool):
            raise ExternalServiceError(
                f"mlgate-gpu-power-limit response missing boolean 'config_tampered' on VM {vmid}"
            )
        config_tampered = raw_tampered
        raw_gpus = parsed.get("gpus")
        if not isinstance(raw_gpus, list) or not raw_gpus:
            raise ExternalServiceError(
                f"mlgate-gpu-power-limit returned empty or invalid 'gpus' list on VM {vmid}"
            )
        entries: list[GpuPowerLimitEntry] = []
        for raw_entry in cast(list[object], raw_gpus):
            if not isinstance(raw_entry, Mapping):
                raise ExternalServiceError(
                    f"mlgate-gpu-power-limit returned non-object GPU entry on VM {vmid}"
                )
            item = cast(Mapping[str, object], raw_entry)
            raw_idx = item.get("index")
            raw_target = item.get("target_watts")
            raw_changed = item.get("changed")
            raw_reset_ok = item.get("reset_ok")
            if (
                not isinstance(raw_idx, int)
                or isinstance(raw_idx, bool)
                or not isinstance(raw_target, int)
                or isinstance(raw_target, bool)
                or raw_target < 1
                or not isinstance(raw_changed, bool)
                or not isinstance(raw_reset_ok, bool)
            ):
                raise ExternalServiceError(
                    f"mlgate-gpu-power-limit returned malformed GPU entry on VM {vmid}"
                )
            raw_prev = item.get("previous_watts")
            prev_w = (
                float(raw_prev)
                if isinstance(raw_prev, int | float) and not isinstance(raw_prev, bool)
                else None
            )
            raw_applied = item.get("applied_watts")
            applied_w = (
                float(raw_applied)
                if isinstance(raw_applied, int | float)
                and not isinstance(raw_applied, bool)
                else None
            )
            raw_err = item.get("error")
            err = str(raw_err) if raw_err is not None and str(raw_err) else None
            entries.append(
                GpuPowerLimitEntry(
                    index=raw_idx,
                    name=str(item.get("name") or f"GPU {raw_idx}"),
                    target_watts=raw_target,
                    previous_watts=prev_w,
                    applied_watts=applied_w,
                    changed=raw_changed,
                    reset_ok=raw_reset_ok,
                    error=err,
                )
            )
        return GpuPowerLimitCheckResult(
            gpus=tuple(entries),
            config_tampered=config_tampered,
        )

    async def setup_desktop(
        self,
        node: Node,
        *,
        vmid: int,
        username: str,
        display_gpu_index: int | None = None,
        reset_password: bool = False,
    ) -> DesktopCredentials:
        """Sync desktop init scripts and configure desktop services via QGA.

        Existing RDP/Sunshine credentials inside the VM are preserved unless
        ``reset_password=True`` is explicitly requested.
        """
        password = secrets.token_urlsafe(16) if reset_password else ""
        payload_dict: dict[str, object] = {
            "username": username,
        }
        if password:
            payload_dict["password"] = password
        if display_gpu_index is not None:
            payload_dict["display_gpu_index"] = display_gpu_index
        payload = json.dumps(payload_dict)

        async with self._open_client(node) as client:
            await self._wait_for_qga(client, node.name, vmid)
            await self._qga_write_file(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-virtual-display",
                load_virtual_display_script(),
            )
            await self._qga_write_file(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-desktop-init",
                load_desktop_init_script(),
            )
            out_data, _ = await self._qga_exec(
                client,
                node.name,
                vmid,
                "/usr/local/sbin/mlgate-desktop-init",
                extra_args=["--json-stdin"],
                input_data=payload,
            )
            vm_ip = ""
            if out_data.strip():
                try:
                    parsed_out = cast(object, json.loads(out_data))
                    if isinstance(parsed_out, Mapping):
                        raw_ip = cast(Mapping[str, object], parsed_out).get("ip")
                        if isinstance(raw_ip, str):
                            vm_ip = raw_ip.strip()
                except ValueError:
                    pass
            if not vm_ip:
                try:
                    cfg = await self._get_vm_config(client, node.name, vmid)
                    vm_ip = _extract_ip_from_ipconfig(cfg.get("ipconfig0")) or ""
                except ExternalServiceError:
                    vm_ip = ""

        return DesktopCredentials(
            username=username,
            ip=vm_ip,
            password=password,
        )

    async def get_node_storage(self, node: Node) -> tuple[NodeStorageMetric, ...]:
        """Query Proxmox node storage usage for ``local-zfs``, ``fast``, and ``hdd``."""
        async with self._open_client(node) as client:
            data = await self._request_data(
                client, "GET", f"/nodes/{node.name}/storage"
            )
        if not isinstance(data, list):
            raise ExternalServiceError(
                f"Proxmox /nodes/{node.name}/storage returned non-list payload"
            )

        metrics: list[NodeStorageMetric] = []
        for item in cast(list[object], data):
            if not isinstance(item, Mapping):
                continue
            entry = cast(Mapping[str, object], item)
            pool = entry.get("storage")
            if not isinstance(pool, str) or pool not in _TRACKED_STORAGE_POOLS:
                continue
            used = entry.get("used")
            total = entry.get("total")
            if (
                isinstance(used, int)
                and not isinstance(used, bool)
                and isinstance(total, int)
                and not isinstance(total, bool)
            ):
                metrics.append(
                    NodeStorageMetric(
                        node=node.name,
                        pool=pool,
                        used_bytes=max(0, used),
                        total_bytes=max(0, total),
                    )
                )
        order = {"local-zfs": 0, "fast": 1, "hdd": 2}
        metrics.sort(key=lambda m: order.get(m.pool, 99))
        return tuple(metrics)

    async def get_node_vm_disks(self, node: Node) -> dict[int, VmDiskUsage]:
        """Query per-VM disk usage across tracked pools (``local-zfs``, ``fast``, ``hdd``)."""
        order = {"local-zfs": 0, "fast": 1, "hdd": 2}
        async with self._open_client(node) as client:
            storage_data = await self._request_data(
                client, "GET", f"/nodes/{node.name}/storage"
            )
            if not isinstance(storage_data, list):
                raise ExternalServiceError(
                    f"Proxmox /nodes/{node.name}/storage returned non-list payload"
                )
            pools: list[str] = []
            for item in cast(list[object], storage_data):
                if not isinstance(item, Mapping):
                    continue
                pool = cast(Mapping[str, object], item).get("storage")
                if (
                    isinstance(pool, str)
                    and pool in _TRACKED_STORAGE_POOLS
                    and pool not in pools
                ):
                    pools.append(pool)
            pools.sort(key=lambda p: order.get(p, 99))

            # Track per-(vmid, pool): [alloc_bytes, used_sum, all_have_used, any_has_used]
            per_vm_pool: dict[int, dict[str, tuple[int, int, bool, bool]]] = {}
            for pool in pools:
                content_data = await self._request_data(
                    client,
                    "GET",
                    f"/nodes/{node.name}/storage/{pool}/content",
                    params={"content": "images"},
                )
                if not isinstance(content_data, list):
                    continue
                for raw_vol in cast(list[object], content_data):
                    if not isinstance(raw_vol, Mapping):
                        continue
                    vol = cast(Mapping[str, object], raw_vol)
                    raw_vmid = vol.get("vmid")
                    if not isinstance(raw_vmid, int) or isinstance(raw_vmid, bool):
                        continue
                    raw_size = vol.get("size")
                    size_bytes = (
                        max(0, raw_size)
                        if isinstance(raw_size, int) and not isinstance(raw_size, bool)
                        else 0
                    )
                    raw_used = vol.get("used")
                    if isinstance(raw_used, int) and not isinstance(raw_used, bool):
                        has_used = True
                        used_val = max(0, raw_used)
                    else:
                        has_used = False
                        used_val = 0

                    vm_pools = per_vm_pool.setdefault(raw_vmid, {})
                    prev = vm_pools.get(pool)
                    if prev is None:
                        vm_pools[pool] = (size_bytes, used_val, has_used, has_used)
                    else:
                        prev_alloc, prev_used, prev_all, prev_any = prev
                        vm_pools[pool] = (
                            prev_alloc + size_bytes,
                            prev_used + used_val,
                            prev_all and has_used,
                            prev_any or has_used,
                        )

        result: dict[int, VmDiskUsage] = {}
        for vmid, vm_pools in per_vm_pool.items():
            pool_entries: list[VmDiskPoolUsage] = []
            total_alloc = 0
            total_used = 0
            any_used = False
            all_used = True
            for pool in sorted(vm_pools.keys(), key=lambda p: order.get(p, 99)):
                alloc_b, used_b, pool_all_used, pool_any_used = vm_pools[pool]
                total_alloc += alloc_b
                if pool_all_used:
                    pool_used_opt: int | None = used_b
                    total_used += used_b
                    any_used = True
                elif pool_any_used:
                    pool_used_opt = used_b
                    total_used += used_b
                    any_used = True
                    all_used = False
                else:
                    pool_used_opt = None
                    all_used = False
                pool_entries.append(
                    VmDiskPoolUsage(
                        pool=pool,
                        used_bytes=pool_used_opt,
                        allocated_bytes=alloc_b,
                    )
                )
            result[vmid] = VmDiskUsage(
                node=node.name,
                vmid=vmid,
                used_bytes=total_used if any_used else None,
                allocated_bytes=total_alloc,
                pools=tuple(pool_entries),
                used_partial=any_used and not all_used,
            )
        return result

    async def probe_node_inventory(
        self,
        node: Node,
        *,
        pci_devices: tuple[str, ...] = (),
        desktop_display_pci: str | None = None,
        gpu_types: Mapping[str, GpuTypeDef] | None = None,
    ) -> NodeInventory:
        """Probe CPU cores, RAM, PCI GPUs, optional display GPU, and IOMMU isolation."""
        async with self._open_client(node) as client:
            status_data = await self._request_data(
                client, "GET", f"/nodes/{node.name}/status"
            )
            pci_data = await self._request_data(
                client, "GET", f"/nodes/{node.name}/hardware/pci"
            )

        if not isinstance(status_data, Mapping):
            raise ExternalServiceError(
                f"Proxmox /nodes/{node.name}/status returned unexpected payload"
            )
        if not isinstance(pci_data, list):
            raise ExternalServiceError(
                f"Proxmox /nodes/{node.name}/hardware/pci returned unexpected payload"
            )

        status_map = cast(Mapping[str, object], status_data)
        cpuinfo = status_map.get("cpuinfo")
        meminfo = status_map.get("memory")
        cpu_cores = 0
        cpu_model: str | None = None
        if isinstance(cpuinfo, Mapping):
            cpuinfo_map = cast(Mapping[str, object], cpuinfo)
            raw_cpus = cpuinfo_map.get("cpus")
            if isinstance(raw_cpus, int) and not isinstance(raw_cpus, bool):
                cpu_cores = raw_cpus
            raw_model = cpuinfo_map.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                cpu_model = raw_model.strip()
        ram_gb = 0
        if isinstance(meminfo, Mapping):
            raw_total = cast(Mapping[str, object], meminfo).get("total")
            if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                ram_gb = int(raw_total // (1024**3))

        all_pci = [
            cast(Mapping[str, object], entry)
            for entry in cast(list[object], pci_data)
            if isinstance(entry, Mapping)
        ]

        allowed_pci = {_normalize_pci_addr(p) for p in pci_devices}
        raw_display_pci = desktop_display_pci or node.desktop_display_pci
        target_display_pci = (
            _normalize_pci_addr(raw_display_pci) if raw_display_pci else None
        )
        expected_compute_vendors: frozenset[str] = _GPU_VENDORS
        if gpu_types is not None and node.gpus:
            resolved_vendors = {
                _VENDOR_HEX_BY_NAME[gpu_types[gt].vendor]
                for gt in node.gpus
                if gt in gpu_types and gpu_types[gt].vendor in _VENDOR_HEX_BY_NAME
            }
            if resolved_vendors:
                expected_compute_vendors = frozenset(resolved_vendors)

        display_entry: Mapping[str, object] | None = None
        gpu_entries: list[Mapping[str, object]] = []
        for entry in all_pci:
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            norm_id = _normalize_pci_addr(raw_id)
            pci_class = str(entry.get("class") or "").lower()
            vendor = str(entry.get("vendor") or "").lower()
            vendor_name = str(entry.get("vendor_name") or "").lower()
            device_name = str(entry.get("device_name") or "").lower()

            if (
                vendor in _EXCLUDED_VGA_VENDORS
                or "aspeed" in vendor_name
                or "aspeed" in device_name
                or "bmc" in device_name
                or "matrox" in vendor_name
            ):
                continue

            if not pci_class.startswith(_PCI_DISPLAY_CLASS_PREFIX):
                continue

            if target_display_pci is not None and norm_id == target_display_pci:
                display_entry = entry

            if allowed_pci:
                if norm_id not in allowed_pci:
                    continue
            else:
                if vendor and vendor not in expected_compute_vendors:
                    continue

            gpu_entries.append(entry)

        # When desktop_display_pci is an auxiliary GPU (e.g. Ryzen 8700G iGPU alongside
        # a compute dGPU), exclude it from compute gpu_entries so it is not counted
        # against node.gpus.
        expected_compute_total = sum(node.gpus.values())
        if (
            target_display_pci is not None
            and not allowed_pci
            and expected_compute_total > 0
            and len(gpu_entries) > expected_compute_total
        ):
            gpu_entries = [
                e
                for e in gpu_entries
                if _normalize_pci_addr(str(e.get("id") or "")) != target_display_pci
            ]

        gpu_entries.sort(key=lambda e: _normalize_pci_addr(str(e.get("id") or "")))

        assigned_counts: dict[str, int] = {}
        gpus: list[NodeGpuInfo] = []
        # Map IOMMU group -> allowed (pci_slot, vendor_hex) pairs. Checking vendor +
        # display/audio class prevents APU multi-function siblings (e.g. AMD 1022 USB
        # xHCI / PSP on the same slot as a 1002 iGPU) from bypassing isolation checks.
        allowed_group_peers: dict[int, set[tuple[str, str]]] = {}
        compute_groups: set[int] = set()
        iommu_isolated = True
        desktop_display_gpu: NodeGpuInfo | None = None

        for idx, entry in enumerate(gpu_entries):
            pci_addr = str(entry.get("id") or "").strip()
            vendor = str(entry.get("vendor") or "").lower()
            device_name = str(entry.get("device_name") or "")
            raw_iommu = entry.get("iommugroup")
            iommu_group = (
                raw_iommu
                if isinstance(raw_iommu, int) and not isinstance(raw_iommu, bool)
                else -1
            )
            if iommu_group < 0:
                iommu_isolated = False

            gpu_type = _match_gpu_type(device_name, vendor, node.gpus, assigned_counts)
            assigned_counts[gpu_type] = assigned_counts.get(gpu_type, 0) + 1

            raw_vram = entry.get("vram_gb")
            vram_gb = (
                raw_vram
                if isinstance(raw_vram, int) and not isinstance(raw_vram, bool)
                else 0
            )
            info = NodeGpuInfo(
                gpu_id=f"gpu-{idx}",
                gpu_type=gpu_type,
                pci_address=pci_addr,
                iommu_group=iommu_group,
                vram_gb=vram_gb,
            )
            gpus.append(info)
            if (
                target_display_pci is not None
                and _normalize_pci_addr(pci_addr) == target_display_pci
            ):
                desktop_display_gpu = info
            compute_groups.add(iommu_group)
            allowed_group_peers.setdefault(iommu_group, set()).add(
                (_pci_slot(pci_addr), vendor)
            )

        if desktop_display_gpu is None and display_entry is not None:
            pci_addr = str(display_entry.get("id") or "").strip()
            vendor = str(display_entry.get("vendor") or "").lower()
            raw_iommu = display_entry.get("iommugroup")
            iommu_group = (
                raw_iommu
                if isinstance(raw_iommu, int) and not isinstance(raw_iommu, bool)
                else -1
            )
            if iommu_group < 0 or iommu_group in compute_groups:
                iommu_isolated = False
            aux_type = (
                "amd-igpu"
                if vendor == "0x1002"
                else "intel-igpu"
                if vendor == "0x8086"
                else "display-gpu"
            )
            desktop_display_gpu = NodeGpuInfo(
                gpu_id="display-0",
                gpu_type=aux_type,
                pci_address=pci_addr,
                iommu_group=iommu_group,
                vram_gb=0,
            )
            allowed_group_peers.setdefault(iommu_group, set()).add(
                (_pci_slot(pci_addr), vendor)
            )

        # Verify GPU IOMMU groups are valid and contain no unrelated non-bridge
        # devices; multiple GPUs sharing a group is valid for full-set nodes
        # (validated against allow_flavors during onboarding).
        if iommu_isolated and allowed_group_peers:
            for entry in all_pci:
                raw_iommu = entry.get("iommugroup")
                if not isinstance(raw_iommu, int) or isinstance(raw_iommu, bool):
                    continue
                if raw_iommu not in allowed_group_peers:
                    continue
                pci_class = str(entry.get("class") or "").lower()
                if pci_class.startswith(_PCI_BRIDGE_CLASS_PREFIX):
                    continue
                raw_id = entry.get("id")
                if not isinstance(raw_id, str):
                    continue
                vendor = str(entry.get("vendor") or "").lower()
                slot = _pci_slot(raw_id)
                is_gpu_or_audio = pci_class.startswith(
                    _PCI_DISPLAY_CLASS_PREFIX
                ) or pci_class.startswith(_PCI_AUDIO_CLASS_PREFIX)
                if not (
                    is_gpu_or_audio and (slot, vendor) in allowed_group_peers[raw_iommu]
                ):
                    iommu_isolated = False
                    break

        return NodeInventory(
            cpu_cores=cpu_cores,
            ram_gb=ram_gb,
            gpus=tuple(gpus),
            iommu_isolated=iommu_isolated,
            desktop_display_gpu=desktop_display_gpu,
            cpu_model=cpu_model,
        )
