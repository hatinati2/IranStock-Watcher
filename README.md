# IranStock Watcher

پنل وب دیده‌بان بورس ایران برای Ubuntu Server

## ویژگی‌ها
- پایش پیام ناظر TSETMC برای نمادهای انتخاب‌شده
- پایش اطلاعیه‌های کدال فقط برای نمادهای فهرست‌شده
- تاریخ شروع شمسی
- ارسال اعلان به چت ربات و کانال تلگرام
- اتصال تلگرام از طریق HTTP/SOCKS5 و لینک‌های VLESS/Hysteria2 با sing-box
- پشتیبانی از VLESS + XHTTP/SplitHTTP با موتور رسمی Xray-core
- رابط فارسی و راست‌چین، تاریخ‌های شمسی، گزارش وضعیت و صف ارسال پایدار
- اجرای دائمی با systemd

## نصب تک‌خطی روی Ubuntu

برای نصب سریع، این دستور را در ترمینال سرور اجرا کن؛ نصب‌کننده پورت، مسیر اختصاصی، نام کاربری و رمز عبور را از تو می‌پرسد:

```bash
curl -fsSL https://raw.githubusercontent.com/hatinati2/IranStock-Watcher/main/install.sh | sudo bash
```

## نصب مرحله‌ای (روش جایگزین)

```bash
git clone https://github.com/hatinati2/IranStock-Watcher.git
cd IranStock-Watcher
chmod +x install.sh
sudo ./install.sh
```

نصب‌کننده هنگام اجرا پورت، مسیر اختصاصی URL، نام کاربری و رمز پنل را می‌پرسد. نمونه:
`http://SERVER-IP:8085/my-private-path`

## نصب موتور Xray برای VLESS + XHTTP

لینک‌های VLESS که در پارامترشان `type=xhttp` یا `type=splithttp` دارند، در sing-box رسمی پشتیبانی نمی‌شوند. برای این نوع لینک، موتور رسمی Xray-core لازم است. پس از نصب پنل، روی سرور اجرا کن:

```bash
sudo bash /opt/iranstock-watcher/app/install_xray.sh
```

این نصب‌کننده باینری رسمی Xray را از انتشارهای XTLS دریافت و SHA256 آن را بررسی می‌کند؛ سرویس systemd یا قانون فایروال ایجاد نمی‌کند. برنامه فقط هنگام استفاده از VLESS + XHTTP، Xray را به‌صورت محلی اجرا می‌کند. سایر لینک‌های VLESS و Hysteria2 همچنان با sing-box کار می‌کنند.

## رفتار شبکه
- پنل فقط با HTTP اجرا می‌شود؛ HTTPS یا گواهی TLS راه‌اندازی نمی‌شود.
- برنامه هیچ قانون UFW، iptables، nftables یا firewalld را ایجاد، فعال، غیرفعال یا تغییر نمی‌دهد.
- سرویس روی `0.0.0.0` گوش می‌دهد. دسترسی واقعی از بیرون همچنان تابع شبکه و تنظیمات خود سرور/ارائه‌دهنده است.
- HTTP رمزنگاری ندارد. اطلاعات ورود و تنظیمات در مسیر شبکه به‌صورت متن قابل مشاهده‌اند؛ استفاده از این حالت مسئولیت مدیر سرور است.

## داده‌ها
داده‌ها و تنظیمات در `/opt/iranstock-watcher/data` ذخیره می‌شوند. توکن‌ها در فایل تنظیمات محلی سرور ذخیره شده و نباید در Git قرار گیرند.

## به‌روزرسانی
```bash
cd /opt/iranstock-watcher/app
sudo git pull
sudo systemctl restart iranstock-watcher
```

## وضعیت پروژه
نسخه وب به‌صورت مستقل از رابط دسکتاپ پیاده‌سازی شده است. پیش از استفاده عملی، اتصال زنده به TSETMC، کدال، تلگرام و پراکسی روی سرور مقصد باید آزمایش شود.
