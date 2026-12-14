#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C
apt-get -o Acquire::Retries=3 update
apt-get -o Acquire::Retries=3 install -y curl ca-certificates openssl ufw mesa-utils libgl1-mesa-dri mesa-vulkan-drivers
lang=@@LOCALE@@
apt-get -o Acquire::Retries=3 install -y "language-pack-gnome-${lang%%_*}"
locale-gen "$lang"
update-locale LANG="$lang"
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target
# A regular file in the user's home works in the confined Firefox snap.
desk_user=@@DESKTOP_USER@@
runuser -u "$desk_user" -- tee "/home/$desk_user/desktop-test.html" <browser.html >/dev/null

ufw default deny incoming
ufw default allow outgoing
ufw allow in proto tcp from 10.77.0.2 to 10.77.0.10 port 8317,18317
ufw --force enable
for name in cpamp proxyworker; do
    id "$name" >/dev/null 2>&1 || useradd -r -U -M -s /usr/sbin/nologin "$name"
done

fetch() {
    curl -q -fsSL --proto '=https' --proto-redir '=https' --max-time 600 --retry 3 "$1" -o package.tar.gz
    printf '%s  package.tar.gz\n' "$2" | sha256sum -c -
    tar xzf package.tar.gz "$3"
    install -m 755 "$3" "/usr/local/bin/$(basename "$3")"
}
fetch https://github.com/router-for-me/CLIProxyAPI/releases/download/v8.1.27/CLIProxyAPI_8.1.27_linux_amd64.tar.gz \
  ea650c0354225ad82502e95175d5c78eb03cb5ab50136b196b06cbaa3ee5a549 cli-proxy-api
fetch https://github.com/cpamp-hq/cpamp/releases/download/v1.14.13/cpa-manager-plus_v1.14.13_linux_amd64.tar.gz \
  94adcb75b118f50aae28d6da0e161b5f0307cfbfd99e151cd59f6f4037185139 cpa-manager-plus_v1.14.13_linux_amd64/cpa-manager-plus
bash keys.sh
install -m 644 cliproxyapi.service cpamp.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cliproxyapi cpamp
