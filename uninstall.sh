#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "اجرا: sudo ./uninstall.sh"
  exit 1
fi

SERVICE_NAME="iranstock-watcher"
systemctl stop "$SERVICE_NAME" 2>/dev/null || true
systemctl disable "$SERVICE_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/$SERVICE_NAME.service"
systemctl daemon-reload

echo "سرویس و فایل واحد systemd حذف شدند."
read -rp "داده‌ها و تنظیمات ذخیره‌شده در /opt/iranstock-watcher نیز حذف شوند؟ [y/N] " REMOVE_DATA
if [[ "${REMOVE_DATA:-N}" =~ ^[Yy]$ ]]; then
  rm -f /etc/iranstock-watcher.env
  rm -rf /opt/iranstock-watcher
  echo "برنامه، تنظیمات و داده‌ها حذف شدند."
else
  echo "داده‌ها و تنظیمات حفظ شدند."
fi

echo "قوانین فایروال در این عملیات تغییر داده نشدند."
