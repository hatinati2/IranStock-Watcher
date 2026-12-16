# راهنمای نصب Ubuntu

## نصب تک‌خطی

روی Ubuntu 22.04 یا 24.04 با کاربر دارای sudo:

```bash
curl -fsSL https://raw.githubusercontent.com/hatinati2/IranStock-Watcher/main/install.sh | sudo bash
```

این دستور فایل نصب را از شاخه اصلی GitHub دریافت و اجرا می‌کند. نصب‌کننده خودش مخزن را در مسیر برنامه دریافت می‌کند و پورت، مسیر اختصاصی، نام کاربری و رمز عبور را از تو می‌پرسد.

## نصب مرحله‌ای (روش جایگزین)

```bash
git clone https://github.com/hatinati2/IranStock-Watcher.git
cd IranStock-Watcher
chmod +x install.sh install_singbox.sh uninstall.sh
sudo ./install.sh
```

نصب‌کننده این موارد را می‌پرسد:
1. پورت HTTP پنل
2. مسیر اختصاصی URL
3. نام کاربری مدیر
4. رمز عبور مدیر

نمونه آدرس:
`http://203.0.113.10:8085/my-private-path/`

## رفتار HTTP و فایروال

- برنامه فقط HTTP ارائه می‌کند و TLS/HTTPS راه‌اندازی نمی‌کند.
- برنامه روی `0.0.0.0` گوش می‌دهد تا روی IP سرور قابل دسترسی باشد.
- نصب‌کننده هیچ قانون فایروالی ایجاد، حذف، فعال، غیرفعال یا تغییر نمی‌دهد.
- پورت انتخاب‌شده توسط مدیر سرور مدیریت می‌شود؛ نصب‌کننده آن را در UFW یا iptables باز نمی‌کند.
- HTTP رمزنگاری ندارد. نام کاربری، رمز عبور، کوکی نشست و داده‌های فرم در شبکه قابل شنود هستند.

## موتور Xray برای VLESS + XHTTP

لینک‌های VLESS با `type=xhttp` یا `type=splithttp` با sing-box رسمی اجرا نمی‌شوند. برای این لینک‌ها، Xray-core رسمی را نصب کن:

```bash
sudo bash /opt/iranstock-watcher/app/install_xray.sh
```

نصب‌کننده فقط باینری رسمی Xray را دریافت و SHA256 آن را بررسی می‌کند؛ سرویس systemd یا تنظیمات فایروال تغییر نمی‌کند. پنل برای لینک‌های XHTTP، Xray را به‌عنوان پراکسی SOCKS محلی اجرا می‌کند. سایر انواع پراکسی تغییری نمی‌کنند.

## مدیریت سرویس

```bash
sudo systemctl status iranstock-watcher
sudo systemctl restart iranstock-watcher
sudo systemctl stop iranstock-watcher
sudo journalctl -u iranstock-watcher -f
```

## به‌روزرسانی کد

```bash
cd /opt/iranstock-watcher/app
sudo git pull --ff-only
sudo /opt/iranstock-watcher/venv/bin/pip install -r requirements.txt
sudo systemctl restart iranstock-watcher
```

## مسیر داده‌ها

- پایگاه‌داده: `/opt/iranstock-watcher/data/iranstock.db`
- لاگ sing-box: `/opt/iranstock-watcher/data/singbox.log`
- متغیرهای محرمانه نصب: `/etc/iranstock-watcher.env`

توکن ربات و Secret پراکسی را در Git یا Issue عمومی قرار نده.

## پروکسی تلگرام

- HTTP/HTTPS و SOCKS5 مستقیماً از طریق requests پشتیبانی می‌شوند.
- VLESS و Hysteria2 از طریق sing-box محلی پشتیبانی می‌شوند. نصب‌کننده پیشنهاد نصب خودکار sing-box را نمایش می‌دهد.
- MTProxy مستقیم از طریق Telethon انجام می‌شود و به API ID و API Hash نیاز دارد.
- لینک Web Proxy تلگرام برای Bot API جایگزین HTTP/SOCKS نیست.
