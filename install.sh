#!/usr/bin/env bash
set -euo pipefail
shopt -u patsub_replacement 2>/dev/null || true

# Append sbin dirs so Debian non-root operators find showmount/groupadd while
# keeping caller PATH (including test fake-bin shims) ahead of system paths.
PATH="${PATH}:/usr/local/sbin:/usr/sbin:/sbin"
export PATH

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="${PROJECT_ROOT:-${SCRIPT_DIR}}"

SUDO="${SUDO-sudo}"
ALLOW_ROOT="${ALLOW_ROOT:-0}"
MLGATES_ETC_DIR="${MLGATES_ETC_DIR:-/etc/ml-gates}"
MLGATES_OPT_DIR="${MLGATES_OPT_DIR:-/opt/ml-gates}"
MLGATES_VAR_DIR="${MLGATES_VAR_DIR:-/var/lib/ml-gates}"
NAS_ADMIN_DIR="${NAS_ADMIN_DIR:-/nas-admin}"
FSTAB_PATH="${FSTAB_PATH:-/etc/fstab}"
PROMETHEUS_ETC_DIR="${PROMETHEUS_ETC_DIR:-/etc/prometheus}"
DEFAULT_ETC_DIR="${DEFAULT_ETC_DIR:-/etc/default}"
NODE_EXPORTER_TEXTFILE_DIR="${NODE_EXPORTER_TEXTFILE_DIR:-/var/lib/prometheus/node-exporter}"
SYSTEMD_UNIT_DIR="${SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
OS_RELEASE_PATH="${OS_RELEASE_PATH:-/etc/os-release}"
UV_INSTALL_DIR="${UV_INSTALL_DIR:-/usr/local/bin}"
GIT_SAFE_DIR_SKIP="${GIT_SAFE_DIR_SKIP:-0}"

_LAST_WRITE_CHANGED=0
_TMP_FILES=()

_cleanup_tmp_files() {
    local f
    for f in "${_TMP_FILES[@]+"${_TMP_FILES[@]}"}"; do
        rm -f "${f}" 2>/dev/null || true
    done
}
trap '_cleanup_tmp_files' EXIT

log() {
    printf '[install.sh] %s\n' "$*"
}

warn() {
    printf '[install.sh] WARNING: %s\n' "$*" >&2
}

die() {
    printf '[install.sh] ERROR: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: ./install.sh [<stage> [arg]]

Stages (omitting <stage> runs 'bootstrap'):
  bootstrap                   Run preflight -> packages -> python -> keys -> env
  preflight                   Verify non-root user, Debian trixie, and Tailscale status
  packages                    Install system apt packages (prometheus, restic, nfs, ...)
  python                      Install uv, create /opt/ml-gates/.venv, link repo
  keys                        Generate /etc/ml-gates/ssh Ed25519 control & backup keys
  env                         Create /etc/ml-gates/env template (0600, never overwrites)
  nas                         Configure /nas-admin NFS mount, verify no_root_squash, dirs
  backup-init                 Verify SFTP backup SSH, init local & remote restic repos
  monitoring                  Configure and restart Prometheus, Node Exporter, Alertmanager
  check                       Validate config, Tailscale, NAS mount, backup, Discord state
  services                    Enable and start ml-gates.service (requires DISCORD_TOKEN)
  render <target>             Print rendered config to stdout without modifying system
                              Targets: env | unit | prometheus | alertmanager
EOF
}

require_non_root() {
    if [[ "${EUID}" -eq 0 && "${ALLOW_ROOT}" != "1" ]]; then
        die "Do not run ./install.sh with sudo or as root. Run as an operator user (set ALLOW_ROOT=1 to override)."
    fi
}

run_priv() {
    if [[ -n "${SUDO}" ]]; then
        "${SUDO}" "$@"
    else
        "$@"
    fi
}

can_set_owner() {
    [[ -n "${SUDO}" || "${EUID}" -eq 0 ]]
}

# Parse systemd-style KEY=VALUE content literally without shell expansion (no source/eval).
load_env_from_content() {
    local content="$1"
    local line key val
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        [[ "${line}" =~ ^[[:space:]]*(#.*)?$ ]] && continue
        if [[ "${line}" =~ ^[[:space:]]*export[[:space:]]+(.*)$ ]]; then
            line="${BASH_REMATCH[1]}"
        fi
        if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            key="${BASH_REMATCH[1]}"
            val="${BASH_REMATCH[2]}"
            if [[ ${#val} -ge 2 && "${val:0:1}" == '"' && "${val: -1}" == '"' ]]; then
                val="${val:1:${#val}-2}"
            elif [[ ${#val} -ge 2 && "${val:0:1}" == "'" && "${val: -1}" == "'" ]]; then
                val="${val:1:${#val}-2}"
            fi
            export "${key}=${val}"
        fi
    done <<<"${content}"
}

read_env_priv() {
    local env_file="${MLGATES_ETC_DIR}/env"
    if [[ -r "${env_file}" ]]; then
        cat "${env_file}"
        return 0
    fi
    if run_priv test -f "${env_file}"; then
        run_priv cat "${env_file}"
        return 0
    fi
    return 1
}

load_env_file() {
    local content
    if ! content="$(read_env_priv)"; then
        return 1
    fi
    load_env_from_content "${content}"
    return 0
}

run_with_env_priv() {
    local env_file="${MLGATES_ETC_DIR}/env"
    if run_priv test -f "${env_file}"; then
        run_priv bash -c '
            set -euo pipefail
            env_file="$1"
            shift
            printf -v sq "\047"
            printf -v cr "\r"
            while IFS= read -r line || [[ -n "${line}" ]]; do
                line="${line%"${cr}"}"
                [[ "${line}" =~ ^[[:space:]]*(#.*)?$ ]] && continue
                if [[ "${line}" =~ ^[[:space:]]*export[[:space:]]+(.*)$ ]]; then
                    line="${BASH_REMATCH[1]}"
                fi
                if [[ "${line}" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
                    key="${BASH_REMATCH[1]}"
                    val="${BASH_REMATCH[2]}"
                    if [[ ${#val} -ge 2 && "${val:0:1}" == "\"" && "${val: -1}" == "\"" ]]; then
                        val="${val:1:${#val}-2}"
                    elif [[ ${#val} -ge 2 && "${val:0:1}" == "${sq}" && "${val: -1}" == "${sq}" ]]; then
                        val="${val:1:${#val}-2}"
                    fi
                    export "${key}=${val}"
                fi
            done < "${env_file}"
            unset MLGATES_ETC_DIR MLGATES_OPT_DIR MLGATES_VAR_DIR
            exec "$@"
        ' _ "${env_file}" "$@"
    else
        run_priv env -u MLGATES_ETC_DIR -u MLGATES_OPT_DIR -u MLGATES_VAR_DIR "$@"
    fi
}

python_bin() {
    if [[ -x "${MLGATES_OPT_DIR}/.venv/bin/python" ]] || run_priv test -x "${MLGATES_OPT_DIR}/.venv/bin/python"; then
        printf '%s\n' "${MLGATES_OPT_DIR}/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        command -v python3
    else
        die "Neither ${MLGATES_OPT_DIR}/.venv/bin/python nor python3 is available"
    fi
}

write_file_priv() {
    local dest="$1"
    local mode="$2"
    local content="$3"
    local owner="${4:-}"

    run_priv install -d -m 0755 "$(dirname -- "${dest}")"

    local tmp_file
    tmp_file="$(mktemp)"
    _TMP_FILES+=("${tmp_file}")
    printf '%s' "${content}" >"${tmp_file}"

    _LAST_WRITE_CHANGED=0
    if run_priv test -f "${dest}" && run_priv cmp -s "${tmp_file}" "${dest}"; then
        rm -f "${tmp_file}"
        run_priv chmod "${mode}" "${dest}"
        if [[ -n "${owner}" ]] && can_set_owner; then
            run_priv chown "${owner}" "${dest}"
        fi
        return 0
    fi

    _LAST_WRITE_CHANGED=1
    if [[ -n "${owner}" ]] && can_set_owner; then
        local owner_user="${owner%%:*}"
        local owner_group="${owner#*:}"
        run_priv install -o "${owner_user}" -g "${owner_group}" -m "${mode}" "${tmp_file}" "${dest}"
    else
        run_priv install -m "${mode}" "${tmp_file}" "${dest}"
    fi
    rm -f "${tmp_file}"
}

ensure_git_safe_directory() {
    local dir="$1"
    if [[ "${GIT_SAFE_DIR_SKIP}" == "1" ]]; then
        return 0
    fi
    if ! command -v git >/dev/null 2>&1; then
        return 0
    fi
    local existing=""
    existing="$(run_priv git config --global --get-all safe.directory 2>/dev/null || true)"
    if ! grep -Fxq -- "${dir}" <<<"${existing}"; then
        run_priv git config --global --add safe.directory "${dir}"
    fi
}

render_env() {
    cat <<'EOF'
# Environment configuration for ml-gates (/etc/ml-gates/env, mode 0600)
# Secrets live ONLY in this file (never in git or config/*.toml).
# Parsed literally as KEY=VALUE (like systemd EnvironmentFile=; no shell expansion).
# Avoid leading/trailing whitespace; wrap values in matching quotes only if desired.
ML_GATES_ENV=prod

# Discord Bot token. Keep 'pending-discord-setup' until Discord is ready;
# mlgatectl, NAS, backup-init, monitoring, and machine onboarding work before Discord setup.
DISCORD_TOKEN=pending-discord-setup

# Tailscale OAuth client credentials (devices:core write + device_invites)
TS_OAUTH_CLIENT_ID=
TS_OAUTH_CLIENT_SECRET=

# Restic repository encryption password (back up externally alongside backup_sftp_ed25519!)
RESTIC_PASSWORD=

# Optional Discord IDs (or configure under [discord] in config/prod.toml)
# MLGATES_DISCORD__GUILD_ID=
# MLGATES_DISCORD__ROLE_USER=
# MLGATES_DISCORD__ROLE_ADMIN=
# MLGATES_DISCORD__CHANNEL_STATUS=
# MLGATES_DISCORD__CHANNEL_ACTIVITY=
# MLGATES_DISCORD__CHANNEL_COMMANDS=
# MLGATES_DISCORD__CHANNEL_ADMIN=
# MLGATES_DISCORD__CHANNEL_ALERTS=
# MLGATES_DOCS__USER_GUIDE_URL=

# Optional Alertmanager Discord webhook URL (leave unset/commented until Discord is configured)
# DISCORD_ALERT_WEBHOOK_URL=
EOF
}

render_unit() {
    local unit_path="${UV_INSTALL_DIR}"
    if [[ ":${unit_path}:" != *":/usr/local/bin:"* ]]; then
        unit_path="${unit_path}:/usr/local/bin"
    fi
    cat <<EOF
[Unit]
Description=ml-gates control plane (Discord bot and periodic scheduler)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${MLGATES_ETC_DIR}/ml-infra
Environment=PATH=${unit_path}:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=ML_GATES_ENV=prod
Environment=UV_PROJECT_ENVIRONMENT=${MLGATES_OPT_DIR}/.venv
Environment=UV_PYTHON_INSTALL_DIR=${MLGATES_OPT_DIR}/python
EnvironmentFile=${MLGATES_ETC_DIR}/env
ExecStart=${MLGATES_OPT_DIR}/.venv/bin/ml-gates
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
}

render_prometheus() {
    cat <<EOF
global:
  scrape_interval: 30s
  evaluation_interval: 30s

rule_files:
  - "${PROMETHEUS_ETC_DIR}/rules/*.yml"

alerting:
  alertmanagers:
    - static_configs:
        - targets:
            - "127.0.0.1:9093"

scrape_configs:
  - job_name: "node"
    file_sd_configs:
      - files:
          - "${PROMETHEUS_ETC_DIR}/targets/mlgate.json"
        refresh_interval: 30s
  - job_name: "ml-gates"
    static_configs:
      - targets:
          - "127.0.0.1:9100"
        labels:
          machine: "ml-gates"
EOF
}

render_alertmanager() {
    local webhook_set="${DISCORD_ALERT_WEBHOOK_URL+set}"
    local webhook_val="${DISCORD_ALERT_WEBHOOK_URL:-}"
    local role_set="${MLGATES_DISCORD__ROLE_ADMIN+set}"
    local role_val="${MLGATES_DISCORD__ROLE_ADMIN:-}"
    local legacy_role_set="${DISCORD_ROLE_ADMIN_ID+set}"
    local legacy_role_val="${DISCORD_ROLE_ADMIN_ID:-}"

    local env_file="${MLGATES_ETC_DIR}/env"
    local env_content=""
    if [[ -r "${env_file}" ]]; then
        env_content="$(cat "${env_file}")"
    elif [[ -z "${webhook_set}" || -z "${role_set}" ]] && [[ -e "${env_file}" || ( -n "${SUDO}" && "${EUID}" -ne 0 ) ]]; then
        if ! env_content="$(read_env_priv 2>/dev/null)"; then
            env_content=""
        fi
    fi
    if [[ -n "${env_content}" ]]; then
        load_env_from_content "${env_content}"
    fi

    if [[ -n "${webhook_set}" ]]; then
        DISCORD_ALERT_WEBHOOK_URL="${webhook_val}"
    fi
    if [[ -n "${role_set}" ]]; then
        MLGATES_DISCORD__ROLE_ADMIN="${role_val}"
    fi
    if [[ -n "${legacy_role_set}" ]]; then
        DISCORD_ROLE_ADMIN_ID="${legacy_role_val}"
    fi

    local webhook="${DISCORD_ALERT_WEBHOOK_URL:-}"
    local role_admin="${MLGATES_DISCORD__ROLE_ADMIN:-${DISCORD_ROLE_ADMIN_ID:-}}"

    if [[ -n "${webhook}" ]]; then
        cat <<EOF
global:
  resolve_timeout: 5m

route:
  group_by: ["alertname", "instance"]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 24h
  receiver: "discord-alerts"
  routes:
    - matchers:
        - alertname="MachineDown"
      receiver: "discord-alerts-admin"

receivers:
  - name: "discord-alerts"
    discord_configs:
      - webhook_url: "${webhook}"
        send_resolved: true
        title: '{{ if eq .Status "firing" }}[FIRING]{{ else }}[RESOLVED]{{ end }} {{ .CommonLabels.alertname }}'
        message: |
          {{ range .Alerts }}• {{ .Annotations.summary }} ({{ .Labels.instance }})
          {{ end }}

  - name: "discord-alerts-admin"
    discord_configs:
      - webhook_url: "${webhook}"
        send_resolved: true
        title: '{{ if eq .Status "firing" }}[CRITICAL]{{ else }}[RESOLVED]{{ end }} MachineDown'
        message: |
EOF
        if [[ -n "${role_admin}" ]]; then
            printf '          <@&%s>\n' "${role_admin}"
        fi
        cat <<'EOF'
          {{ range .Alerts }}• {{ .Annotations.summary }} ({{ .Labels.instance }})
          {{ end }}
EOF
    else
        cat <<'EOF'
global:
  resolve_timeout: 5m

route:
  group_by: ["alertname", "instance"]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 24h
  receiver: "discord-alerts"
  routes:
    - matchers:
        - alertname="MachineDown"
      receiver: "discord-alerts-admin"

receivers:
  - name: "discord-alerts"

  - name: "discord-alerts-admin"
EOF
    fi
}

stage_render() {
    local target="${1:-}"
    case "${target}" in
        env) render_env ;;
        unit) render_unit ;;
        prometheus) render_prometheus ;;
        alertmanager) render_alertmanager ;;
        *)
            die "Unknown render target '${target}'. Expected: env | unit | prometheus | alertmanager"
            ;;
    esac
}

stage_preflight() {
    require_non_root
    if [[ ! -r "${OS_RELEASE_PATH}" ]]; then
        die "Cannot read ${OS_RELEASE_PATH}"
    fi
    local codename
    codename="$(sed -n 's/^VERSION_CODENAME=//p' "${OS_RELEASE_PATH}" | head -n 1 | tr -d '"' | tr -d "'" | tr -d '[:space:]')"
    if [[ "${codename}" != "trixie" ]]; then
        die "Expected Debian 13 (VERSION_CODENAME=trixie) in ${OS_RELEASE_PATH}, got '${codename:-<unset>}'"
    fi
    log "OS check passed (VERSION_CODENAME=trixie)."

    if command -v tailscale >/dev/null 2>&1; then
        if ! tailscale status >/dev/null 2>&1; then
            warn "Tailscale is installed but not logged in/ready ('tailscale status' failed). Continuing."
        else
            log "Tailscale status OK."
        fi
    else
        warn "'tailscale' command not found. Install/authenticate Tailscale before onboarding machines."
    fi
}

stage_packages() {
    require_non_root
    log "Updating apt index and installing control-plane packages..."
    run_priv apt-get update
    run_priv env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
        just \
        nfs-common \
        openssh-client \
        prometheus \
        prometheus-alertmanager \
        prometheus-node-exporter \
        restic \
        sqlite3 \
        vim
}

stage_python() {
    require_non_root
    local uv_bin="${UV_INSTALL_DIR}/uv"
    if [[ ! -x "${uv_bin}" ]]; then
        log "Installing uv into ${UV_INSTALL_DIR}..."
        run_priv install -d -m 0755 "${UV_INSTALL_DIR}"
        curl -LsSf https://astral.sh/uv/install.sh | run_priv env UV_INSTALL_DIR="${UV_INSTALL_DIR}" sh
    fi
    if [[ ! -x "${uv_bin}" ]]; then
        die "uv binary not found after installation (expected at ${uv_bin})"
    fi

    run_priv install -d -m 0755 \
        "${MLGATES_OPT_DIR}" \
        "${MLGATES_OPT_DIR}/python" \
        "${MLGATES_ETC_DIR}" \
        "${MLGATES_VAR_DIR}" \
        "${MLGATES_VAR_DIR}/snapshot" \
        "${NODE_EXPORTER_TEXTFILE_DIR}"

    local repo_link="${MLGATES_ETC_DIR}/ml-infra"
    if [[ "${PROJECT_ROOT}" != "${repo_link}" ]]; then
        if run_priv test -d "${repo_link}" && ! run_priv test -L "${repo_link}"; then
            local existing_git_root=""
            existing_git_root="$(git -C "${repo_link}" rev-parse --show-toplevel 2>/dev/null || true)"
            if [[ -n "${existing_git_root}" && "${existing_git_root}" != "${PROJECT_ROOT}" ]]; then
                warn "${repo_link} is an existing directory (git root: ${existing_git_root}), leaving it instead of linking ${PROJECT_ROOT}."
            else
                warn "${repo_link} is an existing directory; leaving it in place."
            fi
        else
            run_priv ln -sfn "${PROJECT_ROOT}" "${repo_link}"
            log "Linked ${repo_link} -> ${PROJECT_ROOT}"
        fi
    fi

    ensure_git_safe_directory "${PROJECT_ROOT}"
    if [[ "${PROJECT_ROOT}" != "${repo_link}" ]]; then
        ensure_git_safe_directory "${repo_link}"
    fi

    if ! run_priv test -x "${MLGATES_OPT_DIR}/.venv/bin/python"; then
        log "Creating virtualenv at ${MLGATES_OPT_DIR}/.venv (Python 3.12 under ${MLGATES_OPT_DIR}/python)..."
        run_priv env UV_PYTHON_INSTALL_DIR="${MLGATES_OPT_DIR}/python" \
            "${uv_bin}" venv "${MLGATES_OPT_DIR}/.venv" --python 3.12
    fi

    log "Syncing dependencies into ${MLGATES_OPT_DIR}/.venv..."
    run_priv env \
        UV_PROJECT_ENVIRONMENT="${MLGATES_OPT_DIR}/.venv" \
        UV_PYTHON_INSTALL_DIR="${MLGATES_OPT_DIR}/python" \
        "${uv_bin}" sync --locked --no-dev --project "${PROJECT_ROOT}"

    run_priv chmod -R a+rX "${MLGATES_OPT_DIR}/python"
}

stage_keys() {
    require_non_root
    local ssh_dir="${MLGATES_ETC_DIR}/ssh"
    run_priv install -d -m 0700 "${ssh_dir}"

    local control_key="${ssh_dir}/id_ed25519"
    local backup_key="${ssh_dir}/backup_sftp_ed25519"

    if ! run_priv test -f "${control_key}"; then
        log "Generating control SSH key at ${control_key}..."
        run_priv ssh-keygen -t ed25519 -N "" -f "${control_key}" -C "ml-gates-control"
        run_priv chmod 0600 "${control_key}"
        if run_priv test -f "${control_key}.pub"; then
            run_priv chmod 0644 "${control_key}.pub"
        fi
    else
        log "Control SSH key already exists at ${control_key}."
    fi

    if ! run_priv test -f "${backup_key}"; then
        log "Generating backup SFTP SSH key at ${backup_key}..."
        run_priv ssh-keygen -t ed25519 -N "" -f "${backup_key}" -C "ml-gates-backup"
        run_priv chmod 0600 "${backup_key}"
        if run_priv test -f "${backup_key}.pub"; then
            run_priv chmod 0644 "${backup_key}.pub"
        fi
    else
        log "Backup SFTP SSH key already exists at ${backup_key}."
    fi

    printf '\n=== Public SSH Keys ===\n'
    printf 'Control key (%s.pub):\n' "${control_key}"
    run_priv cat "${control_key}.pub"
    printf 'Backup SFTP key (%s.pub):\n' "${backup_key}"
    run_priv cat "${backup_key}.pub"
    printf '\nIMPORTANT: Back up %s (private key) and RESTIC_PASSWORD in an external password manager!\n\n' "${backup_key}"
}

stage_env() {
    require_non_root
    local env_file="${MLGATES_ETC_DIR}/env"
    run_priv install -d -m 0755 "${MLGATES_ETC_DIR}"

    if run_priv test -e "${env_file}"; then
        log "${env_file} already exists; leaving untouched."
        return 0
    fi

    local content
    content="$(render_env)"
    write_file_priv "${env_file}" "0600" "${content}"$'\n' "root:root"
    log "Created ${env_file} (mode 0600)."
}

stage_bootstrap() {
    stage_preflight
    stage_packages
    stage_python
    stage_keys
    stage_env

    cat <<EOF

Bootstrap complete. Next steps:
  1. Edit secrets and IDs (keep DISCORD_TOKEN=pending-discord-setup until Discord is ready):
       sudo vim ${MLGATES_ETC_DIR}/env
  2. Configure UGREEN NAS mount (${NAS_ADMIN_DIR}) and verify no_root_squash:
       just gates-nas
  3. Register ${MLGATES_ETC_DIR}/ssh/backup_sftp_ed25519.pub on the remote SFTP host, then init restic:
       just gates-backup-init
  4. Configure and start Prometheus / Node Exporter / Alertmanager:
       just gates-monitoring
  5. Verify config, Tailscale OAuth, NAS, and backups:
       just gates-check
  6. Add machines to machines.yaml and onboard them:
       vim ${PROJECT_ROOT}/machines.yaml
       just ctl machine sync
       just ctl machine onboard <machine-name>
  7. Once Discord Bot/channels/webhook are configured in ${MLGATES_ETC_DIR}/env:
       just gates-monitoring
       just gates-enable
EOF
}

stage_nas() {
    require_non_root
    load_env_file || true

    local py_exe
    py_exe="$(python_bin)"
    local env_name="${ML_GATES_ENV:-prod}"
    local config_path="${PROJECT_ROOT}/config/${env_name}.toml"

    local nas_export="${MLGATES_PATHS__NAS_EXPORT:-}"
    if [[ -z "${nas_export}" ]]; then
        if [[ ! -f "${config_path}" ]]; then
            die "Cannot resolve nas_export: ${config_path} not found and MLGATES_PATHS__NAS_EXPORT is unset."
        fi
        nas_export="$("${py_exe}" -c 'import sys, tomllib; data = tomllib.loads(open(sys.argv[1], encoding="utf-8").read()); print(data.get("paths", {}).get("nas_export") or "")' "${config_path}")"
    fi
    if [[ -z "${nas_export}" || "${nas_export}" != *:* ]]; then
        die "Invalid or empty nas_export: '${nas_export}'"
    fi

    local nas_host="${nas_export%%:*}"
    log "Checking NFS exports on ${nas_host}..."
    showmount -e "${nas_host}"

    local fstab_line="${nas_export} ${NAS_ADMIN_DIR} nfs vers=3,hard,_netdev,nofail,x-systemd.automount 0 0"
    local current_fstab=""
    if run_priv test -f "${FSTAB_PATH}"; then
        current_fstab="$(run_priv cat "${FSTAB_PATH}")"
    fi

    local updated_fstab
    updated_fstab="$("${py_exe}" -c '
import sys

existing = sys.stdin.read()
mountpoint = sys.argv[1]
desired = sys.argv[2]
kept = []
for line in existing.splitlines():
    stripped = line.strip()
    if stripped and not stripped.startswith("#"):
        parts = stripped.split()
        if len(parts) >= 2 and parts[1] == mountpoint:
            continue
    kept.append(line)
kept.append(desired)
print("\n".join(kept))
' "${NAS_ADMIN_DIR}" "${fstab_line}" <<<"${current_fstab}")"
    write_file_priv "${FSTAB_PATH}" "0644" "${updated_fstab}"$'\n' "root:root"

    run_priv install -d -m 0755 "${NAS_ADMIN_DIR}"
    run_priv systemctl daemon-reload
    run_priv systemctl restart remote-fs.target
    if ! mountpoint -q "${NAS_ADMIN_DIR}" >/dev/null 2>&1; then
        run_priv mount "${NAS_ADMIN_DIR}"
    fi

    local probe_file="${NAS_ADMIN_DIR}/.root_squash_check"
    run_priv rm -f "${probe_file}"
    run_priv touch "${probe_file}"
    local owner_uid
    owner_uid="$(run_priv stat -c '%u' "${probe_file}")"
    run_priv rm -f "${probe_file}"
    if [[ "${owner_uid}" != "0" ]]; then
        printf 'ERROR: %s is root-squashed (probe owner uid=%s, expected 0).\n' "${NAS_ADMIN_DIR}" "${owner_uid}" >&2
        printf 'Configure UGREEN NAS NFS permissions for %s with 2 rules:\n' "${nas_export}" >&2
        printf '  1. 192.168.200.0/24     -> Read/Write, Squash: root_squash\n' >&2
        printf '  2. 192.168.200.2 (this) -> Read/Write, Squash: no_root_squash\n' >&2
        exit 1
    fi
    log "Verified no_root_squash on ${NAS_ADMIN_DIR}."

    if getent group mlusers >/dev/null 2>&1; then
        local existing_gid
        existing_gid="$(getent group mlusers | cut -d: -f3)"
        if [[ "${existing_gid}" != "19999" ]]; then
            die "Group 'mlusers' already exists with gid=${existing_gid}, expected 19999."
        fi
    else
        run_priv groupadd -f -g 19999 mlusers
    fi

    run_priv install -d -m 0755 "${NAS_ADMIN_DIR}/users"
    run_priv install -d -m 3775 "${NAS_ADMIN_DIR}/datasets"
    run_priv install -d -m 0700 "${NAS_ADMIN_DIR}/backup" "${NAS_ADMIN_DIR}/backup/ml-gates"
    if can_set_owner; then
        run_priv chown root:root "${NAS_ADMIN_DIR}/users" "${NAS_ADMIN_DIR}/backup" "${NAS_ADMIN_DIR}/backup/ml-gates"
        run_priv chown root:19999 "${NAS_ADMIN_DIR}/datasets"
    fi
    run_priv chmod 0755 "${NAS_ADMIN_DIR}/users"
    run_priv chmod 3775 "${NAS_ADMIN_DIR}/datasets"
    run_priv chmod 0700 "${NAS_ADMIN_DIR}/backup/ml-gates"
    log "NAS directories ready under ${NAS_ADMIN_DIR}."
}

stage_backup_init() {
    require_non_root
    load_env_file || die "Missing ${MLGATES_ETC_DIR}/env. Run './install.sh env' first."

    if [[ -z "${RESTIC_PASSWORD:-}" ]]; then
        die "RESTIC_PASSWORD is empty in ${MLGATES_ETC_DIR}/env. Set it before running backup-init."
    fi

    local py_exe="${MLGATES_OPT_DIR}/.venv/bin/python"
    local mlgatectl_bin="${MLGATES_OPT_DIR}/.venv/bin/mlgatectl"
    if ! run_priv test -x "${py_exe}" || ! run_priv test -x "${mlgatectl_bin}"; then
        die "Control-plane virtualenv missing under ${MLGATES_OPT_DIR}/.venv. Run './install.sh python' first."
    fi

    local env_name="${ML_GATES_ENV:-prod}"

    local resolved_lines
    resolved_lines="$(run_with_env_priv "${py_exe}" -c '
import sys
from pathlib import Path
from urllib.parse import urlsplit
from mlgate_adapters.config import load_settings

settings = load_settings(env=sys.argv[1], config_dir=Path(sys.argv[2]) / "config")
local_repo = str(settings.backup.local_repo or "")
remote_repo = str(settings.backup.remote_repo or "")
sftp_key = str(settings.ssh.backup_sftp_key_path or "")

sftp_target = ""
sftp_port = ""
if remote_repo.startswith("sftp://"):
    parsed = urlsplit(remote_repo)
    if not parsed.hostname or not parsed.path:
        sys.stderr.write(f"Invalid sftp URL remote_repo: {remote_repo!r}\n")
        sys.exit(1)
    sftp_target = f"{parsed.username}@{parsed.hostname}" if parsed.username else parsed.hostname
    sftp_port = str(parsed.port or "")
elif remote_repo.startswith("sftp:"):
    spec = remote_repo.removeprefix("sftp:")
    if ":" not in spec:
        sys.stderr.write(f"Invalid sftp remote_repo: {remote_repo!r}\n")
        sys.exit(1)
    sftp_target, remote_path = spec.split(":", 1)
    if not sftp_target or not remote_path:
        sys.stderr.write(f"Invalid sftp remote_repo: {remote_repo!r}\n")
        sys.exit(1)

print(local_repo)
print(remote_repo)
print(sftp_key)
print(sftp_target)
print(sftp_port)
' "${env_name}" "${PROJECT_ROOT}")"

    local local_repo remote_repo backup_sftp_key_path sftp_target sftp_port
    {
        IFS= read -r local_repo
        IFS= read -r remote_repo
        IFS= read -r backup_sftp_key_path
        IFS= read -r sftp_target
        IFS= read -r sftp_port
    } <<<"${resolved_lines}"

    if [[ -z "${local_repo}" && -z "${remote_repo}" ]]; then
        die "Both backup.local_repo and backup.remote_repo are unset."
    fi

    if [[ -n "${remote_repo}" && "${remote_repo}" == sftp:* ]]; then
        local sftp_test_opts=(-b -)
        if [[ -n "${backup_sftp_key_path}" ]]; then
            if ! run_priv test -f "${backup_sftp_key_path}"; then
                die "Backup SFTP private key not found: ${backup_sftp_key_path}"
            fi
            sftp_test_opts+=(-i "${backup_sftp_key_path}" -o IdentitiesOnly=yes)
        fi
        if [[ -n "${sftp_port}" ]]; then
            sftp_test_opts+=(-P "${sftp_port}")
        fi
        sftp_test_opts+=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)

        log "Testing SFTP access to ${sftp_target}${sftp_port:+:${sftp_port}}..."
        if ! printf 'pwd\n' | run_priv sftp "${sftp_test_opts[@]}" "${sftp_target}" >/dev/null; then
            local pub_hint="${backup_sftp_key_path:+${backup_sftp_key_path}.pub}"
            pub_hint="${pub_hint:-${MLGATES_ETC_DIR}/ssh/backup_sftp_ed25519.pub}"
            printf 'ERROR: Cannot authenticate to %s over SFTP.\n' "${sftp_target}" >&2
            printf 'Authorize the backup public key and re-run:\n' >&2
            printf '  sudo ssh-copy-id%s -i %s %s\n' "${sftp_port:+ -p ${sftp_port}}" "${pub_hint}" "${sftp_target}" >&2
            exit 1
        fi
    fi

    if [[ -n "${local_repo}" ]]; then
        if ! run_priv test -f "${local_repo}/config"; then
            log "Initializing local restic repository: ${local_repo}"
            run_priv install -d -m 0700 "${local_repo}"
            run_with_env_priv restic -r "${local_repo}" init
        else
            log "Local restic repository already initialized: ${local_repo}"
        fi
    fi

    if [[ -n "${remote_repo}" ]]; then
        if [[ "${remote_repo}" == sftp:* ]]; then
            local sftp_args=""
            if [[ -n "${backup_sftp_key_path}" ]]; then
                local quoted_key
                quoted_key="$(printf '%q' "${backup_sftp_key_path}")"
                sftp_args="-i ${quoted_key} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
            else
                sftp_args="-o BatchMode=yes -o StrictHostKeyChecking=accept-new"
            fi
            if ! run_with_env_priv restic -o "sftp.args=${sftp_args}" -r "${remote_repo}" cat config >/dev/null 2>&1; then
                log "Initializing remote restic repository: ${remote_repo}"
                run_with_env_priv restic -o "sftp.args=${sftp_args}" -r "${remote_repo}" init
            else
                log "Remote restic repository already initialized: ${remote_repo}"
            fi
        else
            if ! run_with_env_priv restic -r "${remote_repo}" cat config >/dev/null 2>&1; then
                log "Initializing remote restic repository: ${remote_repo}"
                run_with_env_priv restic -r "${remote_repo}" init
            else
                log "Remote restic repository already initialized: ${remote_repo}"
            fi
        fi
    fi

    log "Running initial backup via mlgatectl..."
    local backup_json
    backup_json="$(run_with_env_priv "${mlgatectl_bin}" --env "${env_name}" backup --json)"
    printf '%s\n' "${backup_json}"

    "${py_exe}" -c '
import json, sys
payload = json.loads(sys.argv[1])
res = payload.get("result") or {}
if not payload.get("ok") or not res.get("local_ok") or not res.get("remote_ok"):
    sys.stderr.write(f"Backup verification failed: {payload}\n")
    sys.exit(1)
' "${backup_json}"
}

stage_monitoring() {
    require_non_root
    load_env_file || true

    run_priv install -d -m 0755 \
        "${PROMETHEUS_ETC_DIR}/targets" \
        "${PROMETHEUS_ETC_DIR}/rules" \
        "${NODE_EXPORTER_TEXTFILE_DIR}"

    if ! run_priv test -f "${PROMETHEUS_ETC_DIR}/targets/mlgate.json"; then
        write_file_priv "${PROMETHEUS_ETC_DIR}/targets/mlgate.json" "0644" $'[]\n' "root:root"
    fi

    local rules_src="${PROJECT_ROOT}/alerts/mlgate.rules.yml"
    if [[ ! -f "${rules_src}" ]]; then
        die "Alert rules file not found: ${rules_src}"
    fi
    write_file_priv "${PROMETHEUS_ETC_DIR}/rules/mlgate.rules.yml" "0644" "$(cat "${rules_src}")"$'\n' "root:root"

    write_file_priv "${PROMETHEUS_ETC_DIR}/prometheus.yml" "0644" "$(render_prometheus)"$'\n' "root:root"
    write_file_priv "${DEFAULT_ETC_DIR}/prometheus" "0644" $'ARGS="--storage.tsdb.retention.time=2d --web.enable-lifecycle"\n' "root:root"
    write_file_priv "${DEFAULT_ETC_DIR}/prometheus-node-exporter" "0644" "ARGS=\"--collector.textfile.directory=${NODE_EXPORTER_TEXTFILE_DIR}\""$'\n' "root:root"

    local am_owner="root:root"
    local am_mode="0644"
    if getent group prometheus >/dev/null 2>&1; then
        am_owner="root:prometheus"
        am_mode="0640"
    fi
    write_file_priv "${PROMETHEUS_ETC_DIR}/alertmanager.yml" "${am_mode}" "$(render_alertmanager)"$'\n' "${am_owner}"

    run_priv systemctl daemon-reload
    run_priv systemctl enable prometheus-node-exporter prometheus prometheus-alertmanager
    run_priv systemctl restart prometheus-node-exporter prometheus prometheus-alertmanager
    log "Monitoring services configured and restarted."
}

stage_check() {
    require_non_root
    load_env_file || die "Missing ${MLGATES_ETC_DIR}/env. Run './install.sh env' first."

    local env_name="${ML_GATES_ENV:-prod}"
    local mlgatectl_bin="${MLGATES_OPT_DIR}/.venv/bin/mlgatectl"
    if ! run_priv test -x "${mlgatectl_bin}"; then
        die "mlgatectl not found at ${mlgatectl_bin}. Run './install.sh python' first."
    fi

    log "1/4 Checking configuration..."
    run_with_env_priv "${mlgatectl_bin}" --env "${env_name}" check-config

    log "2/4 Checking Tailscale OAuth..."
    run_with_env_priv "${mlgatectl_bin}" --env "${env_name}" check-tailscale

    log "3/4 Checking NAS mount at ${NAS_ADMIN_DIR}..."
    if ! run_priv test -d "${NAS_ADMIN_DIR}" || ! mountpoint -q "${NAS_ADMIN_DIR}" >/dev/null 2>&1; then
        die "${NAS_ADMIN_DIR} is not mounted. Run './install.sh nas' first."
    fi
    for subdir in users datasets backup/ml-gates; do
        if ! run_priv test -d "${NAS_ADMIN_DIR}/${subdir}"; then
            die "Missing expected NAS directory: ${NAS_ADMIN_DIR}/${subdir}"
        fi
    done
    log "NAS mount OK (${NAS_ADMIN_DIR})."

    log "4/4 Running restic backup check..."
    local py_exe
    py_exe="$(python_bin)"
    local backup_json
    backup_json="$(run_with_env_priv "${mlgatectl_bin}" --env "${env_name}" backup --json)"
    printf '%s\n' "${backup_json}"
    "${py_exe}" -c '
import json, sys
payload = json.loads(sys.argv[1])
res = payload.get("result") or {}
if not payload.get("ok") or not res.get("local_ok") or not res.get("remote_ok"):
    sys.stderr.write(f"Backup check failed: {payload}\n")
    sys.exit(1)
' "${backup_json}"

    if [[ -z "${DISCORD_TOKEN:-}" || "${DISCORD_TOKEN}" == "pending-discord-setup" ]]; then
        printf '\nDiscord status: PENDING (DISCORD_TOKEN=%s). Configure Discord in %s, then run:\n  just gates-monitoring\n  just gates-enable\n' \
            "${DISCORD_TOKEN:-<empty>}" "${MLGATES_ETC_DIR}/env"
    else
        printf '\nDiscord status: READY. Run "just gates-enable" to enable and start ml-gates.service.\n'
    fi
}

stage_services() {
    require_non_root
    load_env_file || die "Missing ${MLGATES_ETC_DIR}/env. Run './install.sh env' first."

    if [[ -z "${DISCORD_TOKEN:-}" || "${DISCORD_TOKEN}" == "pending-discord-setup" ]]; then
        die "Refusing to enable ml-gates.service: DISCORD_TOKEN in ${MLGATES_ETC_DIR}/env is '${DISCORD_TOKEN:-<empty>}'. Set a real Discord Bot token first."
    fi

    local unit_path="${SYSTEMD_UNIT_DIR}/ml-gates.service"
    write_file_priv "${unit_path}" "0644" "$(render_unit)"$'\n' "root:root"
    local unit_changed="${_LAST_WRITE_CHANGED}"

    run_priv systemctl daemon-reload
    run_priv systemctl enable --now ml-gates.service
    if [[ "${unit_changed}" -eq 1 ]]; then
        run_priv systemctl restart ml-gates.service
    fi
    run_priv systemctl is-active --quiet ml-gates.service
    log "ml-gates.service is enabled and active."
}

main() {
    local stage="${1:-bootstrap}"
    case "${stage}" in
        -h|--help|help)
            usage
            exit 0
            ;;
        bootstrap)
            stage_bootstrap
            ;;
        preflight)
            stage_preflight
            ;;
        packages)
            stage_packages
            ;;
        python)
            stage_python
            ;;
        keys)
            stage_keys
            ;;
        env)
            stage_env
            ;;
        nas)
            stage_nas
            ;;
        backup-init)
            stage_backup_init
            ;;
        monitoring)
            stage_monitoring
            ;;
        check)
            stage_check
            ;;
        services)
            stage_services
            ;;
        render)
            shift || true
            stage_render "${1:-}"
            ;;
        *)
            printf 'Unknown stage: %s\n\n' "${stage}" >&2
            usage >&2
            exit 1
            ;;
    esac
}

main "$@"
