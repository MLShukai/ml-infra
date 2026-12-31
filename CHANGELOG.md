# Changelog

All notable changes to `ml-infra` are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0.0, a minor release (`0.x.0`) may include breaking changes.

## [Unreleased](https://github.com/MLShukai/ml-infra/commits/main)

### Added

- **Pure domain core (`src/mlgate_core/`) for Proxmox VE on-demand GPU VMs**:
  - Declarative `machines.yaml` parser (`parse_machines_data` for `gpu_types`, `nodes` with `extra_pools` / `allow_flavors` / `pci_devices`, and `flavors`).
  - Best-Fit GPU slice scheduler (`select_gpu_slice`, `select_best_fit_node`), immutable VM IP pool (`192.168.201.1`–`192.168.203.254`) and VMID (`100`–`8999`) allocators, and strict FIFO `create_queued` / `start_queued` queue planner with simulated state & per-`(node, gpu_type)` conflict blocking (`compute_blocked_gpu_pairs`, `plan_queue_dispatch`).
  - Full use cases for users (`register`, `delete_user`, `restore_user`, `process_due_deletions`), SSH keys (`add_keys`, `remove_key`, `list_keys`), VM lifecycle (`request_vm`, `shutdown_vm`, `start_vm`, `extend_vm`, `clone_vm`, `rename_vm`, `destroy_vm`, `desktop_control`, `dispatch_queue`), unattended Proxmox install (`handle_pve_install`, `handle_pve_firstboot`, `unlock_node_install`), node lifecycle (`sync_machines_from_yaml`, `onboard_node`, `retire_node`, `maintenance_control`), `/status` board & detail views, runtime config management, and `1m`/`5m`/`1h` periodic tasks.
  - Added VM renaming (`rename_vm`, Discord `/rename <vm> <new_name>`, CLI `mlgatectl rename <vm> <new_name>`, `HttpxProxmoxHypervisor.rename_vm`, `SqliteRegistry.update_vm(..., name=...)`): allows VM owners to rename any live VM (`create_queued`, `running`, `stopped`, `start_queued`) with `<username>-<slug>` normalization, Proxmox config synchronization (with rollback on registry error), Prometheus `ml_vm` target sync for running VMs, and `vm_renamed` audit events.
  - Added in-place VM cold restart (`restart_vm`, `RestartVmResult`, Discord `/restart <vm>`, CLI `mlgatectl restart <vm>`, `render_restart_vm_reply`, `render_activity_vm_restarted`, `render_admin_vm_restarted_by_admin`): cold-restarts a `running` VM via Proxmox (`shutdown_vm` → `start_vm` → `configure_guest` / `setup_desktop`) while preserving its node, flavor, assigned GPUs, IP, and lease `expires_at` without yielding to queued requests, with automatic rollback to `stopped` + ACL/metrics resync on post-shutdown start failure, admin proxy support with `#admin` audit logs (without exposing owner desktop passwords), and `vm_restarted` events.
  - Added automatic VM recovery after physical node power loss/reboot (`Hypervisor.get_node_uptime`, `HttpxProxmoxHypervisor.get_node_uptime`, `Periodic1mResult.node_reboot_restarted`, `render_node_reboot_restarted_dm`, `render_activity_vm_auto_restarted`, `render_admin_vm_auto_restart_failed`): when `run_1m_tasks` sees a `running` VM reported as `stopped` on Proxmox, it lazily queries node uptime (`GET /nodes/{node}/status`) once per node and restarts VMs whose latest start/restart predates the node's boot time (with 5s clock tolerance) through the normal `start_vm` → `configure_guest` → `setup_desktop(reset_password=False)` flow while preserving lease `expires_at`, GPUs, and IP. Distinguishes host reboots from guest `sudo poweroff` (including after recovery or manual `/restart`), skips expired VMs, defers recovery while a node is in maintenance mode, retries transient post-outage failures with deduplicated `#alerts` notifications, and notifies owners via DM and `#activity`.
  - Added admin-only physical Proxmox VE node reboot command (`Hypervisor.reboot_node`, `HttpxProxmoxHypervisor.reboot_node`, `reboot_node`, `RebootNodeResult`, `REBOOTABLE_NODE_STATES`, Discord `/reboot <node>` with 60s `ConfirmView` and admin-only autocomplete, CLI `mlgatectl node reboot <node> [-y|--yes]`, `render_reboot_node_reply`, `render_activity_node_reboot`, `render_admin_node_reboot`, `render_node_rebooting_dm`): allows `ml-admin` operators to reboot `active` or `retiring` Proxmox hosts via `POST /nodes/{node}/status` (`command=reboot`), preserves running VM state in SQLite for automatic post-reboot recovery, notifies affected running-VM owners via DM, posts to `#activity` and `#admin`, and records `node_reboot_requested` audit events.
- **Unattended Proxmox VE HTTP installer & ISO kit**:
  - `provision/pve_iso/build_iso.sh` (`proxmox-auto-install-assistant --fetch-from http`) and `just pve-iso` recipe building a single shared unattended installer ISO without baked-in secrets or host specifics.
  - Shared SystemRescue SSH inspection/wipe ISO kit (`provision/rescue_iso/build_rescue_iso.sh`, `just rescue-iso`) and dynamic `ml-gate` HTTP endpoints (`GET /pve-ssh-keys`, `GET /pve-rescue-init`, `POST /pve-rescue-report`): boots without baked-in keys, fetches deduplicated admin SSH keys (`onboard_ssh_public_key` + active SQLite `ml-admin` keys + optional `ssh.admin_authorized_keys_path` file), enables `sshd`, and posts ready-to-use `ssh root@<ip>`, NIC MACs, `/dev/disk/by-id/...` paths with FS/partition status, and GPU PCI/IOMMU details to `#ml-admin`. Also injects the same admin SSH public keys into `answer.toml` `root-ssh-keys` during `POST /pve-install`.
  - Safe post-install extra-pool disk initialization CLI (`mlgatectl node wipe-extra <node> <pool> --yes`, `wipe_node_extra_pool`, `check_wipeable_extra_disk`, `wipe_extra_pool_disk`): wipes unmounted stale filesystem/partition signatures on `fast`/`hdd` disks over SSH while strictly rejecting `active`/`retiring`/`retired` nodes, nodes with live VMs, `pvesm`-registered pools, `install_disk`, imported ZFS pools (including `rpool`), and active mounts.
  - Stdlib `asyncio` HTTP/1.1 server (`src/mlgate_adapters/http_install/server.py`) serving `POST /pve-install` (`200` dynamic `answer.toml` + atomic `install_locked=1`, `403` re-install lock, `404` unknown MAC notification to `#ml-admin`), `POST /pve-firstboot`, and `GET /healthz`, protected by `1 MiB` body cap and `10s` read timeout.
- **Proxmox VE REST API v2 hypervisor & node onboarding (`src/mlgate_adapters/proxmox/`, `provision/node_onboard/`)**:
  - `HttpxProxmoxHypervisor` with UPID task polling, per-node API token store (`/etc/ml-gate/pve-tokens.json`, mode `0600`), Linked Clone from templates (`9001`/`9011` default, `9002`/`9012` desktop), `scsi0` resize, `scsi0`-only Full Clone (provisioning fresh empty thin `fast`/`hdd` disks), Proxmox host-side VM Firewall rules, and QEMU Guest Agent `guest/ping` + `guest/exec` (`mlgate-guest-init`, `mlgate-desktop-init`, `mlgate-gpu-power-limit`).
  - Automatic plain-text VM quick guide (`~/README.txt`, mode `0644`) generated atomically by `mlgate-guest-init` on every VM boot, summarizing home-directory mount status and data lifecycles (`~`, `~/fast`, `~/hdd`, `~/nas`, `~/datasets`), basic VM notes (`default`/`desktop`, GPU power limits), and pointers to `#ml-readme` and `docs/user-guide.md`.
  - Declarative GPU power limit management in `machines.yaml` (opt-in via `nodes.*.power_limit_watts` for PSU-constrained servers and optional `gpu_types.*.power_limit_watts` defaults), applied automatically at VM startup and reboot (`mlgate-gpu-power-limit.service`, `nvidia-persistenced`), enforced every minute from `ml-gate` via QGA with automatic reset, fail-closed tamper/failure alerts to `#ml-alerts` and owner DMs, and Prometheus metrics (`mlgate_gpu_power_limit_watts`, `mlgate_gpu_power_limit_target_watts`, `GpuPowerLimitExceeded` alert rule).
  - `ProxmoxNodeProvisioner` handling API token issuance, OS-device-guarded `fast` (ZFS) and `hdd` (LVM-thin) storage pools, IOMMU/VFIO configuration (excluding ASPEED BMC VGA), PCI/IOMMU group isolation validation, Proxmox Firewall + `node_exporter`, Debian 13 template building, and smoke testing.
  - Scheduled zero-downtime Debian 13 VM template rebuilds (`templates.rebuild_interval` default `7d`, `config/prod.toml` `[templates]` `auto_rebuild_enabled = true` / `rebuild_hour_utc = 19` = JST 04:00): verifies/refreshes latest Debian 13 Cloud Image via `SHA512SUMS`, runs `apt-get dist-upgrade` + `autoremove --purge` inside `virt-customize`, rotates templates across unused reserved VMIDs (`9000`–`9099`) outside `mutation_lock`, atomically swaps active VMIDs & `nodes.templates_rev`, garbage-collects unreferenced old templates via `zfs list -H -o origin`, and exposes `mlgatectl node rebuild-templates [<node> | --all]` and `mlgatectl tick templates [--force]`.
  - Declarative Proxmox VE host-side `Zagitta/gpu-unlock` provisioning (`gpu_types.<type>.gpu_unlock: true` in `machines.yaml`, enabled by default for RTX 3000 / 4000 series: `rtx-3070`, `rtx-4060`, `rtx-4090`) via `provision/node_onboard/gpu_unlock.py` and `vfio.py`: detects Ampere/Ada PCI addresses from `lspci -Dnn`, builds and installs pinned `gpu-unlock` Debian packages without `sudo`, sets `gpu_unlock.targets=<pci-addrs>` and `softdep vfio-pci pre: gpu_unlock` within the single VFIO reboot cycle, and verifies `/sys/module/gpu_unlock` after recovery.
  - Per-node desktop display GPU designation (`nodes.<node>.desktop_display_pci` in `machines.yaml`) supporting both auxiliary CPU iGPUs (e.g. Ryzen 7 8700G Radeon 780M alongside RTX 5070 Ti: attached only on `image: desktop`, leaving `default` compute-only and enforcing single-`desktop`-VM exclusivity per auxiliary iGPU) and multi-GPU display pinning (e.g. dual RTX 4060 pinning desktop output to the PCIe x4 slot while keeping the PCIe x8 GPU at `hostpci0` / `cuda:0`). Guest desktop setup configures targeted EDID virtual display, Mutter udev rules (`mutter-device-preferred-primary` / `mutter-device-ignore`), `nvidia-drm modeset=0` + Mesa GLX/EGL + Sunshine VAAPI for non-NVIDIA display GPUs, and AMD iGPU reset mitigations (host `d3cold_allowed=0` udev rule, APU same-slot non-GPU exclusion, and guest `mlgate-amdgpu-unbind.service`).
- **Dedicated Samba gateway (`ml-smb`, `provision/smb_container/`, `src/mlgate_adapters/smb/`)**:
  - Standard Debian Samba + OpenSSH Docker container (`compose.smb.yaml`, macvlan `.200.3`) with persistent Samba state and `AsyncSshSmbGateway` managing per-user UID-aligned accounts, `/srv/ml/users/<username>` (`0700`), and Sticky-Bit-protected `/srv/ml/datasets` (`1777`), mounted directly inside `default`/`desktop` VMs at `~/nas` and `~/datasets` alongside `~/fast` and `~/hdd`.
  - Self-contained `ml-smb-updater` sidecar (`Dockerfile.updater`, `updater.py`, included in `compose.smb.yaml`) polling `main`, verifying GitHub CI check runs, rebuilding only `ml-smb` when `provision/smb_container/` changes while preserving container project/mounts/keys, and rolling back to the previous image if the healthcheck fails.
- **Updated adapters, CLI (`mlgatectl`), Discord bot, daemon (`ml-gate`), and monitoring**:
  - `HttpxTailscaleClient` (OAuth2 + invites + ETag `If-Match` ACL updates with `412` retry and pending-deletion admin exclusion), `HttpxMetricsClient` (separated `pve_node` and `ml_vm` `file_sd_configs`, `down_since_seconds`, `mlgate_node_storage_*` textfile metrics), and `alerts/mlgate.rules.yml` (`NodeDown`, `NodeStorageHigh`, `GpuTemperatureHigh`, `BackupStale`).
  - `mlgatectl` CLI (`register`, `key`, `request`, `shutdown`, `start`, `extend`, `clone`, `destroy`, `desktop`, `status`, `delete`, `restore`, `maintenance`, `config`, `node sync|onboard|unlock-install|retire`, `tick`, `backup`, `check-config`, `check-tailscale`), Discord slash commands & persistent `#ml-status` board, and `ml-gate` daemon sharing `RuntimeContainer.mutation_lock`.
  - Per-VM thin-provisioned disk usage reporting via Proxmox VE storage content API (`get_node_vm_disks`) shown in `/status mine` (per-VM breakdown and user total) and admin-only `/status users` / `mlgatectl status users` (all-user VM count & disk usage list, cluster totals, and node storage pools), plus explicit `pvesm set local-zfs --sparse 1` enforcement during node onboarding.
  - Total flavor VRAM display (`flavor_total_vram_gb`) next to flavor names across `/status` and `#status` available flavors and `/status <node>` allowed flavors.
  - All-user read-only cluster settings view via `/status config`, CLI `mlgatectl status config`, and a persistent `[現在の設定]` (`board:config`) button on `#status` (showing effective global settings such as `vm.max_per_user`, request duration limits, and scoped flavor/node overrides without requiring Prometheus), and replaced hardcoded VM limit `5` references in `docs/user-guide.md`, `docs/discord-readme.md`, and `specs/12_user_guide.md` with pointers to `/status config`.
  - One-command Discord profile switching (`just gate-discord dev|prod|status` / `./install.sh discord`) overlaying `/etc/ml-gate/discord.{dev,prod}.env` via `/etc/ml-gate/discord.env`, clearing `status_messages` cache, updating Alertmanager webhook routing, and restarting `ml-gate.service`.
  - `#ml-admin` git `main` tracking notifications (`render_git_sync_admin`) showing `old_sha -> new_sha`, commit subject, actual diff summary (`machines.yaml`, `alerts/`, `#ml-readme`), and CI status without spurious alert-rule re-syncs, plus one-shot `ml-gate` startup notifications (`render_admin_startup`) on Discord ready.
  - `#ml-alerts` error capture notifications for non-admin Discord commands and UI interactions (`render_user_command_error_alert`, `notify_user_command_error`): posts command name, caller, redacted safe arguments, error type, and error details (distinguishing `🚨` system/external errors from `⚠️` domain errors with `suppress_mentions=True`) whenever a non-`ml-admin` user's command fails, ensuring ephemeral errors are visible to operators without affecting user replies.
  - Tailscale invite completion guard for all non-`/register` user commands and UI actions (`TailscaleClient.is_member`, `HttpxTailscaleClient.is_member`, `TailscaleInvitePendingError`, `render_tailscale_invite_pending_alert`, `require_actor_user`): verifies that a registered user's `ts_email` is an `active`/`idle` Tailnet member before running `/key`, `/request`, `/shutdown`, `/start`, `/extend`, `/clone`, `/rename`, `/destroy`, `/desktop`, `/status`, or `#ml-status` UI interactions (caching confirmed emails in `bot_state` and resetting on `/register` email change), instructs the user to finish Tailscale onboarding first, and emits a single deduplicated alert to `#ml-alerts`.
- **Disposable Proxmox VE E2E suite & documentation**:
  - Updated `e2e/`, `compose.e2e.yaml`, and `tests/e2e/test_scenarios.py` for `t-gate`, `t-smb`, and single-node Proxmox VE (`local-zfs` + `fast` + `hdd`) covering 10 E2E scenarios (`specs/07_test_environment.md`).
  - Rewrote `README.md`, `docs/operator-setup.md`, and `docs/os-install.md` for the v2 Proxmox VE architecture.
  - Added end-user workflow guide [`docs/user-guide.md`](docs/user-guide.md), minimal `#ml-readme` summary [`docs/discord-readme.md`](docs/discord-readme.md) (linking to the GitHub guide), synced [`specs/12_user_guide.md`](specs/12_user_guide.md), and added git-tracked `#ml-readme` channel auto-sync (`MLGATE_DISCORD__CHANNEL_README`, `render_readme_pages`, `sync_readme_channel` on the 5-minute tick).
  - Added client-side Docker Tailscale + local WireGuard L3 gateway [`compose.tailscale-proxy.yaml`](compose.tailscale-proxy.yaml) and [`provision/tailscale_proxy/`](provision/tailscale_proxy/) (`ts-proxy` TUN mode with `--accept-routes`, kernel WireGuard / `wireguard-go` fallback on `127.0.0.1:51820/udp`, NAT forwarding for `192.168.200.0/22`, and `proxy_ctl.py` exporting `artifacts/ml-infra-wg.conf`), `just ts-up` / `ts-wg-up` / `ts-wg-down` / `ts-logs` / `ts-status` / `ts-down` recipes (with Git Bash configured as `windows-shell`), macOS/Windows/Linux install & usage guides in [`docs/user-guide.md`](docs/user-guide.md) / [`docs/discord-readme.md`](docs/discord-readme.md), and tests in `tests/provision/test_tailscale_proxy_ctl.py`.

### Changed

- **Accelerated guest VM initialization and GPU power-limit enforcement (`provision/node_onboard/mlgate-guest-init.sh`, `provision/node_onboard/mlgate-gpu-power-limit.sh`)**:
  - Updated `mlgate-guest-init.sh` to skip recursive `find "$HOME_DIR"` ownership scans on restarts when UID/GID and home ownership already match, skip unchanged `/etc/sudoers.d/90-mlgate-user` writes and `visudo` checks, batch missing supplementary group additions into a single `usermod`, and skip unchanged `/etc/fstab` rewrites and `systemctl daemon-reload`.
  - Updated `mlgate-gpu-power-limit.sh` to skip per-GPU power-limit writes during `--apply` when a GPU is already within tolerance, and to apply power limits across multiple GPUs in parallel via `ThreadPoolExecutor`.
- **Accelerated VM provisioning and startup control-plane orchestration (`src/mlgate_adapters/proxmox/client.py`, `src/mlgate_adapters/smb/client.py`, `src/mlgate_core/usecases/vms.py`)**:
  - Switched `HttpxProxmoxHypervisor` task, QGA, and graceful-shutdown polling to adaptive backoff (`0.2s` initial interval doubling up to the configured cap), pooled per-node `httpx.AsyncClient` connections with `aclose()` cleanup and token-rotation refresh, and cached verified Proxmox PCI resource mappings per `(node, pci_address)` with automatic invalidate-and-retry self-healing on `PUT /config` errors.
  - Batched `AsyncSshSmbGateway` POSIX/Samba account operations (`ensure_user`, `disable_user`, `enable_user`, `delete_user`) into single SSH round-trips while keeping Samba secrets strictly on `stdin`.
  - Overlapped `ensure_smb_secret` with `hypervisor.create_vm` / `start_vm` and overlapped `rebuild_tailscale_acl` with `sync_prometheus_targets` in `request_vm`, `start_vm`, `shutdown_vm`, and `dispatch_queue` with settled rollback guarantees.
- **Preserved `desktop` VM RDP/Sunshine passwords across VM restarts (`src/mlgate_core/ports.py`, `src/mlgate_core/usecases/vms.py`, `src/mlgate_core/render.py`, `src/mlgate_adapters/proxmox/client.py`, `provision/node_onboard/mlgate-desktop-init.sh`)**:
  - Added `reset_password: bool = False` to `Hypervisor.setup_desktop` / `HttpxProxmoxHypervisor.setup_desktop` and made `password` optional in `mlgate-desktop-init --json-stdin` so existing GNOME Remote Desktop (`grdctl`) and Sunshine credentials inside a VM are no longer overwritten on `/start`, `/restart`, or queued `start` dispatches.
  - Issued desktop passwords only on initial VM creation (`request_vm` and `create_queued` dispatch) and explicit `/desktop <vm>` re-issue; `/start` and `/restart` no longer send a password DM and render the unchanged connection details in their ephemeral replies.
- Updated `pve-3070` in `machines.yaml` from 7 to 8 `rtx-3070` GPUs and removed the `3070-7` flavor.
- **Aligned input validations across core, Discord, and provisioning scripts with actual technical limits (`src/mlgate_core/validation.py`, `src/mlgate_core/machines.py`, `src/mlgate_adapters/discord/modals.py`, `provision/`)**:
  - Expanded VM names (`VM_NAME_RE`, `normalize_vm_name`) from arbitrary 3–41 / 1–31 char caps to the full RFC 1123 / Proxmox VE single DNS label limit (1–63 chars, requiring alphanumeric start/end so trailing hyphens no longer fail at the Proxmox API), and normalized uppercase and `_` to `-` in user-supplied slugs (e.g. `g_s_n` → `<user>-g-s-n`, `My_Exp` → `<user>-my-exp`); removed redundant `VM_SLUG_RE` alias.
  - Expanded POSIX/SMB usernames (`USERNAME_RE`, `RegisterModal`, `mlgate-guest-init.sh`, `mlgate-desktop-init.sh`, `provision/smb_container/entrypoint.sh`) from 2–21 chars to the Linux `useradd`/`utmp` limit of 1–32 chars (`^[a-z][a-z0-9_-]{0,31}$`).
  - Relaxed `parse_duration` (removing redundant `allow_minutes` / `CONFIG_DURATION_RE` split) to accept case-insensitive `m / h / d / w` uniformly across `/request`, `/start`, `/extend`, and `/config` (resolving the mismatch where `request.min_duration` allowed minutes while requests rejected them).
  - Lowered minimum accepted SSH RSA key size in `parse_ssh_keys` from 3072 bit to the standard OpenSSH/NIST 2048 bit minimum (`MIN_RSA_KEY_BITS = 2048`), and tightened `machines.yaml` `_NODE_NAME_RE` to reject trailing hyphens per RFC 1123.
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
- Restructured and streamlined `README.md`, `docs/` (`user-guide.md`, `discord-readme.md`, `operator-setup.md`, `os-install.md`), and `specs/12_user_guide.md` with curated content, collapsible details, quote-faded notes, and targeted emoji callouts.
- Renamed Discord channel references across docs, specs, guest `~/README.txt`, renderer messages, and logs to `#readme`, `#status`, `#activity`, `#general`, `#admin`, and `#alerts` (keeping `MLGATE_DISCORD__CHANNEL_*` config/env keys unchanged).

### Fixed

- **Prevented split-brain and `VM already running` deadlocks after QGA ping timeouts during VM start/restart (`src/mlgate_core/usecases/vms.py`, `src/mlgate_core/usecases/periodic.py`, `src/mlgate_adapters/proxmox/client.py`)**:

  - Triggered rollback `hypervisor.shutdown_vm` whenever `hypervisor.start_vm` fails mid-flight (such as a QEMU Guest Agent ping timeout after `POST .../status/start` already booted the VM) across `restart_vm`, `start_vm`, `dispatch_queue`, and post-node-reboot auto-restart, preventing VMs from staying running with GPUs attached on Proxmox while recorded as `stopped` in SQLite.
  - Updated `HttpxProxmoxHypervisor.start_vm` to check `GET .../status/current` first and gracefully stop (with forced-stop fallback) any stale `running` VM before reconfiguring and starting it, allowing previously stuck VMs to recover cleanly on the next `/start`.

- **Prevented Proxmox host OOM kills on 64 GiB VFIO nodes (`machines.yaml`, `provision/node_onboard/vfio.py`)**:

  - Lowered `4060-1`, `4060-2`, and `3070-8` flavor RAM in `machines.yaml` from `56 GiB` to `52 GiB` (and scaled `3070-1`/`3070-2`/`3070-4` to `6`/`12`/`24 GiB` so 8 concurrent slices stay within `48 GiB`) to leave safe headroom for Proxmox daemons, ZFS ARC, and kernel slabs on swapless 62 GiB-usable hosts.
  - Disabled `ksmtuned` and stopped/unmerged KSM (`printf '2' > /sys/kernel/mm/ksm/run`) during `configure_vfio` onboarding because VFIO-pinned guest pages cannot be merged and KSM only consumed ~900 MiB of unreclaimable `ksm_rmap_item` slab and CPU.

- **Configured Proxmox guest VMs and templates with `cpu: host` passthrough (`src/mlgate_adapters/proxmox/client.py`, `provision/node_onboard/templates.py`, `provision/node_onboard/onboard.py`, `e2e/`)**:

  - Set `"cpu": "host"` in `HttpxProxmoxHypervisor.create_vm` and `start_vm` (`PUT .../config`) and `--cpu host` in Debian 13 template creation (`qm create`), onboarding smoke test (`qm set`), and E2E templates instead of relying on Proxmox's `kvm64` CLI/API default. This exposes host CPU instruction sets (SSE4.2, AVX2, FMA, etc.) required by modern runtimes such as Claude Code CLI (Bun) and ML workloads, and automatically upgrades existing stopped VMs on their next `/start`.

- **Returned plain ID values in all Discord slash-command autocompletes (`src/mlgate_adapters/discord/commands.py`)**:

  - Simplified `_match_choices` to accept plain string values and emit `app_commands.Choice(name=value[:100], value=value[:100])` across all slash-command autocompletes (`flavor`, `vm`, `target`, `fingerprint_or_id`, `node`, `scope`, `key`, `user`), preventing parenthesized descriptions from being inserted into the Discord input field on Tab completion while keeping descriptive labels in status boards, command replies, and select menus.

- **Preserved 1-hour backup schedule across daemon restarts and isolated 1-hour task failures (`src/mlgate_core/scheduler.py`, `src/mlgate_core/usecases/periodic.py`, `src/mlgate_adapters/daemon.py`, `src/mlgate_core/types.py`)**:

  - Persisted `last_1h_run_at` in `bot_state` at the end of `run_1h_tasks` and added `compute_initial_tick_delay` so `SchedulerLoop` waits only the remaining interval (clamped to at least `interval_1m` to avoid firing before Discord startup completes) after service restarts instead of resetting back to a full 3600s, preventing `BackupStale` alerts during consecutive self-updates.
  - Isolated exceptions in preceding `run_1h_tasks` steps (`process_due_deletions`, per-node `retire_node`, `rebuild_tailscale_acl`, `sync_prometheus_targets`) and `backup.run_backup()` itself (logging and recording into `Periodic1hResult.errors`, while still sending `#alerts` notifications on backup failure) so transient errors in one step no longer skip scheduled restic backups.

- **Supported non-email Tailscale IdP login names (`@github` / `@passkey`) during `/register`, membership checks, and ACL sync (`src/mlgate_core/validation.py`, `src/mlgate_adapters/tailscale/client.py`, `src/mlgate_adapters/discord/modals.py`, `src/mlgate_core/render.py`)**:

  - Added `TAILSCALE_IDP_LOGIN_DOMAINS = frozenset({"github", "passkey"})` and `is_tailscale_idp_login` in `mlgate_core.validation`, allowing `validate_ts_email` to accept Tailscale GitHub/Passkey login names (e.g. `myxyy@github`) while continuing to reject malformed domains like `a@localhost` or `alice@gmail`.
  - Updated `HttpxTailscaleClient.invite_user` to skip `POST /user-invites` and return `manual_invite_required=True` immediately for non-member `@github`/`@passkey` logins, and updated `#admin` manual-invite notices and `/register` UI guidance to instruct sharing an invite link.

- **Displayed slot capacity instead of raw GPU count for single set-flavor nodes on `/status` and `#status` (`src/mlgate_core/types.py`, `src/mlgate_core/usecases/status.py`, `src/mlgate_core/render.py`)**:

  - Added `NodeStatusEntry.set_flavor_gpus` resolved from `machines.yaml` when a node restricts leases to a single multi-GPU flavor (such as `pve-4060-dual` with `allow_flavors: [4060-2]`), so `_format_gpu_quota_bracket` renders `[rtx-4060×2 空き 1/1 (セット枠)]` (and `0/1` when occupied) instead of `空き 2/2`.

- **Set `0644` permissions on `mlgate_backup.prom` textfile output (`src/mlgate_adapters/git/backup.py`)**:

  - Added `os.chmod(tmp_path, 0o644)` before `os.replace` in `_write_textfile_atomic` so `tempfile.mkstemp`'s default `0600` mode no longer prevents `prometheus-node-exporter` (`User=prometheus`) from reading `mlgate_backup_last_success_timestamp_seconds` and triggering `node_textfile_scrape_error=1`.

- **Ensured Prometheus/Alertmanager survive reboots and made `/status mine` / `/status users` resilient to Prometheus outages (`install.sh`, `src/mlgate_adapters/prometheus/client.py`, `src/mlgate_core/usecases/status.py`)**:

  - Updated `install.sh` (`stage_monitoring`, `render prometheus-dropin`) to write `/etc/systemd/system/prometheus.service.d/ml-gate.conf` with `RuntimeDirectory=<subpath>` and `RuntimeDirectoryPreserve=yes` whenever `PROMETHEUS_TSDB_PATH` resides under `/run/` (and remove stale drop-ins otherwise), fixing post-reboot Prometheus startup panics (`open /run/prometheus-tsdb/queries.active: no such file or directory`).
  - Updated `install.sh` (`stage_monitoring`, `render alertmanager-default`) to configure `/etc/default/prometheus-alertmanager` with `ARGS="--cluster.listen-address="`, disabling the unused HA gossip mesh so single-node Alertmanager no longer fails on boot before DHCP assigns a private IP.
  - Wrapped `httpx.HTTPError` in `HttpxMetricsClient` as `ExternalServiceError`, and updated `get_status_list` so `/status mine` (querying only the caller's running VMs) and `/status users` degrade gracefully when Prometheus is unreachable while keeping `/status` (cluster overview), `/status <node>`, and `#status` board sync fail-loudly rather than misreporting all nodes as down.

- **Waited for external Proxmox HTTPS API readiness after VFIO reboot and allowed management ICMP in node `host.fw` (`provision/node_onboard/onboard.py`)**:

  - Extended `wait_for_node_recovery` with an optional `api_ready_check` callback (and real-time elapsed guard alongside `slept`) and wired `ProxmoxNodeProvisioner._wait_for_node_recovery` to probe `self._hypervisor.probe_node_inventory(node)` until `pveproxy` (`:8006`) actually responds, preventing immediate `All connection attempts failed` failures in Step 4 (`inventory`) when `pvesh` succeeds before `pveproxy` finishes binding.
  - Added `IN ACCEPT -p icmp` rules for `ml_gate_ip` and `corp_subnet_cidr` in `_render_host_fw` so management hosts can `ping` Proxmox nodes while keeping tenant VM traffic blocked by default.

- **Prevented Windows Git CRLF checkouts from breaking `just ts-up` WireGuard gateway startup (`.gitattributes`, `.pre-commit-config.yaml`, `provision/tailscale_proxy/`, `docs/user-guide.md`)**:

  - Added `.gitattributes` (`* text=auto eol=lf` and explicit `eol=lf` for `*.sh`, `justfile`, and `Dockerfile*`) and configured `mixed-line-ending --fix=lf` in `.pre-commit-config.yaml` so Windows clones with `core.autocrlf=true` preserve LF line endings.
  - Updated `provision/tailscale_proxy/Dockerfile` to strip CR bytes (`tr -d '\r'`) from `entrypoint.sh` at image build time so existing CRLF Windows clones still start cleanly on `just ts-up`.
  - Updated `provision/tailscale_proxy/proxy_ctl.py` to emit a stderr warning when `provision/tailscale_proxy/entrypoint.sh` contains CRLF and to write `artifacts/ml-infra-wg.conf` with normalized LF line endings.

- **Normalized underscore-containing usernames to hyphens in VM name prefixes (`src/mlgate_core/validation.py`)**:

  - Updated `normalize_vm_name` to convert `_` to `-` in the `<username>` prefix (and accept either `<dns-username>-` or `<username>-` when a caller includes the prefix explicitly) so users registered with underscore usernames (e.g. `singup_009`) can run `/request`, `/clone`, and `/rename` with Proxmox VE / RFC 1123 compliant VM names (e.g. `singup-009-singup-001`, `singup-009-1`) while keeping their POSIX/SMB username unchanged.

- **Reconciled `#ml-readme` directly against live Discord channel messages instead of DB hash cache (`src/mlgate_core/usecases/status.py`, `src/mlgate_core/ports.py`, `src/mlgate_core/types.py`, `src/mlgate_adapters/notify/`)**:

  - Added `ChannelMessage` and `Notifier.list_channel_messages` (filtering to the bot's own messages in `DiscordNotifier`, returning `None` in `ConsoleNotifier`, and tracking live messages in `MemoryNotifier`), and simplified `sync_readme_channel` (dropping unused `registry` and `clock` parameters in 0.x) to inspect actual channel messages before deciding to post, edit on diff, or delete surplus pages. Prevents stale or non-Discord `status_messages` entries (such as `console-1` from CLI runs) and manual Discord deletions from silently blocking `#ml-readme` delivery.

- **Synced `#ml-readme` immediately on Discord bot startup and logged Discord channel delivery failures (`src/mlgate_adapters/discord/bot.py`, `src/mlgate_adapters/git/source.py`, `src/mlgate_adapters/notify/discord_notifier.py`)**:

  - Updated `MlgateDiscordBot.on_ready` to load the local `user_guide_path` (`read_local_readme`) and run `sync_readme_channel` under `mutation_lock` once on startup when `channel_readme` is configured, eliminating the 5-minute wait after `ml-gate` restarts or `just gate-discord prod` profile switches and decoupling initial posting from remote `git pull`. Added warning logs in `DiscordNotifier` when channel resolution, sending, editing, or deletion fails with Discord API errors (`NotFound` / `Forbidden` / `HTTPException`) so permission or channel-ID issues are visible in `journalctl`.

- **Configured Sunshine VAAPI VBR rate control and Tailscale-safe UDP packet size (`provision/node_onboard/mlgate-desktop-init.sh`, `docs/user-guide.md`, `docs/operator-setup.md`)**:

  - Added `packetsize = 1200` as a non-overwriting default for all `desktop` VMs to prevent UDP fragmentation over Tailscale/WireGuard (MTU 1280), and enabled `vaapi_rc = vbr` and `vaapi_strict_rc_buffer = enabled` for non-NVIDIA VAAPI display GPUs (with automatic cleanup when switching back to NVIDIA), resolving AMD `radeonsi` CBR filler-data bandwidth saturation and packet drops. Documented recommended Moonlight bitrates over Tailscale in `docs/user-guide.md` and optional router UDP port forwarding (including MAP-E) for Tailscale Direct connections in `docs/operator-setup.md`.

- **Mapped whole PCI slots for multi-function discrete GPUs in Proxmox PCI resource mappings (`src/mlgate_adapters/proxmox/client.py`)**:

  - Added `_resolve_pci_mapping_path` in `_ensure_pci_mappings` so discrete GPUs whose same-slot sibling functions all belong to the same vendor, IOMMU group, and GPU companion PCI classes (e.g. RTX 5070 Ti `0000:01:00.0` VGA + `0000:01:00.1` HD Audio) omit the `.0` function suffix (`path=0000:01:00`), passing all GPU functions via Proxmox `PVE::Mapping::PCI` and upgrading existing single-function mappings in place. Fixes NVIDIA Blackwell (`nvidia-open 620.70.10`) `GMCAPI_CMD_GSP_INIT failed: 0x65` / `unexpected WPR2 already up` initialization failures while keeping single-function paths (e.g. `0000:71:00.0`) for APU slots that share host PSP/USB devices or separate IOMMU groups.

- **Gracefully shut down running VMs before purging in `HttpxProxmoxHypervisor.destroy_vm` (`src/mlgate_adapters/proxmox/client.py`)**:

  - Extracted `_graceful_stop_vm` and updated `destroy_vm` to send `POST /status/shutdown` (with a 60s timeout and forced `POST /status/stop` fallback on error or timeout) instead of immediately hard-killing running VMs. Ensures NVIDIA Blackwell GPUs (e.g. RTX 5070 Ti) cleanly tear down GSP/WPR2 state and AMD Ryzen iGPUs execute `mlgate-amdgpu-unbind.service` during `/destroy`, preventing `unexpected WPR2 already up` GPU lockups on subsequent VMs.

- **Fixed `just ts-up` crashing on Windows with CP932 `UnicodeDecodeError` (`provision/tailscale_proxy/proxy_ctl.py`)**:

  - Pass `encoding="utf-8", errors="replace"` to `subprocess.run` in `_default_runner` so `docker compose` / `tailscale status --json` UTF-8 output containing non-ASCII characters (e.g., localized Tailnet user display names) decodes cleanly on non-UTF-8 Windows locales instead of crashing `subprocess._readerthread` and leaving `stdout` as `None`.

- **Prevented node onboarding from mistaking pre-reboot SSH responses for post-reboot recovery (`provision/node_onboard/vfio.py`, `provision/node_onboard/onboard.py`)**:

  - Record `/proc/sys/kernel/random/boot_id` immediately before triggering `systemctl reboot` in `configure_vfio`, and require `_wait_for_node_recovery` to observe a different `boot_id` (and a non-`stopping` systemd state) before probing `pvesh` and advancing to `inventory` / `firewall`. Fixes `Transaction for pve-firewall.service/start is destructive` races when SSH remained reachable for ~1s while shutdown was in progress.

- **Formatted all user-facing Discord/CLI timestamps in JST (`src/mlgate_core/render.py`)**:

  - Updated `_format_dt` (via shared `_to_jst` helper with `_format_collected_time`) to convert UTC timestamps to Japan Standard Time (`YYYY-MM-DD HH:MM JST`) instead of printing raw UTC across VM lease expiry notices (`/request`, `/start`, `/extend`, queued-start DM, expiring-soon DM, `#ml-activity`), scheduled user deletion notices (`/delete`, `#ml-admin`), and SSH key listings (`/key list`), while keeping internal storage, `Clock`, and `--json` payloads in UTC.

- **Fixed Discord `#ml-status` / `/status` interaction timeouts and UTC timestamp footer (`src/mlgate_adapters/discord/`, `src/mlgate_core/`)**:

  - Added `thinking=True` to `interaction.response.defer(ephemeral=True, thinking=True)` in `#ml-status` board interactions (`_reply_board_mine`, `_reply_board_detail`) and `RegisterModal.on_submit` so component and modal interactions acknowledge with an ephemeral thinking state instead of `DEFERRED_UPDATE_MESSAGE`.
  - Converted `/status` refresh/pagination buttons and node-detail select menu into persistent `DynamicItem` handlers (`StatusRefreshButton`, `StatusRefreshSelect`) registered on `MlgateDiscordBot` and raised `StatusRefreshView` timeout from `300s` to `900s`, eliminating silent timeouts after 5 minutes or bot restarts.
  - Added `CommandTree.on_error` and view `on_error` fallbacks so unexpected interaction errors reply ephemerally instead of timing out, and offloaded synchronous `git_source.fetch_and_check()` in `run_5m_tasks` to `asyncio.to_thread` so 5-minute git/GitHub checks never block the Discord event loop.
  - Converted status embed footers (`render_status_board_page`, `render_status_list`, `render_status_detail`) from UTC to JST (`取得: HH:MM JST`).

- **Fixed `desktop` VM RDP session missing GNOME top bar / dock UI (`provision/node_onboard/`)**:

  - Switched GNOME Remote Desktop from user `--headless` mode (`gnome-remote-desktop-headless.service`, which spawned a bare secondary virtual monitor without GNOME Shell's primary top bar/Activities UI) to standard user Desktop Sharing (`gnome-remote-desktop.service`) with `screen-share-mode = 'mirror-primary'` so RDP and Sunshine display the exact same primary Wayland desktop (`DP-1`).
  - Added `gnome-keyring` to the `desktop` template (with on-demand installation fallback for existing VMs) and provisioned a passwordless unlocked default `login` keyring for autologin sessions so `grdctl rdp set-credentials` works unattended across reboots.

- **Fixed `desktop` VM Sunshine (`:47990`) and GNOME Remote Desktop RDP (`:3389`) provisioning (`provision/node_onboard/`, `src/mlgate_adapters/proxmox/client.py`)**:

  - Fixed a quoting bug in the `desktop` template `virt-customize` script (`jq` regex escaping) that prevented the Debian Trixie Sunshine `.deb` from installing and removed `|| true` so template builds fail fast if Sunshine cannot be installed.
  - Added `mlgate-virtual-display` (`mlgate-virtual-display.service`, booted before `gdm3`) to inject a 128-byte 1920x1080 EDID via DRM debugfs `edid_override` and force-enable a headless output on the primary GPU (`boot_vga=1` preferred) so Mutter Wayland and Sunshine KMS + NVENC/VAAPI start without a physical monitor.
  - Updated `mlgate-desktop-init.sh` to write Debian's `/etc/gdm3/daemon.conf` (instead of `/etc/gdm3/custom.conf`), disable GNOME screen locking/idle blanking via `dconf`/`gsettings`, fix `~/.config` and `~/.local` ownership, configure user-session `gnome-remote-desktop-headless.service` via `grdctl --headless` (with `disable-view-only` and no `pkexec`/keyring dependency), enable/start `app-dev.lizardbyte.app.Sunshine.service` with `capture = kms`, `origin_web_ui_allowed = lan`, and `csrf_allowed_origins = https://<vm-ip>:47990`, preserve running GUI sessions on `/desktop` credential re-issue, and fail fast unless both `:3389` and `:47990` are listening.
  - Synced `mlgate-virtual-display` and `mlgate-desktop-init` via Proxmox QGA `file-write` before `setup_desktop` executes.

- **Fixed Proxmox QGA `agent/file-write` 500 wide-character error on UTF-8 guest scripts (`src/mlgate_adapters/proxmox/client.py`)**:

  - Pre-encode `content` as ASCII Base64 and pass `encode=0` to `POST /nodes/{node}/qemu/{vmid}/agent/file-write`, avoiding Proxmox VE's `PVE/API2/Qemu/Agent.pm` `Wide character in subroutine entry` error when syncing `mlgate-guest-init.sh` containing non-ASCII characters (such as the Japanese `~/README.txt` guide) during `/request` and `/start`.

- **Sized LVM-thin `hdd` pool metadata and repair headroom during node onboarding (`provision/node_onboard/storage.py`)**:

  - Added `compute_lvmthin_layout` (mirroring Proxmox VE's `PVE::API2::Disks::LVMThin` sizing: 1% metadata clamped to 1–16 GiB on production disks, minus 3x metadata for `tmeta`, `pmspare`, and `lvconvert --repair`, 4 MiB extent aligned) and updated `_ensure_lvmthin_hdd_pool` to pass explicit `-L` and `--poolmetadatasize` to `lvcreate`, preventing multi-TB HDDs from falling back to oversized 8 MiB thin chunks with zero VG free space.

- **Prevented QGA timeout when formatting multi-TB thin `extra_pools` disks (`provision/node_onboard/mlgate-guest-init.sh`, `src/mlgate_adapters/proxmox/client.py`)**:

  - Updated `mkfs.ext4` in `mlgate-guest-init.sh` to use `-O sparse_super2 -E lazy_itable_init=1,lazy_journal_init=1,nodiscard,packed_meta_blocks=1`, packing metadata at the start of the disk and eliminating thousands of 8 MiB zero-filled LVM-thin chunk allocations (~34 GiB → ~72 MiB on an 8.5 TiB disk) that caused `/request` to exceed the 120s QGA timeout.
  - Synced the latest `mlgate-guest-init.sh` onto guest VMs via Proxmox QGA `POST /agent/file-write` immediately before `configure_guest` executes `/usr/local/sbin/mlgate-guest-init`, so fixes apply immediately to existing Proxmox templates without requiring a full template rebuild.

- **Fixed `GitSelfUpdater` spuriously rolling back during self-restart (`src/mlgate_adapters/git/updater.py`)**:

  - Pass `--no-block` to `systemctl restart ml-gate.service` and accept `SIGTERM` exit codes (`-15` / `143`) so systemd terminating the cgroup during self-restart no longer triggers a rollback to the previous commit and marks the new commit in `last_failed_commit`.
  - Pass `--no-dev` to `uv sync --frozen` during self-update and rollback to match `install.sh`.

- **Use Proxmox PCI resource mappings for API-token GPU passthrough (`src/mlgate_adapters/proxmox/client.py`, `e2e/provision-cluster.sh`)**:

  - Automatically ensure per-GPU entries under `/cluster/mapping/pci` (`mlgate-gpu-<pci-addr>`) before `create_vm` and `start_vm` and attach GPUs via `hostpci<N>: mapping=<id>,pcie=1` instead of raw PCI addresses, fixing Proxmox VE 8/9 `500 only root can set 'hostpci0' config for non-mapped devices` errors under API token authentication without requiring node re-onboarding.
  - Virtualized `/cluster/mapping/pci` endpoints in `e2e/provision-cluster.sh`'s `pve-e2e-api-shim.py` to match the updated adapter contract.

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
