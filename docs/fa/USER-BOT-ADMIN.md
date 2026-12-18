# راهنمای مدیر ربات مستقل کاربران

این راهنما مربوط به ربات تلگرام کاربران است و تنظیمات ربات فعلی مدیر یا واچ‌لیست اصلی را تغییر نمی‌دهد.

## ۱. پیش‌نیازها

- نسخه‌ای از پروژه را نصب کن که شامل صفحه «تنظیمات ربات کاربران» و فایل سرویس `iranstock-userbot.service` باشد.
- از BotFather یک ربات جدید بساز؛ توکن ربات جدید را به جای توکن ربات فعلی مدیر استفاده نکن.
- یک کانال برای عضویت اجباری مشخص کن.
- ربات جدید را در کانال به‌عنوان Administrator اضافه کن و اجازه مشاهده اعضا را برایش فراهم کن.
- لینک عضویت کانال باید پیوند مستقیم HTTPS از دامنه `t.me` باشد.

### نصب تازه در زمانی که PR هنوز Draft است

تا وقتی PR شماره ۱ ادغام نشده، شاخه `main` هنوز شامل ربات مستقل و اصلاح کنترل سرویس نیست. برای نصب تازه، شاخه آزمایشی را صریحاً تعیین کن:

~~~bash
curl -fsSL https://raw.githubusercontent.com/hatinati2/IranStock-Watcher/feature/user-telegram-bot/install.sh | sudo env INSTALL_BRANCH=feature/user-telegram-bot bash
~~~

این دستور فقط برای سرور تازه و نصب اولیه است. پس از ادغام PR در `main`، نصب عادی بدون `INSTALL_BRANCH` کافی خواهد بود. برای سروری که از قبل نصب شده است، `install.sh` را اجرا نکن؛ نصب‌کننده وجود مخزن، فایل تنظیمات پنل یا دیتابیس مدیر را تشخیص می‌دهد و برای جلوگیری از بازنویسی تنظیمات متوقف می‌شود. از روند مهاجرت و `update.sh` در بخش بعد استفاده کن.


## ۲-الف. آماده‌سازی نصب موجود برای آزمون (بدون نصب مجدد)

این بخش برای سروری است که نسخه قدیمی پنل روی آن فعال است. فایل install.sh را برای ارتقا اجرا نکن؛ آن فایل نصب تازه و تعاملی است و مقادیر ورود پنل را دوباره می‌سازد.

ابتدا از داده‌های پنل و تنظیمات محیطی نسخه پشتیبان خصوصی تهیه کن:

~~~bash
sudo bash -c 'umask 077; d=/root/iranstock-backup-$(date +%Y%m%d-%H%M%S); mkdir -p "$d"; cp -a /opt/iranstock-watcher/data "$d/"; cp -a /etc/iranstock-watcher.env "$d/" 2>/dev/null || true; cp -a /etc/sudoers.d/iranstock-userbot "$d/" 2>/dev/null || true; cp -a /etc/systemd/system/iranstock-userbot.service "$d/" 2>/dev/null || true; cp -a /etc/systemd/system/iranstock-userbot-enable.service "$d/" 2>/dev/null || true; cp -a /etc/systemd/system/iranstock-userbot-disable.service "$d/" 2>/dev/null || true; cp -a /etc/polkit-1/rules.d/50-iranstock-userbot.rules "$d/" 2>/dev/null || true; echo "Backup: $d"'
~~~

وضعیت پوشه کد را بررسی کن. اگر دستور status تغییری نشان داد، ادامه نده و ابتدا علت تغییرات محلی را بررسی کن:

~~~bash
sudo -u iranstock git -C /opt/iranstock-watcher/app status --short
~~~

پس از اطمینان از تمیزبودن checkout، شاخه آزمایشی را دریافت و انتخاب کن:

~~~bash
sudo -u iranstock git -C /opt/iranstock-watcher/app fetch origin feature/user-telegram-bot
sudo -u iranstock git -C /opt/iranstock-watcher/app checkout -B feature/user-telegram-bot --track origin/feature/user-telegram-bot
~~~

بسته systemd و Polkit را روی نصب موجود آماده کن. این دستورها ربات را start یا enable نمی‌کنند:

~~~bash
sudo apt-get update
sudo apt-get install -y polkitd
sudo install -o root -g root -m 0644 /opt/iranstock-watcher/app/deploy/iranstock-userbot.service /etc/systemd/system/iranstock-userbot.service
sudo install -o root -g root -m 0644 /opt/iranstock-watcher/app/deploy/iranstock-userbot-enable.service /etc/systemd/system/iranstock-userbot-enable.service
sudo install -o root -g root -m 0644 /opt/iranstock-watcher/app/deploy/iranstock-userbot-disable.service /etc/systemd/system/iranstock-userbot-disable.service
sudo install -d -o root -g root -m 0755 /etc/polkit-1/rules.d
sudo install -o root -g root -m 0644 /opt/iranstock-watcher/app/deploy/50-iranstock-userbot.rules /etc/polkit-1/rules.d/50-iranstock-userbot.rules
~~~

قانون Polkit فقط به کاربر iranstock اجازه start/stop/restart واحد ربات و start کردن دو واحد کمکی ثابت را می‌دهد. آن واحدهای کمکی فقط فرمان ثابت systemctl enable یا disable iranstock-userbot.service را با مالک root اجرا می‌کنند؛ هیچ اجازه عمومی برای مدیریت سایر سرویس‌ها یا تغییر دلخواه unit fileها داده نمی‌شود.

مجوز sudo را فقط برای restart سرویس پنل در زمان اجرای updater نگه دار و مجوزهای قدیمی ربات را با این فایل جایگزین کن:

~~~bash
SYSTEMCTL_BIN="$(command -v systemctl)"
printf 'iranstock ALL=(root) NOPASSWD: %s restart iranstock-watcher.service\n' "$SYSTEMCTL_BIN" | sudo tee /etc/sudoers.d/iranstock-userbot >/dev/null
sudo chown root:root /etc/sudoers.d/iranstock-userbot
sudo chmod 0440 /etc/sudoers.d/iranstock-userbot
sudo visudo -cf /etc/sudoers.d/iranstock-userbot
sudo visudo -c
sudo systemctl daemon-reload
~~~

اگر فایل تنظیمات قدیمی وجود دارد، آن را بدون حذف نسخه قبلی به مسیر جدید منتقل کن:

~~~bash
if sudo test -f /etc/iranstock-userbot.env && ! sudo test -e /opt/iranstock-watcher/data/user-bot.env; then
  sudo install -o iranstock -g iranstock -m 0600 /etc/iranstock-userbot.env /opt/iranstock-watcher/data/user-bot.env
fi
if sudo test -e /opt/iranstock-watcher/data/user-bot.env; then
  sudo chown iranstock:iranstock /opt/iranstock-watcher/data/user-bot.env
  sudo chmod 0600 /opt/iranstock-watcher/data/user-bot.env
fi
sudo systemctl daemon-reload
~~~

حالا updater را با حساب محدود و با انتخاب صریح شاخه آزمایشی اجرا کن:

~~~bash
sudo -u iranstock env UPDATE_BRANCH=feature/user-telegram-bot bash /opt/iranstock-watcher/app/update.sh
~~~

این مرحله در صورت فعال بودن، سرویس فعلی پنل را restart می‌کند تا کد جدید بارگذاری شود؛ چند لحظه دسترسی پنل قطع و دوباره برقرار می‌شود. سرویس ربات کاربران همچنان خاموش و غیرفعال می‌ماند تا پس از ذخیره توکن و تأیید کانال، خودت از پنل آن را شروع کنی. هیچ دیتابیس یا فایل تنظیمات مدیر حذف یا بازنویسی نمی‌شود.

پس از به‌روزرسانی، وارد پنل شو و بخش «تنظیمات ربات کاربران» را باز کن. توکن ربات آزمایشی را مستقیماً در همان صفحه وارد کن؛ توکن را در ترمینال، گزارش یا گفت‌وگو قرار نده. برای آزمون اولیه از کانال آزمایشی و دو حساب تلگرام استفاده کن. دکمه «شروع ربات» فقط پردازش ربات را شروع می‌کند؛ برای اجرای خودکار پس از reboot باید جداگانه «فعال‌سازی شروع خودکار» را انتخاب کنی.

## ۲. تنظیمات از داخل پنل

۱. وارد پنل وب مدیر شو.
۲. از بالای داشبورد روی «تنظیمات ربات کاربران» بزن.
۳. توکن ربات جدید را وارد کن.
۴. شناسه کانال را به‌صورت `@channel_name` یا شناسه عددی `-100...` وارد کن.
۵. لینک عضویت را وارد کن؛ برای کانال عمومی نمونه `https://t.me/channel_name` است.
۶. فاصله بررسی TSETMC را در بازه ۲۰ تا ۶۰۰ ثانیه و فاصله بررسی کدال را در بازه ۱۲۰ تا ۳۶۰۰ ثانیه تنظیم کن.
۷. تنظیمات را ذخیره کن.

فیلد توکن پس از بارگذاری صفحه همیشه خالی است. اگر توکن جدیدی وارد نکنی، توکن موجود حفظ می‌شود. برای حذف توکن، گزینه «حذف صریح توکن ذخیره‌شده» را علامت بزن. مقدار کامل توکن هرگز در صفحه یا دیتابیس تنظیمات برنامه نمایش داده نمی‌شود.

توکن در فایل مستقل زیر ذخیره می‌شود:

`/opt/iranstock-watcher/data/user-bot.env`

مجوز فایل باید `0600` باشد و مالک آن کاربر سرویس `iranstock` باشد. این فایل را در مخزن Git، گزارش خطا، گفت‌وگو یا تیکت پشتیبانی قرار نده.

## ۳. بررسی اتصال و کانال

از همان صفحه، «بررسی اتصال ربات و دسترسی مدیر کانال» را اجرا کن. نتیجه موفق باید هر دو مورد زیر را تأیید کند:

- Telegram Bot API توکن را می‌پذیرد و هویت پاسخ متعلق به یک Bot است.
- ربات در کانال اجباری وضعیت `administrator` یا `creator` دارد.

اگر ربات مدیر کانال نباشد، عضویت کاربران به‌طور قابل اتکا بررسی نمی‌شود؛ تا رفع این موضوع ربات کاربران را شروع نکن. خطای API یا پاسخ نامعتبر عضویت را تأییدشده تلقی نمی‌کند.

## ۴. اجرای سرویس مستقل

پس از ذخیره تنظیمات و تأیید اتصال، در بخش «مدیریت سرویس مستقل» می‌توانی:

- «شروع ربات» را برای اجرای سرویس انتخاب کنی.
- «توقف ربات» را برای توقف پردازش جدید استفاده کنی.
- «راه‌اندازی مجدد ربات» را پس از تغییر توکن، کانال یا فاصله‌ها اجرا کنی.
- «فعال‌سازی شروع خودکار» را فقط زمانی انتخاب کنی که می‌خواهی ربات پس از reboot سرور نیز اجرا شود.
- «غیرفعال‌سازی شروع خودکار» را برای جلوگیری از اجرای خودکار بعدی به‌کار ببری.

نصب‌کننده واحد systemd را ثبت می‌کند، اما سرویس جدید را خودکار فعال یا شروع نمی‌کند. عملیات پنل فقط واحد `iranstock-userbot.service` را هدف می‌گیرد و به سرویس `iranstock-watcher.service`، MonitorWorker، واچ‌لیست مدیر، تنظیمات ربات فعلی یا صف اعلان مدیر دست نمی‌زند.

پنل با درخواست مستقیم systemd و مجوز محدود Polkit کار می‌کند؛ برای همین محدودیت NoNewPrivileges سرویس پنل حذف نمی‌شود. مجوز start/stop/restart فقط به واحد ربات و دو واحد کمکی ثابت محدود است و هیچ دسترسی عمومی به systemd یا اجرای فرمان دلخواه وجود ندارد.

## ۵. به‌روزرسانی و حفظ داده‌ها

به‌روزرسانی را با اسکریپت پروژه انجام بده:

```bash
sudo -u iranstock bash /opt/iranstock-watcher/app/update.sh
```

این اسکریپت باید با حساب محدود `iranstock` اجرا شود، نه root؛ به همین دلیل کد قابل‌نوشتن توسط حساب سرویس با سطح root اجرا نمی‌شود. این اسکریپت فقط روی شاخه فعلی و با fast-forward اجرا می‌شود. پیش از update وضعیت فعال بودن پنل و ربات را می‌خواند و فقط سرویس‌هایی را restart می‌کند که قبلاً فعال بوده‌اند. سرویس رباتی که غیرفعال بوده خودکار start یا enable نمی‌شود.

دیتابیس اصلی مدیر، دیتابیس مستقل ربات کاربران و فایل `user-bot.env` در مسیر داده‌ها قرار دارند و توسط update جایگزین نمی‌شوند.

## ۶. حذف نصب

اسکریپت `uninstall.sh` واحدهای systemd پنل و ربات و فایل sudoers محدود ربات را حذف می‌کند. سپس جداگانه می‌پرسد که آیا مسیر برنامه و داده‌ها نیز حذف شوند. پاسخ پیش‌فرض «خیر» است؛ در صورت حفظ داده‌ها، فایل تنظیمات ربات و هر دو دیتابیس باقی می‌مانند.

حذف داده‌ها برگشت‌پذیر نیست؛ فقط در صورت داشتن نسخه پشتیبان و قصد قطعی برای حذف، آن را تأیید کن.

## ۷. آزمون پذیرش قبل از استفاده عمومی

از ربات و کانال آزمایشی و حداقل دو حساب تلگرام استفاده کن:

۱. حساب اول عضو کانال شود و حساب دوم عضو نباشد.
۲. حساب اول نمادهای A و B و حساب دوم پس از عضویت نمادهای B و C را انتخاب کند.
۳. رویدادهای آزمایشی نمادهای A، B و C را بررسی کن؛ هر اعلان باید فقط به مشترکان همان نماد برسد.
۴. حساب اول را از کانال خارج کن و بررسی کن که دسترسی/ارسال پس از پایان اعتبار cache متوقف شود.
۵. کارکرد واچ‌لیست مدیر، سرویس فعلی و صف اعلان‌های مدیر را قبل و بعد مقایسه کن.
۶. restart و retry را بررسی کن تا اعلان موفق تکراری ارسال نشود.

تا تکمیل این آزمون، ربات را برای کاربران عمومی فعال نکن. Collector کدال در نسخه فعلی فقط صفحه اول جدیدترین نتایج هر نماد را بررسی می‌کند و ممکن است در بازه‌هایی با تعداد زیاد اطلاعیه، گزارش قدیمی‌تر را از دست بدهد.


## پراکسی مشترک همه ربات‌های تلگرام

- تنها منبع پراکسی، فیلد «پراکسی تلگرام» در تنظیمات تلگرام داشبورد اصلی است؛ برای ربات کاربران یا ربات‌هایی که در آینده به پنل اضافه می‌شوند، لینک جداگانه وارد نکن.
- پنل در زمان ذخیره تنظیمات ربات یا پیش از شروع/راه‌اندازی مجدد آن، آخرین مقدار را به فایل محیطی خصوصی ربات منتقل می‌کند. مقدار در آن فایل به‌صورت Base64 URL-safe ثبت می‌شود تا قالب EnvironmentFile به‌هم نریزد؛ این کدگذاری رمزنگاری نیست و حفاظت واقعی فایل با مجوز 0600 انجام می‌شود.
- هر پردازش ربات از همان منبع مشترک، پل محلی اختصاصی خودش را با sing-box یا Xray اجرا می‌کند. بنابراین تنظیم پراکسی مشترک است اما پردازش‌ها و چرخه عمر آن‌ها مستقل باقی می‌ماند.
- تمام درخواست‌های Telegram Bot API ربات جدید (از جمله getMe، getUpdates، بررسی عضویت و ارسال پیام) از همان پل عبور می‌کنند.
- پس از تغییر پراکسی در داشبورد اصلی، رباتی که از قبل فعال است باید جداگانه Restart شود تا مسیر تازه را دریافت کند.
- MTProxy مستقیم برای HTTP Bot API قابل استفاده نیست؛ در صورت انتخاب MTProxy، آزمون اتصال و شروع ربات جدید با پیام خطای مشخص متوقف می‌شود. از HTTP/SOCKS5 یا لینک‌های پشتیبانی‌شده VLESS/VMess/Trojan/Shadowsocks/TUIC/Hysteria2 استفاده کن.
