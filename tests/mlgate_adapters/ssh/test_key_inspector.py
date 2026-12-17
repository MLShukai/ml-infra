"""Unit and contract tests for ``OpenSshKeyInspector``."""

import shutil
import subprocess
from pathlib import Path

import pytest

from mlgate_adapters.ssh import OpenSshKeyInspector
from mlgate_core.errors import ValidationError
from mlgate_core.ports import KeyInspector


class TestOpenSshKeyInspector:
    @pytest.mark.skipif(
        shutil.which("ssh-keygen") is None,
        reason="ssh-keygen binary not installed",
    )
    def test_real_ssh_keygen_validates_ed25519_and_rejects_garbage(
        self, tmp_path: Path
    ):
        key_path = tmp_path / "id_ed25519"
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
                str(key_path),
            ],
            check=True,
        )
        pub_line = (tmp_path / "id_ed25519.pub").read_text(encoding="utf-8").strip()

        inspector: KeyInspector = OpenSshKeyInspector()
        inspected = inspector.inspect(pub_line)

        assert inspected.algorithm == "ssh-ed25519"
        assert inspected.bits == 256
        assert inspected.comment == "alice@ml"
        assert inspected.fingerprint.startswith("SHA256:")
        assert inspected.base64_data == pub_line.split()[1]

        with pytest.raises(ValidationError):
            inspector.inspect("ssh-ed25519 AAAAnotavalidkey alice@ml")

    def test_mocked_valid_ed25519_and_rsa_keys(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[tuple[list[str], str]] = []

        def fake_run(
            cmd: list[str],
            *,
            input: str,
            capture_output: bool,
            text: bool,
            check: bool,
            timeout: float,
        ) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, input))
            if "ssh-ed25519" in input:
                stdout = "256 SHA256:EdFp123456 alice@workstation (ED25519)\n"
            else:
                stdout = "4096 SHA256:RsaFp789012 (RSA)\n"
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=stdout, stderr=""
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        inspector = OpenSshKeyInspector(timeout_s=5.0)

        ed = inspector.inspect(
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI alice@workstation"
        )
        assert ed.algorithm == "ssh-ed25519"
        assert ed.bits == 256
        assert ed.fingerprint == "SHA256:EdFp123456"
        assert ed.comment == "alice@workstation"
        assert calls[0][0] == ["ssh-keygen", "-l", "-f", "-"]

        rsa = inspector.inspect("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQC")
        assert rsa.algorithm == "ssh-rsa"
        assert rsa.bits == 4096
        assert rsa.fingerprint == "SHA256:RsaFp789012"
        assert rsa.comment is None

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
        ("returncode", "stdout", "stderr", "expected_substr"),
        [
            (1, "", "(stdin) is not a public key file.", "not a public key"),
            (0, "", "", "no output"),
            (0, "256\n", "", "Unexpected ssh-keygen output"),
            (0, "notanint SHA256:abc comment\n", "", "bit length"),
            (0, "0 SHA256:abc comment\n", "", "Unexpected ssh-keygen metadata"),
        ],
    )
    def test_rejects_invalid_key_and_bad_subprocess_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        returncode: int,
        stdout: str,
        stderr: str,
        expected_substr: str,
    ):
        def fake_run(
            *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["ssh-keygen"],
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        inspector = OpenSshKeyInspector()

        with pytest.raises(ValidationError) as exc_info:
            inspector.inspect("ssh-ed25519 AAAAinvalid test")
        assert expected_substr in str(exc_info.value)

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
