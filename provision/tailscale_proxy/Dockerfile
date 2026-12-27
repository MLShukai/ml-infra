FROM tailscale/tailscale:stable

RUN apk add --no-cache wireguard-tools wireguard-go

COPY entrypoint.sh /usr/local/bin/ml-ts-gw-entrypoint.sh
# Strip CR bytes in case an existing Windows clone checked out CRLF before .gitattributes.
RUN tr -d '\r' < /usr/local/bin/ml-ts-gw-entrypoint.sh > /usr/local/bin/ml-ts-gw-entrypoint.sh.tmp \
    && mv /usr/local/bin/ml-ts-gw-entrypoint.sh.tmp /usr/local/bin/ml-ts-gw-entrypoint.sh \
    && chmod 0755 /usr/local/bin/ml-ts-gw-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/ml-ts-gw-entrypoint.sh"]
