#!/bin/bash
# From a client outside Proxmox. No credentials, no redirects or TLS exceptions.
set -euo pipefail
if [[ $# -ne 3 || ! $1 =~ ^[a-zA-Z0-9.-]+$ || ! $2 =~ ^[a-zA-Z0-9.-]+$ || ! $3 =~ ^(allowed|blocked)$ ]]; then
    echo 'Usage: ./verify-public.sh api.example.com panel.example.com allowed|blocked' >&2
    exit 2
fi
check_http() {
    local code
    code=$(curl -q -4sS --connect-timeout 10 --max-time 20 -o /dev/null -w '%{http_code}' "https://$1")
    printf '%s %s\n' "$1" "$code"
    [[ $code == "$2" ]]
}
check_http "$1/v1/models" 401
check_http "$1/v0/management/config" 404
check_http "$1/v8/management/config" 404
check_http "$1/management.html" 404
if [[ $3 == allowed ]]; then
    check_http "$2/management.html" 200
else
    check_http "$2/management.html" 403
fi
