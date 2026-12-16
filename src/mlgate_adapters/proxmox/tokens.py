"""Per-node Proxmox VE API token persistence (``pve-tokens.json``)."""

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from mlgate_core.errors import ValidationError


@dataclass(frozen=True, slots=True)
class PveNodeToken:
    """Proxmox VE API token credentials for a single standalone node."""

    token_id: str
    secret: str


class PveTokenStore:
    """Thread-safe JSON token store persisted atomically with mode ``0600``."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def load_all(self) -> dict[str, PveNodeToken]:
        """Load all node tokens from disk (returns empty dict if missing)."""
        with self._lock:
            return self._load_unlocked()

    def get(self, node_name: str) -> PveNodeToken | None:
        """Return token credentials for ``node_name``, or ``None`` if absent."""
        with self._lock:
            return self._load_unlocked().get(node_name)

    def set(self, node_name: str, token: PveNodeToken) -> None:
        """Persist or update API token for ``node_name`` atomically (mode ``0600``)."""
        clean_node = node_name.strip()
        if not clean_node:
            raise ValidationError("Node name must not be empty")
        if not token.token_id.strip() or not token.secret.strip():
            raise ValidationError("Proxmox token_id and secret must not be empty")

        normalized = PveNodeToken(
            token_id=token.token_id.strip(),
            secret=token.secret.strip(),
        )
        with self._lock:
            tokens = self._load_unlocked()
            tokens[clean_node] = normalized
            self._write_unlocked(tokens)

    def remove(self, node_name: str) -> bool:
        """Remove token entry for ``node_name`` if present."""
        with self._lock:
            tokens = self._load_unlocked()
            if node_name not in tokens:
                return False
            del tokens[node_name]
            self._write_unlocked(tokens)
            return True

    def _load_unlocked(self) -> dict[str, PveNodeToken]:
        if not self._path.exists():
            return {}
        raw_text = self._path.read_text(encoding="utf-8")
        if not raw_text.strip():
            return {}
        loaded = cast(object, json.loads(raw_text))
        if not isinstance(loaded, Mapping):
            raise ValidationError(f"Invalid Proxmox token store format: {self._path}")

        tokens: dict[str, PveNodeToken] = {}
        for node_key, entry in cast(Mapping[object, object], loaded).items():
            if not isinstance(node_key, str) or not isinstance(entry, Mapping):
                raise ValidationError(
                    f"Invalid entry in Proxmox token store: {self._path}"
                )
            entry_map = cast(Mapping[object, object], entry)
            token_id = entry_map.get("token_id")
            secret = entry_map.get("secret")
            if (
                not isinstance(token_id, str)
                or not token_id.strip()
                or not isinstance(secret, str)
                or not secret.strip()
            ):
                raise ValidationError(
                    f"Invalid token fields for '{node_key}' in {self._path}"
                )
            tokens[node_key] = PveNodeToken(
                token_id=token_id.strip(),
                secret=secret.strip(),
            )
        return tokens

    def _write_unlocked(self, tokens: Mapping[str, PveNodeToken]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            node_name: {"token_id": tok.token_id, "secret": tok.secret}
            for node_name, tok in sorted(tokens.items())
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            prefix=".pve-tokens-", suffix=".tmp", dir=str(self._path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._path)
            os.chmod(self._path, 0o600)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
