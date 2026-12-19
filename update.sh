#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="/opt/iranstock-watcher"
APP_DIR="$ROOT_DIR/app"
PANEL_SERVICE="iranstock-watcher.service"
USER_BOT_SERVICE="iranstock-userbot.service"
USER_BOT_POLKIT_RULE="/etc/polkit-1/rules.d/50-iranstock-userbot.rules"
USER_BOT_ENABLE_HELPER="/etc/systemd/system/iranstock-userbot-enable.service"
USER_BOT_DISABLE_HELPER="/etc/systemd/system/iranstock-userbot-disable.service"
UPDATE_BRANCH="${UPDATE_BRANCH:-main}"
UPDATE_MODE="${1:-all}"
USER_BOT_ONLY=0

case "$UPDATE_MODE" in
  all)
    if [[ $# -gt 1 ]]; then
      echo "نحوه استفاده: update.sh [--user-bot-only]"
      exit 1
    fi
    ;;
  --user-bot-only)
    if [[ $# -gt 1 ]]; then
      echo "نحوه استفاده: update.sh [--user-bot-only]"
      exit 1
    fi
    USER_BOT_ONLY=1
    ;;
  *)
    echo "گزینه نامعتبر: $UPDATE_MODE"
    echo "نحوه استفاده: update.sh [--user-bot-only]"
    exit 1
    ;;
esac

if [[ "$(id -u)" -eq 0 || "$(id -un)" != "iranstock" ]]; then
  echo "این به‌روزرسان باید با حساب محدود iranstock اجرا شود، نه root."
  echo "اجرا: sudo -u iranstock bash /opt/iranstock-watcher/app/update.sh"
  exit 1
fi
if [[ ! -d "$APP_DIR/.git" ]]; then
  echo "مخزن برنامه پیدا نشد؛ ابتدا install.sh را اجرا کن."
  exit 1
fi

if ! SYSTEMCTL_BIN="$(command -v systemctl)"; then
  echo "systemctl پیدا نشد."
  exit 1
fi
if ! SUDO_BIN="$(command -v sudo)"; then
  echo "sudo پیدا نشد؛ ابتدا نصب sudo و مجوز محدود سرویس‌ها را بررسی کن."
  exit 1
fi

CURRENT_BRANCH="$(git -C "$APP_DIR" branch --show-current)"
if [[ "$CURRENT_BRANCH" != "$UPDATE_BRANCH" ]]; then
  echo "شاخه فعلی $CURRENT_BRANCH است؛ برای به‌روزرسانی باید UPDATE_BRANCH=$CURRENT_BRANCH را صریحاً تعیین کنی."
  exit 1
fi

# The default mode retains the existing panel-update behavior. The isolated
# mode never requires or invokes permission to restart the manager panel.
if [[ "$USER_BOT_ONLY" -eq 0 ]]; then
  if ! "$SUDO_BIN" -n -l "$SYSTEMCTL_BIN" restart "$PANEL_SERVICE" >/dev/null 2>&1; then
    echo "مجوز محدود restart برای iranstock-watcher.service نصب نیست."
    echo "ابتدا آماده‌سازی یک‌باره سرویس و sudoers را طبق docs/fa/USER-BOT-ADMIN.md انجام بده."
    exit 1
  fi
fi

PANEL_WAS_ACTIVE=0
USER_BOT_WAS_ACTIVE=0
if [[ "$USER_BOT_ONLY" -eq 0 ]] && systemctl is-active --quiet "$PANEL_SERVICE"; then
  PANEL_WAS_ACTIVE=1
fi
if systemctl is-active --quiet "$USER_BOT_SERVICE"; then USER_BOT_WAS_ACTIVE=1; fi

if [[ "$USER_BOT_ONLY" -eq 1 && "$USER_BOT_WAS_ACTIVE" -ne 1 ]]; then
  echo "حالت --user-bot-only فقط وقتی اجرا می‌شود که iranstock-userbot.service از قبل فعال باشد."
  echo "هیچ pull یا تغییری انجام نشد."
  exit 1
fi

USER_BOT_RESTART_MODE="none"
if [[ "$USER_BOT_WAS_ACTIVE" -eq 1 ]]; then
  if [[ -r "$USER_BOT_POLKIT_RULE" && -r "$USER_BOT_ENABLE_HELPER" && -r "$USER_BOT_DISABLE_HELPER" ]]; then
    USER_BOT_RESTART_MODE="polkit"
  elif "$SUDO_BIN" -n -l "$SYSTEMCTL_BIN" restart "$USER_BOT_SERVICE" >/dev/null 2>&1; then
    # Backward compatibility for existing servers before the one-time Polkit migration.
    USER_BOT_RESTART_MODE="legacy-sudo"
  else
    echo "ربات کاربران فعال است اما مجوز محدود Polkit نصب نیست؛ ابتدا ارتقای مجوز سرویس را انجام بده."
    exit 1
  fi
fi

echo "دریافت تغییرات شاخه $UPDATE_BRANCH ..."
git -C "$APP_DIR" pull --ff-only origin "$UPDATE_BRANCH"

echo "به‌روزرسانی وابستگی‌های Python ..."
"$ROOT_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

if [[ "$USER_BOT_ONLY" -eq 1 ]]; then
  echo "حالت --user-bot-only فعال است؛ سرویس پنل شخصی restart نمی‌شود."
elif [[ "$PANEL_WAS_ACTIVE" -eq 1 ]]; then
  "$SUDO_BIN" -n "$SYSTEMCTL_BIN" restart "$PANEL_SERVICE"
else
  echo "سرویس پنل پیش از به‌روزرسانی فعال نبود؛ وضعیت آن تغییر نکرد."
fi

if [[ "$USER_BOT_WAS_ACTIVE" -eq 1 ]]; then
  if [[ "$USER_BOT_RESTART_MODE" == "polkit" ]]; then
    "$SYSTEMCTL_BIN" --no-ask-password restart "$USER_BOT_SERVICE"
  else
    "$SUDO_BIN" -n "$SYSTEMCTL_BIN" restart "$USER_BOT_SERVICE"
    echo "هشدار: ربات با مجوز قدیمی sudo restart شد؛ مهاجرت یک‌باره Polkit را تکمیل کن."
  fi
else
  echo "سرویس ربات پیش از به‌روزرسانی فعال نبود؛ فعال یا شروع نشد."
fi

echo "به‌روزرسانی پایان یافت. دیتابیس‌ها، فایل تنظیمات ربات و واچ‌لیست‌ها حفظ شدند."
if [[ "$USER_BOT_ONLY" -eq 1 ]]; then
  echo "حالت محدود: فقط iranstock-userbot.service به‌روزرسانی و restart شد؛ سرویس پنل شخصی دست‌نخورده ماند."
else
  echo "فقط سرویس‌هایی که پیش از به‌روزرسانی فعال بودند restart شدند."
fi
echo "دسترسی مدیریتی updater فقط برای restart پنل و در مهاجرت قدیمی به‌صورت موقت برای restart ربات استفاده می‌شود؛ کنترل پنل ربات در نصب جدید با Polkit محدود انجام می‌شود. هیچ قانون فایروالی تغییر نمی‌کند."
