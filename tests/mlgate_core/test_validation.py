"""Tests for ``mlgate_core.validation``."""

import pytest

from mlgate_core.errors import ConflictError, StateError, ValidationError
from mlgate_core.types import (
    MachineDef,
    SettingRecord,
    StorageConfigDef,
    StorageHomeDef,
    StorageVolumeDef,
)
from mlgate_core.validation import (
    expand_target_selector,
    find_config_tag_conflicts,
    normalize_config_scope,
    parse_config_duration,
    parse_request_duration,
    parse_ssh_keys,
    resolve_machine_config,
    resolve_setting_for_machine,
    validate_machine_duration_ranges,
    validate_package_name,
    validate_storage_config,
    validate_storage_device,
    validate_storage_fstype,
    validate_storage_mountpoint,
    validate_storage_volume_name,
    validate_tag_name,
    validate_ts_email,
    validate_username,
)
from tests.mlgate_core.conftest import FakeClock, FakeKeyInspector, make_machine


class TestUsernameAndIdentifiers:
    @pytest.mark.parametrize(
        "name",
        ["alice", "bob_1", "ml-user01", "ab"],
    )
    def test_valid_usernames(self, name):
        assert validate_username(name) == name

    @pytest.mark.parametrize(
        "name",
        ["a", "Alice", "1bob", "a" * 33, "root", "admin", "mlgate", "gop", "docker"],
    )
    def test_invalid_or_reserved_usernames(self, name):
        with pytest.raises(ValidationError):
            validate_username(name, admin_user="gop")

    def test_custom_admin_user_is_reserved(self):
        with pytest.raises(ValidationError) as exc:
            validate_username("opsadmin", admin_user="opsadmin")
        assert "予約語" in str(exc.value)

    @pytest.mark.parametrize("email", ["alice@example.com", "a+b@sub.domain.jp"])
    def test_valid_ts_email(self, email):
        assert validate_ts_email(f" {email} ") == email

    @pytest.mark.parametrize("email", ["", "not-an-email", "a@localhost", "a b@c.com"])
    def test_invalid_ts_email(self, email):
        with pytest.raises(ValidationError):
            validate_ts_email(email)

    def test_tag_validation_rejects_reserved_and_machine_names(self):
        assert validate_tag_name("remote-desktop") == "remote-desktop"
        with pytest.raises(ValidationError):
            validate_tag_name("all")
        with pytest.raises(ValidationError):
            validate_tag_name("gpu-a", machine_names=frozenset({"gpu-a"}))

    def test_package_name_validation(self):
        assert validate_package_name("ripgrep") == "ripgrep"
        assert validate_package_name("libstdc++6") == "libstdc++6"
        with pytest.raises(ValidationError):
            validate_package_name("bad;rm -rf /")


class TestSshKeyParsing:
    def test_parses_mixed_lines_and_normalizes(self, key_inspector: FakeKeyInspector):
        raw = '\n# comment\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey alice@laptop\nfrom="1.2.3.4" ssh-ed25519 AAAAC3bad\nssh-rsa AAAAB3Nza2048weak weak@old\nssh-rsa AAAAB3Nza4096strong strong@rsa\n'
        results = parse_ssh_keys(raw, key_inspector)
        assert len(results) == 4
        assert results[0].ok is True
        assert (
            results[0].normalized_key == "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey"
        )
        assert results[0].comment == "alice@laptop"
        assert results[1].ok is False
        assert "先頭オプション" in (results[1].error or "")
        assert results[2].ok is False
        assert "3072" in (results[2].error or "")
        assert results[3].ok is True
        assert results[3].normalized_key == "ssh-rsa AAAAB3Nza4096strong"


class TestDurationsAndSelectors:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("1h", 3600), ("2d", 172800), ("1w", 604800)],
    )
    def test_request_duration(self, raw, expected):
        assert parse_request_duration(raw) == expected

    @pytest.mark.parametrize("raw", ["0h", "1m", "30m", "10s", "abc"])
    def test_invalid_request_duration(self, raw):
        with pytest.raises(ValidationError):
            parse_request_duration(raw)

    def test_request_duration_allow_minutes(self):
        assert parse_request_duration("1m", allow_minutes=True) == 60
        with pytest.raises(ValidationError):
            parse_request_duration("1m")
        with pytest.raises(ValidationError):
            parse_request_duration("0m", allow_minutes=True)
        with pytest.raises(ValidationError):
            parse_request_duration("10s", allow_minutes=True)

    def test_config_duration(self):
        assert parse_config_duration("0", allow_zero=True) == 0
        assert parse_config_duration("5m") == 300
        assert parse_config_duration("10s", allow_seconds=True) == 10
        with pytest.raises(ValidationError):
            parse_config_duration("0", allow_zero=False)

    def test_expand_target_selector_order_and_dedup(self):
        m1 = make_machine("gpu-a", tags=("nvidia", "debian"), shared=True, sort_order=1)
        m2 = make_machine(
            "gpu-b", tags=("nvidia", "multigpu", "debian"), shared=True, sort_order=2
        )
        m3 = make_machine(
            "ci-box", tags=("cpu-only", "debian"), shared=False, sort_order=3
        )
        m4 = make_machine(
            "old-box",
            tags=("nvidia", "debian"),
            state="retired",
            shared=True,
            sort_order=4,
        )
        machines = [m4, m3, m2, m1]

        assert [m.name for m in expand_target_selector("all", machines)] == [
            "gpu-a",
            "gpu-b",
        ]
        assert [
            m.name for m in expand_target_selector("tag:nvidia+multigpu", machines)
        ] == ["gpu-b"]
        assert [m.name for m in expand_target_selector("gpu-b, all", machines)] == [
            "gpu-a",
            "gpu-b",
        ]

        with pytest.raises(ValidationError):
            expand_target_selector("ci-box", machines, require_shared=True)
        with pytest.raises(ValidationError):
            expand_target_selector("unknown-host", machines)
        with pytest.raises(StateError):
            expand_target_selector("old-box", machines)

    def test_machine_def_all_tags_deduplicates(self):
        mdef = MachineDef(
            name="gpu-1",
            ip="192.168.250.10",
            os="debian",
            gpu="nvidia",
            gpus=4,
            shared=True,
            manual_tags=("nvidia", "remote-desktop"),
        )
        assert mdef.all_tags == ("nvidia", "multigpu", "debian", "remote-desktop")


class TestConfigScopeResolution:
    def test_scope_precedence_and_tag_conflict(self, clock: FakeClock):
        m = make_machine("gpu-a", tags=("nvidia", "multigpu", "remote-desktop"))
        now = clock.now()
        settings = [
            SettingRecord("notify.expiring_before", "*", "30m", None, now),
            SettingRecord("notify.expiring_before", "tag:nvidia", "45m", None, now),
            SettingRecord("kill.term_grace", "tag:nvidia", "20s", None, now),
            SettingRecord("kill.term_grace", "tag:multigpu", "30s", None, now),
        ]
        val, src = resolve_setting_for_machine(m, "notify.expiring_before", settings)
        assert (val, src) == ("45m", "tag:nvidia")

        with pytest.raises(ConflictError) as exc:
            resolve_setting_for_machine(
                m, "kill.term_grace", settings, strict_tag_conflict=True
            )
        assert "gpu-a" in str(exc.value)
        assert "multigpu" in str(exc.value)

        # Fallback mode on runtime payload resolution
        payload = resolve_machine_config(m, settings)
        assert payload == {
            "notify_expiring_before_s": 2700,
            "kill_term_grace_s": 10,  # default fallback on tag conflict
            "gpu": "nvidia",
            "remote_desktop": True,
        }
        conflicts = find_config_tag_conflicts([m], settings)
        assert len(conflicts) == 1
        assert conflicts[0].conflicting_tags == ("multigpu", "nvidia")

    def test_duration_range_validation_and_global_only_scope(self, clock: FakeClock):
        m = make_machine("gpu-a")
        now = clock.now()
        with pytest.raises(ValidationError):
            normalize_config_scope("tag:nvidia", [m], key="delete.grace_days")
        bad_settings = [
            SettingRecord("request.min_duration", "*", "2d", None, now),
            SettingRecord("request.default_duration", "*", "1d", None, now),
        ]
        with pytest.raises(ValidationError):
            validate_machine_duration_ranges([m], bad_settings)


class TestStorageValidation:
    @pytest.mark.parametrize(
        "name",
        [
            "archive",
            "scratch",
            "data",
            "local",
            "work",
            "hdd",
            "ssd",
            "a",
            "vol_1-a",
        ],
    )
    def test_valid_storage_volume_names(self, name):
        assert validate_storage_volume_name(name) == name

    @pytest.mark.parametrize(
        "name",
        [
            "",
            ".",
            "..",
            ".ssh",
            ".bashrc",
            "a/b",
            "Archive",
            "-bad",
            "_bad",
            "a" * 33,
            "all",
            "lost+found",
            "nas",
            "datasets",
        ],
    )
    def test_invalid_storage_volume_names(self, name):
        with pytest.raises(ValidationError):
            validate_storage_volume_name(name)

    @pytest.mark.parametrize("fstype", ["ext4", "xfs", "btrfs"])
    def test_valid_storage_fstypes(self, fstype):
        assert validate_storage_fstype(fstype) == fstype

    @pytest.mark.parametrize("fstype", ["", "ext3", "ntfs", "vfat", "zfs"])
    def test_invalid_storage_fstypes(self, fstype):
        with pytest.raises(ValidationError):
            validate_storage_fstype(fstype)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/dev/sdb", "/dev/sdb"),
            ("/dev/nvme0n1p1", "/dev/nvme0n1p1"),
            (
                "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1+part1",
                "/dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi1+part1",
            ),
            ("/dev/disk/by-uuid/1234-abcd", "/dev/disk/by-uuid/1234-abcd"),
            ("/dev/sdb/", "/dev/sdb"),
        ],
    )
    def test_valid_storage_devices(self, raw, expected):
        assert validate_storage_device(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "/dev",
            "/dev/",
            "/dev/.",
            "/dev/..",
            "/dev/disk/../sda",
            "/dev/foo/..",
            "dev/sdb",
            "/tmp/fake",
            "/dev/sd b",
            "/dev/sdb;rm",
            "//dev/sdb",
        ],
    )
    def test_invalid_storage_devices(self, raw):
        with pytest.raises(ValidationError):
            validate_storage_device(raw)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/mnt/archive", "/mnt/archive"),
            ("/mnt/archive/", "/mnt/archive"),
            ("/data/vol_1", "/data/vol_1"),
            ("/srv/ml+scratch", "/srv/ml+scratch"),
            ("/var/mnt/archive", "/var/mnt/archive"),
        ],
    )
    def test_valid_storage_mountpoints(self, raw, expected):
        assert validate_storage_mountpoint(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "mnt/archive",
            "/",
            "/.",
            "/home",
            "/home/alice",
            "/boot",
            "/boot/efi",
            "/etc",
            "/etc/mlgate",
            "/var",
            "/usr",
            "/usr/local",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/dev",
            "/dev/shm",
            "/proc",
            "/sys",
            "/run",
            "/tmp",
            "/tmp/data",
            "/root",
            "/nas",
            "/nas/users",
            "/nas-admin",
            "/nas-admin/backup",
            "/mnt/archive/..",
            "/mnt/../../etc",
            "//mnt/archive",
            "/mnt/with space",
        ],
    )
    def test_invalid_storage_mountpoints(self, raw):
        with pytest.raises(ValidationError):
            validate_storage_mountpoint(raw)

    def test_validate_storage_config_normalizes_and_rejects_duplicates(self):
        normalized = validate_storage_config(
            StorageConfigDef(
                home=StorageHomeDef(device="/dev/sdb/", fstype="xfs"),
                volumes=(
                    StorageVolumeDef(
                        name="archive",
                        device="/dev/sdc/",
                        mountpoint="/mnt/archive/",
                        fstype="btrfs",
                    ),
                ),
            )
        )
        assert normalized.home == StorageHomeDef(device="/dev/sdb", fstype="xfs")
        assert normalized.volumes == (
            StorageVolumeDef(
                name="archive",
                device="/dev/sdc",
                mountpoint="/mnt/archive",
                fstype="btrfs",
            ),
        )

        # Duplicate volume name
        with pytest.raises(ValidationError) as exc_name:
            validate_storage_config(
                StorageConfigDef(
                    volumes=(
                        StorageVolumeDef("archive", "/dev/sdb", "/mnt/a"),
                        StorageVolumeDef("archive", "/dev/sdc", "/mnt/b"),
                    )
                )
            )
        assert "重複" in str(exc_name.value)

        # Duplicate device across home and volumes
        with pytest.raises(ValidationError) as exc_home_dev:
            validate_storage_config(
                StorageConfigDef(
                    home=StorageHomeDef("/dev/sdb"),
                    volumes=(StorageVolumeDef("archive", "/dev/sdb/", "/mnt/archive"),),
                )
            )
        assert "重複" in str(exc_home_dev.value)

        # Duplicate device across volumes
        with pytest.raises(ValidationError) as exc_vol_dev:
            validate_storage_config(
                StorageConfigDef(
                    volumes=(
                        StorageVolumeDef("a", "/dev/sdb", "/mnt/a"),
                        StorageVolumeDef("b", "/dev/sdb/", "/mnt/b"),
                    )
                )
            )
        assert "重複" in str(exc_vol_dev.value)

        # Duplicate mountpoint across volumes
        with pytest.raises(ValidationError) as exc_mp:
            validate_storage_config(
                StorageConfigDef(
                    volumes=(
                        StorageVolumeDef("a", "/dev/sdb", "/mnt/shared"),
                        StorageVolumeDef("b", "/dev/sdc", "/mnt/shared/"),
                    )
                )
            )
        assert "重複" in str(exc_mp.value)
