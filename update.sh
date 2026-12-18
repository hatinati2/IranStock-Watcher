#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="/opt/iranstock-watcher"
APP_DIR="$ROOT_DIR/app"
DATA_DIR="$ROOT_DIR/data"
PANEL_SERVICE="iranstock-watcher.service"
USER_BOT_SERVICE="iranstock-userbot.service"
UPDATE_BRANCH="${UPDATE_BRANCH:-main}"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "اجرا: sudo bash /opt/iranstock-watcher/app/update.sh"
  exit 1
fi
if [[ ! -d "$APP_DIR/.git" ]]; then
  echo "مخزن برنامه پیدا نشد؛ ابتدا install.sh را اجرا کن."
  exit 1
fi
if ! id iranstock >/dev/null 2>&1; then
  echo "حساب سرویس iranstock پیدا نشد."
  exit 1
fi

CURRENT_BRANCH="$(git -C "$APP_DIR" branch --show-current)"
if [[ "$CURRENT_BRANCH" != "$UPDATE_BRANCH" ]]; then
  echo "شاخه فعلی $CURRENT_BRANCH است؛ برای به‌روزرسانی باید UPDATE_BRANCH=$CURRENT_BRANCH را صریحاً تعیین کنی."
  exit 1
fi

PANEL_WAS_ACTIVE=0
USER_BOT_WAS_ACTIVE=0
if systemctl is-active --quiet "$PANEL_SERVICE"; then PANEL_WAS_ACTIVE=1; fi
if systemctl is-active --quiet "$USER_BOT_SERVICE"; then USER_BOT_WAS_ACTIVE=1; fi

echo "دریافت تغییرات شاخه $UPDATE_BRANCH ..."
runuser -u iranstock -- git -C "$APP_DIR" pull --ff-only origin "$UPDATE_BRANCH"

echo "به‌روزرسانی وابستگی‌های Python ..."
runuser -u iranstock -- "$ROOT_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# Install sudo only when needed on an older deployment.
if ! command -v visudo >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y sudo
fi

# This installs/refreshes the isolated unit and its exact-command sudoers file.
# It does not enable or start the user bot when it was previously inactive.
source "$APP_DIR/deploy/userbot-service-management.sh"
install_user_bot_service_support "$APP_DIR" "$DATA_DIR"

if [[ "$PANEL_WAS_ACTIVE" -eq 1 ]]; then
  systemctl restart "$PANEL_SERVICE"
else
  echo "سرویس پنل پیش از به‌روزرسانی فعال نبود؛ وضعیت آن تغییر نکرد."
fi

if [[ "$USER_BOT_WAS_ACTIVE" -eq 1 ]]; then
  if [[ -f "$DATA_DIR/user-bot.env" ]]; then
    systemctl restart "$USER_BOT_SERVICE"
  else
    echo "سرویس ربات قبلاً فعال بود اما فایل تنظیمات پیدا نشد؛ برای جلوگیری از راه‌اندازی ناقص restart نشد."
  fi
else
  echo "سرویس ربات پیش از به‌روزرسانی فعال نبود؛ فعال یا شروع نشد."
fi

echo "به‌روزرسانی پایان یافت. دیتابیس‌ها، فایل تنظیمات ربات و واچ‌لیست‌ها حفظ شدند."
echo "هیچ قانون فایروال یا شبکه‌ای تغییر نکرد."
