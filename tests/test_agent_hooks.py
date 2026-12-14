"""Tests for the Antigravity agent hooks under .agents/hooks/."""

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = REPO_ROOT / ".agents"
HOOKS_DIR = AGENTS_DIR / "hooks"


def run_hook(
    script: str, payload: Mapping[str, object], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    path = HOOKS_DIR / script
    return subprocess.run(
        [sys.executable, str(path)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **(env or {})},
        timeout=30,
    )


class TestHooksConfig:
    def test_hooks_json_references_existing_scripts(self):
        config = json.loads((AGENTS_DIR / "hooks.json").read_text(encoding="utf-8"))

        assert set(config) == {"guard-command", "boundary-guard"}
        pre = config["guard-command"]["PreToolUse"][0]
        assert pre["matcher"] == "run_command|read_file|edit_file|write_file"
        assert (AGENTS_DIR / "hooks" / "pretooluse-guard-command.py").is_file()

        post = config["boundary-guard"]["PostToolUse"][0]
        assert post["matcher"] == "edit_file|write_file"
        assert len(config["boundary-guard"]["PreInvocation"]) == 1
        assert (AGENTS_DIR / "hooks" / "posttooluse-boundary-guard.py").is_file()


class TestPreToolUseGuardCommand:
    @staticmethod
    def run_command(command: str) -> dict[str, object]:
        result = run_hook(
            "pretooluse-guard-command.py",
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": "call-1",
                    "name": "run_command",
                    "args": {"CommandLine": command},
                },
            },
        )
        assert result.returncode == 0
        return json.loads(result.stdout)

    @pytest.mark.parametrize(
        "command",
        [
            "pip install httpx",
            "pip3 install -U httpx",
            "python -m pip install httpx",
            "uv pip install httpx",
            "cd src && pip install -e .",
            "FOO=1 pip install httpx",
            "python3.12 -m pip install httpx",
            "uv run pip install httpx",
            "uv run --frozen python -m pip install httpx",
            ".venv/bin/pip install httpx",
        ],
    )
    def test_blocks_pip_install(self, command: str):
        response = self.run_command(command)

        assert response["decision"] == "deny"
        assert "uv add" in str(response["reason"])

    @pytest.mark.parametrize(
        "command",
        [
            "git commit --no-verify -m 'x'",
            "git commit -n -m 'x'",
            "git commit -anm 'x'",
            "git -c core.editor=true commit -n -m 'x'",
            "git -C repo --no-pager commit --no-verify -m 'x'",
        ],
    )
    def test_blocks_commit_without_verification(self, command: str):
        response = self.run_command(command)

        assert response["decision"] == "deny"
        assert "pre-commit" in str(response["reason"])

    @staticmethod
    def run_file_tool(tool_name: str, path: str) -> dict[str, object]:
        result = run_hook(
            "pretooluse-guard-command.py",
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": "call-file-1",
                    "name": tool_name,
                    "args": {"Path": path},
                },
            },
        )
        assert result.returncode == 0
        return json.loads(result.stdout)

    @pytest.mark.parametrize(
        "command",
        [
            "git push --force origin feat/x",
            "git push -f origin feat/x",
            "git push --force-with-lease origin feat/x",
            "git push origin +feat/x",
            "git -C repo push -f origin feat/x",
            "git reset --hard",
            "git reset --hard HEAD~1",
            "git -C repo reset --hard origin/main",
            "git clean -f",
            "git clean -fdx",
            "git clean --force",
            "git checkout .",
            "git checkout -- .",
        ],
    )
    def test_blocks_destructive_git_commands(self, command: str):
        response = self.run_command(command)

        assert response["decision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "rm -rf /tmp/foo",
            "rm -fr build",
            "rm -r -f build",
            "rm --recursive --force build",
            "sudo apt-get update",
            "FOO=1 sudo ls",
        ],
    )
    def test_blocks_rm_rf_and_sudo(self, command: str):
        response = self.run_command(command)

        assert response["decision"] == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "cat ~/.ssh/id_ed25519",
            "ls -la /home/gop/.ssh",
            "cp $HOME/.ssh/config /tmp/x",
            "cat ${HOME}/.ssh/authorized_keys",
            "ls /root/.ssh",
        ],
    )
    def test_blocks_ssh_directory_access_in_commands(self, command: str):
        response = self.run_command(command)

        assert response["decision"] == "deny"
        assert ".ssh" in str(response["reason"])

    @pytest.mark.parametrize(
        "tool_name",
        ["read_file", "edit_file", "write_file"],
    )
    @pytest.mark.parametrize(
        "path",
        [
            "/home/gop/.ssh/id_ed25519",
            "/home/gop/.ssh",
            "~/.ssh/config",
            "/root/.ssh/authorized_keys",
        ],
    )
    def test_blocks_ssh_directory_access_in_file_tools(self, tool_name: str, path: str):
        response = self.run_file_tool(tool_name, path)

        assert response["decision"] == "deny"
        assert ".ssh" in str(response["reason"])

    @pytest.mark.parametrize(
        ("tool_name", "path"),
        [
            ("read_file", "/home/gop/ml-infra/specs/02_user_management_spec.md"),
            ("write_file", "/home/gop/ml-infra/src/mlgate_core/ssh_keys.py"),
            ("edit_file", "/home/gop/ml-infra/.sshd_config.example"),
        ],
    )
    def test_allows_safe_file_tool_paths(self, tool_name: str, path: str):
        response = self.run_file_tool(tool_name, path)

        assert response == {"decision": "allow"}

    @pytest.mark.parametrize(
        "command",
        [
            "uv add httpx",
            "uv pip list",
            "pip list",
            "git commit -m 'feat(core): add -n flag docs'",
            "git commit -am 'fix: x'",
            "echo 'pip install httpx'",
            "uv run pytest -q",
            "git -c core.editor=true commit -m 'x'",
            "git -C repo log -n 3",
            "git push origin feat/x",
            "git push -u origin chore/2026-12-14/setup",
            "git reset HEAD~1",
            "git checkout -b feat/x",
            "git checkout main -- README.md",
            "rm -f /tmp/single-file.txt",
            "cat src/mlgate_core/ssh_keys.py",
        ],
    )
    def test_allows_other_commands(self, command: str):
        response = self.run_command(command)

        assert response == {"decision": "allow"}

    def test_fails_open_on_malformed_input(self):
        result = run_hook("pretooluse-guard-command.py", {"toolCall": {}})

        assert result.returncode == 0
        assert json.loads(result.stdout) == {"decision": "allow"}

    def test_outputs_ascii_safe_json_under_cp1252(self):
        result = run_hook(
            "pretooluse-guard-command.py",
            {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": "call-1",
                    "name": "run_command",
                    "args": {"CommandLine": "pip install httpx"},
                },
            },
            env={"PYTHONIOENCODING": "cp1252"},
        )

        assert result.returncode == 0
        response = json.loads(result.stdout)
        assert response["decision"] == "deny"
        assert "uv add" in str(response["reason"])


class TestBoundaryGuard:
    @staticmethod
    def temp_env(tmp_path: Path) -> dict[str, str]:
        temp_dir = str(tmp_path / "tmp")
        Path(temp_dir).mkdir(exist_ok=True)
        return {"TMPDIR": temp_dir, "TEMP": temp_dir, "TMP": temp_dir}

    @staticmethod
    def write_source(project_dir: Path, relative: str, text: str) -> Path:
        path = project_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def trigger_and_consume(
        self, path: Path, project_dir: Path, tmp_path: Path, cid: str = "conv-1"
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        env = self.temp_env(tmp_path)
        post = run_hook(
            "posttooluse-boundary-guard.py",
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid,
                "workspacePaths": [str(project_dir)],
                "cwd": str(project_dir),
                "toolCall": {
                    "id": "call-1",
                    "name": "write_file",
                    "args": {"Path": str(path)},
                },
            },
            env=env,
        )
        assert post.returncode == 0

        first = run_hook(
            "posttooluse-boundary-guard.py",
            {"hookEventName": "PreInvocation", "conversationId": cid},
            env=env,
        )
        second = run_hook(
            "posttooluse-boundary-guard.py",
            {"hookEventName": "PreInvocation", "conversationId": cid},
            env=env,
        )
        assert first.returncode == 0
        assert second.returncode == 0
        return (
            json.loads(post.stdout),
            json.loads(first.stdout),
            json.loads(second.stdout),
        )

    @pytest.mark.parametrize(
        "source",
        [
            "import discord\n",
            "from asyncssh import connect\n",
            "import httpx\n",
            "import sqlite3\n",
            "from mlgate_adapters.discord import bot\n",
        ],
    )
    def test_warns_once_on_forbidden_core_import(self, tmp_path: Path, source: str):
        project = tmp_path / "repo"
        path = self.write_source(project, "src/mlgate_core/usecase.py", source)

        post, first, second = self.trigger_and_consume(path, project, tmp_path)

        assert post == {}
        steps = first["injectSteps"]
        assert isinstance(steps, list)
        message = steps[0]["systemMessage"]["systemMessage"]
        assert "BOUNDARY GUARD" in message
        assert "L1" in message
        assert second == {}

    @pytest.mark.parametrize(
        ("relative", "source"),
        [
            ("agent/mlgate.py", "import httpx\n"),
            (
                "agent/mlgate.py",
                "import subprocess\nsubprocess.run('ls', shell=True)\n",
            ),
            (".agents/worktrees/wt/src/mlgate_core/x.py", "import discord\n"),
            (".agents/worktrees/wt/agent/mlgate.py", "import yaml\n"),
            (".claude/worktrees/wt/src/mlgate_core/x.py", "import sqlite3\n"),
        ],
    )
    def test_warns_on_agent_and_worktree_violations(
        self, tmp_path: Path, relative: str, source: str
    ):
        project = tmp_path / "repo"
        path = self.write_source(project, relative, source)

        _, first, _ = self.trigger_and_consume(path, project, tmp_path)

        assert "BOUNDARY GUARD" in json.dumps(first, ensure_ascii=False)

    def test_allows_stdlib_and_local_imports_in_agent(self, tmp_path: Path):
        project = tmp_path / "repo"
        path = self.write_source(
            project,
            "agent/mlgate.py",
            "import json\nimport subprocess\nfrom agent import state\n"
            "subprocess.run(['ls', '-la'], check=True)\n",
        )

        post, first, _ = self.trigger_and_consume(path, project, tmp_path)

        assert post == {}
        assert first == {}

    def test_ignores_lines_marked_allow_boundary(self, tmp_path: Path):
        project = tmp_path / "repo"
        path = self.write_source(
            project,
            "src/mlgate_core/special.py",
            "import sqlite3  # mlgate: allow-boundary\n",
        )

        post, first, _ = self.trigger_and_consume(path, project, tmp_path)

        assert post == {}
        assert first == {}

    @pytest.mark.parametrize(
        "relative",
        [
            "src/mlgate_adapters/discord/bot.py",
            "tests/test_bot.py",
            ".agents/worktrees/wt/tests/test_bot.py",
        ],
    )
    def test_ignores_files_outside_guarded_areas(self, tmp_path: Path, relative: str):
        project = tmp_path / "repo"
        path = self.write_source(project, relative, "import discord\n")

        post, first, _ = self.trigger_and_consume(path, project, tmp_path)

        assert post == {}
        assert first == {}

    def test_fails_open_on_malformed_input(self):
        result = run_hook(
            "posttooluse-boundary-guard.py", {"hookEventName": "PostToolUse"}
        )

        assert result.returncode == 0
        assert json.loads(result.stdout) == {}

    def test_outputs_ascii_safe_json_under_cp1252(self, tmp_path: Path):
        project = tmp_path / "repo"
        path = self.write_source(
            project, "src/mlgate_core/usecase.py", "import discord\n"
        )
        env = {**self.temp_env(tmp_path), "PYTHONIOENCODING": "cp1252"}

        post = run_hook(
            "posttooluse-boundary-guard.py",
            {
                "hookEventName": "PostToolUse",
                "conversationId": "conv-cp1252",
                "workspacePaths": [str(project)],
                "cwd": str(project),
                "toolCall": {
                    "id": "call-1",
                    "name": "write_file",
                    "args": {"Path": str(path)},
                },
            },
            env=env,
        )
        pre = run_hook(
            "posttooluse-boundary-guard.py",
            {"hookEventName": "PreInvocation", "conversationId": "conv-cp1252"},
            env=env,
        )

        assert post.returncode == 0
        assert pre.returncode == 0
        assert "BOUNDARY GUARD" in json.dumps(json.loads(pre.stdout))
