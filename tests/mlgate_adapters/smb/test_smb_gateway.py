"""Unit and contract tests for ``AsyncSshSmbGateway``."""

import json
import stat
from pathlib import Path

import pytest

from mlgate_adapters.smb import AsyncSshSmbGateway, SshRunResult
from mlgate_core.errors import ExternalServiceError, ValidationError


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
    async def test_ensure_user_persists_0600_secret_passes_via_stdin_and_is_idempotent(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner()
        users_file = tmp_path / "secrets" / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        creds = await gateway.ensure_user("alice", 20001)

        assert creds.username == "alice"
        assert creds.uid == 20001
        assert len(creds.secret) >= 16
        assert await gateway.get_user_secret("alice") == creds.secret
        assert await gateway.get_user_secret("unknown") is None
        assert stat.S_IMODE(users_file.stat().st_mode) == 0o600

        persisted = json.loads(users_file.read_text(encoding="utf-8"))
        assert persisted == {
            "alice": {"uid": 20001, "secret": creds.secret, "enabled": True}
        }
        # Secret must be delivered via stdin, never embedded in command-line arguments
        assert all(creds.secret not in cmd for cmd, _ in runner.calls)
        assert any(
            stdin == f"{creds.secret}\n{creds.secret}\n" for _, stdin in runner.calls
        )
        sync_calls = [
            stdin for cmd, stdin in runner.calls if "/var/lib/ml-smb/users.json" in cmd
        ]
        assert len(sync_calls) == 1
        assert json.loads(sync_calls[0] or "{}") == persisted

        # Re-ensuring reuses the persisted secret rather than rotating it
        runner.calls.clear()
        second = await gateway.ensure_user("alice", 20001)
        assert second.secret == creds.secret

    async def test_disable_enable_and_delete_update_state_and_preserve_datasets(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner()
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        alice_creds = await gateway.ensure_user("alice", 20001)
        bob_creds = await gateway.ensure_user("bob", 20002)

        await gateway.disable_user("alice")
        disabled_state = json.loads(users_file.read_text(encoding="utf-8"))
        assert disabled_state["alice"]["enabled"] is False
        assert disabled_state["alice"]["secret"] == alice_creds.secret

        await gateway.enable_user("alice")
        assert (
            json.loads(users_file.read_text(encoding="utf-8"))["alice"]["enabled"]
            is True
        )

        runner.calls.clear()
        await gateway.delete_user("alice")

        commands = [cmd for cmd, _ in runner.calls]
        assert any("/srv/ml/users/alice" in cmd for cmd in commands)
        assert all("/srv/ml/datasets" not in cmd for cmd in commands)
        assert await gateway.get_user_secret("alice") is None
        assert await gateway.get_user_secret("bob") == bob_creds.secret

        # Deleting an already-deleted user remains idempotent
        await gateway.delete_user("alice")

    @pytest.mark.parametrize(
        "bad_username",
        [
            "",
            "Alice",
            "1alice",
            "alice ",
            "alice\nbob",
            "alice; rm -rf /",
            "../datasets",
            "alice/bob",
            "a" * 33,
        ],
    )
    async def test_rejects_invalid_username_before_running_commands(
        self, tmp_path: Path, bad_username: str
    ):
        runner = _FakeSshRunner()
        gateway = AsyncSshSmbGateway(
            "192.168.250.3", tmp_path / "smb-users.json", runner=runner
        )

        for call in (
            gateway.ensure_user(bad_username, 20001),
            gateway.get_user_secret(bad_username),
            gateway.disable_user(bad_username),
            gateway.enable_user(bad_username),
            gateway.delete_user(bad_username),
        ):
            with pytest.raises(ValidationError):
                await call
        assert runner.calls == []

    @pytest.mark.parametrize("bad_uid", [0, -5, True])
    async def test_rejects_invalid_uid(self, tmp_path: Path, bad_uid: int):
        runner = _FakeSshRunner()
        gateway = AsyncSshSmbGateway(
            "192.168.250.3", tmp_path / "smb-users.json", runner=runner
        )

        with pytest.raises(ValidationError):
            await gateway.ensure_user("alice", bad_uid)
        assert runner.calls == []

    async def test_command_failure_raises_without_writing_local_users_file(
        self, tmp_path: Path
    ):
        runner = _FakeSshRunner(fail_on_substring="smbpasswd -s -a")
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        with pytest.raises(ExternalServiceError, match="simulated remote failure"):
            await gateway.ensure_user("alice", 20001)
        assert not users_file.exists()

    async def test_batches_ssh_commands_to_minimize_round_trips(self, tmp_path: Path):
        runner = _FakeSshRunner()
        users_file = tmp_path / "smb-users.json"
        gateway = AsyncSshSmbGateway("192.168.250.3", users_file, runner=runner)

        creds = await gateway.ensure_user("alice", 20001)
        # 1 batched account/samba/dir command + 1 remote users.json sync
        assert len(runner.calls) == 2
        assert all(creds.secret not in cmd for cmd, _ in runner.calls)
        assert runner.calls[0][1] == f"{creds.secret}\n{creds.secret}\n"

        runner.calls.clear()
        await gateway.disable_user("alice")
        assert len(runner.calls) == 2

        runner.calls.clear()
        await gateway.enable_user("alice")
        assert len(runner.calls) == 2

        runner.calls.clear()
        await gateway.delete_user("alice")
        assert len(runner.calls) == 2
