"""Stdlib ``asyncio`` HTTP/1.1 server for Proxmox unattended install and firstboot."""

import asyncio
import base64
import binascii
import json
import os
import re
import shlex
import tempfile
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs

from mlgate_core.errors import NotFoundError, ValidationError
from mlgate_core.machines import normalize_mac
from mlgate_core.ports import (
    Clock,
    MetricsClient,
    NodeProvisioner,
    Notifier,
    Registry,
)
from mlgate_core.types import CoreConfig, Node, PveInstallDisk, PveInstallProbe
from mlgate_core.usecases.pve_install import handle_pve_firstboot, handle_pve_install

_DEFAULT_MAX_BODY_BYTES = 1_048_576  # 1 MiB
_DEFAULT_READ_TIMEOUT_S = 10.0
_MAX_HEADER_BYTES = 65_536
_ALLOWED_HOST_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "ssh-rsa",
    }
)
_HOST_KEY_BLOB_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")

_STATUS_REASONS: dict[int, str] = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    413: "Payload Too Large",
    500: "Internal Server Error",
}


class _RequestPayloadTooLargeError(Exception):
    """Raised when incoming HTTP request body exceeds configured byte limit."""


class _BadHttpRequestError(Exception):
    """Raised when incoming HTTP framing or headers are malformed."""


def _parse_probe_payload(raw: object) -> PveInstallProbe:
    if not isinstance(raw, dict):
        raise _BadHttpRequestError("Probe payload must be a JSON object")
    payload = cast(dict[str, object], raw)

    macs: list[str] = []
    if "macs" in payload:
        raw_macs = payload["macs"]
        if not isinstance(raw_macs, list):
            raise _BadHttpRequestError("'macs' must be a JSON array")
        for item in cast(list[object], raw_macs):
            if not isinstance(item, str):
                raise _BadHttpRequestError("'macs' elements must be strings")
            macs.append(item)
    elif isinstance(payload.get("network_interfaces"), list):
        for iface in cast(list[object], payload["network_interfaces"]):
            if isinstance(iface, dict):
                mac_val = cast(dict[str, object], iface).get("mac")
                if isinstance(mac_val, str):
                    macs.append(mac_val)
    else:
        raise _BadHttpRequestError("Probe payload requires 'macs' array")

    dmi_product: str | None = None
    dmi_manufacturer: str | None = None
    raw_prod = payload.get("dmi_product")
    raw_mfg = payload.get("dmi_manufacturer")
    if isinstance(raw_prod, str):
        dmi_product = raw_prod
    if isinstance(raw_mfg, str):
        dmi_manufacturer = raw_mfg

    raw_dmi = payload.get("dmi")
    if isinstance(raw_dmi, dict):
        dmi_map = cast(dict[str, object], raw_dmi)
        sys_map = (
            cast(dict[str, object], dmi_map["system"])
            if isinstance(dmi_map.get("system"), dict)
            else dmi_map
        )
        if dmi_product is None:
            for key in ("product", "name", "product_name", "system-product-name"):
                val = sys_map.get(key)
                if isinstance(val, str) and val.strip():
                    dmi_product = val.strip()
                    break
        if dmi_manufacturer is None:
            for key in ("manufacturer", "vendor", "system-manufacturer"):
                val = sys_map.get(key)
                if isinstance(val, str) and val.strip():
                    dmi_manufacturer = val.strip()
                    break

    disks: list[PveInstallDisk] = []
    if "disks" in payload and payload["disks"] is not None:
        raw_disks = payload["disks"]
        if not isinstance(raw_disks, list):
            raise _BadHttpRequestError("'disks' must be a JSON array")
        for entry in cast(list[object], raw_disks):
            if not isinstance(entry, dict):
                raise _BadHttpRequestError("'disks' elements must be JSON objects")
            dmap = cast(dict[str, object], entry)
            devpath = dmap.get("devpath") or dmap.get("path")
            if not isinstance(devpath, str) or not devpath.strip():
                raise _BadHttpRequestError("Disk entry missing string 'devpath'")
            raw_model = dmap.get("model")
            model = raw_model if isinstance(raw_model, str) else None
            raw_size = dmap.get("size_bytes")
            if raw_size is None:
                raw_size = dmap.get("size")
            size_bytes = (
                raw_size
                if isinstance(raw_size, int) and not isinstance(raw_size, bool)
                else None
            )
            disks.append(
                PveInstallDisk(
                    devpath=devpath,
                    model=model,
                    size_bytes=size_bytes,
                )
            )

    return PveInstallProbe(
        macs=tuple(macs),
        dmi_product=dmi_product,
        dmi_manufacturer=dmi_manufacturer,
        disks=tuple(disks),
    )


def _parse_firstboot_payload(raw: object) -> tuple[str, tuple[str, ...]]:
    if not isinstance(raw, dict):
        raise _BadHttpRequestError("Firstboot payload must be a JSON object")
    payload = cast(dict[str, object], raw)
    node_id: str | None = None
    for key in ("node", "node_name", "mac", "hostname", "fqdn"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            node_id = val.strip()
            break
    if node_id is None:
        raise _BadHttpRequestError(
            "Firstboot payload requires non-empty 'node' or 'mac'"
        )

    host_keys: list[str] = []
    raw_keys = payload.get("ssh_host_keys")
    if raw_keys is not None:
        if not isinstance(raw_keys, list):
            raise _BadHttpRequestError("'ssh_host_keys' must be a JSON array")
        for item in cast(list[object], raw_keys):
            if not isinstance(item, str):
                raise _BadHttpRequestError("'ssh_host_keys' elements must be strings")
            cleaned = item.strip()
            if cleaned:
                host_keys.append(cleaned)

    return node_id, tuple(host_keys)


def _validate_ssh_host_key(raw_key: str) -> tuple[str, str] | None:
    if "\n" in raw_key or "\r" in raw_key:
        return None
    parts = raw_key.split()
    if len(parts) < 2:
        return None
    key_type, key_blob = parts[0], parts[1]
    if key_type not in _ALLOWED_HOST_KEY_TYPES:
        return None
    if not _HOST_KEY_BLOB_RE.fullmatch(key_blob):
        return None
    try:
        decoded = base64.b64decode(key_blob, validate=True)
    except binascii.Error:
        return None
    if len(decoded) < 32:
        return None
    return key_type, key_blob


def _known_hosts_line_matches_host(line: str, host_ip: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    parts = stripped.split(None, 1)
    if not parts:
        return False
    host_tokens = parts[0].split(",")
    return host_ip in host_tokens


def _pin_ssh_host_keys(
    known_hosts_path: Path,
    host_ip: str,
    raw_keys: Sequence[str],
) -> bool:
    validated: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_key in raw_keys:
        parsed = _validate_ssh_host_key(raw_key)
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            validated.append(parsed)
    if not validated:
        return False

    existing_lines: list[str] = []
    if known_hosts_path.exists():
        existing_lines = [
            line
            for line in known_hosts_path.read_text(encoding="utf-8").splitlines()
            if not _known_hosts_line_matches_host(line, host_ip)
        ]

    for key_type, key_blob in validated:
        existing_lines.append(f"{host_ip} {key_type} {key_blob}")
    content = "\n".join(existing_lines) + "\n"

    known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".known_hosts-", suffix=".tmp", dir=str(known_hosts_path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, known_hosts_path)
        os.chmod(known_hosts_path, 0o644)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _resolve_installing_node(registry: Registry, node_id: str) -> Node | None:
    cleaned = node_id.strip()
    node = registry.get_node(cleaned)
    if node is None:
        try:
            mac = normalize_mac(cleaned)
        except ValidationError:
            mac = None
        if mac is not None:
            node = registry.get_node_by_mac(mac)
    if node is None or node.state != "installing":
        return None
    return node


def _render_firstboot_script(node_name: str, callback_url: str) -> str:
    node_json = json.dumps(node_name)
    payload_prefix = '{"node": ' + node_json + ', "ssh_host_keys": ['
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'host_keys_json=""\n'
        "for f in /etc/ssh/ssh_host_ed25519_key.pub "
        "/etc/ssh/ssh_host_ecdsa_key.pub "
        "/etc/ssh/ssh_host_rsa_key.pub; do\n"
        '  if [ -r "$f" ]; then\n'
        '    line=$(awk \'NF>=2 {print $1 " " $2; exit}\' "$f")\n'
        '    if [ -n "$line" ]; then\n'
        '      host_keys_json="${host_keys_json:+${host_keys_json},}\\"${line}\\""\n'
        "    fi\n"
        "  fi\n"
        "done\n"
        f'payload={shlex.quote(payload_prefix)}"${{host_keys_json}}]}}"\n'
        "curl -fsS --retry 12 --retry-delay 5 --retry-all-errors "
        "-X POST -H 'Content-Type: application/json' "
        '-d "$payload" '
        f"{shlex.quote(callback_url)}\n"
    )


class HttpInstallServer:
    """Asyncio HTTP/1.1 server handling ``/pve-install``, ``/pve-firstboot``, and ``/healthz``."""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 8880,
        registry: Registry,
        provisioner: NodeProvisioner,
        metrics: MetricsClient,
        notifier: Notifier,
        clock: Clock,
        core_config: CoreConfig | None = None,
        mutation_lock: asyncio.Lock | None = None,
        root_password_hash: str = "!",
        root_password: str | None = None,
        known_hosts_path: Path | None = None,
        max_body_bytes: int = _DEFAULT_MAX_BODY_BYTES,
        read_timeout_s: float = _DEFAULT_READ_TIMEOUT_S,
    ) -> None:
        self._host = host
        self._port = port
        self._registry = registry
        self._provisioner = provisioner
        self._metrics = metrics
        self._notifier = notifier
        self._clock = clock
        self._core_config = core_config
        self._mutation_lock = mutation_lock
        self._root_password_hash = root_password_hash
        self._root_password = root_password
        self._known_hosts_path = known_hosts_path
        self._max_body_bytes = max_body_bytes
        self._read_timeout_s = read_timeout_s
        self._server: asyncio.Server | None = None

    @property
    def bound_port(self) -> int:
        """Return the TCP port the server is currently listening on."""
        if self._server is None or not self._server.sockets:
            raise RuntimeError("HttpInstallServer is not started")
        sockname = cast(tuple[object, ...], self._server.sockets[0].getsockname())
        port = sockname[1]
        if not isinstance(port, int):
            raise RuntimeError(f"Unexpected socket port: {port!r}")
        return port

    async def start(self) -> None:
        """Start listening for incoming HTTP/1.1 connections."""
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self._host,
            port=self._port,
            limit=_MAX_HEADER_BYTES,
        )

    async def stop(self) -> None:
        """Stop accepting connections and wait for active handlers to drain."""
        if self._server is None:
            return
        server = self._server
        self._server = None
        server.close()
        await server.wait_closed()

    async def __aenter__(self) -> "HttpInstallServer":
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        body: bytes,
        *,
        content_type: str = "application/json; charset=utf-8",
    ) -> None:
        reason = _STATUS_REASONS.get(status_code, "OK")
        header = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        try:
            writer.write(header + body)
            await writer.drain()
        except ConnectionError:
            pass

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        payload: dict[str, object],
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, status_code, body)

    async def _read_chunked_body(
        self,
        reader: asyncio.StreamReader,
        deadline: float,
    ) -> bytes:
        loop = asyncio.get_running_loop()
        chunks: list[bytes] = []
        total = 0

        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            size_line = await asyncio.wait_for(
                reader.readuntil(b"\r\n"), timeout=remaining
            )
            size_token = size_line[:-2].split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError as exc:
                raise _BadHttpRequestError("Invalid chunk size") from exc
            if chunk_size < 0:
                raise _BadHttpRequestError("Negative chunk size")
            if chunk_size == 0:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=remaining)
                break

            total += chunk_size
            if total > self._max_body_bytes:
                raise _RequestPayloadTooLargeError

            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            data = await asyncio.wait_for(
                reader.readexactly(chunk_size + 2), timeout=remaining
            )
            if not data.endswith(b"\r\n"):
                raise _BadHttpRequestError("Malformed chunk terminator")
            chunks.append(data[:-2])

        return b"".join(chunks)

    async def _read_http_request(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[str, str, bytes]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._read_timeout_s

        try:
            raw_head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=self._read_timeout_s
            )
        except asyncio.LimitOverrunError as exc:
            raise _BadHttpRequestError("HTTP headers too large") from exc

        head_text = raw_head[:-4].decode("latin-1")
        lines = head_text.split("\r\n")
        if not lines or not lines[0]:
            raise _BadHttpRequestError("Empty request line")

        parts = lines[0].split(" ")
        if len(parts) != 3:
            raise _BadHttpRequestError("Malformed request line")
        method, raw_target, version = parts
        if not version.startswith("HTTP/1."):
            raise _BadHttpRequestError("Unsupported HTTP version")

        path = raw_target
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" not in line:
                raise _BadHttpRequestError("Malformed header line")
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()

        transfer_encoding = headers.get("transfer-encoding", "").lower()
        if "chunked" in transfer_encoding:
            body = await self._read_chunked_body(reader, deadline)
            return method.upper(), path, body

        content_length = 0
        if "content-length" in headers:
            try:
                content_length = int(headers["content-length"])
            except ValueError as exc:
                raise _BadHttpRequestError("Invalid Content-Length") from exc
            if content_length < 0:
                raise _BadHttpRequestError("Negative Content-Length")
            if content_length > self._max_body_bytes:
                raise _RequestPayloadTooLargeError

        if content_length == 0:
            return method.upper(), path, b""

        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError
        body = await asyncio.wait_for(
            reader.readexactly(content_length), timeout=remaining
        )
        return method.upper(), path, body

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                method, path, body = await self._read_http_request(reader)
            except TimeoutError:
                await self._send_json(writer, 408, {"error": "request_timeout"})
                return
            except _RequestPayloadTooLargeError:
                await self._send_json(writer, 413, {"error": "payload_too_large"})
                return
            except (_BadHttpRequestError, UnicodeDecodeError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return
            except (asyncio.IncompleteReadError, ConnectionError):
                return

            await self._dispatch(writer, method, path, body)
        except Exception as exc:
            await self._send_json(writer, 500, {"error": str(exc)})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def _dispatch(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        path: str,
        body: bytes,
    ) -> None:
        route, _, query_str = path.partition("?")

        if route == "/healthz":
            if method != "GET":
                await self._send_json(writer, 405, {"error": "method_not_allowed"})
                return
            await self._send_json(writer, 200, {"ok": True})
            return

        if route == "/pve-install":
            if method != "POST":
                await self._send_json(writer, 405, {"error": "method_not_allowed"})
                return
            try:
                decoded = cast(object, json.loads(body.decode("utf-8")))
                probe = _parse_probe_payload(decoded)
            except (UnicodeDecodeError, ValueError, _BadHttpRequestError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return

            lock_ctx = (
                self._mutation_lock
                if self._mutation_lock is not None
                else nullcontext()
            )
            async with lock_ctx:
                resp = await handle_pve_install(
                    probe,
                    registry=self._registry,
                    notifier=self._notifier,
                    config=self._core_config,
                    root_password_hash=self._root_password_hash,
                    root_password=self._root_password,
                )

            if resp.status_code == 200:
                toml_bytes = (resp.answer_toml or "").encode("utf-8")
                await self._send_response(
                    writer,
                    200,
                    toml_bytes,
                    content_type="application/toml; charset=utf-8",
                )
            elif resp.status_code == 403:
                await self._send_json(
                    writer,
                    403,
                    {
                        "error": resp.reason or "install_locked",
                        "node": resp.locked_node,
                    },
                )
            else:
                await self._send_json(
                    writer,
                    resp.status_code,
                    {"error": resp.reason or "unknown_mac"},
                )
            return

        if route == "/pve-firstboot":
            if method == "GET":
                params = parse_qs(query_str)
                node_values = params.get("node", [])
                node_name = node_values[0].strip() if node_values else ""
                if not node_name:
                    await self._send_json(
                        writer, 400, {"error": "missing 'node' query parameter"}
                    )
                    return
                cfg = (
                    self._core_config if self._core_config is not None else CoreConfig()
                )
                callback_url = (
                    f"http://{cfg.ml_gate_ip}:{cfg.http_install_port}/pve-firstboot"
                )
                script = _render_firstboot_script(node_name, callback_url)
                await self._send_response(
                    writer,
                    200,
                    script.encode("utf-8"),
                    content_type="text/x-shellscript; charset=utf-8",
                )
                return

            if method != "POST":
                await self._send_json(writer, 405, {"error": "method_not_allowed"})
                return
            try:
                decoded = cast(object, json.loads(body.decode("utf-8")))
                node_id, ssh_host_keys = _parse_firstboot_payload(decoded)
            except (UnicodeDecodeError, ValueError, _BadHttpRequestError) as exc:
                await self._send_json(writer, 400, {"error": str(exc)})
                return

            lock_ctx = (
                self._mutation_lock
                if self._mutation_lock is not None
                else nullcontext()
            )
            try:
                async with lock_ctx:
                    if self._known_hosts_path is not None and ssh_host_keys:
                        installing_node = _resolve_installing_node(
                            self._registry, node_id
                        )
                        if installing_node is not None:
                            _pin_ssh_host_keys(
                                self._known_hosts_path,
                                installing_node.ip,
                                ssh_host_keys,
                            )
                    result = await handle_pve_firstboot(
                        node_id,
                        registry=self._registry,
                        provisioner=self._provisioner,
                        metrics=self._metrics,
                        notifier=self._notifier,
                        clock=self._clock,
                        config=self._core_config,
                    )
            except NotFoundError as exc:
                await self._send_json(writer, 404, {"error": str(exc)})
                return

            status = 202 if result.triggered else 200
            out: dict[str, object] = {
                "ok": True,
                "node": result.node.name,
                "state": result.node.state,
                "triggered": result.triggered,
            }
            if result.onboard_result is not None:
                out["completed_steps"] = list(result.onboard_result.completed_steps)
                if result.onboard_result.error is not None:
                    out["error"] = result.onboard_result.error
            await self._send_json(writer, status, out)
            return

        await self._send_json(writer, 404, {"error": "not_found"})
