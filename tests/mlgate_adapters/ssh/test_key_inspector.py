"""Unit and contract tests for ``OpenSshKeyInspector``."""

import shutil
import subprocess
from pathlib import Path

import pytest

from mlgate_adapters.ssh import OpenSshKeyInspector
from mlgate_core.errors import ValidationError


class TestOpenSshKeyInspector:
    @pytest.mark.skipif(
        shutil.which("ssh-keygen") is None,
        reason="ssh-keygen binary not installed",
    )
    def test_real_ssh_keygen_validates_ed25519_rsa_and_rejects_garbage(
        self, tmp_path: Path
    ):
        ed_path = tmp_path / "id_ed25519"
        subprocess.run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "alice@ml",
                "-f",
                str(ed_path),
            ],
            check=True,
        )
        ed_pub = (tmp_path / "id_ed25519.pub").read_text(encoding="utf-8").strip()

        rsa_path = tmp_path / "id_rsa"
        subprocess.run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "rsa",
                "-b",
                "3072",
                "-N",
                "",
                "-C",
                "",
                "-f",
                str(rsa_path),
            ],
            check=True,
        )
        rsa_pub = (tmp_path / "id_rsa.pub").read_text(encoding="utf-8").strip()

        inspector = OpenSshKeyInspector()

        ed = inspector.inspect(ed_pub)
        assert ed.algorithm == "ssh-ed25519"
        assert ed.bits == 256
        assert ed.comment == "alice@ml"
        assert ed.fingerprint.startswith("SHA256:")
        assert ed.base64_data == ed_pub.split()[1]

        rsa = inspector.inspect(rsa_pub)
        assert rsa.algorithm == "ssh-rsa"
        assert rsa.bits == 3072
        assert rsa.comment is None
        assert rsa.fingerprint.startswith("SHA256:")
        assert rsa.base64_data == rsa_pub.split()[1]

        with pytest.raises(ValidationError):
            inspector.inspect("ssh-ed25519 AAAAnotavalidkey alice@ml")

    @pytest.mark.parametrize(
        "bad_input",
        ["", "   ", "ssh-ed25519 AAAA\nssh-ed25519 BBBB", "ssh-ed25519"],
    )
    def test_rejects_empty_multiline_or_incomplete_key_before_subprocess(
        self, monkeypatch: pytest.MonkeyPatch, bad_input: str
    ):
        def should_not_run(*args: object, **kwargs: object) -> object:
            raise AssertionError("subprocess.run should not be called")

        monkeypatch.setattr(subprocess, "run", should_not_run)
        inspector = OpenSshKeyInspector()

        with pytest.raises(ValidationError):
            inspector.inspect(bad_input)

    @pytest.mark.parametrize(
        "raised",
        [
            subprocess.TimeoutExpired(cmd=["ssh-keygen"], timeout=1.0),
            FileNotFoundError("ssh-keygen not found"),
        ],
    )
    def test_timeout_or_missing_binary_raises_validation_error(
        self, monkeypatch: pytest.MonkeyPatch, raised: Exception
    ):
        def fake_run(*args: object, **kwargs: object) -> object:
            raise raised

        monkeypatch.setattr(subprocess, "run", fake_run)
        inspector = OpenSshKeyInspector(timeout_s=1.0)

        with pytest.raises(ValidationError) as exc_info:
            inspector.inspect("ssh-ed25519 AAAAvalid test")
        assert "ssh-keygen" in str(exc_info.value)
