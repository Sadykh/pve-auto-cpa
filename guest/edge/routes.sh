#!/bin/bash
set -euo pipefail
caddy fmt --overwrite Caddyfile
caddy validate --config "$PWD/Caddyfile" --adapter caddyfile
install -m 644 Caddyfile /etc/caddy/Caddyfile.new
cp -p /etc/caddy/Caddyfile /etc/caddy/Caddyfile.previous
mv /etc/caddy/Caddyfile.new /etc/caddy/Caddyfile
if ! systemctl reload-or-restart caddy; then
    mv /etc/caddy/Caddyfile.previous /etc/caddy/Caddyfile
    echo "Caddy: возвращён предыдущий файл" >&2
    exit 1
fi
