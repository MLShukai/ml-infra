"""OpenSSH public key inspector backed by ``ssh-keygen -l -f -``."""

import subprocess

from mlgate_core.errors import ValidationError
from mlgate_core.types import InspectedKey


class OpenSshKeyInspector:
    """Validate and extract metadata from an OpenSSH public key line."""

    def __init__(self, *, timeout_s: float = 10.0) -> None:
        self._timeout_s = timeout_s

    def inspect(self, key_line: str) -> InspectedKey:
        """Inspect a single SSH public key line using ``ssh-keygen -l -f -``."""
        cleaned = key_line.strip()
        if not cleaned or "\n" in cleaned or "\r" in cleaned:
            raise ValidationError("SSH public key must be a single non-empty line")

        tokens = cleaned.split()
        if len(tokens) < 2:
            raise ValidationError("SSH public key is missing base64 key material")

        key_type = tokens[0]
        base64_data = tokens[1]
        comment = " ".join(tokens[2:]) if len(tokens) >= 3 else None

        try:
            proc = subprocess.run(
                ["ssh-keygen", "-l", "-f", "-"],
                input=f"{cleaned}\n",
                capture_output=True,
                text=True,
                check=False,
                timeout=self._timeout_s,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValidationError(f"Failed to execute ssh-keygen: {exc}") from exc

        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or "invalid public key"
            raise ValidationError(f"Invalid SSH public key: {detail}")

        bits, fingerprint = _parse_ssh_keygen_output(proc.stdout)
        return InspectedKey(
            algorithm=key_type,
            bits=bits,
            base64_data=base64_data,
            comment=comment,
            fingerprint=fingerprint,
        )


def _parse_ssh_keygen_output(stdout: str) -> tuple[int, str]:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise ValidationError("ssh-keygen produced no output")

    first = lines[0]
    parts = first.split(None, 2)
    if len(parts) < 2:
        raise ValidationError(f"Unexpected ssh-keygen output: {first!r}")

    bits_raw, fingerprint = parts[0], parts[1]
    try:
        bits = int(bits_raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid key bit length: {bits_raw!r}") from exc
    if bits <= 0 or not fingerprint:
        raise ValidationError(f"Unexpected ssh-keygen metadata: {first!r}")
    return bits, fingerprint
