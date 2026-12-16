"""Unit tests for Ventoy auto-installation templates and preseed renderer."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from provision.ventoy import render_preseed

REPO_ROOT = Path(__file__).resolve().parents[2]
VENTOY_DIR = REPO_ROOT / "provision" / "ventoy"
VENTOY_JSON = VENTOY_DIR / "ventoy.json"
PRESEED_TEMPLATE = VENTOY_DIR / "debian-preseed.cfg.template"

_DUMMY_HASH = "$6$testsalt12345678$examplehashvalueforunittestsOnly0123456789abcdef"
_DUMMY_KEY_1 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyOnePlaceholder000000000000000000001 admin@example"
_DUMMY_KEY_2 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKeyTwoPlaceholder000000000000000000002 gop@ml-gate"


class TestVentoyTemplates:
    def test_ventoy_json_schema(self):
        data = json.loads(VENTOY_JSON.read_text(encoding="utf-8"))
        entries = data["auto_install"]
        assert isinstance(entries, list) and len(entries) >= 1
        debian = entries[0]
        assert debian["image"].startswith("/debian-")
        assert debian["image"].endswith(".iso")
        assert debian["template"] == "/ventoy/script/debian-preseed.cfg"

    def test_preseed_template_directives_and_no_embedded_secrets(self):
        text = PRESEED_TEMPLATE.read_text(encoding="utf-8")
        assert "blacklist ath12k" in text
        assert "modprobe -r ath12k" in text
        assert "d-i netcfg/get_hostname string $$HOSTNAME$$" in text
        assert "d-i netcfg/hostname string $$HOSTNAME$$" in text
        assert "d-i apt-setup/non-free-firmware boolean true" in text
        assert "d-i passwd/root-login boolean false" in text
        assert "d-i passwd/username string __ADMIN_USER__" in text
        assert (
            "d-i passwd/user-password-crypted password __ADMIN_PASSWORD_HASH__" in text
        )
        assert "__ADMIN_SSH_KEYS_PRINTF_ARGS__" in text
        assert 'echo "$u ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-$u' in text
        assert "/etc/dhcpcd.conf" in text
        assert "update-initramfs -u" in text
        # Disk partitioning must stay interactive (no partman-auto directives).
        assert "partman-auto/" not in text
        # Template must never contain real crypt hashes or real SSH keys.
        assert re.search(r"\$(?:6|5|y|1)\$", text) is None
        assert "ssh-ed25519 " not in text
        assert "ssh-rsa " not in text


class TestRenderPreseed:
    def test_render_preseed_substitutes_placeholders_and_preserves_ventoy_vars(self):
        template = PRESEED_TEMPLATE.read_text(encoding="utf-8")
        rendered = render_preseed.render_preseed(
            template,
            password_hash=_DUMMY_HASH,
            authorized_keys=[_DUMMY_KEY_1, _DUMMY_KEY_2],
            admin_user="gop",
        )
        assert "__ADMIN_" not in rendered
        assert "d-i netcfg/get_hostname string $$HOSTNAME$$" in rendered
        assert "d-i netcfg/hostname string $$HOSTNAME$$" in rendered
        assert f"d-i passwd/user-password-crypted password {_DUMMY_HASH}" in rendered
        assert "d-i passwd/username string gop" in rendered
        assert "  u=gop; \\" in rendered
        assert (
            f'  printf "%s\\\\n" \\\n    "{_DUMMY_KEY_1}" \\\n    "{_DUMMY_KEY_2}" \\\n    > /home/$u/.ssh/authorized_keys; \\'
            in rendered
        )

    def test_parse_authorized_keys_ignores_comments_and_blanks(self):
        raw = f"\n# Operator keys\n{_DUMMY_KEY_1}\n  \n  {_DUMMY_KEY_2}  \n"
        assert render_preseed.parse_authorized_keys(raw) == [_DUMMY_KEY_1, _DUMMY_KEY_2]

    @pytest.mark.parametrize(
        "bad_hash",
        [
            "",
            "plaintext-password",
            "$6$has spaces$abc",
            "$6$bad'quote$abc",
            "$1$legacy-md5$abc",
        ],
    )
    def test_validate_password_hash_rejects_invalid(self, bad_hash: str):
        with pytest.raises(ValueError):
            render_preseed.validate_password_hash(bad_hash)

    @pytest.mark.parametrize(
        "bad_keys",
        [
            "",
            "# comment only\n",
            "not-a-key AAAA comment",
            "ssh-ed25519 not@base64! comment",
            f"{_DUMMY_KEY_1}'; rm -rf /",
            f'{_DUMMY_KEY_1}"$(id)"',
        ],
    )
    def test_parse_authorized_keys_rejects_invalid(self, bad_keys: str):
        with pytest.raises(ValueError):
            render_preseed.parse_authorized_keys(bad_keys)

    @pytest.mark.parametrize("bad_user", ["", "Root", "bad user", "gop;id", "-gop"])
    def test_validate_admin_user_rejects_invalid(self, bad_user: str):
        with pytest.raises(ValueError):
            render_preseed.validate_admin_user(bad_user)

    def test_cli_ventoy_dir_writes_json_and_preseed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        keys_file = tmp_path / "keys"
        keys_file.write_text(f"{_DUMMY_KEY_1}\n{_DUMMY_KEY_2}\n", encoding="utf-8")
        usb_root = tmp_path / "usb"
        monkeypatch.setenv("VENTOY_ADMIN_PASSWORD_HASH", _DUMMY_HASH)

        rc = render_preseed.main(
            [
                "--authorized-keys",
                str(keys_file),
                "--ventoy-dir",
                str(usb_root),
            ]
        )
        assert rc == 0
        dest_json = usb_root / "ventoy" / "ventoy.json"
        dest_preseed = usb_root / "ventoy" / "script" / "debian-preseed.cfg"
        assert dest_json.read_text(encoding="utf-8") == VENTOY_JSON.read_text(
            encoding="utf-8"
        )
        preseed_text = dest_preseed.read_text(encoding="utf-8")
        assert _DUMMY_HASH in preseed_text
        assert _DUMMY_KEY_1 in preseed_text
        assert _DUMMY_KEY_2 in preseed_text

    def test_cli_output_file_and_password_hash_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        keys_file = tmp_path / "keys"
        keys_file.write_text(f"{_DUMMY_KEY_1}\n", encoding="utf-8")
        hash_file = tmp_path / "hash"
        hash_file.write_text(f"{_DUMMY_HASH}\n", encoding="utf-8")
        out_file = tmp_path / "out" / "debian-preseed.cfg"
        monkeypatch.delenv("VENTOY_ADMIN_PASSWORD_HASH", raising=False)

        rc = render_preseed.main(
            [
                "--authorized-keys",
                str(keys_file),
                "--password-hash-file",
                str(hash_file),
                "--output",
                str(out_file),
            ]
        )
        assert rc == 0
        assert _DUMMY_HASH in out_file.read_text(encoding="utf-8")

    def test_cli_returns_nonzero_when_password_hash_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        keys_file = tmp_path / "keys"
        keys_file.write_text(f"{_DUMMY_KEY_1}\n", encoding="utf-8")
        monkeypatch.delenv("VENTOY_ADMIN_PASSWORD_HASH", raising=False)

        rc = render_preseed.main(
            [
                "--authorized-keys",
                str(keys_file),
                "--output",
                str(tmp_path / "out.cfg"),
            ]
        )
        assert rc == 1
