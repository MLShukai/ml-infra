# ml-infra

Machine learning cluster management infrastructure for shared GPU machines (`ml-gates`, machine-side `mlgate` agent, provisioning, monitoring, and E2E test environment).

[![Test](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml)
[![Type Check](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml)
[![Format & Lint](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/MLShukai/ml-infra/blob/main/LICENSE)

## Overview

`ml-infra` manages shared ML machines so team members and external researchers can reserve machines via Discord, connect over Tailscale SSH (or optional Remote Desktop), and share datasets safely on NAS.

- **Control plane (`ml-gates`)**: Core domain logic (`src/mlgate_core/`) decoupled from Discord, CLI (`mlgatectl`), SQLite registry, SSH, Tailscale, Prometheus, and notifications (`src/mlgate_adapters/`).
- **Machine-side agent (`agent/`)**: `mlgate` CLI and `mlgate-keys` (`sshd` `AuthorizedKeysCommand`), written with Python's standard library only. Machine occupancy state is authoritative on each machine so access control and expiry continue working even if `ml-gates` is down.
- **Infrastructure & specs**: Design specifications live in [`specs/`](specs/). Machine definitions, base packages, Prometheus alert rules, pyinfra provisioning, and Proxmox E2E tests are managed alongside the code.

## Setup

Prerequisites: [uv](https://docs.astral.sh/uv/), [just](https://just.systems/), and Python 3.12+.

```sh
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
just setup   # uv venv --clear, uv sync, pre-commit install
```

## Commands

| Recipe           | Description                                                |
| ---------------- | ---------------------------------------------------------- |
| `just setup`     | Recreate `.venv/`, install dependencies and pre-commit     |
| `just format`    | Run all pre-commit hooks (ruff, mdformat, codespell, ...)  |
| `just test`      | Run pytest with coverage                                   |
| `just test-fast` | Run pytest excluding `slow` and `e2e` tests                |
| `just type`      | Run pyright (strict on `src/` and `agent/`, standard else) |
| `just run`       | Run `format`, `test`, and `type` (gate before commit)      |
| `just clean`     | Remove build, coverage, and cache artifacts                |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for project layout, architectural rules, testing strategy, and Git workflow.

## License

MIT. See [LICENSE](LICENSE).
