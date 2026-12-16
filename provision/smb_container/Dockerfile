FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        samba \
        smbclient \
        openssh-server \
        ca-certificates \
        python3 \
        tini \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 19999 mlusers \
    && mkdir -p /srv/ml/users /srv/ml/datasets /var/lib/ml-smb /run/sshd /etc/ml-smb /usr/local/share/ml-smb /root/.ssh \
    && chmod 0755 /srv/ml/users \
    && chmod 1777 /srv/ml/datasets \
    && chmod 0755 /run/sshd \
    && chmod 0700 /root/.ssh

RUN printf '%s\n' \
    'PasswordAuthentication no' \
    'KbdInteractiveAuthentication no' \
    'ChallengeResponseAuthentication no' \
    'PubkeyAuthentication yes' \
    'PermitRootLogin prohibit-password' \
    'AuthorizedKeysFile .ssh/authorized_keys /etc/ml-smb/authorized_keys' \
    > /etc/ssh/sshd_config.d/ml-smb.conf

COPY smb.conf /usr/local/share/ml-smb/smb.conf
COPY smb.conf /etc/samba/smb.conf
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 22 445

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
