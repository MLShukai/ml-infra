#!/usr/bin/env bash
set -euo pipefail
shopt -u patsub_replacement 2>/dev/null || true

# Append sbin dirs so Debian non-root operators find showmount while
# keeping caller PATH (including test fake-bin shims) ahead of system paths.
PATH="${PATH}:/usr/local/sbin:/usr/sbin:/sbin"
export PATH

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="${PROJECT_ROOT:-${SCRIPT_DIR}}"

SUDO="${SUDO-sudo}"
ALLOW_ROOT="${ALLOW_ROOT:-0}"
MLGATE_ETC_DIR="${MLGATE_ETC_DIR:-/etc/ml-gate}"
MLGATE_OPT_DIR="${MLGATE_OPT_DIR:-/opt/ml-gate}"
MLGATE_VAR_DIR="${MLGATE_VAR_DIR:-/var/lib/ml-gate}"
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
  python                      Install uv, create /opt/ml-gate/.venv, link repo
  keys                        Generate /etc/ml-gate/ssh Ed25519 control & backup keys
  env                         Create /etc/ml-gate/env template (0600, never overwrites)
  nas                         Configure /nas-admin NFS mount, verify no_root_squash, backup dir
  backup-init                 Verify SFTP backup SSH, init local & remote restic repos
  monitoring                  Configure and restart Prometheus, Node Exporter, Alertmanager
  check                       Validate config, Tailscale, NAS mount, backup, Discord state
  services                    Enable and start ml-gate.service (requires DISCORD_TOKEN)
  discord [dev|prod|status]   Show or hot-switch active Discord profile (dev <-> prod)
  render <target>             Print rendered config to stdout without modifying system
                              Targets: env | discord-env | unit | prometheus | prometheus-default | prometheus-dropin | alertmanager | alertmanager-default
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

read_single_env_priv() {
    local target="$1"
    if [[ -r "${target}" ]]; then
        cat "${target}"
        return 0
    fi
    if run_priv test -f "${target}"; then
        run_priv cat "${target}"
        return 0
    fi
    return 1
}

read_env_priv() {
    local base_content=""
    local discord_content=""
    if ! base_content="$(read_single_env_priv "${MLGATE_ETC_DIR}/env")"; then
        return 1
    fi
    printf '%s\n' "${base_content}"
    if discord_content="$(read_single_env_priv "${MLGATE_ETC_DIR}/discord.env")"; then
        printf '%s\n' "${discord_content}"
    fi
    return 0
}

unset_discord_env_vars() {
    unset DISCORD_TOKEN DISCORD_ALERT_WEBHOOK_URL \
        MLGATE_DISCORD__GUILD_ID MLGATE_DISCORD__ROLE_USER MLGATE_DISCORD__ROLE_ADMIN \
        MLGATE_DISCORD__CHANNEL_STATUS MLGATE_DISCORD__CHANNEL_ACTIVITY \
        MLGATE_DISCORD__CHANNEL_GENERAL MLGATE_DISCORD__CHANNEL_README \
        MLGATE_DISCORD__CHANNEL_ADMIN \
        MLGATE_DISCORD__CHANNEL_ALERTS MLGATE_DOCS__USER_GUIDE_URL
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
    local env_file="${MLGATE_ETC_DIR}/env"
    local discord_env_file="${MLGATE_ETC_DIR}/discord.env"
    if run_priv test -f "${env_file}"; then
        run_priv bash -c '
            set -euo pipefail
            env_file="$1"
            discord_env_file="$2"
            shift 2
            printf -v sq "\047"
            printf -v cr "\r"
            for f in "${env_file}" "${discord_env_file}"; do
                [[ -f "${f}" ]] || continue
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
                done < "${f}"
            done
            unset MLGATE_ETC_DIR MLGATE_OPT_DIR MLGATE_VAR_DIR
            exec "$@"
        ' _ "${env_file}" "${discord_env_file}" "$@"
    else
        run_priv env -u MLGATE_ETC_DIR -u MLGATE_OPT_DIR -u MLGATE_VAR_DIR "$@"
    fi
}

python_bin() {
    if [[ -x "${MLGATE_OPT_DIR}/.venv/bin/python" ]] || run_priv test -x "${MLGATE_OPT_DIR}/.venv/bin/python"; then
        printf '%s\n' "${MLGATE_OPT_DIR}/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        command -v python3
    else
        die "Neither ${MLGATE_OPT_DIR}/.venv/bin/python nor python3 is available"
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
# Environment configuration for ml-gate (/etc/ml-gate/env, mode 0600)
# Secrets live ONLY in this file (never in git or config/*.toml).
# Parsed literally as KEY=VALUE (like systemd EnvironmentFile=; no shell expansion).
# Avoid leading/trailing whitespace; wrap values in matching quotes only if desired.
ML_GATE_ENV=prod

# Discord Bot token. Keep 'pending-discord-setup' until Discord is ready;
# mlgatectl, NAS, backup-init, monitoring, and node onboarding work before Discord setup.
DISCORD_TOKEN=pending-discord-setup

# Tailscale OAuth client credentials (devices:core write + device_invites)
TS_OAUTH_CLIENT_ID=
TS_OAUTH_CLIENT_SECRET=

# Restic repository encryption password (back up externally alongside backup_sftp_ed25519!)
RESTIC_PASSWORD=

# Proxmox VE root@pam password used once during node onboarding to issue API tokens
PVE_ADMIN_PASSWORD=

# Optional Discord IDs (or configure under [discord] in config/prod.toml)
# MLGATE_DISCORD__GUILD_ID=
# MLGATE_DISCORD__ROLE_USER=
# MLGATE_DISCORD__ROLE_ADMIN=
# MLGATE_DISCORD__CHANNEL_STATUS=
# MLGATE_DISCORD__CHANNEL_ACTIVITY=
# MLGATE_DISCORD__CHANNEL_GENERAL=
# MLGATE_DISCORD__CHANNEL_README=
# MLGATE_DISCORD__CHANNEL_ADMIN=
# MLGATE_DISCORD__CHANNEL_ALERTS=
# MLGATE_DOCS__USER_GUIDE_URL=

# Optional Alertmanager Discord webhook URL (leave unset/commented until Discord is configured)
# DISCORD_ALERT_WEBHOOK_URL=
EOF
}

render_discord_env() {
    local profile_label="${1:-dev/prod}"
    cat <<EOF
# Discord connection profile (${profile_label}) for ml-gate (mode 0600)
# Switch active profile via: just gate-discord dev   or   just gate-discord prod
# Secrets live ONLY in /etc/ml-gate/*.env (never in git or config/*.toml).
DISCORD_TOKEN=pending-discord-setup

# Discord guild, role, and channel IDs
# MLGATE_DISCORD__GUILD_ID=
# MLGATE_DISCORD__ROLE_USER=
# MLGATE_DISCORD__ROLE_ADMIN=
# MLGATE_DISCORD__CHANNEL_STATUS=
# MLGATE_DISCORD__CHANNEL_ACTIVITY=
# MLGATE_DISCORD__CHANNEL_GENERAL=
# MLGATE_DISCORD__CHANNEL_README=
# MLGATE_DISCORD__CHANNEL_ADMIN=
# MLGATE_DISCORD__CHANNEL_ALERTS=
# MLGATE_DOCS__USER_GUIDE_URL=

# Alertmanager Discord webhook URL for #alerts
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
Description=ml-gate control plane (Discord bot, HTTP install server, and periodic scheduler)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${MLGATE_ETC_DIR}/ml-infra
Environment=PATH=${unit_path}:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=ML_GATE_ENV=prod
Environment=UV_PROJECT_ENVIRONMENT=${MLGATE_OPT_DIR}/.venv
Environment=UV_PYTHON_INSTALL_DIR=${MLGATE_OPT_DIR}/python
EnvironmentFile=${MLGATE_ETC_DIR}/env
EnvironmentFile=-${MLGATE_ETC_DIR}/discord.env
ExecStart=${MLGATE_OPT_DIR}/.venv/bin/ml-gate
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
  - job_name: "pve_node"
    file_sd_configs:
      - files:
          - "${PROMETHEUS_ETC_DIR}/targets/pve_nodes.json"
        refresh_interval: 30s
  - job_name: "ml_vm"
    file_sd_configs:
      - files:
          - "${PROMETHEUS_ETC_DIR}/targets/ml_vms.json"
        refresh_interval: 30s
  - job_name: "ml-gate"
    honor_labels: true
    static_configs:
      - targets:
          - "127.0.0.1:9100"
        labels:
          node: "ml-gate"
EOF
}

render_alertmanager() {
    local webhook_set="${DISCORD_ALERT_WEBHOOK_URL+set}"
    local webhook_val="${DISCORD_ALERT_WEBHOOK_URL:-}"
    local role_set="${MLGATE_DISCORD__ROLE_ADMIN+set}"
    local role_val="${MLGATE_DISCORD__ROLE_ADMIN:-}"

    local env_file="${MLGATE_ETC_DIR}/env"
    local env_content=""
    if [[ -r "${env_file}" ]] || { [[ -z "${webhook_set}" || -z "${role_set}" ]] && [[ -e "${env_file}" || ( -n "${SUDO}" && "${EUID}" -ne 0 ) ]]; }; then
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
        MLGATE_DISCORD__ROLE_ADMIN="${role_val}"
    fi

    local webhook="${DISCORD_ALERT_WEBHOOK_URL:-}"
    local role_admin="${MLGATE_DISCORD__ROLE_ADMIN:-}"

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
        - alertname="NodeDown"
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
        title: '{{ if eq .Status "firing" }}[CRITICAL]{{ else }}[RESOLVED]{{ end }} NodeDown'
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
        - alertname="NodeDown"
      receiver: "discord-alerts-admin"

receivers:
  - name: "discord-alerts"

  - name: "discord-alerts-admin"
EOF
    fi
}

_prometheus_runtime_dir_rel() {
    local tsdb_path="${1:-}"
    if [[ "${tsdb_path}" != /run/* ]]; then
        return 0
    fi
    local rel="${tsdb_path#/run/}"
    while [[ "${rel}" == */ ]]; do
        rel="${rel%/}"
    done
    if [[ -z "${rel}" || "${rel}" =~ [[:space:]] ]]; then
        return 0
    fi
    local seg
    local -a segs=()
    IFS='/' read -r -a segs <<<"${rel}"
    for seg in "${segs[@]}"; do
        if [[ -z "${seg}" || "${seg}" == "." || "${seg}" == ".." ]]; then
            return 0
        fi
    done
    printf '%s\n' "${rel}"
}

render_prometheus_default() {
    local tsdb_set="${PROMETHEUS_TSDB_PATH+set}"
    local tsdb_val="${PROMETHEUS_TSDB_PATH:-}"
    local size_set="${PROMETHEUS_TSDB_RETENTION_SIZE+set}"
    local size_val="${PROMETHEUS_TSDB_RETENTION_SIZE:-}"

    if [[ -z "${tsdb_set}" || -z "${size_set}" ]]; then
        local env_file="${MLGATE_ETC_DIR}/env"
        local env_content=""
        if [[ -r "${env_file}" ]] || { [[ -e "${env_file}" || ( -n "${SUDO}" && "${EUID}" -ne 0 ) ]]; }; then
            if ! env_content="$(read_env_priv 2>/dev/null)"; then
                env_content=""
            fi
        fi
        if [[ -n "${env_content}" ]]; then
            load_env_from_content "${env_content}"
        fi
        if [[ -n "${tsdb_set}" ]]; then
            PROMETHEUS_TSDB_PATH="${tsdb_val}"
        fi
        if [[ -n "${size_set}" ]]; then
            PROMETHEUS_TSDB_RETENTION_SIZE="${size_val}"
        fi
    fi

    local retention_size="${PROMETHEUS_TSDB_RETENTION_SIZE:-1GB}"
    local prom_args="--storage.tsdb.retention.time=2d --storage.tsdb.retention.size=${retention_size} --web.enable-lifecycle"
    if [[ -n "${PROMETHEUS_TSDB_PATH:-}" ]]; then
        prom_args="--storage.tsdb.path=${PROMETHEUS_TSDB_PATH} ${prom_args}"
    fi
    printf 'ARGS="%s"\n' "${prom_args}"
}

render_prometheus_dropin() {
    local tsdb_set="${PROMETHEUS_TSDB_PATH+set}"
    local tsdb_val="${PROMETHEUS_TSDB_PATH:-}"
    if [[ -z "${tsdb_set}" ]]; then
        local env_file="${MLGATE_ETC_DIR}/env"
        local env_content=""
        if [[ -r "${env_file}" ]] || { [[ -e "${env_file}" || ( -n "${SUDO}" && "${EUID}" -ne 0 ) ]]; }; then
            if ! env_content="$(read_env_priv 2>/dev/null)"; then
                env_content=""
            fi
        fi
        if [[ -n "${env_content}" ]]; then
            load_env_from_content "${env_content}"
        fi
        tsdb_val="${PROMETHEUS_TSDB_PATH:-}"
    fi

    local rel
    rel="$(_prometheus_runtime_dir_rel "${tsdb_val}")"
    if [[ -z "${rel}" ]]; then
        return 0
    fi
    cat <<EOF
[Service]
RuntimeDirectory=${rel}
RuntimeDirectoryPreserve=yes
EOF
}

render_alertmanager_default() {
    printf '%s\n' 'ARGS="--cluster.listen-address="'
}

_write_alertmanager_config() {
    local am_owner="root:root"
    local am_mode="0644"
    if getent group prometheus >/dev/null 2>&1; then
        am_owner="root:prometheus"
        am_mode="0640"
    fi
    write_file_priv "${PROMETHEUS_ETC_DIR}/alertmanager.yml" "${am_mode}" "$(render_alertmanager)"$'\n' "${am_owner}"
}

stage_render() {
    local target="${1:-}"
    case "${target}" in
        env) render_env ;;
        discord-env) render_discord_env ;;
        unit) render_unit ;;
        prometheus) render_prometheus ;;
        prometheus-default) render_prometheus_default ;;
        prometheus-dropin) render_prometheus_dropin ;;
        alertmanager) render_alertmanager ;;
        alertmanager-default) render_alertmanager_default ;;
        *)
            die "Unknown render target '${target}'. Expected: env | discord-env | unit | prometheus | prometheus-default | prometheus-dropin | alertmanager | alertmanager-default"
            ;;
    esac
}

_check_tailscale_subnet_routes() {
    local ts_status_json=""
    local ts_prefs_json=""
    ts_status_json="$(tailscale status --json 2>/dev/null || true)"
    ts_prefs_json="$(tailscale debug prefs 2>/dev/null || true)"

    local missing_routes=""
    local py_exe=""
    if [[ -x "${MLGATE_OPT_DIR}/.venv/bin/python" ]]; then
        py_exe="${MLGATE_OPT_DIR}/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
        py_exe="$(command -v python3)"
    fi

    if [[ -n "${py_exe}" && ( -n "${ts_status_json}" || -n "${ts_prefs_json}" ) ]]; then
        missing_routes="$("${py_exe}" -c '
import json, sys

expected = ("192.168.201.0/24", "192.168.202.0/24", "192.168.203.0/24")
found = set()

for raw in (sys.argv[1], sys.argv[2]):
    if not raw.strip():
        continue
    try:
        data = json.loads(raw)
    except ValueError:
        continue
    if not isinstance(data, dict):
        continue
    for key in ("AdvertiseRoutes", "PrimaryRoutes", "AllowedIPs"):
        vals = data.get(key)
        if isinstance(vals, list):
            found.update(str(v) for v in vals)
    self_node = data.get("Self")
    if isinstance(self_node, dict):
        for key in ("PrimaryRoutes", "AllowedIPs"):
            vals = self_node.get(key)
            if isinstance(vals, list):
                found.update(str(v) for v in vals)

missing = [r for r in expected if r not in found]
print(",".join(missing))
' "${ts_status_json}" "${ts_prefs_json}" 2>/dev/null || true)"
    fi

    if [[ -z "${ts_status_json}" && -z "${ts_prefs_json}" ]]; then
        missing_routes="192.168.201.0/24,192.168.202.0/24,192.168.203.0/24"
    elif [[ -z "${py_exe}" ]]; then
        local combined="${ts_status_json}"$'\n'"${ts_prefs_json}"
        local route
        for route in 192.168.201.0/24 192.168.202.0/24 192.168.203.0/24; do
            if ! grep -Fq -- "${route}" <<<"${combined}"; then
                missing_routes="${missing_routes:+${missing_routes},}${route}"
            fi
        done
    fi

    if [[ -n "${missing_routes}" ]]; then
        warn "Tailscale Subnet Router routes (192.168.201.0/24, 192.168.202.0/24, 192.168.203.0/24) are not yet advertised (missing: ${missing_routes}). Run 'sudo tailscale up --advertise-routes=192.168.201.0/24,192.168.202.0/24,192.168.203.0/24'."
    else
        log "Tailscale Subnet Router routes OK (192.168.201.0/24, 192.168.202.0/24, 192.168.203.0/24)."
    fi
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
            _check_tailscale_subnet_routes
        fi
    else
        warn "'tailscale' command not found. Install/authenticate Tailscale before onboarding nodes."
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
        "${MLGATE_OPT_DIR}" \
        "${MLGATE_OPT_DIR}/python" \
        "${MLGATE_ETC_DIR}" \
        "${MLGATE_VAR_DIR}" \
        "${MLGATE_VAR_DIR}/snapshot" \
        "${NODE_EXPORTER_TEXTFILE_DIR}"

    local repo_link="${MLGATE_ETC_DIR}/ml-infra"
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

    if ! run_priv test -x "${MLGATE_OPT_DIR}/.venv/bin/python"; then
        log "Creating virtualenv at ${MLGATE_OPT_DIR}/.venv (Python 3.12 under ${MLGATE_OPT_DIR}/python)..."
        run_priv env UV_PYTHON_INSTALL_DIR="${MLGATE_OPT_DIR}/python" \
            "${uv_bin}" venv "${MLGATE_OPT_DIR}/.venv" --python 3.12
    fi

    log "Syncing dependencies into ${MLGATE_OPT_DIR}/.venv..."
    run_priv env \
        UV_PROJECT_ENVIRONMENT="${MLGATE_OPT_DIR}/.venv" \
        UV_PYTHON_INSTALL_DIR="${MLGATE_OPT_DIR}/python" \
        "${uv_bin}" sync --locked --no-dev --project "${PROJECT_ROOT}"

    run_priv chmod -R a+rX "${MLGATE_OPT_DIR}/python"
}

stage_keys() {
    require_non_root
    local ssh_dir="${MLGATE_ETC_DIR}/ssh"
    run_priv install -d -m 0700 "${ssh_dir}"

    local control_key="${ssh_dir}/id_ed25519"
    local backup_key="${ssh_dir}/backup_sftp_ed25519"

    if ! run_priv test -f "${control_key}"; then
        log "Generating control SSH key at ${control_key}..."
        run_priv ssh-keygen -t ed25519 -N "" -f "${control_key}" -C "ml-gate-control"
        run_priv chmod 0600 "${control_key}"
        if run_priv test -f "${control_key}.pub"; then
            run_priv chmod 0644 "${control_key}.pub"
        fi
    else
        log "Control SSH key already exists at ${control_key}."
    fi

    if ! run_priv test -f "${backup_key}"; then
        log "Generating backup SFTP SSH key at ${backup_key}..."
        run_priv ssh-keygen -t ed25519 -N "" -f "${backup_key}" -C "ml-gate-backup"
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
    local env_file="${MLGATE_ETC_DIR}/env"
    run_priv install -d -m 0755 "${MLGATE_ETC_DIR}"

    if run_priv test -e "${env_file}"; then
        log "${env_file} already exists; leaving untouched."
    else
        local content
        content="$(render_env)"
        write_file_priv "${env_file}" "0600" "${content}"$'\n' "root:root"
        log "Created ${env_file} (mode 0600)."
    fi

    local prof prof_file prof_content
    for prof in dev prod; do
        prof_file="${MLGATE_ETC_DIR}/discord.${prof}.env"
        if run_priv test -e "${prof_file}"; then
            log "${prof_file} already exists; leaving untouched."
        else
            prof_content="$(render_discord_env "${prof}")"
            write_file_priv "${prof_file}" "0600" "${prof_content}"$'\n' "root:root"
            log "Created ${prof_file} (mode 0600)."
        fi
    done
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
       sudo vim ${MLGATE_ETC_DIR}/env
  2. Configure UGREEN NAS mount (${NAS_ADMIN_DIR}) and verify no_root_squash:
       just gate-nas
  3. Register ${MLGATE_ETC_DIR}/ssh/backup_sftp_ed25519.pub on the remote SFTP host, then init restic:
       just gate-backup-init
  4. Configure and start Prometheus / Node Exporter / Alertmanager:
       just gate-monitoring
  5. Verify config, Tailscale OAuth, NAS, and backups:
       just gate-check
  6. Add Proxmox nodes to machines.yaml and onboard them:
       vim ${PROJECT_ROOT}/machines.yaml
       just ctl node sync
       just ctl node onboard <node-name>
  7. Configure dev/prod Discord profiles (${MLGATE_ETC_DIR}/discord.dev.env, discord.prod.env),
     select active profile, update Alertmanager, and start ml-gate.service:
       just gate-discord dev
       just gate-monitoring
       just gate-enable
     (Hot-switch to production Discord anytime via: just gate-discord prod)
EOF
}

stage_nas() {
    require_non_root
    local caller_nas_export_set="${MLGATE_NAS_EXPORT+set}"
    local caller_nas_export="${MLGATE_NAS_EXPORT:-}"
    load_env_file || true
    if [[ -n "${caller_nas_export_set}" ]]; then
        MLGATE_NAS_EXPORT="${caller_nas_export}"
    fi

    local py_exe
    py_exe="$(python_bin)"

    local nas_export="${MLGATE_NAS_EXPORT:-192.168.200.11:/volume1/public}"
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
        printf 'Configure UGREEN NAS NFS permissions for %s with no_root_squash for ml-gate:\n' "${nas_export}" >&2
        printf '  192.168.200.2 (ml-gate) -> Read/Write, Squash: no_root_squash\n' >&2
        exit 1
    fi
    log "Verified no_root_squash on ${NAS_ADMIN_DIR}."

    run_priv install -d -m 0700 "${NAS_ADMIN_DIR}/backup" "${NAS_ADMIN_DIR}/backup/ml-gate"
    if can_set_owner; then
        run_priv chown root:root "${NAS_ADMIN_DIR}/backup" "${NAS_ADMIN_DIR}/backup/ml-gate"
    fi
    run_priv chmod 0700 "${NAS_ADMIN_DIR}/backup" "${NAS_ADMIN_DIR}/backup/ml-gate"
    log "NAS backup directory ready at ${NAS_ADMIN_DIR}/backup/ml-gate."
}

stage_backup_init() {
    require_non_root
    load_env_file || die "Missing ${MLGATE_ETC_DIR}/env. Run './install.sh env' first."

    if [[ -z "${RESTIC_PASSWORD:-}" ]]; then
        die "RESTIC_PASSWORD is empty in ${MLGATE_ETC_DIR}/env. Set it before running backup-init."
    fi

    local py_exe="${MLGATE_OPT_DIR}/.venv/bin/python"
    local mlgatectl_bin="${MLGATE_OPT_DIR}/.venv/bin/mlgatectl"
    if ! run_priv test -x "${py_exe}" || ! run_priv test -x "${mlgatectl_bin}"; then
        die "Control-plane virtualenv missing under ${MLGATE_OPT_DIR}/.venv. Run './install.sh python' first."
    fi

    local env_name="${ML_GATE_ENV:-prod}"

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

    local local_repo="" remote_repo="" backup_sftp_key_path="" sftp_target="" sftp_port=""
    {
        IFS= read -r local_repo || true
        IFS= read -r remote_repo || true
        IFS= read -r backup_sftp_key_path || true
        IFS= read -r sftp_target || true
        IFS= read -r sftp_port || true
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
            pub_hint="${pub_hint:-${MLGATE_ETC_DIR}/ssh/backup_sftp_ed25519.pub}"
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
    local caller_tsdb_set="${PROMETHEUS_TSDB_PATH+set}"
    local caller_tsdb="${PROMETHEUS_TSDB_PATH:-}"
    local caller_size_set="${PROMETHEUS_TSDB_RETENTION_SIZE+set}"
    local caller_size="${PROMETHEUS_TSDB_RETENTION_SIZE:-}"
    load_env_file || true
    if [[ -n "${caller_tsdb_set}" ]]; then
        PROMETHEUS_TSDB_PATH="${caller_tsdb}"
    fi
    if [[ -n "${caller_size_set}" ]]; then
        PROMETHEUS_TSDB_RETENTION_SIZE="${caller_size}"
    fi

    run_priv install -d -m 0755 \
        "${PROMETHEUS_ETC_DIR}/targets" \
        "${PROMETHEUS_ETC_DIR}/rules" \
        "${NODE_EXPORTER_TEXTFILE_DIR}"

    if ! run_priv test -f "${PROMETHEUS_ETC_DIR}/targets/pve_nodes.json"; then
        write_file_priv "${PROMETHEUS_ETC_DIR}/targets/pve_nodes.json" "0644" $'[]\n' "root:root"
    fi
    if ! run_priv test -f "${PROMETHEUS_ETC_DIR}/targets/ml_vms.json"; then
        write_file_priv "${PROMETHEUS_ETC_DIR}/targets/ml_vms.json" "0644" $'[]\n' "root:root"
    fi

    local rules_src="${PROJECT_ROOT}/alerts/mlgate.rules.yml"
    if [[ ! -f "${rules_src}" ]]; then
        die "Alert rules file not found: ${rules_src}"
    fi
    write_file_priv "${PROMETHEUS_ETC_DIR}/rules/mlgate.rules.yml" "0644" "$(cat "${rules_src}")"$'\n' "root:root"

    write_file_priv "${PROMETHEUS_ETC_DIR}/prometheus.yml" "0644" "$(render_prometheus)"$'\n' "root:root"

    if [[ -n "${PROMETHEUS_TSDB_PATH:-}" ]]; then
        if [[ "${PROMETHEUS_TSDB_PATH}" == /run/* ]]; then
            warn "PROMETHEUS_TSDB_PATH=${PROMETHEUS_TSDB_PATH} resides on shared /run tmpfs (20% of RAM, shared with systemd/journald); TSDB compaction preallocate can exhaust /run and halt both Prometheus and journald. Prefer the default path on USB SSD or a dedicated mount."
        fi
        run_priv install -d -m 0755 "${PROMETHEUS_TSDB_PATH}"
        if id prometheus >/dev/null 2>&1 && can_set_owner; then
            run_priv chown prometheus:prometheus "${PROMETHEUS_TSDB_PATH}"
        fi
    fi
    local prom_default_content=""
    prom_default_content="$(PROMETHEUS_TSDB_PATH="${PROMETHEUS_TSDB_PATH:-}" PROMETHEUS_TSDB_RETENTION_SIZE="${PROMETHEUS_TSDB_RETENTION_SIZE:-}" render_prometheus_default)"
    write_file_priv "${DEFAULT_ETC_DIR}/prometheus" "0644" "${prom_default_content}"$'\n' "root:root"

    local prom_dropin_path="${SYSTEMD_UNIT_DIR}/prometheus.service.d/ml-gate.conf"
    local prom_dropin_content=""
    prom_dropin_content="$(PROMETHEUS_TSDB_PATH="${PROMETHEUS_TSDB_PATH:-}" render_prometheus_dropin)"
    if [[ -n "${prom_dropin_content}" ]]; then
        write_file_priv "${prom_dropin_path}" "0644" "${prom_dropin_content}"$'\n' "root:root"
    elif run_priv test -e "${prom_dropin_path}"; then
        run_priv rm -f "${prom_dropin_path}"
    fi

    write_file_priv "${DEFAULT_ETC_DIR}/prometheus-node-exporter" "0644" "ARGS=\"--collector.textfile.directory=${NODE_EXPORTER_TEXTFILE_DIR}\""$'\n' "root:root"
    write_file_priv "${DEFAULT_ETC_DIR}/prometheus-alertmanager" "0644" "$(render_alertmanager_default)"$'\n' "root:root"

    _write_alertmanager_config

    run_priv systemctl daemon-reload
    run_priv systemctl enable prometheus-node-exporter prometheus prometheus-alertmanager
    run_priv systemctl restart prometheus-node-exporter prometheus prometheus-alertmanager
    log "Monitoring services configured and restarted."
}

stage_check() {
    require_non_root
    load_env_file || die "Missing ${MLGATE_ETC_DIR}/env. Run './install.sh env' first."

    local env_name="${ML_GATE_ENV:-prod}"
    local mlgatectl_bin="${MLGATE_OPT_DIR}/.venv/bin/mlgatectl"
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
    if ! run_priv test -d "${NAS_ADMIN_DIR}/backup/ml-gate"; then
        die "Missing expected NAS directory: ${NAS_ADMIN_DIR}/backup/ml-gate"
    fi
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
        printf '\nDiscord status: PENDING (DISCORD_TOKEN=%s). Configure Discord in %s, then run:\n  just gate-monitoring\n  just gate-enable\n' \
            "${DISCORD_TOKEN:-<empty>}" "${MLGATE_ETC_DIR}/env"
    else
        printf '\nDiscord status: READY. Run "just gate-enable" to enable and start ml-gate.service.\n'
    fi
}

stage_services() {
    require_non_root
    load_env_file || die "Missing ${MLGATE_ETC_DIR}/env. Run './install.sh env' first."

    if [[ -z "${DISCORD_TOKEN:-}" || "${DISCORD_TOKEN}" == "pending-discord-setup" ]]; then
        die "Refusing to enable ml-gate.service: DISCORD_TOKEN in ${MLGATE_ETC_DIR}/env is '${DISCORD_TOKEN:-<empty>}'. Set a real Discord Bot token first."
    fi

    local unit_path="${SYSTEMD_UNIT_DIR}/ml-gate.service"
    write_file_priv "${unit_path}" "0644" "$(render_unit)"$'\n' "root:root"
    local unit_changed="${_LAST_WRITE_CHANGED}"

    run_priv systemctl daemon-reload
    run_priv systemctl enable --now ml-gate.service
    if [[ "${unit_changed}" -eq 1 ]]; then
        run_priv systemctl restart ml-gate.service
    fi
    run_priv systemctl is-active --quiet ml-gate.service
    log "ml-gate.service is enabled and active."
}

stage_discord() {
    local action="${1:-status}"
    local active_link="${MLGATE_ETC_DIR}/discord.env"

    case "${action}" in
        status)
            local active_profile="none"
            if [[ -L "${active_link}" ]] || run_priv test -L "${active_link}"; then
                local link_target=""
                link_target="$(readlink "${active_link}" 2>/dev/null || run_priv readlink "${active_link}" 2>/dev/null || true)"
                case "${link_target}" in
                    discord.dev.env|*/discord.dev.env) active_profile="dev" ;;
                    discord.prod.env|*/discord.prod.env) active_profile="prod" ;;
                    *) [[ -n "${link_target}" ]] && active_profile="custom (${link_target})" ;;
                esac
            fi
            unset_discord_env_vars
            load_env_file || true
            local tok_status="READY"
            if [[ -z "${DISCORD_TOKEN:-}" || "${DISCORD_TOKEN}" == "pending-discord-setup" ]]; then
                tok_status="PENDING"
            fi
            printf 'Active Discord profile: %s\nDiscord token status: %s\n' "${active_profile}" "${tok_status}"
            ;;
        dev|prod)
            require_non_root
            local base_env="${MLGATE_ETC_DIR}/env"
            local profile_file="${MLGATE_ETC_DIR}/discord.${action}.env"
            if ! run_priv test -f "${base_env}"; then
                die "Missing ${base_env}. Run './install.sh env' first."
            fi
            if ! run_priv test -f "${profile_file}"; then
                die "Missing ${profile_file}. Run './install.sh env' first."
            fi

            local base_content prof_content merged_token
            base_content="$(read_single_env_priv "${base_env}")"
            prof_content="$(read_single_env_priv "${profile_file}")"
            merged_token="$(
                unset_discord_env_vars
                load_env_from_content "${base_content}"$'\n'"${prof_content}"
                printf '%s' "${DISCORD_TOKEN:-}"
            )"
            if [[ -z "${merged_token}" || "${merged_token}" == "pending-discord-setup" ]]; then
                die "Refusing to switch to Discord profile '${action}': DISCORD_TOKEN in ${profile_file} is '${merged_token:-<empty>}'. Set a real Discord Bot token in ${profile_file} first."
            fi

            local tmp_link="${MLGATE_ETC_DIR}/.discord.env.tmp.$$"
            run_priv ln -sfn "discord.${action}.env" "${tmp_link}"
            run_priv mv -Tf "${tmp_link}" "${active_link}"

            unset_discord_env_vars
            load_env_file

            local db_path="${MLGATE_VAR_DIR}/registry.db"
            if run_priv test -f "${db_path}"; then
                local py_exe
                py_exe="$(python_bin)"
                run_priv "${py_exe}" -c '
import fcntl, os, sqlite3, sys

db_path = sys.argv[1]
lock_fd = os.open(f"{db_path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    with sqlite3.connect(db_path) as conn:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
            ("table", "status_messages"),
        ).fetchone()
        if has_tbl is not None:
            conn.execute("DELETE FROM status_messages")
            conn.commit()
finally:
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    os.close(lock_fd)
' "${db_path}"
                log "Cleared cached status_messages in ${db_path} for immediate #status repost."
            fi

            if run_priv test -f "${PROMETHEUS_ETC_DIR}/alertmanager.yml"; then
                _write_alertmanager_config
                run_priv systemctl restart prometheus-alertmanager
                log "Updated Alertmanager configuration and restarted prometheus-alertmanager."
            fi

            local unit_path="${SYSTEMD_UNIT_DIR}/ml-gate.service"
            if run_priv test -f "${unit_path}"; then
                write_file_priv "${unit_path}" "0644" "$(render_unit)"$'\n' "root:root"
                run_priv systemctl daemon-reload
                run_priv systemctl restart ml-gate.service
                run_priv systemctl is-active --quiet ml-gate.service
                log "Switched active Discord profile to '${action}' and restarted ml-gate.service."
            else
                log "Switched active Discord profile to '${action}'. Run 'just gate-enable' when ready to start ml-gate.service."
            fi
            ;;
        *)
            die "Unknown discord action '${action}'. Expected: dev | prod | status"
            ;;
    esac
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
        discord)
            shift || true
            stage_discord "${1:-status}"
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
