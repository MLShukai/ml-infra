"""Unit and contract tests for ``AsyncSshSmbGateway``."""

import json
import stat
from pathlib import Path

import pytest

from mlgate_adapters.smb import AsyncSshSmbGateway, SshRunResult
from mlgate_core.errors import ExternalServiceError, ValidationError
from mlgate_core.ports import SmbGateway


class _FakeSshRunner:
    def __init__(self, *, fail_on_substring: str | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._fail_on_substring = fail_on_substring

    async def run(self, command: str, *, input_data: str | None = None) -> SshRunResult:
        self.calls.append((command, input_data))
        if self._fail_on_substring and self._fail_on_substring in command:
            return SshRunResult(exit_status=1, stderr="simulated remote failure")
        return SshRunResult(exit_status=0)


class TestAsyncSshSmbGateway:
    async def test_ensure_user_creates_and_persists_secret_with_0600(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner()
        users_file = tmp_path / "secrets" / "smb-users.json"
        gateway: SmbGateway = AsyncSshSmbGateway(
            "192.168.250.3",
            users_file,
            runner=runner,
        )

        creds = await gateway.ensure_user("alice", 20001)

        assert creds.username == "alice"
        assert creds.uid == 20001
        assert len(creds.secret) >= 16
        assert await gateway.get_user_secret("alice") == creds.secret
        assert await gateway.get_user_secret("unknown") is None

        mode = stat.S_IMODE(users_file.stat().st_mode)
        assert mode == 0o600
        persisted = json.loads(users_file.read_text(encoding="utf-8"))
        assert persisted == {
            "alice": {"uid": 20001, "secret": creds.secret, "enabled": True}
        }

        commands = [cmd for cmd, _ in runner.calls]
        assert any("groupadd -g 20001" in cmd for cmd in commands)
        assert any(
            "useradd -M -u 20001 -g 20001 -G mlusers" in cmd
            and "usermod -aG mlusers alice" in cmd
            for cmd in commands
        )
        smbpasswd_calls = [
            (cmd, stdin) for cmd, stdin in runner.calls if "smbpasswd -s -a" in cmd
        ]
        assert len(smbpasswd_calls) == 1
        assert smbpasswd_calls[0][1] == f"{creds.secret}\n{creds.secret}\n"
        assert any("smbpasswd -e alice" in cmd for cmd in commands)
        assert any(
            "/srv/ml/users/alice" in cmd
            and "chown 20001:20001" in cmd
            and "chmod 0700" in cmd
            for cmd in commands
        )
        sync_calls = [
            (cmd, stdin)
            for cmd, stdin in runner.calls
            if "/var/lib/ml-smb/users.json" in cmd
        ]
        assert len(sync_calls) == 1
        assert "0o600" in sync_calls[0][0]
        assert "os.replace" in sync_calls[0][0]
        assert json.loads(sync_calls[0][1] or "{}") == persisted

    async def test_ensure_user_reuses_persisted_secret_idempotently(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner()
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        first = await gateway.ensure_user("bob", 20002)
        runner.calls.clear()
        second = await gateway.ensure_user("bob", 20002)

        assert second.secret == first.secret
        smbpasswd_calls = [
            stdin for cmd, stdin in runner.calls if "smbpasswd -s -a" in cmd
        ]
        assert smbpasswd_calls == [f"{first.secret}\n{first.secret}\n"]

    async def test_disable_and_enable_user_update_state(self, tmp_path: Path):
        runner = _FakeSshRunner()
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        creds = await gateway.ensure_user("carol", 20003)
        runner.calls.clear()

        await gateway.disable_user("carol")
        disable_cmds = [cmd for cmd, _ in runner.calls]
        assert any("smbpasswd -d carol" in cmd for cmd in disable_cmds)
        assert any("usermod -L carol" in cmd for cmd in disable_cmds)

        persisted_disabled = json.loads(users_file.read_text(encoding="utf-8"))
        assert persisted_disabled["carol"]["enabled"] is False
        assert persisted_disabled["carol"]["secret"] == creds.secret
        disable_sync = [
            stdin for cmd, stdin in runner.calls if "/var/lib/ml-smb/users.json" in cmd
        ]
        assert len(disable_sync) == 1
        assert json.loads(disable_sync[0] or "{}") == persisted_disabled

        runner.calls.clear()
        await gateway.enable_user("carol")
        enable_cmds = [cmd for cmd, _ in runner.calls]
        assert any("usermod -U carol" in cmd for cmd in enable_cmds)
        assert any("smbpasswd -e carol" in cmd for cmd in enable_cmds)

        persisted_enabled = json.loads(users_file.read_text(encoding="utf-8"))
        assert persisted_enabled["carol"]["enabled"] is True
        enable_sync = [
            stdin for cmd, stdin in runner.calls if "/var/lib/ml-smb/users.json" in cmd
        ]
        assert len(enable_sync) == 1
        assert json.loads(enable_sync[0] or "{}") == persisted_enabled

    async def test_delete_user_removes_only_user_dir_and_preserves_datasets(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner()
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        await gateway.ensure_user("alice", 20001)
        bob_creds = await gateway.ensure_user("bob", 20002)
        runner.calls.clear()

        await gateway.delete_user("alice")

        commands = [cmd for cmd, _ in runner.calls]
        assert any("smbpasswd -x alice" in cmd for cmd in commands)
        assert any("userdel alice" in cmd for cmd in commands)
        assert any("rm -rf /srv/ml/users/alice" in cmd for cmd in commands)
        assert all("/srv/ml/datasets" not in cmd for cmd in commands)

        assert await gateway.get_user_secret("alice") is None
        assert await gateway.get_user_secret("bob") == bob_creds.secret

        delete_sync = [
            stdin for cmd, stdin in runner.calls if "/var/lib/ml-smb/users.json" in cmd
        ]
        assert len(delete_sync) == 1
        assert json.loads(delete_sync[0] or "{}") == {
            "bob": {"uid": 20002, "secret": bob_creds.secret, "enabled": True}
        }

        # Deleting again remains idempotent.
        await gateway.delete_user("alice")

    @pytest.mark.parametrize(
        "bad_username",
        [
            "",
            "a",
            "Alice",
            "1alice",
            "alice ",
            "alice\nbob",
            "alice; rm -rf /",
            "../datasets",
            "alice/bob",
            "a" * 22,
        ],
    )
    async def test_rejects_invalid_username_before_running_commands(
        self, tmp_path: Path, bad_username: str
    ):
        runner = _FakeSshRunner()
        gateway = AsyncSshSmbGateway(
            "192.168.250.3", tmp_path / "smb-users.json", runner=runner
        )

        with pytest.raises(ValidationError) as exc_info:
            await gateway.ensure_user(bad_username, 20001)
        assert "username" in str(exc_info.value).lower()
        assert runner.calls == []

        with pytest.raises(ValidationError):
            await gateway.get_user_secret(bad_username)
        with pytest.raises(ValidationError):
            await gateway.disable_user(bad_username)
        with pytest.raises(ValidationError):
            await gateway.enable_user(bad_username)
        with pytest.raises(ValidationError):
            await gateway.delete_user(bad_username)
        assert runner.calls == []

    @pytest.mark.parametrize("bad_uid", [0, -5, True])
    async def test_rejects_invalid_uid(self, tmp_path: Path, bad_uid: int):
        runner = _FakeSshRunner()
        gateway = AsyncSshSmbGateway(
            "192.168.250.3", tmp_path / "smb-users.json", runner=runner
        )

        with pytest.raises(ValidationError) as exc_info:
            await gateway.ensure_user("alice", bad_uid)
        assert "uid" in str(exc_info.value).lower()
        assert runner.calls == []

    async def test_command_failure_raises_external_service_error(self, tmp_path: Path):
        runner = _FakeSshRunner(fail_on_substring="smbpasswd -s -a")
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        with pytest.raises(ExternalServiceError) as exc_info:
            await gateway.ensure_user("alice", 20001)
        assert "simulated remote failure" in str(exc_info.value)
        assert not users_file.exists()
