#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "برای نصب sing-box اجرا کن: sudo ./install_singbox.sh"
  exit 1
fi

case "$(dpkg --print-architecture)" in
  amd64) ASSET_SUFFIX="linux-amd64.tar.gz" ;;
  arm64) ASSET_SUFFIX="linux-arm64.tar.gz" ;;
  armhf) ASSET_SUFFIX="linux-armv7.tar.gz" ;;
  *)
    echo "معماری این سرور در نصب‌کننده خودکار پشتیبانی نشده است."
    exit 1
    ;;
esac

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "دریافت آخرین نسخه رسمی sing-box از GitHub Releases..."
ASSET_URL="$(curl -fsSL https://api.github.com/repos/SagerNet/sing-box/releases/latest | python3 -c '
import json,sys
data=json.load(sys.stdin)
suffix=sys.argv[1]
assets=data.get("assets",[])
matches=[a["browser_download_url"] for a in assets if a.get("name","").endswith(suffix)]
if not matches:
    raise SystemExit("Linux archive asset not found")
print(matches[0])
' "$ASSET_SUFFIX")"

curl -fL --retry 3 "$ASSET_URL" -o "$TMP_DIR/sing-box.tar.gz"
tar -xzf "$TMP_DIR/sing-box.tar.gz" -C "$TMP_DIR"
BIN="$(find "$TMP_DIR" -type f -name sing-box -perm -u+x | head -n 1)"
if [[ -z "$BIN" ]]; then
  echo "فایل اجرایی sing-box در آرشیو پیدا نشد."
  exit 1
fi
install -m 0755 "$BIN" /usr/local/bin/sing-box
/usr/local/bin/sing-box version
echo "sing-box با موفقیت نصب شد."
