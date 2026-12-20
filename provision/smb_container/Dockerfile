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
    && mkdir -p /srv/ml/users /srv/ml/datasets /var/lib/ml-smb /var/lib/ml-smb/ssh_host_keys /run/sshd /etc/ml-smb /usr/local/share/ml-smb /root/.ssh \
    && chmod 0755 /srv/ml/users \
    && chmod 1777 /srv/ml/datasets \
    && chmod 0700 /var/lib/ml-smb/ssh_host_keys \
    && chmod 0755 /run/sshd \
    && chmod 0700 /root/.ssh \
    && rm -f /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub \
    && cp -p /usr/sbin/sshd /usr/local/sbin/ml-smb-ctl

RUN printf '%s\n' \
    'PasswordAuthentication no' \
    'KbdInteractiveAuthentication no' \
    'ChallengeResponseAuthentication no' \
    'PubkeyAuthentication yes' \
    'PermitRootLogin prohibit-password' \
    'PidFile /run/ml-smb-ctl.pid' \
    'AuthorizedKeysFile .ssh/authorized_keys /etc/ml-smb/authorized_keys' \
    > /etc/ssh/sshd_config.d/ml-smb.conf

COPY smb.conf /usr/local/share/ml-smb/smb.conf
COPY smb.conf /etc/samba/smb.conf
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 22 445

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
