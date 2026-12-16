#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "این نصب‌کننده باید با دسترسی root اجرا شود."
  echo "اجرا: sudo bash install_xray.sh"
  exit 1
fi

case "$(uname -m)" in
  x86_64|amd64) XRAY_ARCH="64" ;;
  aarch64|arm64) XRAY_ARCH="arm64-v8a" ;;
  *)
    echo "معماری پشتیبانی‌نشده: $(uname -m)"
    exit 1
    ;;
esac

if command -v xray >/dev/null 2>&1; then
  echo "Xray از قبل نصب است:"
  xray version 2>/dev/null || xray -version 2>/dev/null || true
  echo "برای استفاده از آن نیازی به نصب مجدد نیست."
  exit 0
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ARCHIVE="Xray-linux-${XRAY_ARCH}.zip"
BASE_URL="https://github.com/XTLS/Xray-core/releases/latest/download/${ARCHIVE}"

echo "دریافت Xray-core رسمی از مخزن XTLS..."
curl -fL --retry 3 "$BASE_URL" -o "$TMP_DIR/$ARCHIVE"
curl -fsSL --retry 3 "${BASE_URL}.dgst" -o "$TMP_DIR/$ARCHIVE.dgst"

EXPECTED="$(awk -F '= ' '/256=/ {print $2; exit}' "$TMP_DIR/$ARCHIVE.dgst")"
ACTUAL="$(sha256sum "$TMP_DIR/$ARCHIVE" | awk '{print $1}')"
if [[ -z "$EXPECTED" || "$EXPECTED" != "$ACTUAL" ]]; then
  echo "اعتبارسنجی SHA256 فایل Xray ناموفق بود؛ نصب متوقف شد."
  exit 1
fi

python3 - "$TMP_DIR/$ARCHIVE" "$TMP_DIR/extract" <<'PY'
import pathlib
import sys
import zipfile

archive = pathlib.Path(sys.argv[1])
target = pathlib.Path(sys.argv[2])
target.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(archive) as zipped:
    names = [name for name in zipped.namelist() if pathlib.PurePosixPath(name).name == "xray"]
    if len(names) != 1:
        raise SystemExit("فایل اجرایی xray در آرشیو رسمی پیدا نشد یا آرشیو مبهم است.")
    info = zipped.getinfo(names[0])
    if info.file_size <= 0 or info.file_size > 100 * 1024 * 1024:
        raise SystemExit("اندازه فایل اجرایی Xray غیرعادی است.")
    data = zipped.read(info)
    (target / "xray").write_bytes(data)
PY

install -o root -g root -m 0755 "$TMP_DIR/extract/xray" /usr/local/bin/xray
echo
echo "Xray-core نصب شد:"
/usr/local/bin/xray version 2>/dev/null || /usr/local/bin/xray -version
echo
echo "این نصب‌کننده فقط باینری را در /usr/local/bin/xray قرار می‌دهد."
echo "هیچ سرویس systemd، فایروال یا قانون شبکه‌ای را تغییر نمی‌دهد."
