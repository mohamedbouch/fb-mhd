# MOUD Facebook Live Stream Bot

بوت Telegram لتشغيل بث FFmpeg إلى Facebook Live، مع مصادر احتياطية وشعار اختياري.

## الملفات

- `bot.py` — كود البوت.
- `requirements.txt` — مكتبات Python.
- `Dockerfile` — بيئة نشر تتضمن FFmpeg.
- `.env.example` — نموذج متغيرات البيئة.
- `.gitignore` — يمنع رفع الأسرار والملفات المؤقتة.

## التشغيل محلياً

يتطلب Python 3.10 أو أحدث وFFmpeg.

1. انسخ `.env.example` إلى `.env`.
2. ضع رمز Telegram Bot في `BOT_TOKEN`.
3. ضع رقم حسابك الرقمي في `ALLOWED_USER_IDS` لحصر الاستخدام عليك.
4. ثبّت FFmpeg على النظام.
5. نفّذ:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python bot.py
```

على Windows فعّل البيئة عبر `.venv\\Scripts\\activate`.

## النشر باستخدام Docker / Railway

ارفع محتويات المشروع إلى مستودع GitHub، ثم اربط المستودع بخدمة تدعم Docker.
أضف متغيرات البيئة في إعدادات الخدمة:

- `BOT_TOKEN` (إلزامي)
- `ALLOWED_USER_IDS` (موصى به بشدة)
- بقية الإعدادات اختيارية.

سيكتشف Railway ملف `Dockerfile` ويبني الحاوية. لا ترفع ملف `.env` أو رمز البوت إلى GitHub.

## أوامر البوت

- `/start` عرض التعليمات.
- `/stream` إعداد بث جديد.
- `/status` حالة البث.
- `/stop` إيقاف البث.
- `/cancel` إلغاء إعداد البث.

## ملاحظات مهمة

- يجب أن تملك حق استخدام مصدر الفيديو ومفتاح البث.
- لا ترسل Stream Key أو BOT_TOKEN إلى أي شخص، ولا تضعهما في ملفات GitHub.
- عند نشر البوت للعامة، عيّن `ALLOWED_USER_IDS` حتى لا يتمكن الآخرون من استخدام موارد الخادم.
- البث يستهلك موارد CPU وشبكة مستمرة؛ اختر استضافة تسمح بعمليات طويلة الأمد وباستهلاك FFmpeg.
- هذا المشروع لا يضمن أن كل رابط HLS سيعمل؛ قد تتطلب بعض المصادر ترويسات أو ملفات تعريف ارتباط أو آليات وصول خاصة.
