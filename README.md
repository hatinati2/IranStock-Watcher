# IranStock Watcher

پنل وب دیده‌بان بورس ایران برای Ubuntu Server

## ویژگی‌ها
- پایش پیام ناظر TSETMC برای نمادهای انتخاب‌شده
- پایش اطلاعیه‌های کدال فقط برای نمادهای فهرست‌شده
- تاریخ شروع شمسی
- ارسال اعلان به چت شخصی و تفکیک کانال تلگرام پیام ناظر TSETMC از اطلاعیه‌های کدال
- اتصال تلگرام از طریق HTTP/SOCKS5 و لینک‌های VLESS/Hysteria2 با sing-box
- پشتیبانی از VLESS + XHTTP/SplitHTTP با موتور رسمی Xray-core
- رابط فارسی و راست‌چین، تاریخ‌های شمسی، گزارش وضعیت و صف ارسال پایدار
- اجرای دائمی با systemd

## نصب تک‌خطی روی Ubuntu

برای نصب سریع، این دستور را در ترمینال سرور اجرا کن؛ نصب‌کننده پورت، مسیر اختصاصی، نام کاربری و رمز عبور را از تو می‌پرسد:

```bash
curl -fsSL https://raw.githubusercontent.com/hatinati2/IranStock-Watcher/main/install.sh | sudo bash
```

اگر قابلیت ربات مستقل کاربران هنوز در شاخه اصلی ادغام نشده و می‌خواهی نسخه آزمایشی آن را روی یک **سرور تازه** نصب کنی، شاخه را صریحاً تعیین کن:

```bash
curl -fsSL https://raw.githubusercontent.com/hatinati2/IranStock-Watcher/feature/user-telegram-bot/install.sh | sudo env INSTALL_BRANCH=feature/user-telegram-bot bash
```

پس از ادغام Pull Request، دستور نصب معمولی بالا از شاخه `main` استفاده می‌کند. برای ارتقای سروری که از قبل نصب شده است، هرگز `install.sh` را اجرا نکن؛ از `update.sh` و راهنمای مهاجرت ربات مستقل استفاده کن.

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
برای دریافت آخرین نسخه از شاخه اصلی و راه‌اندازی مجدد پنل:

```bash
sudo -u iranstock bash /opt/iranstock-watcher/app/update.sh
```


## مدیریت سرویس، ری‌استارت و مشاهده لاگ‌ها

تمام فرمان‌های زیر را روی خود سرور Ubuntu اجرا کن. نام سرویس پنل `iranstock-watcher` است.

### مشاهده وضعیت سرویس

نمایش وضعیت کامل، زمان اجرا و پردازش‌های پنل:

```bash
sudo systemctl status iranstock-watcher --no-pager --full
```

فقط بررسی فعال یا غیرفعال بودن سرویس:

```bash
sudo systemctl is-active iranstock-watcher
```

### راه‌اندازی مجدد، شروع و توقف پنل

ری‌استارت پنل پس از تغییر تنظیمات یا دریافت نسخه جدید:

```bash
sudo systemctl restart iranstock-watcher
```

شروع سرویس در صورت متوقف بودن:

```bash
sudo systemctl start iranstock-watcher
```

توقف سرویس:

```bash
sudo systemctl stop iranstock-watcher
```

فعال بودن خودکار سرویس هنگام روشن‌شدن سرور:

```bash
sudo systemctl enable iranstock-watcher
```

### مشاهده لاگ‌های پنل

۱۰۰ خط آخر لاگ:

```bash
sudo journalctl -u iranstock-watcher -n 100 --no-pager
```

مشاهده زنده لاگ‌ها (برای خروج از حالت زنده، `Ctrl + C` بزن):

```bash
sudo journalctl -u iranstock-watcher -f
```

فقط خطاهای اخیر سرویس:

```bash
sudo journalctl -u iranstock-watcher -p err -n 100 --no-pager
```

لاگ‌های سرویس از زمان بوت فعلی:

```bash
sudo journalctl -u iranstock-watcher -b --no-pager
```

### مشاهده لاگ موتورهای پراکسی

لاگ sing-box:

```bash
sudo tail -n 100 /opt/iranstock-watcher/data/singbox.log
```

مشاهده زنده لاگ sing-box:

```bash
sudo tail -f /opt/iranstock-watcher/data/singbox.log
```

لاگ Xray برای VLESS + XHTTP:

```bash
sudo tail -n 100 /opt/iranstock-watcher/data/xray-runtime.log
```

مشاهده زنده لاگ Xray:

```bash
sudo tail -f /opt/iranstock-watcher/data/xray-runtime.log
```

این فایل‌ها پس از اجرای موتور مربوطه ایجاد می‌شوند؛ ممکن است پیش از اولین استفاده وجود نداشته باشند.

### بررسی پورت و پاسخ HTTP پنل

در فرمان‌های زیر، `PORT` را با پورتی که هنگام نصب انتخاب کردی و `PANEL_PATH` را با مسیر اختصاصی پنل خودت جایگزین کن. برای نمونه اگر پورت `4030` و مسیر `my-private-path` باشد:

بررسی اینکه برنامه روی پورت موردنظر گوش می‌دهد:

```bash
sudo ss -ltnp | grep ':4030'
```

بررسی پاسخ محلی پنل از داخل سرور:

```bash
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:4030/my-private-path/
```

پاسخ `200` یا `302` می‌تواند نشان دهد وب‌سرور پاسخ می‌دهد؛ برای بررسی کامل، آدرس پنل را در مرورگر نیز باز کن.

### دریافت آخرین نسخه از GitHub

فرمان به‌روزرسانی امن پروژه:

```bash
sudo -u iranstock bash /opt/iranstock-watcher/app/update.sh
sudo systemctl status iranstock-watcher --no-pager --full
```

### نکته مهم هنگام ارسال لاگ برای عیب‌یابی

خروجی `journalctl` و فایل‌های لاگ پراکسی را می‌توان برای بررسی خطا فرستاد، اما قبل از ارسال، هرگونه توکن، UUID، آدرس خصوصی یا اطلاعات محرمانه را حذف یا مخفی کن. فایل `/etc/iranstock-watcher.env` را برای دیگران ارسال نکن؛ این فایل حاوی اطلاعات ورود و کلیدهای محرمانه است.

## وضعیت پروژه
نسخه وب به‌صورت مستقل از رابط دسکتاپ پیاده‌سازی شده است. پیش از استفاده عملی، اتصال زنده به TSETMC، کدال، تلگرام و پراکسی روی سرور مقصد باید آزمایش شود.


### تفکیک مقصدهای تلگرام
در تنظیمات تلگرام می‌توان دو کانال جدا تعیین کرد: کانال پیام‌های ناظر TSETMC و کانال اطلاعیه‌های کدال. چت شخصی، در صورت واردشدن Chat ID، هر دو نوع پیام را دریافت می‌کند. در نصب‌های قدیمی، کانال مشترک قبلی تا زمان تعیین کانال‌های اختصاصی به‌عنوان مقصد پیش‌فرض حفظ می‌شود.


## ربات مستقل کاربران تلگرام

پس از دریافت نسخه‌ای که شامل این قابلیت است، تنظیم توکن جدید، شناسه و لینک کانال اجباری و فاصله Collectorها از مسیر «تنظیمات ربات کاربران» در پنل انجام می‌شود. نصب‌کننده واحد جداگانه `iranstock-userbot.service` را ثبت می‌کند اما آن را خودکار فعال یا شروع نمی‌کند. راه‌اندازی، توقف و فعال‌سازی شروع خودکار فقط از بخش مدیریت ربات و پس از ذخیره پیکربندی انجام می‌شود.

راهنمای مدیر: [docs/fa/USER-BOT-ADMIN.md](docs/fa/USER-BOT-ADMIN.md)

به‌روزرسانی از مسیر `update.sh` انجام می‌شود. اسکریپت وضعیت فعال‌بودن هر دو سرویس را پیش از دریافت کد ثبت می‌کند و فقط سرویسی را restart می‌کند که پیش از به‌روزرسانی فعال بوده است؛ دیتابیس‌ها و فایل تنظیمات خصوصی ربات را جایگزین یا حذف نمی‌کند.
