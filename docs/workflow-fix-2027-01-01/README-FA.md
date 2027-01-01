# اصلاح workflow بیداری — فایل‌های آماده اعمال (۱ ژانویه ۲۰۲۷)

GitHub App مجوز `workflows` ندارد (403 هنگام تلاش مستقیم)، پس این فایل‌ها آماده‌اند تا
با یک تأیید/کلیک مالک در رابط وب GitHub روی مسیر `.github/workflows/` اعمال شوند،
یا بعد از دادن مجوز workflows به Muse GitHub App توسط خود نور اعمال شوند.

- `trigger-v2-staging-autopilot.yml.txt`: کرون 7,22,37,52 + dispatch با confirm_demo_execution=YES (فقط دمو)
- `gem-hunter-v3-live-worker.yml.txt`: حذف اجرای کل تست‌ها قبل از اسکن + کرون 7,37
- `gem-hunter-v2-read-only-scan.yml.txt`: حذف chat_id هاردکد؛ فقط از سکرت
- `independent-radar-hf-keepalive.yml.txt`: جدا شدن چرخه موتور ۲ از پینگ HF + کرون 9,24,39,54

تا اعمال این‌ها، زمان‌بندی خودکار موتور ۱ اثبات‌شده نیست. چرخه دستی دمو با مسیر
push موجود workflow اجرا و قلب‌تپ ثبت می‌شود.
