"""Git repository synchronization and declarative YAML loader implementing ``GitSource``."""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import httpx
import yaml

from mlgate_adapters.git.backup import (
    CommandOutput,
    CommandRunner,
    SubprocessCommandRunner,
)
from mlgate_core.errors import ValidationError
from mlgate_core.machines import MachinesConfig, parse_machines_data
from mlgate_core.types import AlertRuleFile, GitSyncState


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_repo_subpath(repo_dir: Path, configured: Path) -> Path:
    if configured.is_absolute():
        return configured
    candidate = repo_dir / configured
    if candidate.exists() or not configured.exists():
        return candidate
    return configured


def _load_machines_file(path: Path) -> tuple[MachinesConfig, str]:
    raw_bytes = path.read_bytes()
    loaded = cast(object, yaml.safe_load(raw_bytes.decode("utf-8")))
    if not isinstance(loaded, Mapping):
        raise ValidationError(f"{path} はトップレベルがマッピングである必要があります")
    cfg = parse_machines_data(cast(Mapping[str, object], loaded))
    return cfg, _sha256_bytes(raw_bytes)


def _load_alerts_dir(alerts_dir: Path) -> tuple[tuple[AlertRuleFile, ...], str]:
    if not alerts_dir.exists():
        return (), _sha256_bytes(b"")
    if not alerts_dir.is_dir():
        raise ValidationError(f"{alerts_dir} はディレクトリである必要があります")

    files: list[AlertRuleFile] = []
    hasher = hashlib.sha256()
    rule_paths = sorted(
        (
            p
            for p in alerts_dir.iterdir()
            if p.is_file() and p.suffix in {".yml", ".yaml"}
        ),
        key=lambda p: p.name,
    )
    for path in rule_paths:
        content = path.read_text(encoding="utf-8")
        loaded = cast(object, yaml.safe_load(content))
        if loaded is not None and not isinstance(loaded, Mapping):
            raise ValidationError(
                f"アラートルール '{path.name}' の YAML 形式が不正です"
            )
        files.append(AlertRuleFile(filename=path.name, content=content))
        hasher.update(path.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(content.encode("utf-8"))
        hasher.update(b"\0")

    return tuple(files), hasher.hexdigest()


def read_repo_head_info(
    repo_dir: Path,
    *,
    cmd_runner: CommandRunner | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(commit_sha, commit_subject)`` for ``repo_dir`` if it is a git repo."""
    if not (repo_dir / ".git").exists():
        return None, None
    runner = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()
    try:
        sha_res = runner.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"])
        commit_sha = (
            sha_res.stdout.strip()
            if sha_res.returncode == 0 and sha_res.stdout.strip()
            else None
        )
        subj_res = runner.run(["git", "-C", str(repo_dir), "log", "-1", "--format=%s"])
        commit_subject = (
            subj_res.stdout.strip()
            if subj_res.returncode == 0 and subj_res.stdout.strip()
            else None
        )
    except OSError:
        return None, None
    return commit_sha, commit_subject


def _resolve_guide_path(repo_dir: Path, user_guide_path: Path | None) -> Path | None:
    if user_guide_path is None:
        return None
    if user_guide_path.is_absolute():
        return user_guide_path
    return repo_dir / user_guide_path


def _load_optional_readme(path: Path | None) -> tuple[str | None, str]:
    if path is None or not path.is_file():
        return None, ""
    raw_bytes = path.read_bytes()
    return raw_bytes.decode("utf-8"), _sha256_bytes(raw_bytes)


def read_local_readme(repo_dir: Path, user_guide_path: Path | None) -> str | None:
    """Read the local ``#readme`` Markdown file under ``repo_dir`` if present."""
    guide_path = _resolve_guide_path(repo_dir, user_guide_path)
    try:
        markdown, _ = _load_optional_readme(guide_path)
    except OSError:
        return None
    return markdown


class LocalGitSource:
    """``GitSource`` reading local working tree or pulling from a git remote."""

    def __init__(
        self,
        repo_dir: Path,
        *,
        machines_yaml: Path = Path("machines.yaml"),
        alerts_dir: Path = Path("alerts"),
        user_guide_path: Path | None = Path("docs/discord-readme.md"),
        remote: str = "origin",
        branch: str = "main",
        pull: bool = False,
        github_repo: str | None = None,
        cmd_runner: CommandRunner | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._repo_dir = repo_dir
        self._machines_yaml = machines_yaml
        self._alerts_dir = alerts_dir
        self._user_guide_path = user_guide_path
        self._remote = remote
        self._branch = branch
        self._pull = pull
        self._github_repo = github_repo
        self._cmd = cmd_runner if cmd_runner is not None else SubprocessCommandRunner()
        self._http_client = http_client

    def _run_git(self, *git_args: str) -> CommandOutput:
        return self._cmd.run(["git", "-C", str(self._repo_dir), *git_args])

    def _resolve_commit_sha(self, fallback_hashes: tuple[str, ...]) -> str:
        if (self._repo_dir / ".git").exists():
            res = self._run_git("rev-parse", "HEAD")
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        joined = ":".join(fallback_hashes).encode("utf-8")
        return f"local-{_sha256_bytes(joined)[:12]}"

    def _resolve_commit_subject(self) -> str | None:
        if not (self._repo_dir / ".git").exists():
            return None
        res = self._run_git("log", "-1", "--format=%s")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return None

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
        for item in cast(list[object], runs):
            if not isinstance(item, dict):
                return None
            run = cast(dict[str, object], item)
            if run.get("status") != "completed":
                return False
            if run.get("conclusion") not in {"success", "neutral", "skipped"}:
                return False
        return True

    def fetch_and_check(self) -> GitSyncState:
        """Fetch remote commits if configured and load/validate ``machines.yaml`` & ``alerts/``."""
        if self._pull:
            fetch_res = self._run_git("fetch", self._remote, self._branch)
            if fetch_res.returncode != 0:
                detail = fetch_res.stderr.strip() or fetch_res.stdout.strip()
                return GitSyncState(
                    commit_sha="",
                    machines_config=None,
                    alerts=(),
                    machines_yaml_hash="",
                    alerts_hash="",
                    error=f"git fetch failed: {detail}",
                )
            pull_res = self._run_git("pull", "--ff-only", self._remote, self._branch)
            if pull_res.returncode != 0:
                detail = pull_res.stderr.strip() or pull_res.stdout.strip()
                return GitSyncState(
                    commit_sha="",
                    machines_config=None,
                    alerts=(),
                    machines_yaml_hash="",
                    alerts_hash="",
                    error=f"git pull failed: {detail}",
                )

        machines_path = _resolve_repo_subpath(self._repo_dir, self._machines_yaml)
        alerts_path = _resolve_repo_subpath(self._repo_dir, self._alerts_dir)
        guide_path = _resolve_guide_path(self._repo_dir, self._user_guide_path)

        try:
            machines_config, machines_hash = _load_machines_file(machines_path)
            alerts, alerts_hash = _load_alerts_dir(alerts_path)
            readme_markdown, readme_hash = _load_optional_readme(guide_path)
        except (ValidationError, yaml.YAMLError, OSError) as exc:
            commit_sha = self._resolve_commit_sha(("", ""))
            commit_subject = self._resolve_commit_subject()
            ci_passed = self._check_github_ci(commit_sha)
            return GitSyncState(
                commit_sha=commit_sha,
                machines_config=None,
                alerts=(),
                machines_yaml_hash="",
                alerts_hash="",
                branch=self._branch,
                commit_subject=commit_subject,
                ci_passed=ci_passed,
                error=str(exc),
            )

        commit_sha = self._resolve_commit_sha((machines_hash, alerts_hash, readme_hash))
        commit_subject = self._resolve_commit_subject()
        ci_passed = self._check_github_ci(commit_sha)
        return GitSyncState(
            commit_sha=commit_sha,
            machines_config=machines_config,
            alerts=alerts,
            machines_yaml_hash=machines_hash,
            alerts_hash=alerts_hash,
            branch=self._branch,
            commit_subject=commit_subject,
            readme_markdown=readme_markdown,
            readme_hash=readme_hash,
            ci_passed=ci_passed,
            error=None,
        )
