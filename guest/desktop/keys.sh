#!/bin/bash
# No values on stdout. CPA rewrites its own config, including hashing the management key.
set -euo pipefail
umask 077
install -d -m 750 -o root -g cpamp /etc/cpamp
install -d -m 700 -o cpamp -g cpamp /var/lib/cpamp
install -d -m 700 -o proxyworker -g proxyworker /var/lib/cliproxyapi /var/lib/cliproxyapi/auth
for name in admin management; do
    key=/etc/cpamp/$name.key
    if [[ ! -s $key ]]; then
        openssl rand -hex 32 > "$key"
    fi
    chown root:cpamp "$key"
    chmod 640 "$key"
done
install -m 640 -o root -g cpamp manager.json /etc/cpamp/config.json
cfg=/var/lib/cliproxyapi/config.yaml
if [[ ! -s $cfg ]]; then
    cat > "$cfg.new" <<YAML
config-version: 8
server:
  server-id: "$(cat /proc/sys/kernel/random/uuid)"
  host: "0.0.0.0"
  port: 8317
management:
  allow-remote: false
  secret-key: "$(cat /etc/cpamp/management.key)"
  disable-control-panel: true
access:
  api-keys:
    - "$(openssl rand -hex 32)"
oauth:
  auth-dir: "/var/lib/cliproxyapi/auth"
observability:
  usage:
    usage-statistics-enabled: true
  logs:
    debug: false
    logging-to-file: false
    request-log: false
    error-logs-max-files: 2
    logs-max-total-size-mb: 20
YAML
    chown proxyworker:proxyworker "$cfg.new"
    mv "$cfg.new" "$cfg"
fi
