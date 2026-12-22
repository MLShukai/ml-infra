FROM tailscale/tailscale:stable

RUN apk add --no-cache wireguard-tools wireguard-go

COPY entrypoint.sh /usr/local/bin/ml-ts-gw-entrypoint.sh
RUN chmod 0755 /usr/local/bin/ml-ts-gw-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/ml-ts-gw-entrypoint.sh"]
