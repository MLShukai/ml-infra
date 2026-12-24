"""Control-plane self-updater implementing ``mlgate_core.ports.SelfUpdater``."""

import asyncio
import signal
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import cast

import httpx

from mlgate_adapters.git.backup import CommandRunner, SubprocessCommandRunner
from mlgate_adapters.sqlite.registry import SqliteRegistry
from mlgate_core.ports import Notifier
from mlgate_core.render import render_self_update_failed, render_self_updated
from mlgate_core.types import DiscordMessage, Node, Notification, UpdateResult

_LAST_FAILED_COMMIT_KEY = "last_failed_commit"
_LAST_UPDATED_COMMIT_KEY = "last_updated_commit"
_SELF_RESTART_OK_CODES: frozenset[int] = frozenset(
    {0, -int(signal.SIGTERM), 128 + int(signal.SIGTERM)}
)
type SmokeCheckFn = Callable[[], Awaitable[bool]]


class GitSelfUpdater:
    """``SelfUpdater`` deploying verified commits for ``ml-gate`` with rollback."""

    def __init__(
        self,
        *,
        repo_dir: Path,
        registry: SqliteRegistry,
        snapshot_dir: Path,
        notifier: Notifier | None = None,
        github_repo: str | None = None,
        enabled: bool = True,
        restart_service: bool = True,
        service_name: str = "ml-gate.service",
        env_tag: str = "",
        http_client: httpx.AsyncClient | None = None,
        cmd_runner: CommandRunner | None = None,
        smoke_check: SmokeCheckFn | None = None,
    ) -> None:
        self._repo_dir = repo_dir
        self._registry = registry
        self._snapshot_dir = snapshot_dir
        self._notifier = notifier
        self._github_repo = github_repo
        self._enabled = enabled
        self._restart_service = restart_service
        self._service_name = service_name
        self._env_tag = env_tag
        self._http_client = http_client
        self._cmd = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()
        self._smoke_check = smoke_check
        self._boot_sha: str | None = self._current_sha()

    def _current_sha(self) -> str | None:
        res = self._cmd.run(["git", "-C", str(self._repo_dir), "rev-parse", "HEAD"])
        if res.returncode != 0:
            return None
        sha = res.stdout.strip()
        return sha or None

    async def _check_ci_passed(self, commit_sha: str) -> bool:
        if not self._github_repo:
            return True
        url = (
            f"https://api.github.com/repos/{self._github_repo}"
            f"/commits/{commit_sha}/check-runs"
        )
        headers = {"Accept": "application/vnd.github+json"}
        try:
            if self._http_client is not None:
                resp = await self._http_client.get(url, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                return False
            data = cast(object, resp.json())
        except Exception:
            return False

        if not isinstance(data, dict):
            return False
        data_dict = cast(dict[str, object], data)
        runs = data_dict.get("check_runs")
        if not isinstance(runs, list) or not runs:
            return False
        for item in cast(list[object], runs):
            if not isinstance(item, dict):
                return False
            run = cast(dict[str, object], item)
            if run.get("status") != "completed":
                return False
            if run.get("conclusion") not in {"success", "neutral", "skipped"}:
                return False
        return True

    async def _send_notification(
        self, destination: str, kind: str, message: DiscordMessage
    ) -> None:
        if self._notifier is None:
            return
        await self._notifier.send(
            Notification(
                destination=destination,
                kind=kind,
                message=message,
            )
        )

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        active_nodes: Sequence[Node],
    ) -> UpdateResult:
        """Deploy verified commit for ``ml-gate`` or roll back on smoke/service failure."""
        _ = active_nodes
        if not self._enabled:
            return UpdateResult(updated=False, skipped=True, new_sha=commit_sha)

        old_sha = (
            self._boot_sha
            if self._boot_sha is not None
            else await asyncio.to_thread(self._current_sha)
        )
        if old_sha == commit_sha:
            return UpdateResult(
                updated=False,
                skipped=True,
                old_sha=old_sha,
                new_sha=commit_sha,
            )

        last_failed = self._registry.get_bot_state(_LAST_FAILED_COMMIT_KEY)
        if last_failed == commit_sha:
            return UpdateResult(
                updated=False,
                skipped=True,
                old_sha=old_sha,
                new_sha=commit_sha,
                error=f"Commit {commit_sha} previously failed and is skipped",
            )

        if not await self._check_ci_passed(commit_sha):
            return UpdateResult(
                updated=False,
                skipped=True,
                old_sha=old_sha,
                new_sha=commit_sha,
                error=f"CI checks have not passed for {commit_sha}",
            )

        backup_path = self._snapshot_dir / f"pre-update-{commit_sha[:12]}.db"
        await asyncio.to_thread(self._registry.backup_to, backup_path)

        try:
            checkout_res = await asyncio.to_thread(
                self._cmd.run,
                ["git", "-C", str(self._repo_dir), "checkout", commit_sha],
            )
            if checkout_res.returncode != 0:
                err = checkout_res.stderr.strip() or checkout_res.stdout.strip()
                raise RuntimeError(f"git checkout failed: {err}")

            sync_res = await asyncio.to_thread(
                self._cmd.run,
                ["uv", "sync", "--frozen", "--no-dev"],
                cwd=self._repo_dir,
            )
            if sync_res.returncode != 0:
                err = sync_res.stderr.strip() or sync_res.stdout.strip()
                raise RuntimeError(f"uv sync --frozen --no-dev failed: {err}")

            self._registry.run_migrations()

            if self._smoke_check is not None:
                if not await self._smoke_check():
                    raise RuntimeError("ml-gate smoke check failed")

            # Persist updated commit & notify before systemctl restart terminates this process.
            self._registry.set_bot_state(_LAST_UPDATED_COMMIT_KEY, commit_sha)
            await self._send_notification(
                "channel:admin",
                "self_updated",
                render_self_updated(
                    commit_sha,
                    old_sha=old_sha,
                    env_tag=self._env_tag,
                ),
            )

            if self._restart_service:
                # Use --no-block so systemctl queues the restart and returns
                # immediately instead of being killed by systemd's SIGTERM to
                # this cgroup and triggering a spurious rollback. Also treat
                # SIGTERM exit codes as a successful self-restart race.
                restart_res = await asyncio.to_thread(
                    self._cmd.run,
                    ["systemctl", "restart", "--no-block", self._service_name],
                )
                if restart_res.returncode not in _SELF_RESTART_OK_CODES:
                    err = restart_res.stderr.strip() or restart_res.stdout.strip()
                    raise RuntimeError(
                        f"systemctl restart {self._service_name} failed "
                        f"(rc={restart_res.returncode}): {err}"
                    )

        except Exception as exc:
            if old_sha is not None:
                await asyncio.to_thread(
                    self._cmd.run,
                    ["git", "-C", str(self._repo_dir), "checkout", old_sha],
                )
                await asyncio.to_thread(
                    self._cmd.run,
                    ["uv", "sync", "--frozen", "--no-dev"],
                    cwd=self._repo_dir,
                )
            await asyncio.to_thread(self._registry.restore_from, backup_path)
            self._registry.set_bot_state(_LAST_FAILED_COMMIT_KEY, commit_sha)
            fail_msg = render_self_update_failed(
                f"({old_sha or 'unknown'} -> {commit_sha}): {exc}",
                env_tag=self._env_tag,
            )
            await self._send_notification(
                "channel:admin", "self_update_failed", fail_msg
            )
            await self._send_notification(
                "channel:alerts", "self_update_failed", fail_msg
            )
            return UpdateResult(
                updated=False,
                rolled_back=True,
                old_sha=old_sha,
                new_sha=commit_sha,
                error=str(exc),
                notified=self._notifier is not None,
            )

        self._boot_sha = commit_sha
        return UpdateResult(
            updated=True,
            old_sha=old_sha,
            new_sha=commit_sha,
            notified=self._notifier is not None,
        )
