#!/bin/bash
set -eu
caddy validate --config "$PWD/Caddyfile" --adapter caddyfile
