#!/bin/bash
# Packets are only delivered while an Xray TPROXY socket is listening.
set -euo pipefail
nft -c -f udp.nft
install -m 644 udp.nft /etc/desktop-udp.nft
install -m 644 udp.service /etc/systemd/system/xray-udp.service
include='include "/etc/desktop-udp.nft"'
if ! grep -Fxq "$include" /etc/nftables.conf; then
    printf '\n%s\n' "$include" >> /etc/nftables.conf
fi
systemctl daemon-reload
systemctl enable --now xray-udp.service
nft -f /etc/desktop-udp.nft
