#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "اجرا: sudo ./uninstall.sh"
  exit 1
fi

SERVICE_NAME="iranstock-watcher"
USER_BOT_SERVICE_NAME="iranstock-userbot.service"
systemctl stop "$USER_BOT_SERVICE_NAME" 2>/dev/null || true
systemctl disable "$USER_BOT_SERVICE_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/$USER_BOT_SERVICE_NAME" \
  /etc/systemd/system/iranstock-userbot-enable.service \
  /etc/systemd/system/iranstock-userbot-disable.service \
  /etc/sudoers.d/iranstock-userbot \
  /etc/polkit-1/rules.d/50-iranstock-userbot.rules

systemctl stop "$SERVICE_NAME" 2>/dev/null || true
systemctl disable "$SERVICE_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/$SERVICE_NAME.service"
systemctl daemon-reload

echo "سرویس‌های وب و ربات مستقل و فایل‌های واحد systemd حذف شدند."
read -rp "داده‌ها و تنظیمات ذخیره‌شده در /opt/iranstock-watcher نیز حذف شوند؟ [y/N] " REMOVE_DATA
if [[ "${REMOVE_DATA:-N}" =~ ^[Yy]$ ]]; then
  rm -f /etc/iranstock-watcher.env
  rm -f /etc/iranstock-userbot.env
  rm -rf /opt/iranstock-watcher
  echo "برنامه، تنظیمات و داده‌ها حذف شدند."
else
  echo "داده‌ها و تنظیمات حفظ شدند."
fi

echo "قوانین فایروال در این عملیات تغییر داده نشدند."
