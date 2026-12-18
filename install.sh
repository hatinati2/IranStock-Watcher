#!/usr/bin/env bash
set -Eeuo pipefail

REPO_URL="https://github.com/hatinati2/IranStock-Watcher.git"
ROOT_DIR="/opt/iranstock-watcher"
APP_DIR="$ROOT_DIR/app"
DATA_DIR="$ROOT_DIR/data"
SERVICE_NAME="iranstock-watcher"
USER_BOT_SERVICE_NAME="iranstock-userbot.service"
USER_BOT_WAS_ACTIVE=0
SERVICE_FILE="/etc/systemd/system/$SERVICE_NAME.service"
ENV_FILE="/etc/iranstock-watcher.env"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "این نصب‌کننده باید با دسترسی root اجرا شود."
  echo "اجرا: sudo ./install.sh"
  exit 1
fi

# When invoked as curl | sudo bash, stdin contains the script itself.
# Read interactive answers directly from the controlling terminal instead.
if [[ ! -r /dev/tty ]]; then
  echo "ترمینال تعاملی پیدا نشد؛ نصب باید از یک نشست ترمینال اجرا شود."
  exit 1
fi
exec 3<>/dev/tty

if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet "$USER_BOT_SERVICE_NAME"; then
  USER_BOT_WAS_ACTIVE=1
fi

echo
echo "=========================================="
echo "  نصب دیده‌بان بورس ایران روی Ubuntu"
echo "=========================================="
echo

read -r -u 3 -p "پورت پنل HTTP (پیش‌فرض 8085): " APP_PORT
APP_PORT="${APP_PORT:-8085}"
if ! [[ "$APP_PORT" =~ ^[0-9]+$ ]] || (( APP_PORT < 1 || APP_PORT > 65535 )); then
  echo "پورت نامعتبر است."
  exit 1
fi

read -r -u 3 -p "مسیر اختصاصی ورود، بدون / (مثلاً iran-stock-x7p9): " PANEL_PATH
PANEL_PATH="${PANEL_PATH#/}"
PANEL_PATH="${PANEL_PATH%/}"
if [[ ${#PANEL_PATH} -lt 8 || ! "$PANEL_PATH" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "مسیر باید حداقل ۸ کاراکتر و فقط شامل حروف انگلیسی، عدد، خط تیره یا زیرخط باشد."
  exit 1
fi

read -r -u 3 -p "نام کاربری مدیر (پیش‌فرض admin): " ADMIN_USER
ADMIN_USER="${ADMIN_USER:-admin}"
if ! [[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.-]{3,48}$ ]]; then
  echo "نام کاربری نامعتبر است."
  exit 1
fi

while true; do
  read -r -s -u 3 -p "رمز عبور پنل (حداقل ۱۰ کاراکتر): " ADMIN_PASSWORD
  echo
  if (( ${#ADMIN_PASSWORD} >= 10 )); then break; fi
  echo "رمز عبور باید حداقل ۱۰ کاراکتر باشد."
done
read -r -s -u 3 -p "تکرار رمز عبور: " ADMIN_PASSWORD_CONFIRM
echo
if [[ "$ADMIN_PASSWORD" != "$ADMIN_PASSWORD_CONFIRM" ]]; then
  echo "رمزهای عبور یکسان نیستند."
  exit 1
fi
unset ADMIN_PASSWORD_CONFIRM

echo
echo "نصب پیش‌نیازهای سیستم..."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-venv python3-pip git curl ca-certificates tar sudo

if ! id iranstock >/dev/null 2>&1; then
  useradd --system --home "$ROOT_DIR" --shell /usr/sbin/nologin iranstock
fi

mkdir -p "$ROOT_DIR" "$DATA_DIR"
if [[ -d "$APP_DIR/.git" ]]; then
  git -C "$APP_DIR" pull --ff-only
else
  if [[ -e "$APP_DIR" ]]; then
    mv "$APP_DIR" "${APP_DIR}.backup.$(date +%Y%m%d%H%M%S)"
  fi
  git clone --depth 1 "$REPO_URL" "$APP_DIR"
fi

python3 -m venv "$ROOT_DIR/venv"
"$ROOT_DIR/venv/bin/pip" install --upgrade pip wheel
"$ROOT_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

export APP_PORT PANEL_PATH ADMIN_USER ADMIN_PASSWORD DATA_DIR
"$ROOT_DIR/venv/bin/python" - "$ENV_FILE" <<'PY'
import os, secrets, sys
from werkzeug.security import generate_password_hash

out = sys.argv[1]
password = os.environ.pop("ADMIN_PASSWORD")
values = {
    "APP_PORT": os.environ["APP_PORT"],
    "PANEL_PATH": os.environ["PANEL_PATH"],
    "ADMIN_USER": os.environ["ADMIN_USER"],
    "ADMIN_PASSWORD_HASH": generate_password_hash(password),
    "SESSION_SECRET": secrets.token_urlsafe(48),
    "DATA_DIR": os.environ["DATA_DIR"],
    "DB_PATH": os.path.join(os.environ["DATA_DIR"], "iranstock.db"),
    "TZ": "Asia/Tehran",
}
with open(out, "w", encoding="utf-8") as f:
    for key, value in values.items():
        f.write(f'{key}="{value}"\n')
PY
unset ADMIN_PASSWORD

install -m 0644 "$APP_DIR/deploy/iranstock-watcher.service" "$SERVICE_FILE"
chown -R iranstock:iranstock "$ROOT_DIR"
chmod 0750 "$ROOT_DIR" "$APP_DIR" "$DATA_DIR"
chmod 0600 "$ENV_FILE"

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

# Register the isolated bot unit without enabling or starting it on first install.
source "$APP_DIR/deploy/userbot-service-management.sh"
install_user_bot_service_support "$APP_DIR" "$DATA_DIR"
if [[ "$USER_BOT_WAS_ACTIVE" -eq 1 && -f "$DATA_DIR/user-bot.env" ]]; then
  systemctl restart "$USER_BOT_SERVICE_NAME"
fi

echo
echo "آیا موتور sing-box برای لینک‌های VLESS و Hysteria2 نصب شود؟ [Y/n]"
read -r -u 3 INSTALL_SINGBOX
if [[ "${INSTALL_SINGBOX:-Y}" =~ ^[Yy]$ ]]; then
  bash "$APP_DIR/install_singbox.sh"
fi

SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "=========================================="
echo "نصب انجام شد."
echo "پنل: http://${SERVER_IP:-SERVER-IP}:${APP_PORT}/${PANEL_PATH}/"
echo "نام کاربری: $ADMIN_USER"
echo "رمز عبور: همان رمزی که هنگام نصب وارد کردی"
echo
echo "وضعیت سرویس:"
systemctl --no-pager --full status "$SERVICE_NAME" || true
echo
echo "برای مشاهده لاگ:"
echo "journalctl -u $SERVICE_NAME -f"
echo "=========================================="
echo
echo "توجه: این نصب‌کننده هیچ فرمانی برای UFW، iptables، nftables یا firewalld اجرا نمی‌کند."
