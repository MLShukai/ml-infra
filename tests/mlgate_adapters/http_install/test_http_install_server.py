"""Contract tests for ``mlgate_adapters.http_install.HttpInstallServer``."""

import asyncio
import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override

import httpx

from mlgate_adapters.http_install import HttpInstallServer
from mlgate_adapters.sqlite import SqliteRegistry
from mlgate_core.machines import (
    ExtraPoolName,
    FlavorDef,
    GpuTypeDef,
    NodeDef,
    parse_machines_data,
)
from mlgate_core.types import (
    AlertRuleFile,
    ChannelMessage,
    ClusterMetricsSnapshot,
    CoreConfig,
    DiscordMessage,
    Node,
    NodeGpuInfo,
    NodeInventory,
    NodeStorageMetric,
    Notification,
    TemplateCleanupOutcome,
    TemplateRebuildOutcome,
    Vm,
)


class _FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def send(self, notification: Notification) -> str | None:
        self.sent.append(notification)
        return f"msg-{len(self.sent)}"

    async def edit(
        self, channel: str, message_id: str, message: DiscordMessage
    ) -> bool:
        _ = (channel, message_id, message)
        return True

    async def delete_message(self, channel: str, message_id: str) -> bool:
        _ = (channel, message_id)
        return True

    async def list_channel_messages(
        self, channel: str, *, limit: int = 50
    ) -> tuple[ChannelMessage, ...] | None:
        _ = (channel, limit)
        return ()

    async def test_dm(self, discord_id: str) -> bool:
        _ = discord_id
        return True


class _FakeMetrics:
    def __init__(self) -> None:
        self.synced_targets = 0

    async def query_cluster_metrics(
        self, nodes: Sequence[Node], running_vms: Sequence[Vm]
    ) -> ClusterMetricsSnapshot:
        _ = (nodes, running_vms)
        raise NotImplementedError

    async def sync_targets(
        self, nodes: Sequence[Node], running_vms: Sequence[Vm]
    ) -> None:
        _ = (nodes, running_vms)
        self.synced_targets += 1

    async def sync_alerts(self, alerts: Sequence[AlertRuleFile]) -> None:
        _ = alerts

    async def publish_node_storage(self, metrics: Sequence[NodeStorageMetric]) -> None:
        _ = metrics


class _FakeProvisioner:
    def __init__(self, lock: asyncio.Lock | None = None) -> None:
        self.calls: list[str] = []
        self._lock = lock
        self.observed_lock_held = False

    async def onboard_node(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        flavors: Mapping[str, FlavorDef],
        *,
        on_step: Callable[[str], None] | None = None,
    ) -> NodeInventory:
        _ = (node_def, gpu_types, flavors)
        if self._lock is not None:
            self.observed_lock_held = self._lock.locked()
        self.calls.append(node.name)
        if on_step is not None:
            on_step("tokens")
            on_step("templates")
        return NodeInventory(
            cpu_cores=32,
            ram_gb=128,
            gpus=(
                NodeGpuInfo(
                    gpu_id="gpu-0",
                    gpu_type="rtx-4090",
                    pci_address="0000:01:00.0",
                    iommu_group=14,
                    vram_gb=24,
                ),
            ),
            iommu_isolated=True,
        )

    async def rebuild_templates(
        self,
        node: Node,
        node_def: NodeDef,
        gpu_types: Mapping[str, GpuTypeDef],
        *,
        active_vmids: Mapping[str, int],
        revision: str,
    ) -> TemplateRebuildOutcome:
        _ = (node, node_def, gpu_types)
        return TemplateRebuildOutcome(
            revision=revision, active_vmids=dict(active_vmids)
        )

    async def cleanup_unused_templates(
        self,
        node: Node,
        *,
        active_vmids: Mapping[str, int],
    ) -> TemplateCleanupOutcome:
        _ = (node, active_vmids)
        return TemplateCleanupOutcome()

    async def wipe_extra_pool(
        self,
        node: Node,
        node_def: NodeDef,
        pool: ExtraPoolName,
    ) -> str:
        _ = (node, node_def)
        return f"/dev/fake-{pool}"


def _setup_registry(tmp_path: Path) -> SqliteRegistry:
    reg = SqliteRegistry(tmp_path / "registry.db")
    machines = parse_machines_data(
        {
            "gpu_types": {"rtx-4090": {"vendor": "nvidia", "vram_gb": 24}},
            "flavors": {
                "4090-1": {
                    "gpus": {"rtx-4090": 1},
                    "vcpus": 8,
                    "ram_gb": 64,
                    "disk_gb": 150,
                }
            },
            "nodes": {
                "pve-test-a": {
                    "ip": "192.168.250.21",
                    "mac": "aa:bb:cc:dd:ee:01",
                    "install_disk": "/dev/disk/by-id/nvme-test",
                    "gpus": {"rtx-4090": 1},
                }
            },
        }
    )
    reg.set_bot_state("machines_config_json", machines.to_json())
    reg.upsert_node(
        Node(
            name="pve-test-a",
            ip="192.168.250.21",
            mac="aa:bb:cc:dd:ee:01",
            state="pending_install",
            install_locked=False,
            maintenance=False,
            onboard_step=None,
            inventory=None,
            templates_rev=None,
            install_disk="/dev/disk/by-id/nvme-test",
            gpus={"rtx-4090": 1},
        )
    )
    return reg


def _test_core_config() -> CoreConfig:
    return CoreConfig(
        env_tag="[test]",
        onboard_ssh_public_key="ssh-ed25519 AAAAonboard",
        ml_gate_ip="192.168.250.2",
        http_install_port=8880,
        smb_ip="192.168.250.3",
        gateway_ip="192.168.250.1",
        vm_subnet_cidr="192.168.248.0/22",
        corp_subnet_cidr="192.168.100.0/23",
        vm_ip_range_start="192.168.249.1",
        vm_ip_range_end="192.168.249.254",
    )


class TestHttpInstallServer:
    async def test_healthz_and_pve_install_lifecycle(self, tmp_path: Path):
        reg = _setup_registry(tmp_path)
        notifier = _FakeNotifier()
        metrics = _FakeMetrics()
        lock = asyncio.Lock()
        provisioner = _FakeProvisioner(lock=lock)
        clock = _FixedClock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC))

        server = HttpInstallServer(
            host="127.0.0.1",
            port=0,
            registry=reg,
            provisioner=provisioner,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            core_config=_test_core_config(),
            mutation_lock=lock,
        )
        async with server:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base) as client:
                health = await client.get("/healthz")
                assert health.status_code == 200
                assert health.json() == {"ok": True}

                # Unknown MAC -> 404 + #ml-admin notice
                unknown_resp = await client.post(
                    "/pve-install",
                    json={
                        "macs": ["ff:ee:dd:cc:bb:aa"],
                        "dmi_manufacturer": "ASRock",
                        "dmi_product": "X670E",
                        "disks": [
                            {
                                "devpath": "/dev/nvme0n1",
                                "model": "WD Black",
                                "size_bytes": 1024**4,
                            }
                        ],
                    },
                )
                assert unknown_resp.status_code == 404
                assert notifier.sent[-1].kind == "pve_install_unknown"
                assert "ff:ee:dd:cc:bb:aa" in notifier.sent[-1].message.content

                # Known unlocked MAC -> 200 answer.toml + locks node
                ok_resp = await client.post(
                    "/pve-install",
                    json={"macs": ["AA-BB-CC-DD-EE-01"]},
                )
                assert ok_resp.status_code == 200
                assert ok_resp.headers["content-type"].startswith("application/toml")
                assert 'cidr = "192.168.250.21/22"' in ok_resp.text
                assert 'filter.ID_NET_NAME_MAC = "enxaabbccddee01"' in ok_resp.text
                assert 'filter.ID_SERIAL = "test*"' in ok_resp.text
                assert 'ordering = "fully-up"' in ok_resp.text
                assert (
                    "http://192.168.250.2:8880/pve-firstboot?node=pve-test-a"
                    in ok_resp.text
                )

                # GET /pve-firstboot?node=... returns Proxmox from-url callback script
                fb_script_resp = await client.get("/pve-firstboot?node=pve-test-a")
                assert fb_script_resp.status_code == 200
                assert fb_script_resp.headers["content-type"].startswith(
                    "text/x-shellscript"
                )
                assert "#!/usr/bin/env bash" in fb_script_resp.text
                assert "http://192.168.250.2:8880/pve-firstboot" in fb_script_resp.text
                assert '"node": "pve-test-a"' in fb_script_resp.text

                fb_missing = await client.get("/pve-firstboot")
                assert fb_missing.status_code == 400

                node_after = reg.get_node("pve-test-a")
                assert node_after is not None
                assert node_after.install_locked is True
                assert node_after.state == "installing"

                # Second POST -> 403 locked
                locked_resp = await client.post(
                    "/pve-install",
                    json={"macs": ["aa:bb:cc:dd:ee:01"]},
                )
                assert locked_resp.status_code == 403
                assert locked_resp.json()["node"] == "pve-test-a"

                # Firstboot while installing -> 202 + onboard runs under mutation_lock
                fb_resp = await client.post(
                    "/pve-firstboot",
                    json={"node": "pve-test-a", "ip": "192.168.250.21"},
                )
                assert fb_resp.status_code == 202
                fb_json = fb_resp.json()
                assert fb_json["triggered"] is True
                assert fb_json["state"] == "active"
                assert provisioner.calls == ["pve-test-a"]
                assert provisioner.observed_lock_held is True

                # Idempotent second firstboot -> 200 no-op
                fb_again = await client.post(
                    "/pve-firstboot",
                    json={"node": "pve-test-a", "ip": "192.168.250.21"},
                )
                assert fb_again.status_code == 200
                assert fb_again.json()["triggered"] is False
                assert provisioner.calls == ["pve-test-a"]

                # Unknown firstboot node -> 404
                fb_missing = await client.post(
                    "/pve-firstboot",
                    json={"node": "no-such-node", "ip": "192.168.250.99"},
                )
                assert fb_missing.status_code == 404

    async def test_bad_json_and_oversized_413(self, tmp_path: Path):
        reg = _setup_registry(tmp_path)
        server = HttpInstallServer(
            host="127.0.0.1",
            port=0,
            registry=reg,
            provisioner=_FakeProvisioner(),
            metrics=_FakeMetrics(),
            notifier=_FakeNotifier(),
            clock=_FixedClock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)),
            core_config=_test_core_config(),
        )
        async with server:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base) as client:
                bad_json = await client.post(
                    "/pve-install",
                    content=b"{not-valid-json",
                    headers={"Content-Type": "application/json"},
                )
                assert bad_json.status_code == 400

                oversized = await client.post(
                    "/pve-install",
                    content=b"x" * 1_048_577,
                    headers={"Content-Type": "application/json"},
                )
                assert oversized.status_code == 413

    async def test_slowloris_read_timeout_returns_408(self, tmp_path: Path):
        reg = _setup_registry(tmp_path)
        server = HttpInstallServer(
            host="127.0.0.1",
            port=0,
            registry=reg,
            provisioner=_FakeProvisioner(),
            metrics=_FakeMetrics(),
            notifier=_FakeNotifier(),
            clock=_FixedClock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)),
            core_config=_test_core_config(),
            read_timeout_s=0.1,
        )
        async with server:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", server.bound_port
            )
            try:
                writer.write(
                    b"POST /pve-install HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Content-Length: 50\r\n"
                    b"\r\n"
                    b'{"macs":'
                )
                await writer.drain()
                raw_response = await asyncio.wait_for(reader.read(), timeout=2.0)
            finally:
                writer.close()
                await writer.wait_closed()

            assert raw_response.startswith(b"HTTP/1.1 408 Request Timeout")
            body = json.loads(raw_response.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
            assert body["error"] == "request_timeout"

    async def test_firstboot_pins_ssh_host_keys_only_when_installing(
        self, tmp_path: Path
    ):
        reg = _setup_registry(tmp_path)
        known_hosts = tmp_path / "ssh" / "known_hosts"
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        existing_other = "192.168.250.3 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMLSMB00000000000000000000000000000000000000"
        stale_node = "192.168.250.21 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISTALE00000000000000000000000000000000000000"
        known_hosts.write_text(f"{existing_other}\n{stale_node}\n", encoding="utf-8")

        valid_ed25519 = (
            "ssh-ed25519 "
            "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl "
            "root@pve-test-a"
        )
        poison_ed25519 = (
            "ssh-ed25519 "
            "AAAAC3NzaC1lZDI1NTE5AAAAIPOISON0000000000000000000000000000000000000"
        )
        observed_known_hosts: list[str] = []

        class _CheckingProvisioner(_FakeProvisioner):
            @override
            async def onboard_node(
                self,
                node: Node,
                node_def: NodeDef,
                gpu_types: Mapping[str, GpuTypeDef],
                flavors: Mapping[str, FlavorDef],
                *,
                on_step: Callable[[str], None] | None = None,
            ) -> NodeInventory:
                observed_known_hosts.append(known_hosts.read_text(encoding="utf-8"))
                return await super().onboard_node(
                    node, node_def, gpu_types, flavors, on_step=on_step
                )

        provisioner = _CheckingProvisioner()
        server = HttpInstallServer(
            host="127.0.0.1",
            port=0,
            registry=reg,
            provisioner=provisioner,
            metrics=_FakeMetrics(),
            notifier=_FakeNotifier(),
            clock=_FixedClock(datetime(2026, 12, 16, 12, 0, tzinfo=UTC)),
            core_config=_test_core_config(),
            known_hosts_path=known_hosts,
        )

        async with server:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base) as client:
                # 1. While pending_install, firstboot must NOT modify known_hosts
                pre_resp = await client.post(
                    "/pve-firstboot",
                    json={"node": "pve-test-a", "ssh_host_keys": [poison_ed25519]},
                )
                assert pre_resp.status_code == 200
                assert pre_resp.json()["triggered"] is False
                assert poison_ed25519.split()[1] not in known_hosts.read_text(
                    encoding="utf-8"
                )

                # 2. Transition to installing via /pve-install
                install_resp = await client.post(
                    "/pve-install",
                    json={"macs": ["aa:bb:cc:dd:ee:01"]},
                )
                assert install_resp.status_code == 200

                # Script from GET /pve-firstboot collects host pubkeys and passes bash -n
                script_resp = await client.get("/pve-firstboot?node=pve-test-a")
                assert script_resp.status_code == 200
                assert "/etc/ssh/ssh_host_ed25519_key.pub" in script_resp.text
                assert '"ssh_host_keys"' in script_resp.text

                # 3. Firstboot while installing pins valid key BEFORE onboard runs,
                # replaces stale key for 192.168.250.21, keeps other hosts, ignores invalid keys
                fb_resp = await client.post(
                    "/pve-firstboot",
                    json={
                        "node": "pve-test-a",
                        "ssh_host_keys": [
                            valid_ed25519,
                            "ssh-ed25519 not-valid-base64!!!",
                            "ssh-ed25519 AAAAC3\n1.2.3.4 ssh-ed25519 injected",
                        ],
                    },
                )
                assert fb_resp.status_code == 202
                assert len(observed_known_hosts) == 1
                pinned_text = observed_known_hosts[0]
                assert existing_other in pinned_text
                assert stale_node not in pinned_text
                assert (
                    "192.168.250.21 ssh-ed25519 "
                    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
                    in pinned_text
                )
                assert "injected" not in pinned_text

                # 4. Once active, re-POSTing firstboot must NOT overwrite known_hosts
                after_resp = await client.post(
                    "/pve-firstboot",
                    json={"node": "pve-test-a", "ssh_host_keys": [poison_ed25519]},
                )
                assert after_resp.status_code == 200
                assert after_resp.json()["triggered"] is False
                assert poison_ed25519.split()[1] not in known_hosts.read_text(
                    encoding="utf-8"
                )

    async def test_pve_ssh_keys_and_rescue_endpoints(self, tmp_path: Path):
        reg = _setup_registry(tmp_path)
        now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
        admin = reg.create_user(
            discord_id="d-admin",
            username="gop",
            uid=20001,
            ts_email="gop@example.com",
            is_admin=True,
            created_at=now,
        )
        reg.add_ssh_key(
            user_id=admin.id,
            key="ssh-ed25519 AAAAC3AdminSqlKey gop@laptop",
            comment="gop@laptop",
            fingerprint="SHA256:fp-admin",
            added_at=now,
        )
        pending_admin = reg.create_user(
            discord_id="d-pending-admin",
            username="oldadmin",
            uid=20002,
            ts_email="oldadmin@example.com",
            is_admin=True,
            created_at=now,
        )
        reg.add_ssh_key(
            user_id=pending_admin.id,
            key="ssh-ed25519 AAAAC3PendingAdminKey old@laptop",
            comment="old@laptop",
            fingerprint="SHA256:fp-pending-admin",
            added_at=now,
        )
        reg.schedule_user_deletion(pending_admin.id, now + timedelta(days=7))
        regular = reg.create_user(
            discord_id="d-user",
            username="alice",
            uid=20003,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        reg.add_ssh_key(
            user_id=regular.id,
            key="ssh-ed25519 AAAAC3RegularKey alice@laptop",
            comment="alice@laptop",
            fingerprint="SHA256:fp-user",
            added_at=now,
        )

        cfg = CoreConfig(
            env_tag="[test]",
            onboard_ssh_public_key="ssh-ed25519 AAAAonboard",
            extra_admin_ssh_public_keys=("ssh-ed25519 AAAAC3ExtraFileKey ops@host",),
            ml_gate_ip="192.168.250.2",
            http_install_port=8880,
            smb_ip="192.168.250.3",
            gateway_ip="192.168.250.1",
            vm_subnet_cidr="192.168.248.0/22",
            corp_subnet_cidr="192.168.100.0/23",
            vm_ip_range_start="192.168.249.1",
            vm_ip_range_end="192.168.249.254",
        )
        notifier = _FakeNotifier()
        server = HttpInstallServer(
            host="127.0.0.1",
            port=0,
            registry=reg,
            provisioner=_FakeProvisioner(),
            metrics=_FakeMetrics(),
            notifier=notifier,
            clock=_FixedClock(now),
            core_config=cfg,
        )
        async with server:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base) as client:
                # GET /pve-ssh-keys returns onboard + extra file + active ml-admin keys
                keys_resp = await client.get("/pve-ssh-keys")
                assert keys_resp.status_code == 200
                key_lines = [ln for ln in keys_resp.text.splitlines() if ln.strip()]
                assert key_lines == [
                    "ssh-ed25519 AAAAonboard",
                    "ssh-ed25519 AAAAC3ExtraFileKey ops@host",
                    "ssh-ed25519 AAAAC3AdminSqlKey gop@laptop",
                ]
                assert (await client.post("/pve-ssh-keys")).status_code == 405

                # GET /pve-rescue-init returns valid bash script targeting ml-gate endpoints
                init_resp = await client.get("/pve-rescue-init")
                assert init_resp.status_code == 200
                assert "http://192.168.250.2:8880/pve-ssh-keys" in init_resp.text
                assert "http://192.168.250.2:8880/pve-rescue-report" in init_resp.text
                check = subprocess.run(
                    ["bash", "-n"],
                    input=init_resp.text,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert check.returncode == 0, check.stderr
                # Also compile the embedded Python collector heredoc
                py_start = init_resp.text.index("python3 - <<'PY'")
                py_body = (
                    init_resp.text[py_start:].split("\n", 1)[1].split("\nPY\n", 1)[0]
                )
                compile(py_body, "<pve-rescue-init-python>", "exec")

                # POST /pve-rescue-report sends formatted hardware + SSH report to #ml-admin
                report_resp = await client.post(
                    "/pve-rescue-report",
                    json={
                        "ipv4_addresses": ["192.168.250.220"],
                        "nics": [
                            {
                                "name": "eth0",
                                "mac": "aa:bb:cc:dd:ee:88",
                                "ipv4": "192.168.250.220",
                                "link_up": True,
                            }
                        ],
                        "dmi": {
                            "manufacturer": "Supermicro",
                            "product": "H13SSL-N",
                        },
                        "disks": [
                            {
                                "devpath": "/dev/nvme0n1",
                                "by_id_paths": [
                                    "/dev/disk/by-id/nvme-KIOXIA_SSD_ABC123"
                                ],
                                "model": "KIOXIA SSD",
                                "size_bytes": 1000 * 1024**3,
                                "fstypes": ["ext4"],
                                "has_partitions": True,
                            }
                        ],
                        "gpus": [
                            {
                                "pci_address": "0000:01:00.0",
                                "description": "NVIDIA RTX 4090 [10de:2684]",
                                "iommu_group": 12,
                            }
                        ],
                    },
                )
                assert report_resp.status_code == 200
                assert report_resp.json() == {"ok": True}
                assert notifier.sent[-1].kind == "pve_rescue_ready"
                msg_text = notifier.sent[-1].message.content
                assert "ssh root@192.168.250.220" in msg_text
                assert "/dev/disk/by-id/nvme-KIOXIA_SSD_ABC123" in msg_text
                assert "0000:01:00.0" in msg_text

                # Bad payloads and wrong method rejected
                assert (await client.get("/pve-rescue-report")).status_code == 405
                assert (
                    await client.post("/pve-rescue-report", json=["not-an-object"])
                ).status_code == 400

                # POST /pve-install also injects admin SQLite + file keys into answer.toml
                install_resp = await client.post(
                    "/pve-install",
                    json={"macs": ["aa:bb:cc:dd:ee:01"]},
                )
                assert install_resp.status_code == 200
                assert "AAAAC3AdminSqlKey" in install_resp.text
                assert "AAAAC3ExtraFileKey" in install_resp.text
                assert "AAAAC3RegularKey" not in install_resp.text
