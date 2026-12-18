#!/usr/bin/env bash
set -Eeuo pipefail

KEY_PATH="/etc/iranstock-watcher-backup.key"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "این آماده‌ساز باید با دسترسی root اجرا شود: sudo bash deploy/setup-full-backup-key.sh"
  exit 1
fi

if ! id iranstock >/dev/null 2>&1; then
  echo "حساب سرویس iranstock پیدا نشد؛ ابتدا نصب برنامه را بررسی کن."
  exit 1
fi

if [[ -e "$KEY_PATH" || -L "$KEY_PATH" ]]; then
  echo "کلید بک‌آپ از قبل وجود دارد؛ برای جلوگیری از غیرقابل‌بازیابی شدن نسخه‌های قبلی، بازنویسی نشد."
  exit 1
fi

TMP_KEY="$(mktemp /etc/.iranstock-backup-key.XXXXXX)"
trap 'rm -f "$TMP_KEY"' EXIT
umask 077
if ! command -v openssl >/dev/null 2>&1; then
  echo "openssl روی سرور پیدا نشد."
  exit 1
fi
openssl rand -hex 32 > "$TMP_KEY"
install -o root -g iranstock -m 0640 "$TMP_KEY" "$KEY_PATH"

echo "کلید رمزگذاری بک‌آپ کامل ساخته شد."
echo "مسیر: $KEY_PATH"
echo "مالک: root:iranstock · مجوز: 0640"
echo "این کلید هرگز داخل فایل بک‌آپ قرار نمی‌گیرد."
echo "یک نسخه را از طریق SSH به کامپیوتر امن خود منتقل و نگهداری کن."
echo "کلید را در پنل HTTP، مخزن Git یا گفت‌وگو قرار نده."
