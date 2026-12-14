#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
exec python3 -B -I -c 'import sys; sys.path.insert(0, "."); import pve; pve.main()' "$@"
