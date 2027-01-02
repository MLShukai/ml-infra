"""Tests for ``mlgate_core.validation``."""

import pytest

from mlgate_core.errors import ValidationError
from mlgate_core.types import SettingRecord
from mlgate_core.validation import (
    ALLOWED_SSH_KEY_TYPES,
    format_duration,
    normalize_config_scope,
    normalize_vm_name,
    parse_duration,
    parse_setting_seconds,
    parse_ssh_keys,
    resolve_setting,
    validate_config_value,
    validate_duration_ranges,
    validate_ts_email,
    validate_username,
)
from tests.mlgate_core.conftest import FakeClock, FakeKeyInspector


class TestUsernameAndIdentifiers:
    @pytest.mark.parametrize(
        "name", ["a", "alice", "bob_1", "ml-user01", "ab", "a" * 32]
    )
    def test_valid_usernames(self, name):
        assert validate_username(name) == name

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "Alice",
            "1bob",
            "-bob",
            "_bob",
            "a" * 33,
            "root",
            "admin",
            "mlgate",
            "gop",
            "docker",
            "mlusers",
        ],
    )
    def test_invalid_or_reserved_usernames(self, name):
        with pytest.raises(ValidationError):
            validate_username(name, admin_user="gop")

    def test_custom_admin_user_is_reserved(self):
        with pytest.raises(ValidationError) as exc:
            validate_username("opsadmin", admin_user="opsadmin")
        assert "予約語" in str(exc.value)

    @pytest.mark.parametrize(
        "email",
        [
            "alice@example.com",
            "a+b@sub.domain.jp",
            "myxyy@github",
            "MyXyy@GitHub",
            "alice@passkey",
            "bob@PASSKEY",
        ],
    )
    def test_valid_ts_email(self, email):
        assert validate_ts_email(f" {email} ") == email

    @pytest.mark.parametrize(
        "email",
        [
            "",
            "not-an-email",
            "a@localhost",
            "alice@gmail",
            "@github",
            "@passkey",
            "a b@github",
            "a b@c.com",
            "a@.b.com",
            "a@b..c.com",
            "a@github.",
        ],
    )
    def test_invalid_ts_email(self, email):
        with pytest.raises(ValidationError):
            validate_ts_email(email)


class TestNormalizeVmName:
    def test_auto_numbers_when_omitted(self):
        assert normalize_vm_name("alice", None, set()) == "alice-1"
        assert normalize_vm_name("alice", " ", {"alice-1", "alice-2"}) == "alice-3"
        assert normalize_vm_name("a", None, set()) == "a-1"
        assert normalize_vm_name("a" * 32, None, set()) == f"{'a' * 32}-1"

    @pytest.mark.parametrize(
        ("raw_name", "expected"),
        [
            ("train", "alice-train"),
            ("Train", "alice-train"),
            ("g_s_n", "alice-g-s-n"),
            ("My_Exp_01", "alice-my-exp-01"),
            ("alice-train", "alice-train"),
            ("alice_train", "alice-train"),
            ("ALICE-Train", "alice-train"),
            ("exp01-gpu", "alice-exp01-gpu"),
            # Max DNS-label length: len("alice-") == 6, 6 + 57 == 63
            ("x" * 57, f"alice-{'x' * 57}"),
        ],
    )
    def test_normalizes_prefixed_and_unprefixed_names(self, raw_name, expected):
        assert normalize_vm_name("alice", raw_name, set()) == expected

    @pytest.mark.parametrize(
        "bad_name",
        [
            "-bad",
            "_bad",
            "bad-",
            "bad_",
            "alice-",
            "alice--bad",
            "alice-bad-",
            "my exp",
            "a.b",
            "日本語",
            # Exceeds RFC 1123 63-char DNS-label limit: 6 + 58 == 64
            "x" * 58,
        ],
    )
    def test_rejects_invalid_vm_names(self, bad_name):
        with pytest.raises(ValidationError):
            normalize_vm_name("alice", bad_name, set())

    def test_auto_numbers_underscore_username_with_hyphen_prefix(self):
        assert normalize_vm_name("singup_009", None, set()) == "singup-009-1"
        assert (
            normalize_vm_name("singup_009", " ", {"singup-009-1", "singup-009-2"})
            == "singup-009-3"
        )
        assert normalize_vm_name("a_b_c", None, set()) == "a-b-c-1"

    @pytest.mark.parametrize(
        ("username", "raw_name", "expected"),
        [
            ("singup_009", "singup-001", "singup-009-singup-001"),
            ("singup_009", "g_s_n", "singup-009-g-s-n"),
            ("singup_009", "singup-009-train", "singup-009-train"),
            ("singup_009", "singup_009-train", "singup-009-train"),
            ("singup_009", "SINGUP_009-G_S_N", "singup-009-g-s-n"),
            ("a_b_c", "exp01", "a-b-c-exp01"),
            # Max length boundary: 32-char username + "-" + 30-char slug = 63 chars
            ("a" + "_b" * 15 + "c", "x" * 30, f"a{'-b' * 15}c-{'x' * 30}"),
        ],
    )
    def test_normalizes_underscore_username_names(self, username, raw_name, expected):
        assert normalize_vm_name(username, raw_name, set()) == expected

    @pytest.mark.parametrize(
        ("username", "bad_name"),
        [
            ("singup_009", "singup_009-"),
            ("singup_009", "singup-009-"),
            ("singup_009", "singup_009-bad_"),
            ("singup_009", "_leading"),
            ("singup_009", "trailing_"),
            # Exceeds 63-char max VM name length (32 + 1 + 31 = 64)
            ("a" + "_b" * 15 + "c", "x" * 31),
        ],
    )
    def test_rejects_invalid_vm_names_for_underscore_username(self, username, bad_name):
        with pytest.raises(ValidationError):
            normalize_vm_name(username, bad_name, set())


class TestSshKeyParsing:
    @pytest.mark.parametrize("algo", sorted(ALLOWED_SSH_KEY_TYPES))
    def test_accepts_all_allowed_algorithms(
        self, algo, key_inspector: FakeKeyInspector
    ):
        line = f"{algo} AAAAB3Nza4096validKeyData user@host"
        results = parse_ssh_keys(line, key_inspector)
        assert len(results) == 1
        assert results[0].ok is True
        assert results[0].normalized_key == f"{algo} AAAAB3Nza4096validKeyData"

    def test_parses_mixed_lines_rejects_options_and_weak_rsa(
        self, key_inspector: FakeKeyInspector
    ):
        raw = (
            "\n# comment\n"
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey alice@laptop\n"
            'from="1.2.3.4" ssh-ed25519 AAAAC3bad\n'
            'command="/bin/false" ssh-ed25519 AAAAC3bad2\n'
            "ssh-rsa AAAAB3Nza1024weak weak@old\n"
            "ssh-rsa AAAAB3Nza2048ok ok@rsa\n"
            "ssh-rsa AAAAB3Nza4096strong strong@rsa\n"
            "ssh-dss AAAAB3dsa old@dss\n"
        )
        results = parse_ssh_keys(raw, key_inspector)
        assert len(results) == 7
        assert results[0].ok is True
        assert (
            results[0].normalized_key == "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaliceKey"
        )
        assert results[0].comment == "alice@laptop"
        assert results[1].ok is False
        assert "先頭オプション" in (results[1].error or "")
        assert results[2].ok is False
        assert "先頭オプション" in (results[2].error or "")
        assert results[3].ok is False
        assert "2048" in (results[3].error or "")
        assert results[4].ok is True
        assert results[4].normalized_key == "ssh-rsa AAAAB3Nza2048ok"
        assert results[5].ok is True
        assert results[5].normalized_key == "ssh-rsa AAAAB3Nza4096strong"
        assert results[6].ok is False


class TestDurationsAndConfigSpecs:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("30m", 1800),
            ("90M", 5400),
            ("1h", 3600),
            ("2H", 7200),
            ("2d", 172800),
            ("1W", 604800),
        ],
    )
    def test_request_duration(self, raw, expected):
        assert parse_duration(raw) == expected

    @pytest.mark.parametrize("raw", ["0h", "0m", "10s", "abc", "-1h"])
    def test_invalid_request_duration(self, raw):
        with pytest.raises(ValidationError):
            parse_duration(raw)

    def test_duration_flags_and_format(self):
        assert parse_duration("1m") == 60
        assert parse_duration("10s", allow_seconds=True) == 10
        assert parse_duration("10S", allow_seconds=True) == 10
        assert parse_duration("0", allow_zero=True) == 0
        with pytest.raises(ValidationError):
            parse_duration("0", allow_zero=False)
        assert format_duration(604800) == "1週間"
        assert format_duration(90000) == "1日1時間"
        assert format_duration(3660) == "1時間1分"
        assert format_duration(45) == "45秒"

    def test_config_value_validation(self):
        assert validate_config_value("vm.max_per_user", " 05 ") == "5"
        assert validate_config_value("notify.expiring_before", "0") == "0"
        assert validate_config_value("templates.rebuild_interval", "14d") == "14d"
        assert validate_config_value("templates.rebuild_interval", "0") == "0"
        assert parse_setting_seconds("templates.rebuild_interval", "7d") == 7 * 86400
        assert parse_setting_seconds("shutdown.timeout", "120s") == 120
        with pytest.raises(ValidationError):
            validate_config_value("vm.max_per_user", "0")
        with pytest.raises(ValidationError):
            validate_config_value("unknown.key", "1")

    def test_vm_resource_limit_config_specs_and_scopes(self, clock: FakeClock):
        assert validate_config_value("vm.max_vcpus", "0") == "0"
        assert validate_config_value("vm.max_vcpus", " 32 ") == "32"
        assert validate_config_value("vm.max_ram_gb", "0") == "0"
        assert validate_config_value("vm.max_ram_gb", "64") == "64"
        for bad in ("-1", "abc", "1.5", ""):
            with pytest.raises(ValidationError):
                validate_config_value("vm.max_vcpus", bad)
            with pytest.raises(ValidationError):
                validate_config_value("vm.max_ram_gb", bad)

        flavors = frozenset({"cpu-4", "4090-1"})
        nodes = frozenset({"gpu-01"})
        assert (
            normalize_config_scope(
                "flavor:cpu-4",
                flavor_names=flavors,
                node_names=nodes,
                key="vm.max_vcpus",
            )
            == "flavor:cpu-4"
        )
        assert (
            normalize_config_scope(
                "node:gpu-01",
                flavor_names=flavors,
                node_names=nodes,
                key="vm.max_ram_gb",
            )
            == "node:gpu-01"
        )
        now = clock.now()
        settings = [
            SettingRecord("vm.max_vcpus", "*", "32", None, now),
            SettingRecord("vm.max_vcpus", "flavor:cpu-4", "16", None, now),
            SettingRecord("vm.max_vcpus", "node:gpu-01", "24", None, now),
        ]
        assert resolve_setting(
            "vm.max_vcpus", settings, node="gpu-01", flavor="cpu-4"
        ) == ("24", "node:gpu-01")
        assert resolve_setting(
            "vm.max_vcpus", settings, node="gpu-02", flavor="cpu-4"
        ) == ("16", "flavor:cpu-4")
        assert resolve_setting("vm.max_ram_gb", settings) == ("0", "default")


class TestConfigScopeAndPrecedence:
    def test_scope_normalization_and_allowed_scopes(self):
        flavors = frozenset({"4090-1", "radeon-set"})
        nodes = frozenset({"gpu-01", "amd-set"})

        assert normalize_config_scope(None) == "*"
        assert normalize_config_scope("global") == "*"
        assert (
            normalize_config_scope(
                "gpu-01", flavor_names=flavors, node_names=nodes, key="shutdown.timeout"
            )
            == "node:gpu-01"
        )
        assert (
            normalize_config_scope(
                "4090-1",
                flavor_names=flavors,
                node_names=nodes,
                key="request.max_duration",
            )
            == "flavor:4090-1"
        )

        # Global-only key rejects node/flavor scopes
        with pytest.raises(ValidationError):
            normalize_config_scope(
                "gpu-01",
                flavor_names=flavors,
                node_names=nodes,
                key="vm.max_per_user",
            )
        # shutdown.timeout allows global & node, rejects flavor
        with pytest.raises(ValidationError):
            normalize_config_scope(
                "flavor:4090-1",
                flavor_names=flavors,
                node_names=nodes,
                key="shutdown.timeout",
            )
        # templates.rebuild_interval allows global & node, rejects flavor
        assert (
            normalize_config_scope(
                "gpu-01",
                flavor_names=flavors,
                node_names=nodes,
                key="templates.rebuild_interval",
            )
            == "node:gpu-01"
        )
        with pytest.raises(ValidationError):
            normalize_config_scope(
                "flavor:4090-1",
                flavor_names=flavors,
                node_names=nodes,
                key="templates.rebuild_interval",
            )
        with pytest.raises(ValidationError):
            normalize_config_scope(
                "node:unknown", flavor_names=flavors, node_names=nodes
            )

    def test_resolution_precedence_node_over_flavor_over_global_over_default(
        self, clock: FakeClock
    ):
        now = clock.now()
        settings = [
            SettingRecord("request.max_duration", "*", "10d", None, now),
            SettingRecord("request.max_duration", "flavor:4090-1", "7d", None, now),
            SettingRecord("request.max_duration", "node:gpu-01", "3d", None, now),
        ]

        assert resolve_setting(
            "request.max_duration", settings, node="gpu-01", flavor="4090-1"
        ) == ("3d", "node:gpu-01")
        assert resolve_setting(
            "request.max_duration", settings, node="gpu-02", flavor="4090-1"
        ) == ("7d", "flavor:4090-1")
        assert resolve_setting(
            "request.max_duration", settings, node="gpu-02", flavor="4090-2"
        ) == ("10d", "*")
        assert resolve_setting("request.min_duration", settings) == ("1h", "default")

    def test_validate_duration_ranges_detects_inconsistency(self, clock: FakeClock):
        now = clock.now()
        bad_flavor_settings = [
            SettingRecord("request.min_duration", "flavor:4090-1", "2d", None, now),
            SettingRecord("request.default_duration", "*", "1d", None, now),
        ]
        with pytest.raises(ValidationError) as exc_flavor:
            validate_duration_ranges(
                bad_flavor_settings,
                flavor_names=frozenset({"4090-1"}),
                node_names=frozenset({"gpu-01"}),
            )
        assert "flavor:4090-1" in str(exc_flavor.value)

        bad_node_settings = [
            SettingRecord("request.default_duration", "*", "1d", None, now),
            SettingRecord("request.max_duration", "node:gpu-01", "12h", None, now),
        ]
        with pytest.raises(ValidationError) as exc_node:
            validate_duration_ranges(
                bad_node_settings,
                flavor_names=frozenset({"4090-1"}),
                node_names=frozenset({"gpu-01"}),
            )
        assert "node:gpu-01" in str(exc_node.value)

        valid_combined_settings = [
            SettingRecord("request.min_duration", "flavor:4090-1", "2h", None, now),
            SettingRecord(
                "request.default_duration", "flavor:4090-1", "12h", None, now
            ),
            SettingRecord("request.max_duration", "flavor:4090-1", "7d", None, now),
            SettingRecord("request.min_duration", "node:gpu-01", "4h", None, now),
            SettingRecord("request.default_duration", "node:gpu-01", "1d", None, now),
            SettingRecord("request.max_duration", "node:gpu-01", "3d", None, now),
        ]
        validate_duration_ranges(
            valid_combined_settings,
            flavor_names=frozenset({"4090-1"}),
            node_names=frozenset({"gpu-01"}),
        )
