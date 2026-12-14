#!/bin/bash
set -euo pipefail
install -m 640 -o root -g cpamp manager.json /etc/cpamp/config.json
systemctl restart cpamp
