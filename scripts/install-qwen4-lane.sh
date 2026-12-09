#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

install -d -m 0755 /srv/models
install -d -m 0755 /etc/qwen4
install -m 0755 "$REPO_ROOT/scripts/serve-qwen4.sh" /srv/models/serve-qwen4.sh
install -m 0644 "$REPO_ROOT/scripts/qwen4-q5.service" /etc/systemd/system/qwen4-q5.service

if [[ ! -e /etc/qwen4/profile.env ]]; then
  install -m 0644 /dev/null /etc/qwen4/profile.env
fi

systemctl daemon-reload
systemctl enable qwen4-q5.service >/dev/null

echo "installed Qwen4 Q5_K_M lane assets"
