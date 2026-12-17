# Contributing to ml-infra

Keep each pull request focused on a single concern. You may write issues and pull requests in English or Japanese.

## Prerequisites

| Tool                             | Version and notes                                          |
| -------------------------------- | ---------------------------------------------------------- |
| [uv](https://docs.astral.sh/uv/) | Manages Python, the virtualenv, and locked dependencies    |
| [just](https://just.systems/)    | Task runner for setup, formatting, testing, and type check |
| Python                           | 3.12 or later (`.python-version` pins `3.12`)              |

## Setup

```sh
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
just setup   # uv venv --clear, uv sync, pre-commit install
```

## Commands

| Recipe           | What it does                                                                                           |
| ---------------- | ------------------------------------------------------------------------------------------------------ |
| `just setup`     | Recreate `.venv/`, install dependencies and pre-commit                                                 |
| `just format`    | Run every pre-commit hook on all files                                                                 |
| `just test`      | Run pytest with coverage                                                                               |
| `just test-fast` | Run pytest excluding `slow` and `e2e` tests                                                            |
| `just type`      | Run pyright (strict on `src/`, standard elsewhere)                                                     |
| `just run`       | Run `format`, `test`, and `type` in order                                                              |
| `just clean`     | Remove build, coverage, and cache artifacts                                                            |
| `just pve-base`  | Build the disposable Proxmox VE base image inside `compose.e2e.yaml`                                   |
| `just e2e-up`    | Start `compose.e2e.yaml`, boot disposable PVE, create E2E infra VMs (`t-gate`, `t-smb`), and provision |
| `just e2e-test`  | Run `@pytest.mark.e2e` scenarios inside the `e2e` container                                            |
| `just e2e-down`  | Collect E2E logs, stop the disposable PVE VM, and tear down `compose.e2e.yaml`                         |

Run a single test file with `uv run pytest tests/test_agent_hooks.py -v`, or filter with `uv run pytest -k "<expr>"`.

On a host with `just`, the E2E recipes (`pve-base`, `e2e-up`, `e2e-test`, `e2e-down`) delegate automatically into `compose.e2e.yaml`. When `just` is not installed on the host, run them inside the container (for example, `docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base`, or `docker compose -f compose.e2e.yaml up -d --build e2e` and `docker compose -f compose.e2e.yaml exec -T e2e just e2e-up` / `e2e-test` / `e2e-down`).

**`just run` must pass before you commit or open a pull request.**

## Project layout

| Path                   | Contents                                                                      |
| ---------------------- | ----------------------------------------------------------------------------- |
| `src/mlgate_core/`     | Pure domain use cases, scheduler, validation, authorization, ports            |
| `src/mlgate_adapters/` | Discord, CLI (`mlgatectl`), SQLite, Proxmox, SMB, Tailscale, Prometheus       |
| `provision/`           | Unattended Proxmox ISO builder, node onboarding, and `ml-smb` setup           |
| `tests/`               | Unit tests, render snapshot tests, adapter contract tests, hook & layer tests |
| `specs/`               | Design specifications in Japanese                                             |
| `memory/`              | Project decisions, feedback, and agent working notes                          |

## Design rules

- **Core / adapter separation**: `src/mlgate_core/` never imports `discord`, `asyncssh`, `httpx`, `sqlite3`, `pyinfra`, `pydantic`, `pydantic_settings`, `yaml`, or `mlgate_adapters`. External boundaries are injected via abstractions.
- **Secrets out of git**: Never commit tokens, OAuth credentials, passwords, or private keys. Pass secrets via environment variables only (`.env` locally, `/etc/ml-gate/env` in production).
- **Encapsulation**: Prefix internals, including attributes set in `__init__`, with `_`. Expose only what callers need.
- **Typing & style**: pyright strict on `src/`, standard elsewhere. ruff formats and lints with line length 88.
- **Docstrings and comments**: Write in English. Specifications (`specs/`), plans, and `memory/` are written in Japanese.
- **Dependencies**: Add dependencies with `uv add` / `uv add --dev` and commit `uv.lock`. Do not use `pip install`.

## Git and pull requests

- Branch from `main` as `<type>/<YYYY-MM-DD>/<topic>` (types: `feature`, `fix`, `refactor`, `docs`, `chore`).
- Write commit messages and PR titles in English as `<type>(<scope>): <summary>`, one concern per commit.
- Do not commit to `main` directly, force-push, or skip hooks with `--no-verify`.
- Merge the latest `main` into your branch and run `just run` before opening a pull request.
- Record user-visible or operator-visible changes under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md).
