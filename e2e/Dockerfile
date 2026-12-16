FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim

ARG OPENTOFU_VERSION=1.9.0

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        apt-cacher-ng \
        ca-certificates \
        curl \
        git \
        gnupg \
        iproute2 \
        jq \
        just \
        openssh-client \
        openssl \
        procps \
        qemu-system-x86 \
        qemu-utils \
        restic \
        rsync \
        sqlite3 \
        unzip \
        xorriso \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://enterprise.proxmox.com/debian/proxmox-release-trixie.gpg \
        -o /usr/share/keyrings/proxmox-release-trixie.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/proxmox-release-trixie.gpg] http://download.proxmox.com/debian/pve trixie pve-no-subscription" \
        > /etc/apt/sources.list.d/pve-no-subscription.list \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        proxmox-auto-install-assistant \
    && rm -rf /var/lib/apt/lists/*

RUN arch="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/opentofu/opentofu/releases/download/v${OPENTOFU_VERSION}/tofu_${OPENTOFU_VERSION}_linux_${arch}.zip" \
        -o /tmp/tofu.zip \
    && unzip -o /tmp/tofu.zip tofu -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/tofu \
    && rm -f /tmp/tofu.zip \
    && tofu version

RUN python3 - <<'PY'
from pathlib import Path

p = Path("/etc/apt-cacher-ng/acng.conf")
text = p.read_text(encoding="utf-8") if p.exists() else ""
updates = {
    "Port": "3142",
    "BindAddress": "0.0.0.0",
    "CacheDir": "/var/cache/apt-cacher-ng",
    "LogDir": "/var/log/apt-cacher-ng",
    "PassThroughPattern": ".*",
}
lines: list[str] = []
seen: set[str] = set()
for line in text.splitlines():
    s = line.strip()
    matched = False
    for k, v in updates.items():
        if s.startswith(f"{k}:") or s.startswith(f"# {k}:") or s.startswith(f"#{k}:"):
            if k not in seen:
                lines.append(f"{k}: {v}")
                seen.add(k)
            matched = True
            break
    if not matched:
        lines.append(line)
for k, v in updates.items():
    if k not in seen:
        lines.append(f"{k}: {v}")
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

RUN mkdir -p /opt/venv /root/.cache /var/cache/apt-cacher-ng /workspace

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    E2E_IN_CONTAINER=1 \
    ML_GATE_ENV=test \
    PATH="/opt/venv/bin:${PATH}"

WORKDIR /workspace
