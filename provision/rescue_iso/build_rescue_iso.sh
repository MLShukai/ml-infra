#!/usr/bin/env bash
set -euo pipefail

INIT_URL="${INIT_URL:-http://192.168.200.2:8880/pve-rescue-init}"
SOURCE_ISO="${SOURCE_ISO:-${RESCUE_SOURCE_ISO:-artifacts/systemrescue-source.iso}}"
OUTPUT_ISO="${OUTPUT_ISO:-${RESCUE_ISO:-artifacts/systemrescue-mlgate-ssh.iso}}"

usage() {
    cat <<'EOF'
Usage: build_rescue_iso.sh [--source PATH] [--output PATH] [--url URL]

Prepare a shared SystemRescue SSH inspection/wipe ISO that dynamically pulls
admin SSH public keys and posts hardware inventory to ml-gate at boot.

Options:
  -s, --source PATH   Path to the upstream SystemRescue ISO (env: SOURCE_ISO)
  -o, --output PATH   Path for the prepared output ISO (env: OUTPUT_ISO)
  -u, --url URL       ml-gate rescue init script URL (env: INIT_URL)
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
            INIT_URL="$2"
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

if [[ ! -f "${SOURCE_ISO}" ]]; then
    echo "ERROR: Source ISO not found: ${SOURCE_ISO}" >&2
    exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
    rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

RECIPE_DIR="${TMP_DIR}/recipe"
YAML_DIR="${RECIPE_DIR}/iso_add/sysrescue.d"
YAML_FILE="${YAML_DIR}/500-mlgate.yaml"
mkdir -p "${YAML_DIR}"

cat >"${YAML_FILE}" <<EOF
---
global:
  nofirewall: true
  copytoram: true
  setkmap: "us"

autorun:
  ar_disable: false
  ar_nowait: true
  ar_attempts: 5
  exec:
    100:
      url: "${INIT_URL}"
      shell: false
      wait: on_error
      on_error: continue
EOF

mkdir -p "$(dirname "${OUTPUT_ISO}")"
rm -f "${OUTPUT_ISO}"

if command -v sysrescue-customize >/dev/null 2>&1; then
    exec sysrescue-customize --auto \
        --source="${SOURCE_ISO}" \
        --dest="${OUTPUT_ISO}" \
        --recipe="${RECIPE_DIR}" \
        --overwrite
fi

if command -v xorriso >/dev/null 2>&1; then
    exec xorriso \
        -indev "${SOURCE_ISO}" \
        -outdev "${OUTPUT_ISO}" \
        -boot_image any replay \
        -map "${YAML_FILE}" /sysrescue.d/500-mlgate.yaml
fi

echo "ERROR: Neither sysrescue-customize nor xorriso found in PATH. Install xorriso (e.g. apt install xorriso) before building the rescue ISO." >&2
exit 1
