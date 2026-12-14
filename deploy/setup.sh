#!/usr/bin/env bash
# Перше налаштування сервера (Ubuntu) для бота.
# Запуск від root:  bash /opt/barberbot/deploy/setup.sh
set -euo pipefail

APP_DIR=/opt/barberbot
APP_USER=barberbot

echo "==> Встановлюю Python і Git"
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv python3-pip git

echo "==> Додаю 1 ГБ swap (запас пам'яті для маленького сервера)"
if ! swapon --show | grep -q /swapfile; then
    fallocate -l 1G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "==> Створюю окремого користувача для бота (не root — так безпечніше)"
id -u "$APP_USER" >/dev/null 2>&1 || \
    useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"

echo "==> Встановлюю бібліотеки бота"
cd "$APP_DIR"
python3 -m venv venv
venv/bin/pip install --upgrade pip -q
venv/bin/pip install -r requirements.txt -q

chown -R "$APP_USER:$APP_USER" "$APP_DIR"

echo "==> Налаштовую автозапуск"
cp deploy/barberbot.service /etc/systemd/system/barberbot.service
systemctl daemon-reload
systemctl enable barberbot

echo
echo "Готово ✅"
echo "Далі: скопіюйте .env на сервер і запустіть бота:  systemctl start barberbot"
