#!/bin/bash
set -euo pipefail
ip -4 -o addr show wan0 | grep -q '10.76.0.3/24'
ip -4 -o addr show lan0 | grep -q '10.77.0.2/24'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y caddy curl nftables
systemctl stop caddy
printf 'net.ipv4.ip_forward=0\nnet.ipv6.conf.all.forwarding=0\n' >/etc/sysctl.d/90-edge.conf
sysctl -p /etc/sysctl.d/90-edge.conf
nft -c -f firewall.nft
install -m 644 firewall.nft /etc/nftables.conf
nft -f /etc/nftables.conf
systemctl enable --now nftables
systemctl enable caddy
