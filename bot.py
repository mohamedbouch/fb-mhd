
import os
import asyncio
import logging
import subprocess
import tempfile
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ConversationHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")

VIDEO_BITRATE = os.getenv("VIDEO_BITRATE", "2500k")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "128k")
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
RETRY_DELAY = max(3, int(os.getenv("RETRY_DELAY", "8")))
LOGO_WIDTH = max(40, int(os.getenv("LOGO_WIDTH", "150")))
LOGO_OPACITY = min(1.0, max(0.1, float(os.getenv("LOGO_OPACITY", "1.0"))))
OVERLAY_FONT = os.getenv(
    "OVERLAY_FONT",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
)
MAX_SOURCES = max(1, int(os.getenv("MAX_SOURCES", "10")))

# المسافة الافتراضية من حافة الفيديو
LOGO_MARGIN_X = max(0, int(os.getenv("LOGO_MARGIN_X", "24")))
LOGO_MARGIN_Y = max(0, int(os.getenv("LOGO_MARGIN_Y", "24")))

# أقصى إزاحة مسموحة
MAX_LOGO_OFFSET = 2000

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("moud_stream_bot")

WAIT_STREAM_KEY, WAIT_SOURCES, WAIT_SOURCE_HEADERS, WAIT_PERMISSION, \
WAIT_LOGO, WAIT_LOGO_POSITION, WAIT_LOGO_SIZE, \
WAIT_LOGO_OPACITY, WAIT_BOTTOM_TEXT, CONFIRM = range(10)

active_streams: dict[int, dict] = {}

ALLOWED_SCHEMES = {
    "http", "https", "rtmp", "rtmps", "rtmpt", "rtmpe",
    "rtsp", "rtsps", "udp", "srt", "ftp", "mmsh",
}

STATIC_FILE_EXTENSIONS = {
    "mp4", "mkv", "mov", "webm", "avi"
}


def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return (
            parsed.scheme.lower() in ALLOWED_SCHEMES
            and bool(parsed.netloc)
        )
    except Exception:
        return False


def detect_format(url: str) -> str:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix.lstrip(".")
    return suffix.upper() if suffix else "AUTO"


def parse_sources(text: str):
    candidates = [
        line.strip()
        for line in text.splitlines()
        if line.strip()
    ]

    valid = []
    invalid = []

    for item in candidates:
        if is_valid_url(item):
            if item not in valid:
                valid.append(item)
        else:
            invalid.append(item)

    return valid[:MAX_SOURCES], invalid


def parse_headers(text: str) -> dict:
    result = {}

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if not line:
            continue

        if ":" not in line:
            raise ValueError(
                "كل هيدر يجب أن يكون بالشكل Name: value"
            )

        name, value = line.split(":", 1)
        name = name.strip()
        value = value.strip()

        if not name or any(ch.isspace() for ch in name):
            raise ValueError("اسم الهيدر غير صالح")

        if any(ch in name for ch in "\r\n:"):
            raise ValueError("اسم الهيدر غير صالح")

        if any(ch in value for ch in "\r\n"):
            raise ValueError("قيمة الهيدر غير صالحة")

        result[name] = value

    return result


def cleanup_temp_file(path):
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning(
                "Could not remove temporary file: %s", path
            )


def build_ffmpeg_command(
    source,
    target,
    logo_path,
    source_headers=None,
    logo_position="top_right",
    logo_width=LOGO_WIDTH,
    logo_opacity=LOGO_OPACITY,
    bottom_text="",
    logo_x=0,
    logo_y=0,
):
    """
    بناء أمر FFmpeg.
    logo_x:
        موجب = يمين
        سالب = يسار

    logo_y:
        موجب = أسفل
        سالب = أعلى
    """

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
    ]

    source_scheme = urlparse(source).scheme.lower()

    if source_scheme in {"http", "https"}:
        cmd += [
            "-rw_timeout", "20000000",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "10",
        ]

        if source_headers:
            header_block = "".join(
                f"{name}: {value}\r\n"
                for name, value in source_headers.items()
            )
            cmd += ["-headers", header_block]

    elif source_headers:
        logger.warning(
            "Custom HTTP headers ignored for protocol: %s",
            source_scheme,
        )

    ext = Path(
        urlparse(source).path
    ).suffix.lower().lstrip(".")

    if ext in STATIC_FILE_EXTENSIONS:
        cmd += ["-re"]

    cmd += ["-i", source]

    if logo_path:
        cmd += [
            "-loop", "1",
            "-framerate", "25",
            "-i", logo_path,
        ]

    filters = []
    current = "0:v:0"

    if logo_path:

        # إحداثيات الموضع الأساسي
        positions = {
            "top_right": (
                f"W-w-{LOGO_MARGIN_X}+({logo_x}):"
                f"{LOGO_MARGIN_Y}+({logo_y})"
            ),

            "top_left": (
                f"{LOGO_MARGIN_X}+({logo_x}):"
                f"{LOGO_MARGIN_Y}+({logo_y})"
            ),

            "bottom_right": (
                f"W-w-{LOGO_MARGIN_X}+({logo_x}):"
                f"H-h-{LOGO_MARGIN_Y}+({logo_y})"
            ),

            "bottom_left": (
                f"{LOGO_MARGIN_X}+({logo_x}):"
                f"H-h-{LOGO_MARGIN_Y}+({logo_y})"
            ),

            "center": (
                f"(W-w)/2+({logo_x}):"
                f"(H-h)/2+({logo_y})"
            ),
        }

        xy = positions.get(
            logo_position,
            positions["top_right"],
        )

        filters.append(
            "[1:v]"
            "format=rgba,"
            f"colorchannelmixer=aa={logo_opacity:.2f},"
            f"scale={logo_width}:-1"
            "[logo]"
        )

        filters.append(
            f"[{current}][logo]"
            f"overlay={xy}:format=auto"
            "[vlogo]"
        )

        current = "vlogo"

    if bottom_text.strip():

        safe_text = (
            bottom_text
            .replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("'", "\\'")
            .replace("%", "\\%")
            .replace(",", "\\,")
            .replace(";", "\\;")
            .replace("[", "\\[")
            .replace("]", "\\]")
        )

        filters.append(
            f"[{current}]"
            f"drawtext=fontfile='{OVERLAY_FONT}':"
            f"text='{safe_text}':"
            "fontcolor=white:"
            "fontsize=26:"
            "box=1:"
            "boxcolor=0x071A30CC:"
            "boxborderw=14:"
            "x=(w-text_w)/2:"
            "y=h-text_h-35:"
            "fix_bounds=1"
            "[vtext]"
        )

        current = "vtext"

    if filters:
        cmd += [
            "-filter_complex",
            ";".join(filters),
            "-map", f"[{current}]",
            "-map", "0:a:0?",
        ]
    else:
        cmd += [
            "-map", "0:v:0",
            "-map", "0:a:0?",
        ]

    cmd += [
        "-c:v", "libx264",
        "-preset", FFMPEG_PRESET,
        "-tune", "zerolatency",
        "-b:v", VIDEO_BITRATE,
        "-maxrate", VIDEO_BITRATE,
        "-bufsize", "5000k",
        "-pix_fmt", "yuv420p",
        "-g", "50",
        "-c:a", "aac",
        "-b:a", AUDIO_BITRATE,
        "-ar", "44100",
        "-ac", "2",
        "-max_muxing_queue_size", "1024",
        "-f", "flv",
        target,
    ]

    return cmd


def start_ffmpeg(
    source,
    target,
    logo_path,
    log_path,
    settings,
    source_headers=None,
):
    cmd = build_ffmpeg_command(
        source,
        target,
        logo_path,
        source_headers,
        settings.get("logo_position", "top_right"),
        settings.get("logo_width", LOGO_WIDTH),
        settings.get("logo_opacity", LOGO_OPACITY),
        settings.get("bottom_text", ""),
        settings.get("logo_x", 0),
        settings.get("logo_y", 0),
    )

    with open(
        log_path,
        "a",
        encoding="utf-8",
        errors="replace",
    ) as log_file:

        log_file.write(
            f"\n\n===== {datetime.now().isoformat()} "
            f"| SOURCE: {source} =====\n"
        )
        log_file.flush()

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

    return proc


async def notify(context, chat_id, message):
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=message,
        )
    except Exception:
        logger.exception("Could not send Telegram notification")


async def start(update, context):
    await update.message.reply_text(
        "🎥 بوت البث المباشر إلى Facebook\n\n"
        "/stream - إعداد بث جديد\n"
        "/stop - إيقاف البث\n"
        "/status - حالة البث\n"
        "/cancel - إلغاء الإعداد الحالي\n"
        "/help - جميع الأوامر\n\n"
        "يمكنك التحكم في الشعار وتحريكه أثناء البث."
    )


async def stream_start(update, context):
    user_id = update.effective_user.id
    current = active_streams.get(user_id)

    if current and current.get("running"):
        await update.message.reply_text(
            "⚠️ لديك بث نشط. أرسل /stop أولاً."
        )
        return ConversationHandler.END

    context.user_data.clear()

    await update.message.reply_text(
        "🔑 أرسل مفتاح البث من Facebook Live Producer.\n"
        "لا تشارك هذا المفتاح مع أي شخص."
    )

    return WAIT_STREAM_KEY


async def receive_key(update, context):
    key = (update.message.text or "").strip()

    if len(key) < 6 or any(ch.isspace() for ch in key):
        await update.message.reply_text(
            "❌ المفتاح يبدو غير صالح."
        )
        return WAIT_STREAM_KEY

    context.user_data["stream_key"] = key

    await update.message.reply_text(
        "🔗 أرسل روابط المصادر، رابطاً في كل سطر.\n\n"
        "يدعم FFmpeg صيغاً مثل M3U8 وTS وMPD وMP4 وMKV وFLV وRTMP.\n"
        f"الحد الأقصى: {MAX_SOURCES} روابط."
    )

    return WAIT_SOURCES


async def receive_sources(update, context):
    sources, invalid = parse_sources(
        update.message.text or ""
    )

    if not sources:
        await update.message.reply_text(
            "❌ لم أجد رابطاً صالحاً."
        )
        return WAIT_SOURCES

    context.user_data["sources"] = sources
    context.user_data["source_headers"] = [
        {} for _ in sources
    ]
    context.user_data["header_index"] = 0

    invalid_note = (
        f"\nتم تجاهل {len(invalid)} رابط غير صالح."
        if invalid else ""
    )

    await update.message.reply_text(
        f"✅ تم قبول {len(sources)} مصدر.{invalid_note}\n\n"
        f"🔐 هيدرات السيرفر 1 من {len(sources)}\n"
        "أرسل الهيدرات بصيغة Name: value.\n\n"
        "User-Agent: Mozilla/5.0\n"
        "Referer: https://example.com/\n"
        "Origin: https://example.com\n\n"
        "إذا لم يحتاج السيرفر هيدرات أرسل /skip_headers."
    )

    return WAIT_SOURCE_HEADERS


async def receive_source_headers(update, context):
    index = context.user_data.get("header_index", 0)
    sources = context.user_data.get("sources", [])

    if index >= len(sources):
        await update.message.reply_text(
            "❌ حدث خطأ. أرسل /cancel وابدأ من جديد."
        )
        return ConversationHandler.END

    raw = (update.message.text or "").strip()

    try:
        headers = (
            {}
            if raw == "/skip_headers"
            else parse_headers(raw)
        )
    except ValueError as exc:
        await update.message.reply_text(
            f"❌ {exc}\nأعد إرسال الهيدرات."
        )
        return WAIT_SOURCE_HEADERS

    context.user_data["source_headers"][index] = headers

    index += 1
    context.user_data["header_index"] = index

    if index < len(sources):
        await update.message.reply_text(
            f"✅ تم حفظ هيدرات السيرفر {index}.\n\n"
            f"🔐 هيدرات السيرفر {index + 1} من {len(sources)}\n"
            "أرسل الهيدرات أو /skip_headers."
        )
        return WAIT_SOURCE_HEADERS

    await update.message.reply_text(
        "✅ تم إعداد الهيدرات.\n\n"
        "⚖️ أكد أن لديك إذناً قانونياً وصريحاً "
        "لإعادة بث كل مصدر وأن شروطه تسمح بذلك.\n\n"
        "أرسل /authorized للمتابعة."
    )

    return WAIT_PERMISSION


async def confirm_authorized(update, context):
    context.user_data["authorized"] = True

    await update.message.reply_text(
        "🖼️ أرسل صورة الشعار أو /skip_logo."
    )

    return WAIT_LOGO


async def receive_logo(update, context):
    message = update.message

    try:
        if message.photo:
            telegram_file = await message.photo[-1].get_file()
            suffix = ".jpg"

        elif (
            message.document
            and (message.document.mime_type or "").lower()
            in {"image/jpeg", "image/png"}
        ):
            telegram_file = await message.document.get_file()
            suffix = (
                ".png"
                if message.document.mime_type == "image/png"
                else ".jpg"
            )

        else:
            await message.reply_text(
                "❌ أرسل صورة JPG أو PNG أو /skip_logo."
            )
            return WAIT_LOGO

        fd, logo_path = tempfile.mkstemp(
            prefix="moud_logo_",
            suffix=suffix,
        )
        os.close(fd)

        await telegram_file.download_to_drive(
            custom_path=logo_path
        )

        context.user_data["logo_path"] = logo_path

        await ask_logo_position(message)

        return WAIT_LOGO_POSITION

    except Exception:
        logger.exception("Logo download failed")

        await message.reply_text(
            "❌ تعذر تحميل الشعار."
        )

        return WAIT_LOGO


async def skip_logo(update, context):
    context.user_data["logo_path"] = None

    await ask_logo_position(update.message)

    return WAIT_LOGO_POSITION


async def ask_logo_position(message):
    await message.reply_text(
        "📍 اختر مكان الشعار:\n\n"
        "1 أعلى اليمين\n"
        "2 أعلى اليسار\n"
        "3 أسفل اليمين\n"
        "4 أسفل اليسار\n"
        "5 الوسط\n\n"
        "أرسل رقماً من 1 إلى 5."
    )


async def receive_logo_position(update, context):
    choices = {
        "1": "top_right",
        "2": "top_left",
        "3": "bottom_right",
        "4": "bottom_left",
        "5": "center",
    }

    value = (update.message.text or "").strip()

    if value not in choices:
        await update.message.reply_text(
            "❌ أرسل رقماً من 1 إلى 5."
        )
        return WAIT_LOGO_POSITION

    context.user_data["logo_position"] = choices[value]

    await update.message.reply_text(
        "📏 أرسل عرض الشعار بالبكسل (40 إلى 500)."
    )

    return WAIT_LOGO_SIZE


async def receive_logo_size(update, context):
    try:
        width = int((update.message.text or "").strip())

        if not 40 <= width <= 500:
            raise ValueError

    except ValueError:
        await update.message.reply_text(
            "❌ أدخل رقماً بين 40 و500."
        )
        return WAIT_LOGO_SIZE

    context.user_data["logo_width"] = width

    await update.message.reply_text(
        "🌫 أرسل شفافية الشعار من 10 إلى 100."
    )

    return WAIT_LOGO_OPACITY


async def receive_logo_opacity(update, context):
    try:
        opacity = int((update.message.text or "").strip())

        if not 10 <= opacity <= 100:
            raise ValueError

    except ValueError:
        await update.message.reply_text(
            "❌ أدخل نسبة بين 10 و100."
        )
        return WAIT_LOGO_OPACITY

    context.user_data["logo_opacity"] = opacity / 100

    await update.message.reply_text(
        "📝 أرسل النص السفلي أو /skip_text."
    )

    return WAIT_BOTTOM_TEXT


async def receive_bottom_text(update, context):
    text = (update.message.text or "").strip()

    if len(text) > 180:
        await update.message.reply_text(
            "❌ الحد الأقصى 180 حرفاً."
        )
        return WAIT_BOTTOM_TEXT

    context.user_data["bottom_text"] = text

    await show_confirmation(update.message, context)

    return CONFIRM


async def skip_bottom_text(update, context):
    context.user_data["bottom_text"] = ""

    await show_confirmation(update.message, context)

    return CONFIRM


async def show_confirmation(message, context):
    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]

    logo = (
        "نعم"
        if context.user_data.get("logo_path")
        else "لا"
    )

    source_lines = []

    for index, source in enumerate(sources, 1):
        source_lines.append(
            f"{index}. {detect_format(source)} — {source[:85]}"
        )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ تأكيد وبدء البث",
                callback_data="start_stream",
            )
        ],
        [
            InlineKeyboardButton(
                "❌ إلغاء",
                callback_data="cancel_stream",
            )
        ],
    ])

    await message.reply_text(
        "📋 تأكيد إعداد البث\n\n"
        f"🔑 المفتاح: {key[:5]}…{key[-4:]}\n"
        f"📡 عدد المصادر: {len(sources)}\n"
        f"🖼️ إضافة شعار: {logo}\n"
        f"📍 موضع الشعار: {context.user_data.get('logo_position', 'top_right')}\n"
        f"📏 عرض الشعار: {context.user_data.get('logo_width', LOGO_WIDTH)}px\n"
        f"🌫 الشفافية: {int(context.user_data.get('logo_opacity', LOGO_OPACITY) * 100)}%\n"
        f"📝 النص السفلي: {'مفعّل' if context.user_data.get('bottom_text') else 'لا'}\n"
        + "\n".join(source_lines)
        + "\n\nهل تريد بدء البث؟",
        reply_markup=keyboard,
    )


async def confirm(update, context):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id

    if query.data == "cancel_stream":
        cleanup_temp_file(
            context.user_data.get("logo_path")
        )
        context.user_data.clear()

        await query.edit_message_text(
            "❌ تم إلغاء إعداد البث."
        )

        return ConversationHandler.END

    if not shutil.which("ffmpeg"):
        await query.edit_message_text(
            "❌ FFmpeg غير مثبت في Railway."
        )
        cleanup_temp_file(
            context.user_data.get("logo_path")
        )
        return ConversationHandler.END

    if not context.user_data.get("authorized"):
        await query.edit_message_text(
            "❌ لم يتم تأكيد إذن إعادة البث."
        )
        cleanup_temp_file(
            context.user_data.get("logo_path")
        )
        context.user_data.clear()
        return ConversationHandler.END

    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo_path = context.user_data.get("logo_path")

    target = (
        "rtmps://live-api-s.facebook.com:443/rtmp/"
        + key
    )

    log_fd, log_path = tempfile.mkstemp(
        prefix="moud_ffmpeg_",
        suffix=".log",
    )
    os.close(log_fd)

    settings = {
        "logo_position": context.user_data.get(
            "logo_position", "top_right"
        ),
        "logo_width": context.user_data.get(
            "logo_width", LOGO_WIDTH
        ),
        "logo_opacity": context.user_data.get(
            "logo_opacity", LOGO_OPACITY
        ),
        "bottom_text": context.user_data.get(
            "bottom_text", ""
        ),
        "logo_x": 0,
        "logo_y": 0,
    }

    data = {
        "running": True,
        "stop_event": asyncio.Event(),
        "reconfigure_event": asyncio.Event(),
        "proc": None,
        "retired_logo_pa
