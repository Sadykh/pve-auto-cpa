#!/bin/bash
# Stdin is a complete Xray profile. Never log its contents or validation output.
set -euo pipefail
umask 077
cd /etc/xray
exec 9>/run/desktop-outbound.lock
flock -n 9
candidate=$(mktemp --suffix=.json .profile.XXXXXX)
trap 'rm -f "$candidate"' EXIT
if [[ ${1:-} == rollback ]]; then
    cp previous.json "$candidate"
else
    cat > "$candidate"
fi
chgrp xray "$candidate"
chmod 640 "$candidate"
if ! runuser -u xray -- /usr/local/bin/xray run -test -config "/etc/xray/$candidate" >/dev/null 2>&1; then
    echo 'Xray отклонил конфигурацию. Действующий файл сохранён.' >&2
    exit 1
fi
if [[ -s config.json ]] && ! cmp -s config.json "$candidate"; then
    cp -p config.json previous.json
fi
mv -f "$candidate" config.json
systemctl restart xray || echo 'Служба не запустилась' >&2
for _ in {1..8}; do
    if systemctl is-active --quiet xray &&
       dig +time=3 +tries=1 +short @10.77.0.1 -p 1053 example.com A | grep -Eq '^[0-9]+\.'; then
        echo 'Xray и DNS работают'
        exit 0
    fi
    sleep 2
done
if [[ -s previous.json ]]; then
    cp -p previous.json "$candidate"
    mv -f "$candidate" config.json
    systemctl restart xray
    echo 'Возвращён предыдущий файл Xray' >&2
fi
echo 'Проверка DNS через новый профиль не прошла' >&2
exit 1
