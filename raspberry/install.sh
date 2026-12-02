#!/usr/bin/env bash
# Инсталация на приемника на Raspberry Pi OS:   sudo bash install.sh
set -euo pipefail
DIR=/opt/table-receiver
apt-get update -qq
apt-get install -y -qq python3-venv python3-dev swig liblgpio-dev >/dev/null 2>&1 || apt-get install -y -qq python3-venv
mkdir -p "$DIR"
cp table_receiver.py "$DIR/"
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip
"$DIR/venv/bin/pip" install -q "websockets>=13" rpi-rf
# Raspberry Pi 5: RPi.GPIO не работи → rpi-lgpio е съвместим заместител
if grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then
  "$DIR/venv/bin/pip" uninstall -y -q RPi.GPIO || true
  "$DIR/venv/bin/pip" install -q rpi-lgpio
fi
if [ ! -f /etc/default/table-receiver ]; then
  cat > /etc/default/table-receiver <<CFG
# Настройки на приемника (след промяна: sudo systemctl restart table-receiver)
RECEIVER_NAME="$(hostname)"
RECEIVER_GPIO=27
RECEIVER_PORT=8770
RECEIVER_DEBOUNCE=1.5
RECEIVER_KEY=
CFG
fi
cp table-receiver.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now table-receiver
sleep 2
systemctl --no-pager status table-receiver | head -5
echo
echo "Готово. Лог: journalctl -u table-receiver -f"
