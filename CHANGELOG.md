# Changelog

All notable changes to `ml-infra` are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0.0, a minor release (`0.x.0`) may include breaking changes.

## [Unreleased](https://github.com/MLShukai/ml-infra/commits/main)

### Added

- Configuration and environment isolation (`src/mlgate_adapters/config.py`, `config/dev.toml`, `config/test.toml`, `config/prod.toml`, `.env.example`, `compose.dev.yaml`, `.devcontainer/`) with `MLGATES_*` overrides and TOML secret rejection.
- Machine-side standard-library agent (`agent/`): `mlgate` CLI and `mlgate-keys` (`AuthorizedKeysCommand`) with `flock`-serialized atomic `state.json` persistence, cgroup/Docker `mlgate.keep` attribution, NVIDIA/AMD GPU Prometheus textfile metrics, Remote Desktop (`grdctl`/Sunshine/nftables) lifecycle, and idempotent apt package management (`pkg-check`, `pkg-check-remove`, `pkg-apply`).
- Pure domain core (`src/mlgate_core/`): domain models, input/selector/scope validation, `Protocol` ports, pure `render(...) -> DiscordMessage` views, and use cases for users, SSH keys, occupancy, status, packages, config, machine lifecycle, and periodic tasks (`1m`/`5m`/`1h`/`7d`).
- Infrastructure adapters (`src/mlgate_adapters/`): SQLite WAL registry with migrations and snapshot backup, `asyncssh` machine agent and `PyinfraProvisionRunner`, `OpenSshKeyInspector`, Tailscale OAuth2 client, Prometheus HTTP client & `file_sd_configs`/alert rule management, `MemoryNotifier`/`ConsoleNotifier`/`DiscordNotifier`, git config/alert parser (`YamlConfigParser`), `LocalGitSource`, `LocalNasManager`, `ResticBackupRunner`, and `GitSelfUpdater`.
- Entrypoints (`src/mlgate_adapters/cli/`, `src/mlgate_adapters/daemon.py`, `src/mlgate_adapters/discord/`): full `mlgatectl` CLI with `--as`/`--admin`/`--no-role` simulation (rejected in `prod`), `ml-gates` daemon scheduler, and Discord Bot with slash commands, modals, persistent approval/revocation views, and interactive status board.
- Provisioning and E2E environment (`provision/`, `e2e/`, `compose.e2e.yaml`, `justfile`, `tests/e2e/test_scenarios.py`): `inventory_probe.py`, `pyinfra` deploy modules (`base`, `storage`, `gpu_nvidia`, `gpu_amd`, `docker`, `mlgate`, `nas`, `monitoring`, `tailscale`, `remote_desktop`), systemd/sshd/sudoers/Prometheus/Alertmanager templates, Proxmox OpenTofu definitions (including virtual `scsi1` secondary disk on `t-ml-2`), fake `nvidia-smi`/`rocm-smi`, and `@pytest.mark.e2e` scenarios 1–16.
- Optional per-machine `storage` support (`home` secondary SSD and named `volumes` exposed as `~/<name>` symlinks): `StorageConfigDef`/`StorageHomeDef`/`StorageVolumeDef` domain models and validators (`src/mlgate_core/`), `YamlConfigParser` (`machines.yaml`), safe idempotent `provision/deploys/storage.py` (OS backing-device refusal, `blkid` guard, UUID `/etc/fstab` entries, `/home` staging migration preserving `admin_user` SSH keys, `/etc/mlgate/storage.json`), and `agent/` symlink/cleanup lifecycle (`account-create`, `wipe`, `account-purge`).
- Operator setup documentation (`docs/operator-setup.md`), updated `README.md`, and declarative `machines.yaml`, `packages/base.yaml`, and `alerts/mlgate.rules.yml`.

### Changed

- Set production defaults in `config/prod.toml` (`paths.nas_export = "192.168.200.11:/volume1/public"`, `ssh.backup_sftp_key_path = "/etc/ml-gates/ssh/backup_sftp_ed25519"`, and `backup.remote_repo = "sftp:geson@100.108.249.10:/Volumes/Data/mlgate-backup"`).
- Hardened `ResticBackupRunner` (`src/mlgate_adapters/git/backup.py`) to pass non-interactive SSH `sftp.args` (`BatchMode=yes`, `StrictHostKeyChecking=accept-new`, and quoted `-i <key> -o IdentitiesOnly=yes` when `backup_sftp_key_path` is set) to both `restic backup` and `restic forget` for `sftp:` targets while omitting `sftp.args` for local targets.
- Expanded `docs/operator-setup.md` with UI-level Discord server/bot/permission/Webhook setup, Tailscale `tailnet` lookup, UGREEN NAS NFS 2-rule configuration, dedicated SFTP `restic` repository initialization, and Prometheus `--web.enable-lifecycle` instructions.
- Added `"provision"` to `[tool.hatch.build.targets.wheel].packages` and registered `ml-gates` alongside `mlgatectl` in `[project.scripts]` in `pyproject.toml` so CLI and daemon entrypoints resolve `provision.deploys` without `PYTHONPATH`.
- Strengthened `tests/test_layers.py` to enforce top-level imports across `src/` and `agent/` and forbid `yaml`, `pydantic`, and `pydantic_settings` in `src/mlgate_core/`.
- Containerized Proxmox VE E2E execution (`e2e/Dockerfile`, `compose.e2e.yaml`, `e2e/pve-base.sh`, `e2e/e2e-up.sh`, `e2e/e2e-down.sh`, `e2e/provision-cluster.sh`) and unified E2E orchestration (`pve-base`, `e2e-up`, `e2e-test`, `e2e-down`) into `justfile` (delegating to `compose.e2e.yaml`), removing `Makefile`.
- Extended `DiskUsageHigh` in `alerts/mlgate.rules.yml` from `mountpoint=~"/|/home"` to `mountpoint=~"/|/home|/mnt/.*"` to cover per-machine secondary volumes.
