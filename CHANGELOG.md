# Changelog

All notable changes to `ml-infra` are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0.0, a minor release (`0.x.0`) may include breaking changes.

## [Unreleased](https://github.com/MLShukai/ml-infra/commits/main)

### Added

- **Pure domain core (`src/mlgate_core/`) for Proxmox VE on-demand GPU VMs**:
  - Declarative `machines.yaml` parser (`parse_machines_data` for `gpu_types`, `nodes` with `extra_pools` / `allow_flavors` / `pci_devices`, and `flavors`).
  - Best-Fit GPU slice scheduler (`select_gpu_slice`, `select_best_fit_node`), immutable VM IP pool (`192.168.201.1`–`192.168.203.254`) and VMID (`100`–`8999`) allocators, and strict FIFO `create_queued` / `start_queued` queue planner with simulated state & per-`(node, gpu_type)` conflict blocking (`compute_blocked_gpu_pairs`, `plan_queue_dispatch`).
  - Full use cases for users (`register`, `delete_user`, `restore_user`, `process_due_deletions`), SSH keys (`add_keys`, `remove_key`, `list_keys`), VM lifecycle (`request_vm`, `shutdown_vm`, `start_vm`, `extend_vm`, `clone_vm`, `destroy_vm`, `desktop_control`, `dispatch_queue`), unattended Proxmox install (`handle_pve_install`, `handle_pve_firstboot`, `unlock_node_install`), node lifecycle (`sync_machines_from_yaml`, `onboard_node`, `retire_node`, `maintenance_control`), `/status` board & detail views, runtime config management, and `1m`/`5m`/`1h` periodic tasks.
- **Unattended Proxmox VE HTTP installer & ISO kit**:
  - `provision/pve_iso/build_iso.sh` (`proxmox-auto-install-assistant --fetch-from http`) and `just pve-iso` recipe building a single shared unattended installer ISO without baked-in secrets or host specifics.
  - Stdlib `asyncio` HTTP/1.1 server (`src/mlgate_adapters/http_install/server.py`) serving `POST /pve-install` (`200` dynamic `answer.toml` + atomic `install_locked=1`, `403` re-install lock, `404` unknown MAC notification to `#ml-admin`), `POST /pve-firstboot`, and `GET /healthz`, protected by `1 MiB` body cap and `10s` read timeout.
- **Proxmox VE REST API v2 hypervisor & node onboarding (`src/mlgate_adapters/proxmox/`, `provision/node_onboard/`)**:
  - `HttpxProxmoxHypervisor` with UPID task polling, per-node API token store (`/etc/ml-gate/pve-tokens.json`, mode `0600`), Linked Clone from templates (`9001`/`9011` default, `9002`/`9012` desktop), `scsi0` resize, `scsi0`-only Full Clone (provisioning fresh empty thin `fast`/`hdd` disks), Proxmox host-side VM Firewall rules, and QEMU Guest Agent `guest/ping` + `guest/exec` (`mlgate-guest-init`, `mlgate-desktop-init`, `mlgate-gpu-power-limit`).
  - Declarative GPU power limit management in `machines.yaml` (opt-in via `nodes.*.power_limit_watts` for PSU-constrained servers and optional `gpu_types.*.power_limit_watts` defaults), applied automatically at VM startup and reboot (`mlgate-gpu-power-limit.service`, `nvidia-persistenced`), enforced every minute from `ml-gate` via QGA with automatic reset, fail-closed tamper/failure alerts to `#ml-alerts` and owner DMs, and Prometheus metrics (`mlgate_gpu_power_limit_watts`, `mlgate_gpu_power_limit_target_watts`, `GpuPowerLimitExceeded` alert rule).
  - `ProxmoxNodeProvisioner` handling API token issuance, OS-device-guarded `fast` (ZFS) and `hdd` (LVM-thin) storage pools, IOMMU/VFIO configuration (excluding ASPEED BMC VGA), PCI/IOMMU group isolation validation, Proxmox Firewall + `node_exporter`, Debian 13 template building, and smoke testing.
- **Dedicated Samba gateway (`ml-smb`, `provision/smb_container/`, `src/mlgate_adapters/smb/`)**:
  - Standard Debian Samba + OpenSSH Docker container (`compose.smb.yaml`, macvlan `.200.3`) with persistent Samba state and `AsyncSshSmbGateway` managing per-user UID-aligned accounts, `/srv/ml/users/<username>` (`0700`), and Sticky-Bit-protected `/srv/ml/datasets` (`1777`), mounted directly inside `default`/`desktop` VMs at `~/nas` and `~/datasets` alongside `~/fast` and `~/hdd`.
  - Self-contained `ml-smb-updater` sidecar (`Dockerfile.updater`, `updater.py`, included in `compose.smb.yaml`) polling `main`, verifying GitHub CI check runs, rebuilding only `ml-smb` when `provision/smb_container/` changes while preserving container project/mounts/keys, and rolling back to the previous image if the healthcheck fails.
- **Updated adapters, CLI (`mlgatectl`), Discord bot, daemon (`ml-gate`), and monitoring**:
  - `HttpxTailscaleClient` (OAuth2 + invites + ETag `If-Match` ACL updates with `412` retry and pending-deletion admin exclusion), `HttpxMetricsClient` (separated `pve_node` and `ml_vm` `file_sd_configs`, `down_since_seconds`, `mlgate_node_storage_*` textfile metrics), and `alerts/mlgate.rules.yml` (`NodeDown`, `NodeStorageHigh`, `GpuTemperatureHigh`, `BackupStale`).
  - `mlgatectl` CLI (`register`, `key`, `request`, `shutdown`, `start`, `extend`, `clone`, `destroy`, `desktop`, `status`, `delete`, `restore`, `maintenance`, `config`, `node sync|onboard|unlock-install|retire`, `tick`, `backup`, `check-config`, `check-tailscale`), Discord slash commands & persistent `#ml-status` board, and `ml-gate` daemon sharing `RuntimeContainer.mutation_lock`.
  - Per-VM thin-provisioned disk usage reporting via Proxmox VE storage content API (`get_node_vm_disks`) shown in `/status mine` (per-VM breakdown and user total) and admin-only `/status users` / `mlgatectl status users` (all-user VM count & disk usage list, cluster totals, and node storage pools), plus explicit `pvesm set local-zfs --sparse 1` enforcement during node onboarding.
  - One-command Discord profile switching (`just gate-discord dev|prod|status` / `./install.sh discord`) overlaying `/etc/ml-gate/discord.{dev,prod}.env` via `/etc/ml-gate/discord.env`, clearing `status_messages` cache, updating Alertmanager webhook routing, and restarting `ml-gate.service`.
  - `#ml-admin` git `main` tracking notifications (`render_git_sync_admin`) showing `old_sha -> new_sha`, commit subject, actual diff summary (`machines.yaml`, `alerts/`, `#ml-readme`), and CI status without spurious alert-rule re-syncs, plus one-shot `ml-gate` startup notifications (`render_admin_startup`) on Discord ready.
- **Disposable Proxmox VE E2E suite & documentation**:
  - Updated `e2e/`, `compose.e2e.yaml`, and `tests/e2e/test_scenarios.py` for `t-gate`, `t-smb`, and single-node Proxmox VE (`local-zfs` + `fast` + `hdd`) covering 10 E2E scenarios (`specs/07_test_environment.md`).
  - Rewrote `README.md`, `docs/operator-setup.md`, and `docs/os-install.md` for the v2 Proxmox VE architecture.
  - Added end-user workflow guide [`docs/user-guide.md`](docs/user-guide.md), minimal `#ml-readme` summary [`docs/discord-readme.md`](docs/discord-readme.md) (linking to the GitHub guide), synced [`specs/12_user_guide.md`](specs/12_user_guide.md), and added git-tracked `#ml-readme` channel auto-sync (`MLGATE_DISCORD__CHANNEL_README`, `render_readme_pages`, `sync_readme_channel` on the 5-minute tick).
  - Added client-side Docker Tailscale + local WireGuard L3 gateway [`compose.tailscale-proxy.yaml`](compose.tailscale-proxy.yaml) and [`provision/tailscale_proxy/`](provision/tailscale_proxy/) (`ts-proxy` TUN mode with `--accept-routes`, kernel WireGuard / `wireguard-go` fallback on `127.0.0.1:51820/udp`, NAT forwarding for `192.168.200.0/22`, and `proxy_ctl.py` exporting `artifacts/ml-infra-wg.conf`), `just ts-up` / `ts-wg-up` / `ts-wg-down` / `ts-logs` / `ts-status` / `ts-down` recipes (with Git Bash configured as `windows-shell`), macOS/Windows/Linux install & usage guides in [`docs/user-guide.md`](docs/user-guide.md) / [`docs/discord-readme.md`](docs/discord-readme.md), and tests in `tests/test_tailscale_proxy_compose.py` and `tests/provision/test_tailscale_proxy_ctl.py`.

### Changed

- Removed the `raw` VM image (VMID `9000`) so all tenant VMs run on `default` or `desktop` templates with GPU drivers, power-limit enforcement, and metrics tooling preinstalled (breaking change in 0.x; no compatibility shim retained).
- **Switched VM base image from Ubuntu 24.04 LTS (`noble`) to Debian 13 (`trixie`) (`provision/node_onboard/`, `e2e/`)**:
  - Updated template base image to official Debian 13 Generic Cloud Image (`debian-13-generic-amd64.qcow2`), renamed Proxmox VM templates from `tpl-ubuntu-*` to `tpl-debian-*` (and E2E infra template `9900` to `e2e-infra-debian-13`), and expanded root partitions via `virt-resize --expand /dev/sda1` before `virt-customize`.
  - Updated template provisioning packages to Debian 13 equivalents: Docker CE `trixie` repository, NVIDIA official `debian13` CUDA repository (`cuda-keyring` + `nvidia-open` + `linux-headers-amd64` + `dkms autoinstall`), AMD standard kernel `amdgpu` + `firmware-amd-graphics` + `rocm-smi` / `amd-smi`, and `desktop` `firefox-esr` + latest Debian Trixie Sunshine `.deb`.
  - Renamed `provision.node_onboard.render_cloud_init_disable_ubuntu_user` to `render_cloud_init_disable_default_user` (no compatibility shim in 0.x).
- Unified all naming on singular `ml-gate` (`ml-gate`, `ml-gate.service`, `ML_GATE_ENV`, `MLGATE_*`, `/etc/ml-gate/`, `/var/lib/ml-gate/`, `/opt/ml-gate/`, `just gate-*`, `just pve-iso`, `just ctl`).
- Updated `config/dev.toml`, `config/test.toml`, `config/prod.toml`, `.env.example`, and `AppSettings` (`src/mlgate_adapters/config.py`) for Proxmox VE, `http_install`, `smb`, and `network` settings (`PVE_ADMIN_PASSWORD` env secret).
- Replaced `machines.yaml` with the v2 schema (`gpu_types`, `nodes`, `flavors`) and `SqliteRegistry` with the fresh v2 schema (`SCHEMA_VERSION = 1`).
- Updated `install.sh` and `provision/templates/` (`prometheus.yml.j2`, `alertmanager.yml.j2`) for `/etc/ml-gate/`, `PROMETHEUS_TSDB_PATH` support, `pve_node`/`ml_vm` targets, and `NodeDown` Alertmanager routing.
- Strengthened `tests/test_layers.py` and `.agents/hooks/posttooluse-boundary-guard.py` to keep `src/mlgate_core/` stdlib-only (forbidding `pydantic`, `pydantic_settings`, and `yaml`).

### Fixed

- **Fixed `GitSelfUpdater` skipping updates after `LocalGitSource` fast-forward and losing pre-restart notifications (`src/mlgate_adapters/git/updater.py`, `src/mlgate_core/usecases/periodic.py`)**:
  - Track the boot-time commit SHA in `GitSelfUpdater` so `LocalGitSource`'s `git pull --ff-only` no longer masks pending self-updates as `old_sha == commit_sha`.
  - Persist `last_updated_commit` and send the `#ml-admin` update notification before `systemctl restart ml-gate.service`, while deduplicating notifications via `UpdateResult.notified`.
- **Silenced `asyncssh` DSA `CryptographyDeprecationWarning` log noise (`pyproject.toml`, `uv.lock`)**:
  - Upgraded `asyncssh` from `2.24.2` to `2.25.0` (which guards `cryptography` DSA imports against emitting deprecation warnings under `cryptography>=51.0` and also pulls in upstream security fixes).
  - Note: `asyncssh` `2.25.0` disables SHA-1 RSA (`ssh-rsa`) and `ssh-dss` certificates by default; modern OpenSSH hosts (Debian 12 / Ubuntu 24.04 / Proxmox VE 8–9) using Ed25519 / RSA-SHA2 / ECDSA are unaffected.
- **Tailscale `invite_user` member lookup and manual-invite fallback (`src/mlgate_adapters/tailscale/client.py`, `src/mlgate_core/`)**:
  - Check existing tailnet members via `GET /api/v2/tailnet/{tailnet}/users` before calling `POST /user-invites`, returning `accepted=True` for already-joined members without failing `/register`.
  - Fall back gracefully (`manual_invite_required=True`) when `POST /user-invites` returns `403`/`404` under OAuth client credentials, completing `/register` and notifying `#ml-admin` to send an external invite via **Users → Invite external users**.
- **Hardened `ml-smb` SSH daemon against UGREEN UGOS host kill sweeps (`provision/smb_container/`)**:
  - Copied `/usr/sbin/sshd` to `/usr/local/sbin/ml-smb-ctl` (with `PidFile /run/ml-smb-ctl.pid`) so host-side `pkill`/`killall sshd` routines on UGOS Pro no longer terminate the containerized SSH daemon.
  - Supervised `ml-smb-ctl -D -e` inside `entrypoint.sh` with automatic restart (logging to `docker logs` without interrupting `smbd`), extended the `compose.smb.yaml` healthcheck to verify `ml-smb-ctl` alongside `smbd`, and persisted container-generated SSH host keys under `/var/lib/ml-smb/ssh_host_keys`.

### Removed

- Removed all v1 bare-metal shared-OS components cleanly with zero compatibility shims: `agent/`, `tests/agent/`, `packages/` (`packages/base.yaml`), `provision/ventoy/`, `provision/deploys/`, `provision/inventory_probe.py`, legacy `provision/templates/*` (`50-mlgate.conf`, `audit-docker.rules`, `mlgate-boot.service`, `mlgate-nftables.conf`, `ml-gates.service`, `mlgate-tick.*`, `nas.*`, `nvidia-mlgate.conf`, `sudoers-*`), legacy occupancy/package usecases, and all `ml-gates` / `ML_GATES_ENV` / `MLGATES_*` references.
