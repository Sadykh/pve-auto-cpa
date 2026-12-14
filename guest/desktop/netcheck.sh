#!/bin/bash
set -euo pipefail
ip -4 route get 1.1.1.1 | grep -Eq 'via 10\.77\.0\.1 .*src 10\.77\.0\.10( |$)'
[[ -z "$(ip -6 route show default)" ]]
exit_ip=$(curl -q -4fsS --max-time 20 --retry 2 https://api.ipify.org)
[[ "$exit_ip" =~ ^[0-9.]+$ && "$exit_ip" != '@@PUBLIC_IP@@' ]]
expected='@@EXPECTED_EXIT_IP@@'
if [[ -n "$expected" && "$expected" != "$exit_ip" ]]; then
    echo "Внешний адрес $exit_ip не совпадает с EXPECTED_EXIT_IP" >&2
    exit 1
fi
echo "IPv4 выхода Ubuntu: $exit_ip"
