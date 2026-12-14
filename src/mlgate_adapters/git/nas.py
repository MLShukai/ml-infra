"""Local NAS personal directory manager implementing ``NasManager``."""

import os
import shutil
from collections.abc import Callable
from pathlib import Path

from mlgate_core.errors import ValidationError
from mlgate_core.validation import USERNAME_RE

type ChownFn = Callable[[Path, int, int], None]
type ChmodFn = Callable[[Path, int], None]


def _default_chown(path: Path, uid: int, gid: int) -> None:
    os.chown(path, uid, gid)


def _default_chmod(path: Path, mode: int) -> None:
    os.chmod(path, mode)


class LocalNasManager:
    """``NasManager`` managing ``<users_root>/<username>`` directories."""

    def __init__(
        self,
        users_root: Path = Path("/nas-admin/users"),
        *,
        chown_fn: ChownFn | None = None,
        chmod_fn: ChmodFn | None = None,
    ) -> None:
        self._users_root = users_root
        self._chown: ChownFn = chown_fn if chown_fn is not None else _default_chown
        self._chmod: ChmodFn = chmod_fn if chmod_fn is not None else _default_chmod

    @classmethod
    def from_nas_admin_root(
        cls,
        nas_admin_root: Path,
        *,
        chown_fn: ChownFn | None = None,
        chmod_fn: ChmodFn | None = None,
    ) -> "LocalNasManager":
        """Construct a manager targeting ``<nas_admin_root>/users``."""
        return cls(
            nas_admin_root / "users",
            chown_fn=chown_fn,
            chmod_fn=chmod_fn,
        )

    def _validate_user_dir(self, username: str) -> Path:
        cleaned = username.strip()
        if not USERNAME_RE.match(cleaned):
            raise ValidationError(f"不正なユーザー名です: {username!r}")
        return self._users_root / cleaned

    def ensure_user_dir(self, username: str, uid: int) -> None:
        """Create ``<users_root>/<username>`` with ``uid:uid`` ownership and mode ``0700``."""
        if uid <= 0:
            raise ValidationError(f"不正な UID です: {uid}")
        user_dir = self._validate_user_dir(username)
        self._users_root.mkdir(parents=True, exist_ok=True)
        user_dir.mkdir(exist_ok=True)
        self._chown(user_dir, uid, uid)
        self._chmod(user_dir, 0o700)

    def remove_user_dir(self, username: str) -> None:
        """Remove ``<users_root>/<username>`` idempotently."""
        user_dir = self._validate_user_dir(username)
        if user_dir.is_symlink():
            user_dir.unlink()
        elif user_dir.exists():
            shutil.rmtree(user_dir)
