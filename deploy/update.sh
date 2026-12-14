#!/usr/bin/env bash
# Оновити бота до останньої версії з GitHub і перезапустити.
# Запуск від root:  bash /opt/barberbot/deploy/update.sh
set -euo pipefail

APP_DIR=/opt/barberbot
cd "$APP_DIR"
git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true
git pull
venv/bin/pip install -r requirements.txt -q
chown -R barberbot:barberbot "$APP_DIR"
systemctl restart barberbot
sleep 2
systemctl --no-pager status barberbot | head -5
