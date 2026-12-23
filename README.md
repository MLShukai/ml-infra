# ml-infra

Machine learning cluster management infrastructure for on-demand GPU VMs on standalone Proxmox VE nodes (`ml-gate` control plane, `ml-smb` Samba gateway, unattended node provisioning, monitoring, and Proxmox E2E test environment).

[![Test](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/test.yml)
[![Type Check](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/type-check.yml)
[![Format & Lint](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml/badge.svg)](https://github.com/MLShukai/ml-infra/actions/workflows/pre-commit.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/MLShukai/ml-infra/blob/main/LICENSE)

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Setup & Containerized Development](#setup--containerized-development)
- [Commands & CLI](#commands--cli)
- [User & Operator Guides](#user--operator-guides)
- [Contributing](#contributing)

## Overview

`ml-infra` lets team members and external researchers request isolated GPU VMs via Discord, connect directly over a Tailscale Subnet Router (SSH, VSCode, RDP, and Sunshine), and persist work across 3-tier local storage (`~/`, `~/fast`, `~/hdd`) and shared NAS shares (`~/nas`, `~/datasets`).

- **Control plane (`ml-gate`, `192.168.200.2`)**: Pure domain logic (`src/mlgate_core/`) decoupled from Discord, CLI (`mlgatectl`), HTTP unattended installer (`POST /pve-install`, `POST /pve-firstboot`), daemon scheduler (`ml-gate`), SQLite WAL registry, Proxmox VE REST API v2, SSH, Tailscale API, Prometheus/Alertmanager, and `restic` backups (`src/mlgate_adapters/`).
- **Standalone Proxmox VE GPU nodes (`192.168.200.20–199`)**: Independent Proxmox VE hosts (no Corosync cluster) with VFIO PCIe GPU passthrough, ZFS (`local-zfs`, `fast`) + LVM-thin (`hdd`) pools, host-enforced Proxmox Firewall isolation, and prebuilt Debian 13 (Trixie) templates (`default`, `desktop`, `raw`).
- **Leased VMs (`192.168.201.1–192.168.203.254`)**: Per-user VMs with immutable IP allocation, full `sudo`, Cloud-Init + QEMU Guest Agent initialization, and direct home mounts (`~/fast`, `~/hdd`, `~/nas`, `~/datasets`).
- **Samba gateway (`ml-smb`, `192.168.200.3`)**: Dedicated Debian Samba Docker container (`provision/smb_container/`) on the UGREEN NAS (macvlan 10GbE), serving per-user `~/nas` and Sticky-Bit-protected `~/datasets`.
- **Provisioning & E2E**: Shared unattended Proxmox VE ISO builder (`provision/pve_iso/`), automated node onboarding (`provision/node_onboard/`), Prometheus/Alertmanager templates (`provision/templates/`, `alerts/`), and a disposable Proxmox VE E2E suite covering 10 scenarios (`e2e/`, `compose.e2e.yaml`, `tests/e2e/`).
- **Documentation & specs**: End-user guide in [`docs/user-guide.md`](docs/user-guide.md), operator setup guide in [`docs/operator-setup.md`](docs/operator-setup.md), unattended Proxmox VE installation guide in [`docs/os-install.md`](docs/os-install.md), and Japanese design specifications in [`specs/`](specs/).

## Architecture

| Path                   | Role                                                                                                                                                                                                           |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `src/mlgate_core/`     | Pure domain types, `machines.yaml` parser, Best-Fit & FIFO queue scheduler, validation, `answer.toml` renderer, ports, use cases, and pure `render(...) -> DiscordMessage` (Python stdlib only)                |
| `src/mlgate_adapters/` | Discord Bot/Views/Modals, `mlgatectl` CLI, `ml-gate` daemon, `http_install` server, SQLite WAL registry, Proxmox VE REST API client, `ml-smb` SSH client, Tailscale API, Prometheus, `restic` backup, git sync |
| `provision/`           | Unattended PVE ISO builder (`pve_iso/`), `ml-smb` Docker container (`smb_container/`), node onboarding & Debian 13 template builder (`node_onboard/`), and monitoring templates (`templates/`)                 |
| `e2e/`                 | Disposable Proxmox VE E2E automation (`pve-base.sh`, `e2e-up.sh`, `e2e-down.sh`), OpenTofu definitions (`t-gate`, `t-smb`), `machines.test.yaml`, and fake `nvidia-smi` / `rocm-smi`                           |
| `config/`              | Environment TOML files (`dev.toml`, `test.toml`, `prod.toml`); secrets live only in env vars (`.env` / `/etc/ml-gate/env`)                                                                                     |
| `alerts/`              | Git-managed Prometheus alert rules (`mlgate.rules.yml`)                                                                                                                                                        |
| `tests/`               | Unit, render snapshot, adapter contract, layer/hook, provisioning, installer, and 10 `@pytest.mark.e2e` Proxmox scenarios                                                                                      |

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

| Recipe / Command          | Description                                                                               |
| ------------------------- | ----------------------------------------------------------------------------------------- |
| `just setup`              | Recreate `.venv/`, install dependencies and pre-commit                                    |
| `just format`             | Run all pre-commit hooks (ruff, mdformat, codespell, ...)                                 |
| `just test`               | Run pytest with coverage                                                                  |
| `just test-fast`          | Run pytest excluding `slow` and `e2e` tests                                               |
| `just type`               | Run pyright (strict on `src/`, standard elsewhere)                                        |
| `just run`                | Run `format`, `test`, and `type` (gate before commit)                                     |
| `just clean`              | Remove build, coverage, and cache artifacts                                               |
| `just pve-base`           | Build the disposable Proxmox VE base image inside `compose.e2e.yaml`                      |
| `just e2e-up`             | Start `compose.e2e.yaml`, boot disposable PVE, deploy `t-gate`/`t-smb`, and onboard       |
| `just e2e-test`           | Execute all 10 Proxmox `@pytest.mark.e2e` scenarios inside the `e2e` container            |
| `just e2e-down`           | Collect E2E logs, stop the disposable PVE VM, and tear down `compose.e2e.yaml`            |
| `./install.sh`            | Stage-based idempotent `ml-gate` host installer (`bootstrap` / `nas` / `monitoring`...)   |
| `just gate-bootstrap`     | Run `./install.sh bootstrap` (preflight, apt packages, `uv` venv, SSH keys, env)          |
| `just gate-nas`           | Mount `/nas-admin` and verify `no_root_squash` (`./install.sh nas`)                       |
| `just gate-backup-init`   | Verify SFTP access and initialize local & remote `restic` repos                           |
| `just gate-monitoring`    | Configure and restart Prometheus, Node Exporter, and Alertmanager                         |
| `just gate-check`         | Validate config, Tailscale OAuth, NAS mount, `restic` backup, and Discord readiness       |
| `just gate-enable`        | Enable and start `ml-gate.service` once Discord is configured                             |
| `just gate-discord ...`   | Show or hot-switch active Discord profile (`dev` / `prod` / `status`)                     |
| `just pve-iso`            | Build unattended Proxmox VE installer ISO via `provision/pve_iso/build_iso.sh`            |
| `just ctl ...`            | Run `mlgatectl` with `/etc/ml-gate/env` loaded under `sudo`                               |
| `just ts-up` / `ts-down`  | Start/stop Docker Tailscale + local WireGuard L3 gateway (`compose.tailscale-proxy.yaml`) |
| `just ts-wg-up` / `down`  | Toggle host WireGuard tunnel via `wg-quick` (Linux / macOS CLI)                           |
| `uv run mlgatectl --help` | Control-plane CLI (`check-config`, user/key/VM/config/node ops, `tick`, `backup`)         |
| `uv run ml-gate --help`   | Control-plane daemon (HTTP install server, periodic scheduler, and Discord bot)           |

For Proxmox E2E automation, use the `justfile` recipes (`just pve-base`, `just e2e-up`, `just e2e-test`, `just e2e-down`), which automatically delegate into [`compose.e2e.yaml`](compose.e2e.yaml) when run on a host with `just` (see [`specs/07_test_environment.md`](specs/07_test_environment.md)). When `just` is not installed on the host, invoke them inside the container (for example, `docker compose -f compose.e2e.yaml run --rm -T e2e just pve-base`, or `docker compose -f compose.e2e.yaml up -d --build e2e` followed by `docker compose -f compose.e2e.yaml exec -T e2e just e2e-up`, `just e2e-test`, and `just e2e-down`, then `docker compose -f compose.e2e.yaml down`).

## User & Operator Guides

- **End-user guide**: [`docs/user-guide.md`](docs/user-guide.md) (SSH key setup, `/register` and Tailnet switching, optional client-side Docker Tailscale + local WireGuard L3 gateway [`compose.tailscale-proxy.yaml`](compose.tailscale-proxy.yaml) for direct `192.168.201.x` access to ping/SSH/VSCode/browser/RDP/Sunshine without switching the host Tailnet, `/request`, storage lifetimes, VM lifecycle, and troubleshooting), the minimal `#ml-readme` auto-synced message in [`docs/discord-readme.md`](docs/discord-readme.md), and the 1-screen Discord pinned summary in [`specs/12_user_guide.md`](specs/12_user_guide.md).
- **Operator setup**: [`docs/operator-setup.md`](docs/operator-setup.md) (`install.sh`, `provision/smb_container/`, `just gate-*` / `just ctl`) and [`docs/os-install.md`](docs/os-install.md) (shared-USB unattended Proxmox VE installation).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for project layout, architectural rules, testing strategy, and Git workflow.

## License

MIT. See [LICENSE](LICENSE).
