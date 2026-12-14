#!/bin/bash
set -euo pipefail
ip -4 -o addr show lan0 | grep -q '10.77.0.1/24'
ip -4 -o addr show wan0 | grep -q '10.76.0.2/24'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y dnsmasq dnsutils nftables curl unzip ca-certificates
systemctl stop dnsmasq
id xray >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin xray
install -d -o root -g xray -m 0750 /etc/xray
curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 3 --max-time 300 \
  https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-64.zip -o xray.zip
echo 'b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82  xray.zip' | sha256sum -c -
unzip -oq xray.zip xray
install -m 755 xray /usr/local/bin/xray
install -m 644 xray.service /etc/systemd/system/
install -m 700 apply.sh /usr/local/sbin/desktop-outbound
printf 'net.ipv4.ip_forward=0\nnet.ipv6.conf.all.forwarding=0\n' >/etc/sysctl.d/90-gateway.conf
sysctl -p /etc/sysctl.d/90-gateway.conf
nft -c -f firewall.nft
install -m 644 firewall.nft /etc/nftables.conf
nft -f /etc/nftables.conf
install -m 644 dnsmasq.conf /etc/dnsmasq.conf
dnsmasq --test
systemctl daemon-reload
systemctl enable --now nftables
systemctl enable dnsmasq xray
systemctl restart dnsmasq
