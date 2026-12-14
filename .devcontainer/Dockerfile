FROM ghcr.io/astral-sh/uv:python3.12-trixie-slim

ARG USERNAME=gop
ARG USER_UID=1000
ARG USER_GID=1000

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gh \
        git \
        just \
        openssh-client \
        restic \
        sqlite3 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${USER_GID}" "${USERNAME}" \
    && useradd --uid "${USER_UID}" --gid "${USER_GID}" -m -s /bin/bash "${USERNAME}" \
    && mkdir -p /opt/venv "/home/${USERNAME}/.cache" /workspace \
    && chown -R "${USER_UID}:${USER_GID}" /opt/venv "/home/${USERNAME}" /workspace

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_CACHE_DIR=/home/gop/.cache/uv \
    PRE_COMMIT_HOME=/home/gop/.cache/pre-commit \
    UV_LINK_MODE=copy \
    PATH="/opt/venv/bin:${PATH}"

USER ${USERNAME}
WORKDIR /workspace
