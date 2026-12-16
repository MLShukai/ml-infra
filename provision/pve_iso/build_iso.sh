#!/usr/bin/env bash
set -euo pipefail

FETCH_URL="${FETCH_URL:-http://192.168.200.2:8880/pve-install}"
SOURCE_ISO="${SOURCE_ISO:-${PVE_SOURCE_ISO:-artifacts/proxmox-ve-source.iso}}"
OUTPUT_ISO="${OUTPUT_ISO:-${PVE_ISO:-artifacts/proxmox-ve-auto.iso}}"

usage() {
    cat <<'EOF'
Usage: build_iso.sh [--source PATH] [--output PATH] [--url URL]

Prepare a shared Proxmox VE unattended installer ISO using HTTP answer fetch.

Options:
  -s, --source PATH   Path to the upstream Proxmox VE ISO (env: SOURCE_ISO)
  -o, --output PATH   Path for the prepared output ISO (env: OUTPUT_ISO)
  -u, --url URL       ml-gate HTTP answer endpoint (env: FETCH_URL)
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -s|--source)
            [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
            SOURCE_ISO="$2"
            shift 2
            ;;
        -o|--output)
            [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
            OUTPUT_ISO="$2"
            shift 2
            ;;
        -u|--url)
            [[ $# -ge 2 ]] || { echo "ERROR: $1 requires a value" >&2; exit 2; }
            FETCH_URL="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if ! command -v proxmox-auto-install-assistant >/dev/null 2>&1; then
    echo "ERROR: proxmox-auto-install-assistant not found in PATH. Install it on Debian/Proxmox before building the ISO." >&2
    exit 1
fi

if [[ ! -f "${SOURCE_ISO}" ]]; then
    echo "ERROR: Source ISO not found: ${SOURCE_ISO}" >&2
    exit 1
fi

mkdir -p "$(dirname "${OUTPUT_ISO}")"

exec proxmox-auto-install-assistant prepare-iso "${SOURCE_ISO}" \
    --fetch-from http \
    --url "${FETCH_URL}" \
    --output "${OUTPUT_ISO}"
