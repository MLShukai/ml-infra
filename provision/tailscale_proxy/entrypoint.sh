#!/bin/sh
# Configure a local WireGuard gateway (wg0) that forwards traffic into
# tailscale0 (--accept-routes) with NAT, then exec Tailscale containerboot.
set -eu

WG_DIR="${ML_WG_DIR:-/var/lib/wireguard}"
WG_PORT="${ML_WG_PORT:-51820}"
WG_MTU="${ML_WG_MTU:-1280}"
WG_ALLOWED_IPS="${ML_WG_ALLOWED_IPS:-10.200.200.1/32, 192.168.200.0/22}"

umask 077
mkdir -p "${WG_DIR}"
chmod 0700 "${WG_DIR}"

if [ ! -f "${WG_DIR}/server.key" ]; then
    wg genkey > "${WG_DIR}/server.key"
fi
wg pubkey < "${WG_DIR}/server.key" > "${WG_DIR}/server.pub"

if [ ! -f "${WG_DIR}/client.key" ]; then
    wg genkey > "${WG_DIR}/client.key"
fi
wg pubkey < "${WG_DIR}/client.key" > "${WG_DIR}/client.pub"

SERVER_PUB="$(cat "${WG_DIR}/server.pub")"
CLIENT_KEY="$(cat "${WG_DIR}/client.key")"
CLIENT_PUB="$(cat "${WG_DIR}/client.pub")"

cat > "${WG_DIR}/client.conf.tmp" <<EOF
[Interface]
PrivateKey = ${CLIENT_KEY}
Address = 10.200.200.2/32
MTU = ${WG_MTU}

[Peer]
PublicKey = ${SERVER_PUB}
Endpoint = 127.0.0.1:${WG_PORT}
AllowedIPs = ${WG_ALLOWED_IPS}
PersistentKeepalive = 25
EOF
chmod 0600 "${WG_DIR}/client.conf.tmp"
mv "${WG_DIR}/client.conf.tmp" "${WG_DIR}/client.conf"

if ! ip link show dev wg0 >/dev/null 2>&1; then
    if ip link add dev wg0 type wireguard 2>/dev/null; then
        echo "ml-ts-gw: initialized kernel WireGuard interface wg0"
    else
        echo "ml-ts-gw: kernel WireGuard unavailable; starting wireguard-go wg0"
        wireguard-go wg0
    fi
fi

wg set wg0 \
    listen-port 51820 \
    private-key "${WG_DIR}/server.key" \
    peer "${CLIENT_PUB}" \
    allowed-ips 10.200.200.2/32

ip address replace 10.200.200.1/24 dev wg0
ip link set mtu "${WG_MTU}" up dev wg0

iptables -C FORWARD -i wg0 -o tailscale0 -j ACCEPT 2>/dev/null \
    || iptables -I FORWARD 1 -i wg0 -o tailscale0 -j ACCEPT
iptables -C FORWARD -i tailscale0 -o wg0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null \
    || iptables -I FORWARD 1 -i tailscale0 -o wg0 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
iptables -t nat -C POSTROUTING -s 10.200.200.0/24 -o tailscale0 -j MASQUERADE 2>/dev/null \
    || iptables -t nat -A POSTROUTING -s 10.200.200.0/24 -o tailscale0 -j MASQUERADE
iptables -t mangle -C FORWARD -o tailscale0 -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null \
    || iptables -t mangle -A FORWARD -o tailscale0 -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu

exec /usr/local/bin/containerboot
