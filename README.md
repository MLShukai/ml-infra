# ml-infra

Machine learning cluster management infrastructure for shared GPU machines (`ml-gates`, machine-side `mlgate` agent, provisioning, monitoring, and E2E test environment).

[![Test](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml)
[![Type Check](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml)
[![Format & Lint](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/MLShukai/ml-infra/blob/main/LICENSE)

## Overview

`ml-infra` manages shared ML machines so team members and external researchers can reserve machines via Discord, connect over Tailscale SSH (or optional Remote Desktop), and share datasets safely on NAS.

- **Control plane (`ml-gates`)**: Core domain logic (`src/mlgate_core/`) decoupled from Discord, CLI (`mlgatectl`), daemon scheduler (`ml-gates`), SQLite registry, SSH, Tailscale, Prometheus, and notifications (`src/mlgate_adapters/`).
- **Machine-side agent (`agent/`)**: `mlgate` CLI and `mlgate-keys` (`sshd` `AuthorizedKeysCommand`), written with Python's standard library only. Machine occupancy state (`/etc/mlgate/state.json`) is authoritative on each machine so access control, expiry, and handover continue working even if `ml-gates` is down.
- **Provisioning & E2E**: `pyinfra` deploy modules and templates (`provision/`), Ventoy Debian preseed auto-install templates (`provision/ventoy/`), hardware inventory probe (`provision/inventory_probe.py`), Prometheus alert rules (`alerts/`), base package list (`packages/base.yaml`), and disposable containerized Proxmox VE E2E test environment (`e2e/`, `compose.e2e.yaml`, `justfile`).
- **Documentation & specs**: Operator setup guide in [`docs/operator-setup.md`](docs/operator-setup.md), initial Ventoy OS installation guide in [`docs/os-install.md`](docs/os-install.md), and Japanese design specifications in [`specs/`](specs/).

## Architecture

| Path                   | Role                                                                                                                                                                                                                                |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/mlgate_core/`     | Pure domain types, validation, ports, use cases, and pure `render(...) -> DiscordMessage` (Python stdlib only)                                                                                                                      |
| `src/mlgate_adapters/` | Discord Bot/Views/Modals, `mlgatectl` CLI, `ml-gates` daemon, SQLite WAL registry, `asyncssh`, Tailscale API, Prometheus, `restic` backup, git sync                                                                                 |
| `agent/`               | Machine-side `mlgate` CLI, `mlgate-keys`, cgroup/Docker attribution, GPU metrics textfile emitter, desktop & apt package manager (Python stdlib only)                                                                               |
| `provision/`           | `pyinfra` deploy modules (`base`, `storage`, `gpu_nvidia`, `gpu_amd`, `docker`, `mlgate`, `nas`, `monitoring`, `tailscale`, `remote_desktop`), templates, Ventoy OS install configs (`provision/ventoy/`), and `inventory_probe.py` |
| `e2e/`                 | Proxmox auto-install config, OpenTofu VM definitions (`t-gates`, `t-ml-1`..`3`, `t-nas`), `machines.test.yaml`, fake `nvidia-smi` / `rocm-smi`                                                                                      |
| `config/`              | Environment TOML files (`dev.toml`, `test.toml`, `prod.toml`); secrets live only in env vars (`.env` / `/etc/ml-gates/env`)                                                                                                         |
| `tests/`               | Unit, render snapshot, adapter contract, layer/hook, provisioning, and `@pytest.mark.e2e` scenario tests                                                                                                                            |

## Setup & Containerized Development

All development, tests, type checking, and pre-commit formatting run inside the `dev` container defined in [`compose.dev.yaml`](compose.dev.yaml):

```sh
git clone https://github.com/MLShukai/ml-infra.git
cd ml-infra
cp .env.example .env
docker compose -f compose.dev.yaml up -d dev
docker compose -f compose.dev.yaml exec dev just run
```

For local bare-metal tooling (Python 3.12+, [uv](https://docs.astral.sh/uv/), [just](https://just.systems/)):

```sh
just setup   # uv venv --clear, uv sync, pre-commit install
```

## Commands & CLI

| Recipe / Command          | Description                                                                              |
| ------------------------- | ---------------------------------------------------------------------------------------- |
| `just setup`              | Recreate `.venv/`, install dependencies and pre-commit                                   |
| `just format`             | Run all pre-commit hooks (ruff, mdformat, codespell, ...)                                |
| `just test`               | Run pytest with coverage                                                                 |
| `just test-fast`          | Run pytest excluding `slow` and `e2e` tests                                              |
| `just type`               | Run pyright (strict on `src/` and `agent/`, standard else)                               |
| `just run`                | Run `format`, `test`, and `type` (gate before commit)                                    |
| `just clean`              | Remove build, coverage, and cache artifacts                                              |
| `just pve-base`           | Build the disposable Proxmox VE base image inside `compose.e2e.yaml`                     |
| `just e2e-up`             | Start `compose.e2e.yaml`, boot disposable PVE, create 5 VMs, and provision               |
| `just e2e-test`           | Run `@pytest.mark.e2e` scenarios inside the `e2e` container                              |
| `just e2e-down`           | Collect E2E logs, stop the disposable PVE VM, and tear down `compose.e2e.yaml`           |
| `./install.sh`            | Stage-based idempotent `ml-gates` host installer (`bootstrap` / `nas` / `monitoring`...) |
| `just gates-bootstrap`    | Run `./install.sh bootstrap` (preflight, apt packages, `uv` venv, SSH keys, env)         |
| `just gates-nas`          | Mount `/nas-admin` and verify `no_root_squash` (`./install.sh nas`)                      |
| `just gates-backup-init`  | Verify SFTP access and initialize local & remote `restic` repos                          |
| `just gates-monitoring`   | Configure and restart Prometheus, Node Exporter, and Alertmanager                        |
| `just gates-check`        | Validate config, Tailscale OAuth, NAS mount, `restic` backup, and Discord readiness      |
| `just gates-enable`       | Enable and start `ml-gates.service` once Discord is configured                           |
| `just ctl ...`            | Run `mlgatectl` with `/etc/ml-gates/env` loaded under `sudo`                             |
| `uv run mlgatectl --help` | Control-plane CLI (`check-config`, user/occupancy/package/config/machine ops)            |
| `uv run ml-gates --help`  | Control-plane daemon (`--once` for headless single cycle, or full Discord + scheduler)   |

For Proxmox E2E automation, use the `justfile` recipes (`just pve-base`, `just e2e-up`, `just e2e-test`, `just e2e-down`), which automatically delegate into [`compose.e2e.yaml`](compose.e2e.yaml) when run on a host with `just` (see [`specs/07_test_environment.md`](specs/07_test_environment.md)). When `just` is not installed on the host, invoke them inside the container (for example, `docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base`, or `docker compose -f compose.e2e.yaml up -d --build e2e` followed by `docker compose -f compose.e2e.yaml exec -T e2e just e2e-up`, `just e2e-test`, and `just e2e-down`, then `docker compose -f compose.e2e.yaml down`).

## Operator Setup

See [`docs/operator-setup.md`](docs/operator-setup.md) for production setup instructions using [`install.sh`](install.sh) and `just gates-*` / `just ctl` (host bootstrap, Tailscale OAuth, NAS & `restic` backups, Prometheus/Alertmanager, machine onboarding, and final Discord Bot & `systemd` enablement), and [`docs/os-install.md`](docs/os-install.md) for initial bare-metal Debian installation via Ventoy.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for project layout, architectural rules, testing strategy, and Git workflow.

## License

MIT. See [LICENSE](LICENSE).
