"""Control-plane self-updater implementing ``mlgate_core.ports.SelfUpdater``."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import cast

import httpx

from mlgate_adapters.git.source import CommandRunner, SubprocessCommandRunner
from mlgate_adapters.sqlite.registry import SqliteRegistry
from mlgate_core.ports import MachineAgent, Notifier, ProvisionRunner
from mlgate_core.types import DiscordMessage, Machine, Notification, UpdateResult

_LAST_FAILED_COMMIT_KEY = "last_failed_commit"
type HealthCheckFn = Callable[[], Awaitable[bool]]


class GitSelfUpdater:
    """``SelfUpdater`` pulling verified commits with backup, deploy, and rollback."""

    def __init__(
        self,
        *,
        repo_dir: Path,
        registry: SqliteRegistry,
        snapshot_dir: Path,
        machine_agent: MachineAgent,
        provision: ProvisionRunner | None = None,
        notifier: Notifier | None = None,
        github_repo: str | None = None,
        enabled: bool = True,
        agent_deploy_enabled: bool = False,
        admin_user: str = "gop",
        env_tag: str = "",
        http_client: httpx.AsyncClient | None = None,
        cmd_runner: CommandRunner | None = None,
        discord_health_check: HealthCheckFn | None = None,
    ) -> None:
        self._repo_dir = repo_dir
        self._registry = registry
        self._snapshot_dir = snapshot_dir
        self._machine_agent = machine_agent
        self._provision = provision
        self._notifier = notifier
        self._github_repo = github_repo
        self._enabled = enabled
        self._agent_deploy_enabled = agent_deploy_enabled
        self._admin_user = admin_user
        self._env_tag = env_tag
        self._http_client = http_client
        self._cmd = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()
        self._discord_health_check = discord_health_check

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
        run_items = cast(list[object], runs)
        for item in run_items:
            if not isinstance(item, dict):
                return False
            run = cast(dict[str, object], item)
            if run.get("status") != "completed":
                return False
            if run.get("conclusion") not in {"success", "neutral", "skipped"}:
                return False
        return True

    async def _notify(self, destination: str, kind: str, text: str) -> None:
        if self._notifier is None:
            return
        content = f"{text} {self._env_tag}".strip() if self._env_tag else text
        await self._notifier.send(
            Notification(
                destination=destination,
                kind=kind,
                message=DiscordMessage(content=content, ephemeral=False),
            )
        )

    async def check_and_update(
        self,
        *,
        commit_sha: str,
        agent_changed: bool,
        active_machines: Sequence[Machine],
    ) -> UpdateResult:
        """Check CI & failed-commit guard, update safely, and rollback on failure."""
        if not self._enabled:
            return UpdateResult(updated=False, skipped=True, new_sha=commit_sha)

        old_sha = await asyncio.to_thread(self._current_sha)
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

        agent_deployed = False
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
                ["uv", "sync"],
                cwd=self._repo_dir,
            )
            if sync_res.returncode != 0:
                err = sync_res.stderr.strip() or sync_res.stdout.strip()
                raise RuntimeError(f"uv sync failed: {err}")

            self._registry.run_migrations()

            if (
                agent_changed
                and self._agent_deploy_enabled
                and self._provision is not None
                and active_machines
            ):
                deploy_outcomes = await self._provision.deploy_agent(
                    active_machines, admin_user=self._admin_user
                )
                failed_deploys = [
                    name for name, ok in deploy_outcomes.items() if not ok
                ]
                if failed_deploys:
                    raise RuntimeError(
                        f"agent deploy failed on: {', '.join(failed_deploys)}"
                    )
                agent_deployed = True

            if self._discord_health_check is not None:
                if not await self._discord_health_check():
                    raise RuntimeError("Discord connectivity health check failed")

            for machine in active_machines:
                await self._machine_agent.status(machine)

        except Exception as exc:
            if old_sha is not None:
                await asyncio.to_thread(
                    self._cmd.run,
                    ["git", "-C", str(self._repo_dir), "checkout", old_sha],
                )
            await asyncio.to_thread(self._registry.restore_from, backup_path)
            self._registry.set_bot_state(_LAST_FAILED_COMMIT_KEY, commit_sha)
            await self._notify(
                "channel:alerts",
                "self_update_failed",
                f"❌ ml-gates 自動更新に失敗しロールバックしました "
                f"(`{old_sha or 'unknown'}` -> `{commit_sha}`): {exc}",
            )
            return UpdateResult(
                updated=False,
                rolled_back=True,
                old_sha=old_sha,
                new_sha=commit_sha,
                agent_deployed=agent_deployed,
                error=str(exc),
            )

        await self._notify(
            "channel:admin",
            "self_update_succeeded",
            f"🔄 ml-gates を更新しました (`{old_sha or 'unknown'}` -> `{commit_sha}`)"
            + (" [agent 更新あり]" if agent_deployed else ""),
        )
        return UpdateResult(
            updated=True,
            old_sha=old_sha,
            new_sha=commit_sha,
            agent_deployed=agent_deployed,
        )
