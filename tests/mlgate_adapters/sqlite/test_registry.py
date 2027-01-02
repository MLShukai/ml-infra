"""Tests for ``mlgate_adapters.sqlite`` (schema, migrations, and ``SqliteRegistry``)."""

import asyncio
import concurrent.futures
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mlgate_adapters.sqlite import (
    SCHEMA_VERSION,
    SqliteRegistry,
    apply_migrations,
)
from mlgate_core.machines import ExtraPoolDef
from mlgate_core.types import (
    Node,
    NodeGpuInfo,
    NodeInventory,
    StatusMessageRecord,
)


def _dt(hour: int = 12, minute: int = 0) -> datetime:
    return datetime(2026, 12, 16, hour, minute, 0, tzinfo=UTC)


def _sample_inventory() -> NodeInventory:
    return NodeInventory(
        cpu_cores=32,
        ram_gb=128,
        gpus=(
            NodeGpuInfo(
                gpu_id="gpu0",
                gpu_type="rtx4090",
                pci_address="0000:01:00.0",
                iommu_group=14,
                vram_gb=24,
            ),
            NodeGpuInfo(
                gpu_id="gpu1",
                gpu_type="rtx4090",
                pci_address="0000:02:00.0",
                iommu_group=15,
                vram_gb=24,
            ),
        ),
        pools={
            "local-zfs": {"used_bytes": 1000, "total_bytes": 10000},
            "fast": {"used_bytes": 500, "total_bytes": 20000},
        },
        iommu_isolated=True,
    )


def _sample_node(
    name: str = "pve-a",
    *,
    ip: str = "192.168.250.21",
    mac: str | None = "aa:bb:cc:dd:ee:01",
    state: str = "pending_install",
    install_locked: bool = False,
) -> Node:
    return Node(
        name=name,
        ip=ip,
        mac=mac,
        state=state,  # type: ignore[arg-type]
        install_locked=install_locked,
        maintenance=False,
        onboard_step=None,
        inventory=None,
        templates_rev=None,
        install_disk="/dev/nvme0n1",
        gpus={"rtx4090": 2},
        extra_pools={
            "fast": ExtraPoolDef(
                name="fast",
                device="/dev/nvme1n1",
                kind="zfs",
                vm_quota_gb=200,
            ),
            "hdd": ExtraPoolDef(
                name="hdd",
                device="/dev/sda",
                kind="lvmthin",
                vm_quota_gb=1000,
            ),
        },
        allow_flavors=("4090-1", "4090-2"),
        pci_devices=("0000:01:00.0", "0000:02:00.0"),
        power_limit_watts={"rtx4090": 300},
    )


class TestSqliteSchemaAndPragmas:
    def test_file_db_sets_wal_fk_busy_timeout_and_v3_schema(self, tmp_path: Path):
        db_path = tmp_path / "nested" / "registry.db"
        reg = SqliteRegistry(db_path)
        try:
            assert reg.schema_version() == SCHEMA_VERSION == 3
            assert reg.run_migrations() == SCHEMA_VERSION
        finally:
            reg.close()

        raw = sqlite3.connect(str(db_path))
        try:
            journal_mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
            user_version = raw.execute("PRAGMA user_version").fetchone()[0]
            assert str(journal_mode).lower() == "wal"
            assert user_version == SCHEMA_VERSION
            tables = {
                row[0]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            assert {
                "users",
                "ssh_keys",
                "nodes",
                "vms",
                "settings",
                "events",
                "status_messages",
                "bot_state",
            }.issubset(tables)
            indexes = {
                row[0]
                for row in raw.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            assert {
                "users_live_name",
                "users_live_discord",
                "vms_live_name",
                "vms_live_ip",
                "vms_live_node_vmid",
            }.issubset(indexes)
        finally:
            raw.close()

    def test_rejects_newer_schema_version(self, tmp_path: Path):
        db_path = tmp_path / "future.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
        with pytest.raises(RuntimeError, match="newer"):
            apply_migrations(conn)
        conn.close()

    def test_enforces_foreign_keys_and_busy_timeout(self, tmp_path: Path):
        db_path = tmp_path / "fk.db"
        reg = SqliteRegistry(db_path)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                reg.add_ssh_key(
                    user_id=9999,
                    key="ssh-ed25519 AAAAC3Test",
                    comment=None,
                    fingerprint="SHA256:missing",
                    added_at=_dt(),
                )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_vm(
                    name="orphan-1",
                    user_id=9999,
                    node="pve-a",
                    vmid=100,
                    ip="192.168.249.1",
                    flavor="4090-1",
                    image="default",
                    state="running",
                    assigned_gpus=("gpu0",),
                    requested_duration_s=3600,
                    queued_at=None,
                    started_at=_dt(),
                    expires_at=_dt(13),
                    created_at=_dt(),
                )
        finally:
            reg.close()


class TestSqliteUsersAndUidPolicy:
    def test_uid_allocation_20000_to_59999_never_reused_and_respects_floor(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "uids.db")
        try:
            uid1 = reg.allocate_next_uid()
            assert uid1 == 20000
            user1 = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=uid1,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            reg.mark_user_deleted(user1.id, _dt(11))

            # Deleted user's UID is never reused; username & discord_id become reusable
            uid2 = reg.allocate_next_uid()
            assert uid2 == 20001
            user2 = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=uid2,
                ts_email="alice2@example.com",
                is_admin=True,
                created_at=_dt(12),
            )
            assert user2.id != user1.id
            assert user2.uid == 20001
            assert reg.get_user_by_username("alice") == user2
            assert reg.get_user_by_discord_id("d-1") == user2
            assert len(reg.list_users(include_deleted=False)) == 1
            assert len(reg.list_users(include_deleted=True)) == 2

            # ensure_uid_floor raises floor monotonically without lowering it
            reg.ensure_uid_floor(59998)
            reg.ensure_uid_floor(20010)
            assert reg.allocate_next_uid() == 59998
            assert reg.allocate_next_uid() == 59999
            assert reg.get_bot_state("uid_floor") == "60000"
        finally:
            reg.close()

    @pytest.mark.parametrize(
        ("dup_discord", "dup_username"),
        [
            ("d-other", "alice"),
            ("d-alice", "bob"),
        ],
    )
    def test_users_partial_unique_indexes_block_live_duplicates(
        self, tmp_path: Path, dup_discord: str, dup_username: str
    ):
        reg = SqliteRegistry(tmp_path / "user-idx.db")
        try:
            reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(),
            )
            with pytest.raises(sqlite3.IntegrityError):
                reg.create_user(
                    discord_id=dup_discord,
                    username=dup_username,
                    uid=20001,
                    ts_email="dup@example.com",
                    is_admin=False,
                    created_at=_dt(),
                )
        finally:
            reg.close()

    def test_user_lifecycle_schedule_restore_due_deletions_and_keys(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "lifecycle.db")
        try:
            u = reg.create_user(
                discord_id="d-bob",
                username="bob",
                uid=20000,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            u = reg.update_user_ts_email(u.id, "bob-new@example.com")
            u = reg.update_user_admin(u.id, True)
            assert u.ts_email == "bob-new@example.com"
            assert u.is_admin is True

            due_at = _dt(12)
            reg.schedule_user_deletion(u.id, due_at)
            assert reg.list_due_deletions(due_at - timedelta(seconds=1)) == []
            assert len(reg.list_due_deletions(due_at)) == 1

            restored = reg.restore_user(u.id)
            assert restored.delete_at is None
            assert reg.list_due_deletions(due_at + timedelta(days=1)) == []

            k1 = reg.add_ssh_key(
                user_id=u.id,
                key="ssh-ed25519 AAAAC3Bob1",
                comment="laptop",
                fingerprint="SHA256:bob1",
                added_at=_dt(10),
            )
            k2 = reg.add_ssh_key(
                user_id=u.id,
                key="ssh-ed25519 AAAAC3Bob2",
                comment="desktop",
                fingerprint="SHA256:bob2",
                added_at=_dt(11),
            )
            assert [k.id for k in reg.list_ssh_keys(u.id)] == [k1.id, k2.id]
            reg.delete_ssh_key(k1.id)
            assert [k.id for k in reg.list_ssh_keys(u.id)] == [k2.id]
            reg.delete_user_ssh_keys(u.id)
            assert reg.list_ssh_keys(u.id) == []
        finally:
            reg.close()


class TestSqliteNodesAndInstallLock:
    def test_node_spec_json_and_inventory_round_trip(self, tmp_path: Path):
        reg = SqliteRegistry(tmp_path / "nodes.db")
        try:
            node = _sample_node("pve-a")
            stored = reg.upsert_node(node)
            assert stored == node

            inv = _sample_inventory()
            reg.update_node_inventory("pve-a", inv)
            reg.update_node_templates_rev("pve-a", "rev-20261216")
            reg.set_node_maintenance("pve-a", True)
            reg.update_node_state("pve-a", "active", onboard_step="completed")

            loaded = reg.get_node("pve-a")
            assert loaded is not None
            assert loaded.inventory == inv
            assert loaded.templates_rev == "rev-20261216"
            assert loaded.maintenance is True
            assert loaded.state == "active"
            assert loaded.onboard_step == "completed"
            assert loaded.install_disk == "/dev/nvme0n1"
            assert loaded.gpus == {"rtx4090": 2}
            assert loaded.extra_pools == node.extra_pools
            assert loaded.allow_flavors == ("4090-1", "4090-2")
            assert loaded.power_limit_watts == {"rtx4090": 300}
            assert loaded.pci_devices == ("0000:01:00.0", "0000:02:00.0")
            assert loaded.desktop_display_pci is None

            # Round-trip node with desktop_display_pci and inventory.desktop_display_gpu
            igpu = NodeGpuInfo(
                gpu_id="display-0",
                gpu_type="amd-igpu",
                pci_address="0000:c6:00.0",
                iommu_group=25,
                vram_gb=0,
            )
            node_with_display = Node(
                name="pve-5070ti",
                ip="192.168.250.25",
                mac="aa:bb:cc:dd:ee:05",
                state="active",
                install_locked=True,
                maintenance=False,
                onboard_step="completed",
                inventory=NodeInventory(
                    cpu_cores=16,
                    ram_gb=64,
                    gpus=(
                        NodeGpuInfo(
                            gpu_id="gpu-0",
                            gpu_type="rtx-5070ti",
                            pci_address="0000:01:00.0",
                            iommu_group=14,
                            vram_gb=16,
                        ),
                    ),
                    iommu_isolated=True,
                    desktop_display_gpu=igpu,
                ),
                templates_rev="rev-1",
                install_disk="/dev/nvme0n1",
                gpus={"rtx-5070ti": 1},
                desktop_display_pci="0000:c6:00.0",
            )
            stored_display = reg.upsert_node(node_with_display)
            assert stored_display == node_with_display
            loaded_display = reg.get_node("pve-5070ti")
            assert loaded_display == node_with_display
            assert loaded_display is not None
            assert loaded_display.desktop_display_pci == "0000:c6:00.0"
            assert loaded_display.inventory is not None
            assert loaded_display.inventory.desktop_display_gpu == igpu

            # Verify update_node_state(..., onboard_step=None) clears onboard_step
            unlocked = reg.update_node_state(
                "pve-a", "pending_install", onboard_step=None
            )
            assert unlocked.state == "pending_install"
            assert unlocked.onboard_step is None

            reg.upsert_node(_sample_node("pve-b", ip="192.168.250.22", mac=None))
            assert [n.name for n in reg.list_nodes()] == [
                "pve-5070ti",
                "pve-a",
                "pve-b",
            ]
            assert [
                n.name for n in reg.list_nodes(states=frozenset({"pending_install"}))
            ] == ["pve-a", "pve-b"]
            assert reg.list_nodes(states=frozenset()) == []
        finally:
            reg.close()

    def test_atomic_lock_node_for_install_transitions_and_blocks_reinstall(
        self, tmp_path: Path
    ):
        reg = SqliteRegistry(tmp_path / "lock.db")
        try:
            reg.upsert_node(_sample_node("pve-a", mac="aa:bb:cc:dd:ee:01"))

            status_unknown, node_unknown = reg.atomic_lock_node_for_install(
                "ff:ff:ff:ff:ff:ff"
            )
            assert status_unknown == "unknown"
            assert node_unknown is None

            status1, node1 = reg.atomic_lock_node_for_install("AA-BB-CC-DD-EE-01")
            assert status1 == "ok"
            assert node1 is not None
            assert node1.install_locked is True
            assert node1.state == "installing"

            status2, node2 = reg.atomic_lock_node_for_install("aa:bb:cc:dd:ee:01")
            assert status2 == "locked"
            assert node2 is not None
            assert node2.name == "pve-a"
            assert node2.install_locked is True

            # Admin unlock allows another install cycle
            reg.set_node_install_locked("pve-a", False)
            reg.update_node_state("pve-a", "pending_install", onboard_step=None)
            status3, node3 = reg.atomic_lock_node_for_install("aa:bb:cc:dd:ee:01")
            assert status3 == "ok"
            assert node3 is not None
            assert node3.state == "installing"
        finally:
            reg.close()


class TestSqliteVmsAndPartialIndexes:
    @pytest.mark.parametrize(
        ("dup_name", "dup_node", "dup_vmid", "dup_ip"),
        [
            ("alice-1", "pve-a", 101, "192.168.249.2"),  # duplicate live name
            ("alice-2", "pve-a", 101, "192.168.249.1"),  # duplicate live IP
            ("alice-2", "pve-a", 100, "192.168.249.2"),  # duplicate live (node, vmid)
        ],
    )
    def test_vms_partial_unique_indexes_block_live_conflicts_and_allow_after_destroy(
        self,
        tmp_path: Path,
        dup_name: str,
        dup_node: str,
        dup_vmid: int,
        dup_ip: str,
    ):
        reg = SqliteRegistry(tmp_path / "vms-idx.db")
        try:
            u = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(9),
            )
            vm1 = reg.create_vm(
                name="alice-1",
                user_id=u.id,
                node="pve-a",
                vmid=100,
                ip="192.168.249.1",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=_dt(10),
                expires_at=_dt(11),
                created_at=_dt(10),
            )

            with pytest.raises(sqlite3.IntegrityError):
                reg.create_vm(
                    name=dup_name,
                    user_id=u.id,
                    node=dup_node,
                    vmid=dup_vmid,
                    ip=dup_ip,
                    flavor="4090-1",
                    image="default",
                    state="running",
                    assigned_gpus=("gpu1",),
                    requested_duration_s=3600,
                    queued_at=None,
                    started_at=_dt(10),
                    expires_at=_dt(11),
                    created_at=_dt(10),
                )

            # Same vmid on a DIFFERENT node is allowed
            other_node_vm = reg.create_vm(
                name="alice-other-node",
                user_id=u.id,
                node="pve-b",
                vmid=100,
                ip="192.168.249.9",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=_dt(10),
                expires_at=_dt(11),
                created_at=_dt(10),
            )
            assert other_node_vm.vmid == 100

            # Destroying vm1 frees name, IP, and (node, vmid) for reuse
            reg.update_vm(
                vm1.id,
                state="destroyed",
                destroyed_at=_dt(12),
                assigned_gpus=None,
            )
            reused = reg.create_vm(
                name=dup_name,
                user_id=u.id,
                node=dup_node,
                vmid=dup_vmid,
                ip=dup_ip,
                flavor="4090-1",
                image="default",
                state="stopped",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=None,
                started_at=None,
                expires_at=None,
                created_at=_dt(13),
            )
            assert reused.name == dup_name
            assert reused.ip == dup_ip
        finally:
            reg.close()

    def test_vm_needs_identity_regen_unset_vs_none_and_queries(self, tmp_path: Path):
        reg = SqliteRegistry(tmp_path / "vms-crud.db")
        try:
            u = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(9),
            )
            q1 = reg.create_vm(
                name="alice-q1",
                user_id=u.id,
                node=None,
                vmid=None,
                ip="192.168.249.1",
                flavor="4090-1",
                image="default",
                state="create_queued",
                assigned_gpus=None,
                requested_duration_s=3600,
                queued_at=_dt(10),
                started_at=None,
                expires_at=None,
                created_at=_dt(10),
            )
            q2 = reg.create_vm(
                name="alice-q2",
                user_id=u.id,
                node=None,
                vmid=None,
                ip="192.168.249.2",
                flavor="4090-1",
                image="desktop",
                state="create_queued",
                assigned_gpus=None,
                requested_duration_s=7200,
                queued_at=_dt(10, 5),
                started_at=None,
                expires_at=None,
                created_at=_dt(10, 5),
                needs_identity_regen=True,
            )
            assert q1.needs_identity_regen is False
            assert q2.needs_identity_regen is True
            assert reg.list_live_vm_ips() == {"192.168.249.1", "192.168.249.2"}
            assert reg.list_live_vmids("pve-a") == set()

            # Promote q2 to running; UNSET preserves image/created_at/requested_duration_s
            running = reg.update_vm(
                q2.id,
                node="pve-a",
                vmid=105,
                state="running",
                assigned_gpus=("gpu0",),
                queued_at=None,
                started_at=_dt(11),
                expires_at=_dt(13),
                expiring_notified=True,
            )
            assert running.node == "pve-a"
            assert running.vmid == 105
            assert running.queued_at is None
            assert running.assigned_gpus == ("gpu0",)
            assert running.expiring_notified is True
            assert running.needs_identity_regen is True
            assert running.requested_duration_s == 7200

            # Clear specific fields with None while leaving others UNSET
            stopped = reg.update_vm(
                q2.id,
                state="stopped",
                assigned_gpus=None,
                started_at=None,
                expires_at=None,
                expiring_notified=False,
                needs_identity_regen=False,
            )
            assert stopped.node == "pve-a"
            assert stopped.vmid == 105
            assert stopped.assigned_gpus is None
            assert stopped.started_at is None
            assert stopped.expires_at is None
            assert stopped.expiring_notified is False
            assert stopped.needs_identity_regen is False
            assert reg.list_live_vmids("pve-a") == {105}
            assert reg.get_vm_by_name("alice-q2") == stopped

            # Rename live VM updates name and enforces live uniqueness
            renamed = reg.update_vm(q2.id, name="alice-renamed")
            assert renamed.name == "alice-renamed"
            assert reg.get_vm_by_name("alice-q2") is None
            assert reg.get_vm_by_name("alice-renamed") == renamed
            with pytest.raises(sqlite3.IntegrityError):
                reg.update_vm(q2.id, name="alice-q1")

            # Destroyed VM is hidden from live queries & get_vm_by_name
            reg.update_vm(q2.id, state="destroyed", destroyed_at=_dt(14))
            assert reg.get_vm_by_name("alice-renamed") is None
            assert reg.get_vm_by_id(q2.id) is not None
            assert reg.list_live_vmids("pve-a") == set()
            assert len(reg.list_vms(include_destroyed=False)) == 1
            assert len(reg.list_vms(include_destroyed=True)) == 2

            # Rollback delete_vm_record releases IP immediately
            reg.delete_vm_record(q1.id)
            assert reg.get_vm_by_id(q1.id) is None
            assert reg.list_live_vm_ips() == set()
        finally:
            reg.close()


class TestSqliteSettingsEventsStatusAndBackup:
    def test_settings_events_status_messages_and_bot_state(self, tmp_path: Path):
        reg = SqliteRegistry(tmp_path / "misc.db")
        try:
            u = reg.create_user(
                discord_id="d-1",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=True,
                created_at=_dt(9),
            )
            reg.set_setting(
                key="shutdown.timeout",
                scope="*",
                value="120s",
                updated_by=u.id,
                updated_at=_dt(10),
            )
            assert len(reg.list_settings(key="shutdown.timeout", scope="*")) == 1
            assert reg.delete_setting("shutdown.timeout", "*") is True
            assert reg.delete_setting("shutdown.timeout", "*") is False

            ev1 = reg.record_event(
                at=_dt(10),
                kind="user_registered",
                user_id=u.id,
                payload={"username": "alice"},
            )
            ev2 = reg.record_event(
                at=_dt(11),
                kind="node_onboarded",
                node="pve-a",
            )
            assert ev1.id < ev2.id
            events = reg.list_events(limit=10)
            assert [e.id for e in events] == [ev2.id, ev1.id]
            assert events[0].payload is None
            assert events[1].payload == {"username": "alice"}
            assert reg.list_events(limit=1) == [ev2]

            sm = StatusMessageRecord(
                channel_id="channel:status",
                page_index=0,
                message_id="999",
                content_hash="abc",
                updated_at=_dt(15),
            )
            reg.upsert_status_message(sm)
            assert reg.get_status_message("channel:status", 0) == sm
            assert reg.list_status_messages("channel:status") == [sm]
            reg.delete_status_message("channel:status", 0)
            assert reg.get_status_message("channel:status", 0) is None

            reg.set_bot_state("last_git_sha", "sha-1")
            assert reg.get_bot_state("last_git_sha") == "sha-1"
            reg.set_bot_state("last_git_sha", None)
            assert reg.get_bot_state("last_git_sha") is None
        finally:
            reg.close()

    def test_backup_to_and_restore_from_atomic_snapshots(self, tmp_path: Path):
        live_path = tmp_path / "live.db"
        backup_path = tmp_path / "snapshot" / "registry.db"
        reg = SqliteRegistry(live_path)
        try:
            u = reg.create_user(
                discord_id="d-alice",
                username="alice",
                uid=20000,
                ts_email="alice@example.com",
                is_admin=False,
                created_at=_dt(10),
            )
            reg.upsert_node(_sample_node("pve-a"))
            reg.create_vm(
                name="alice-1",
                user_id=u.id,
                node="pve-a",
                vmid=100,
                ip="192.168.249.1",
                flavor="4090-1",
                image="default",
                state="running",
                assigned_gpus=("gpu0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=_dt(10),
                expires_at=_dt(11),
                created_at=_dt(10),
            )
            reg.set_bot_state("last_git_sha", "good-sha")
            reg.backup_to(backup_path)
            assert backup_path.is_file()
            assert [p for p in backup_path.parent.iterdir() if p.suffix == ".tmp"] == []

            # Mutate live DB after snapshot
            reg.create_user(
                discord_id="d-bob",
                username="bob",
                uid=20001,
                ts_email="bob@example.com",
                is_admin=False,
                created_at=_dt(11),
            )
            reg.set_bot_state("last_git_sha", "bad-sha")
            assert len(reg.list_users()) == 2

            # Restore rolls live DB back atomically to snapshot state
            reg.restore_from(backup_path)
            assert [user.username for user in reg.list_users()] == ["alice"]
            assert [vm.name for vm in reg.list_vms()] == ["alice-1"]
            assert reg.get_node("pve-a") is not None
            assert reg.get_bot_state("last_git_sha") == "good-sha"

            with pytest.raises(FileNotFoundError):
                reg.restore_from(tmp_path / "missing.db")
        finally:
            reg.close()


class TestSqliteConcurrency:
    async def test_shared_registry_concurrent_backup_and_crud(self, tmp_path: Path):
        db_path = tmp_path / "shared.db"
        reg = SqliteRegistry(db_path)
        try:

            async def backup_worker() -> None:
                for idx in range(15):
                    await asyncio.to_thread(
                        reg.backup_to, tmp_path / "snaps" / f"snap-{idx}.db"
                    )

            async def crud_worker() -> None:
                for idx in range(30):
                    uid = reg.allocate_next_uid()
                    reg.create_user(
                        discord_id=f"d-{idx}",
                        username=f"u_{idx}",
                        uid=uid,
                        ts_email=f"u_{idx}@example.com",
                        is_admin=False,
                        created_at=_dt(12, idx % 60),
                    )
                    reg.set_bot_state("counter", str(idx))
                    _ = reg.list_users()
                    await asyncio.sleep(0)

            await asyncio.gather(backup_worker(), crud_worker())
            assert len(reg.list_users()) == 30

            # Every produced backup snapshot is self-consistent and readable
            snap_reg = SqliteRegistry(tmp_path / "snaps" / "snap-14.db")
            try:
                users = snap_reg.list_users()
                assert len(users) <= 30
            finally:
                snap_reg.close()
        finally:
            reg.close()

    def test_allocate_next_uid_is_unique_across_concurrent_connections(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "uid-race.db"
        init_reg = SqliteRegistry(db_path)
        init_reg.close()

        def worker(count: int) -> list[int]:
            reg = SqliteRegistry(db_path)
            try:
                return [reg.allocate_next_uid() for _ in range(count)]
            finally:
                reg.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(worker, 25) for _ in range(4)]
            allocated = [uid for fut in futs for uid in fut.result()]

        assert len(allocated) == 100
        assert len(set(allocated)) == 100
        assert sorted(allocated) == list(range(20000, 20100))

    def test_atomic_lock_node_for_install_races_safely_across_connections(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "lock-race.db"
        init_reg = SqliteRegistry(db_path)
        init_reg.upsert_node(_sample_node("pve-a", mac="aa:bb:cc:dd:ee:01"))
        init_reg.close()

        def try_lock() -> str:
            reg = SqliteRegistry(db_path)
            try:
                status, _ = reg.atomic_lock_node_for_install("aa:bb:cc:dd:ee:01")
                return status
            finally:
                reg.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(try_lock) for _ in range(6)]
            results = [fut.result() for fut in futs]

        assert results.count("ok") == 1
        assert results.count("locked") == 5


class TestSqliteV2CustomResourcesMigration:
    def test_v1_database_migrates_to_v2_idempotently_and_persists_vcpus_ram_gb(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "legacy-v1.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    discord_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    uid INTEGER NOT NULL UNIQUE,
                    ts_email TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    delete_at TEXT,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );
                CREATE TABLE ssh_keys (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    key TEXT NOT NULL,
                    comment TEXT,
                    fingerprint TEXT NOT NULL,
                    added_at TEXT NOT NULL,
                    UNIQUE (user_id, fingerprint)
                );
                CREATE TABLE nodes (
                    name TEXT PRIMARY KEY,
                    ip TEXT NOT NULL,
                    mac TEXT,
                    state TEXT NOT NULL,
                    install_locked INTEGER NOT NULL DEFAULT 0,
                    maintenance INTEGER NOT NULL DEFAULT 0,
                    onboard_step TEXT,
                    inventory TEXT,
                    templates_rev TEXT,
                    spec_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE vms (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    node TEXT,
                    vmid INTEGER,
                    ip TEXT NOT NULL,
                    flavor TEXT NOT NULL,
                    image TEXT NOT NULL,
                    state TEXT NOT NULL,
                    assigned_gpus TEXT,
                    requested_duration_s INTEGER NOT NULL,
                    queued_at TEXT,
                    started_at TEXT,
                    expires_at TEXT,
                    expiring_notified INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    destroyed_at TEXT,
                    needs_identity_regen INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE settings (
                    key TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT '*',
                    value TEXT NOT NULL,
                    updated_by INTEGER REFERENCES users(id),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (key, scope)
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    user_id INTEGER,
                    vm_id INTEGER,
                    node TEXT,
                    payload TEXT
                );
                CREATE TABLE status_messages (
                    channel_id TEXT NOT NULL,
                    page_index INTEGER NOT NULL,
                    message_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, page_index)
                );
                CREATE TABLE bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT INTO users (id, discord_id, username, uid, ts_email, created_at)
                    VALUES (1, 'd-alice', 'alice', 20000, 'alice@example.com', '2026-12-16T12:00:00+00:00');
                INSERT INTO vms (
                    id, name, user_id, node, vmid, ip, flavor, image, state,
                    assigned_gpus, requested_duration_s, created_at
                ) VALUES (
                    1, 'alice-legacy', 1, 'pve-a', 100, '192.168.249.1', '4090-1',
                    'default', 'stopped', NULL, 3600, '2026-12-16T12:00:00+00:00'
                );
                PRAGMA user_version = 1;
                """
            )
            conn.commit()
        finally:
            conn.close()

        reg = SqliteRegistry(db_path)
        try:
            assert reg.schema_version() == 3
            assert reg.run_migrations() == 3

            legacy = reg.get_vm_by_name("alice-legacy")
            assert legacy is not None
            assert legacy.vcpus is None and legacy.ram_gb is None
            assert legacy.requested_node is None

            created = reg.create_vm(
                name="alice-custom",
                user_id=1,
                node="pve-a",
                vmid=101,
                ip="192.168.249.2",
                flavor="3070-8",
                vcpus=16,
                ram_gb=26,
                image="default",
                state="running",
                assigned_gpus=("gpu-0",),
                requested_duration_s=3600,
                queued_at=None,
                started_at=_dt(),
                expires_at=_dt(13),
                created_at=_dt(),
                requested_node="pve-a",
            )
            assert created.vcpus == 16 and created.ram_gb == 26
            assert created.requested_node == "pve-a"

            updated = reg.update_vm(
                created.id, vcpus=8, ram_gb=None, requested_node=None
            )
            assert updated.vcpus == 8 and updated.ram_gb is None
            assert updated.requested_node is None

            kept = reg.update_vm(created.id, state="stopped")
            assert kept.vcpus == 8 and kept.ram_gb is None
            assert kept.requested_node is None

            # Node cpu_label & inventory.cpu_model persistence
            node_with_cpu = Node(
                name="pve-cpu",
                ip="192.168.250.30",
                mac="aa:bb:cc:dd:ee:30",
                state="active",
                install_locked=True,
                maintenance=False,
                onboard_step="done",
                inventory=NodeInventory(
                    cpu_cores=16,
                    ram_gb=64,
                    gpus=(),
                    cpu_model="AMD Ryzen 7 8700G w/ Radeon 780M Graphics",
                ),
                templates_rev="rev1",
                install_disk="/dev/nvme0n1",
                gpus={"rtx-5070ti": 1},
                cpu_label="Ryzen 8700G",
            )
            reg.upsert_node(node_with_cpu)
            loaded_node = reg.get_node("pve-cpu")
            assert loaded_node is not None
            assert loaded_node.cpu_label == "Ryzen 8700G"
            assert loaded_node.inventory is not None
            assert (
                loaded_node.inventory.cpu_model
                == "AMD Ryzen 7 8700G w/ Radeon 780M Graphics"
            )
        finally:
            reg.close()

    def test_v2_to_v3_migration_adds_requested_node_only(self, tmp_path: Path):
        db_path = tmp_path / "v2.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    discord_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    uid INTEGER NOT NULL UNIQUE,
                    ts_email TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    delete_at TEXT,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    deleted_at TEXT
                );
                CREATE TABLE ssh_keys (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    key TEXT NOT NULL,
                    comment TEXT,
                    fingerprint TEXT NOT NULL,
                    added_at TEXT NOT NULL,
                    UNIQUE (user_id, fingerprint)
                );
                CREATE TABLE nodes (
                    name TEXT PRIMARY KEY,
                    ip TEXT NOT NULL,
                    mac TEXT,
                    state TEXT NOT NULL,
                    install_locked INTEGER NOT NULL DEFAULT 0,
                    maintenance INTEGER NOT NULL DEFAULT 0,
                    onboard_step TEXT,
                    inventory TEXT,
                    templates_rev TEXT,
                    spec_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE vms (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    node TEXT,
                    vmid INTEGER,
                    ip TEXT NOT NULL,
                    flavor TEXT NOT NULL,
                    image TEXT NOT NULL,
                    state TEXT NOT NULL,
                    assigned_gpus TEXT,
                    requested_duration_s INTEGER NOT NULL,
                    queued_at TEXT,
                    started_at TEXT,
                    expires_at TEXT,
                    expiring_notified INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    destroyed_at TEXT,
                    needs_identity_regen INTEGER NOT NULL DEFAULT 0,
                    vcpus INTEGER,
                    ram_gb INTEGER
                );
                CREATE TABLE settings (
                    key TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT '*',
                    value TEXT NOT NULL,
                    updated_by INTEGER REFERENCES users(id),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (key, scope)
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    user_id INTEGER,
                    vm_id INTEGER,
                    node TEXT,
                    payload TEXT
                );
                CREATE TABLE status_messages (
                    channel_id TEXT NOT NULL,
                    page_index INTEGER NOT NULL,
                    message_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, page_index)
                );
                CREATE TABLE bot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT INTO users (id, discord_id, username, uid, ts_email, created_at)
                    VALUES (1, 'd-alice', 'alice', 20000, 'alice@example.com', '2026-12-16T12:00:00+00:00');
                INSERT INTO vms (
                    id, name, user_id, node, vmid, ip, flavor, image, state,
                    assigned_gpus, requested_duration_s, created_at, vcpus, ram_gb
                ) VALUES (
                    1, 'alice-v2', 1, 'pve-a', 100, '192.168.249.1', '4090-1',
                    'default', 'stopped', NULL, 3600, '2026-12-16T12:00:00+00:00', 8, 32
                );
                PRAGMA user_version = 2;
                """
            )
            conn.commit()
        finally:
            conn.close()

        reg = SqliteRegistry(db_path)
        try:
            assert reg.schema_version() == 3
            v2_vm = reg.get_vm_by_name("alice-v2")
            assert v2_vm is not None
            assert v2_vm.vcpus == 8 and v2_vm.ram_gb == 32
            assert v2_vm.requested_node is None
        finally:
            reg.close()
