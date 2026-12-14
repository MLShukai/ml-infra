"""Git synchronization and declarative YAML loader implementing ``GitSource``."""

import hashlib
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

import httpx
import yaml

from mlgate_adapters.git.yaml_parser import YamlConfigParser
from mlgate_core.errors import ValidationError
from mlgate_core.types import BasePackages, GitSyncState


@dataclass(frozen=True, slots=True)
class CommandOutput:
    """Result returned by ``CommandRunner``."""

    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    """Subprocess execution abstraction using argument lists only."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput: ...


class SubprocessCommandRunner:
    """Default ``CommandRunner`` invoking ``subprocess.run`` without a shell."""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandOutput:
        completed = subprocess.run(
            list(args),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=False,
            capture_output=True,
            text=True,
        )
        return CommandOutput(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_repo_subpath(repo_dir: Path, configured: Path) -> Path:
    if configured.is_absolute():
        return configured
    candidate = repo_dir / configured
    if candidate.exists() or not configured.exists():
        return candidate
    return configured


class LocalGitSource:
    """``GitSource`` reading local working tree or pulling from a git remote."""

    def __init__(
        self,
        repo_dir: Path,
        *,
        machines_yaml: Path = Path("machines.yaml"),
        base_packages_yaml: Path = Path("packages/base.yaml"),
        alerts_dir: Path = Path("alerts"),
        remote: str = "origin",
        branch: str = "main",
        pull: bool = False,
        github_repo: str | None = None,
        parser: YamlConfigParser | None = None,
        cmd_runner: CommandRunner | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._repo_dir = repo_dir
        self._machines_yaml = machines_yaml
        self._base_packages_yaml = base_packages_yaml
        self._alerts_dir = alerts_dir
        self._remote = remote
        self._branch = branch
        self._pull = pull
        self._github_repo = github_repo
        self._parser = parser if parser is not None else YamlConfigParser()
        self._cmd = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()
        self._http_client = http_client

    def _run_git(self, *git_args: str) -> CommandOutput:
        return self._cmd.run(
            ["git", "-C", str(self._repo_dir), *git_args],
        )

    def _resolve_commit_sha(self, fallback_hashes: tuple[str, ...]) -> str:
        if (self._repo_dir / ".git").exists():
            res = self._run_git("rev-parse", "HEAD")
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        joined = ":".join(fallback_hashes).encode("utf-8")
        return f"local-{_sha256_bytes(joined)[:12]}"

    def _check_github_ci(self, commit_sha: str) -> bool | None:
        if not self._github_repo or commit_sha.startswith("local-"):
            return None
        url = (
            f"https://api.github.com/repos/{self._github_repo}"
            f"/commits/{commit_sha}/check-runs"
        )
        headers = {"Accept": "application/vnd.github+json"}
        try:
            if self._http_client is not None:
                resp = self._http_client.get(url, headers=headers)
            else:
                with httpx.Client(timeout=10.0) as client:
                    resp = client.get(url, headers=headers)
            if resp.status_code != 200:
                return None
            data = cast(object, resp.json())
        except Exception:
            return None

        if not isinstance(data, dict):
            return None
        data_dict = cast(dict[str, object], data)
        runs = data_dict.get("check_runs")
        if not isinstance(runs, list) or not runs:
            return None
        run_items = cast(list[object], runs)
        for item in run_items:
            if not isinstance(item, dict):
                return None
            run = cast(dict[str, object], item)
            if run.get("status") != "completed":
                return False
            if run.get("conclusion") not in {"success", "neutral", "skipped"}:
                return False
        return True

    def fetch_and_check(self) -> GitSyncState:
        """Fetch remote commits if configured and load/validate YAML definitions."""
        if self._pull:
            fetch_res = self._run_git("fetch", self._remote, self._branch)
            if fetch_res.returncode != 0:
                return GitSyncState(
                    commit_sha="",
                    machines=(),
                    base_packages=BasePackages(all=(), tags={}),
                    alerts=(),
                    machines_yaml_hash="",
                    base_packages_hash="",
                    alerts_hash="",
                    error=f"git fetch failed: {fetch_res.stderr.strip() or fetch_res.stdout.strip()}",
                )
            pull_res = self._run_git("pull", "--ff-only", self._remote, self._branch)
            if pull_res.returncode != 0:
                return GitSyncState(
                    commit_sha="",
                    machines=(),
                    base_packages=BasePackages(all=(), tags={}),
                    alerts=(),
                    machines_yaml_hash="",
                    base_packages_hash="",
                    alerts_hash="",
                    error=f"git pull failed: {pull_res.stderr.strip() or pull_res.stdout.strip()}",
                )

        machines_path = _resolve_repo_subpath(self._repo_dir, self._machines_yaml)
        base_path = _resolve_repo_subpath(self._repo_dir, self._base_packages_yaml)
        alerts_path = _resolve_repo_subpath(self._repo_dir, self._alerts_dir)

        try:
            machines = self._parser.parse_machines_file(machines_path)
            base_packages = self._parser.parse_base_packages_file(base_path)
            alerts = self._parser.parse_alerts_dir(alerts_path)

            machines_hash = _sha256_bytes(machines_path.read_bytes())
            base_hash = _sha256_bytes(base_path.read_bytes())
            alert_hasher = hashlib.sha256()
            for alert in alerts:
                alert_hasher.update(alert.filename.encode("utf-8"))
                alert_hasher.update(b"\0")
                alert_hasher.update(alert.content.encode("utf-8"))
                alert_hasher.update(b"\0")
            alerts_hash = alert_hasher.hexdigest()
        except (ValidationError, yaml.YAMLError, OSError) as exc:
            commit_sha = self._resolve_commit_sha(("", "", ""))
            return GitSyncState(
                commit_sha=commit_sha,
                machines=(),
                base_packages=BasePackages(all=(), tags={}),
                alerts=(),
                machines_yaml_hash="",
                base_packages_hash="",
                alerts_hash="",
                error=str(exc),
            )

        commit_sha = self._resolve_commit_sha((machines_hash, base_hash, alerts_hash))
        ci_passed = self._check_github_ci(commit_sha)
        return GitSyncState(
            commit_sha=commit_sha,
            machines=machines,
            base_packages=base_packages,
            alerts=alerts,
            machines_yaml_hash=machines_hash,
            base_packages_hash=base_hash,
            alerts_hash=alerts_hash,
            ci_passed=ci_passed,
            error=None,
        )
