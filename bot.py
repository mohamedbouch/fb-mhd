import os
import asyncio
import logging
import subprocess
import tempfile
import shutil
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ConversationHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# ================== Config ==================

VIDEO_BITRATE = os.getenv("VIDEO_BITRATE", "2500k")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "128k")
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
RETRY_DELAY = max(3, int(os.getenv("RETRY_DELAY", "8")))
LOGO_WIDTH = max(40, int(os.getenv("LOGO_WIDTH", "150")))
MAX_SOURCES = max(1, int(os.getenv("MAX_SOURCES", "10")))
BITRATE_STEP = max(100, int(os.getenv("BITRATE_STEP", "300")))
MIN_VIDEO_BITRATE = max(500, int(os.getenv("MIN_VIDEO_BITRATE", "800")))
MAX_BITRATE_RETRIES = max(1, int(os.getenv("MAX_BITRATE_RETRIES", "5")))

ALLOWED_USER_IDS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if value.strip().isdigit()
}

# 🔊 فلتر الصوت (نبرة أرق وأعلى)
VOICE_FILTERS = os.getenv(
    "VOICE_FILTERS",
    "asetrate=44100*1.35,"
    "aresample=44100,"
    "atempo=0.74,"
    "highpass=f=180,"
    "lowpass=f=11000,"
    "equalizer=f=300:t=q:w=1:g=-5,"
    "equalizer=f=4000:t=q:w=1:g=4,"
    "treble=g=5"
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("moud_stream_bot")

# إضافة حالة جديدة لاختيار الضبابية
WAIT_STREAM_KEY, WAIT_SOURCES, WAIT_LOGO, WAIT_BLUR, CONFIRM = range(5)
active_streams: dict[int, dict] = {}

ALLOWED_SCHEMES = {
    "http", "https", "rtmp", "rtmps", "rtmpt", "rtmpe",
    "rtsp", "rtsps", "udp", "srt", "ftp", "mmsh",
}
STATIC_FILE_EXTENSIONS = {"mp4", "mkv", "mov", "webm", "avi"}


def is_authorized(user_id: int) -> bool:
    return not ALLOWED_USER_IDS or user_id in ALLOWED_USER_IDS

async def deny_if_unauthorized(update: Update) -> bool:
    user = update.effective_user
    if user and is_authorized(user.id):
        return False
    if update.effective_message:
        await update.effective_message.reply_text(
            "⛔ هذا البوت غير مفعّل لحسابك. اطلب من المسؤول إضافتك."
        )
    return True

def is_valid_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return (
            parsed.scheme.lower() in ALLOWED_SCHEMES
            and bool(parsed.netloc)
            and not any(ch.isspace() for ch in url)
        )
    except Exception:
        return False

def detect_format(url: str) -> str:
    path = urlparse(url).path.lower()
    suffix = Path(path).suffix.lstrip(".")
    return suffix.upper() if suffix else "AUTO"

def parse_sources(text: str) -> tuple[list[str], list[str]]:
    candidates = [line.strip() for line in text.splitlines() if line.strip()]
    valid, invalid = [], []
    for item in candidates:
        if is_valid_url(item):
            if item not in valid:
                valid.append(item)
        else:
            invalid.append(item)
    return valid[:MAX_SOURCES], invalid

def cleanup_temp_file(path: str | None) -> None:
    if path:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not remove temporary file: %s", path)

def _parse_kbps(value: str) -> int:
    value = value.strip().lower()
    if value.endswith("k"):
        return int(float(value[:-1]))
    if value.endswith("m"):
        return int(float(value[:-1]) * 1000)
    return int(float(value))

def _format_kbps(kbps: int) -> str:
    return f"{max(kbps, MIN_VIDEO_BITRATE)}k"

def lower_bitrate(current: str) -> str:
    return _format_kbps(_parse_kbps(current) - BITRATE_STEP)

def is_bitrate_error(log_path: str) -> bool:
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as file:
            text = "".join(file.readlines()[-120:]).lower()
            keywords = (
                "broken pipe", "connection reset", "network is unreachable",
                "i/o error", "failed to write", "error writing trailer",
                "rtmp server", "server error",
            )
            return any(keyword in text for keyword in keywords)
    except Exception:
        return False

# دالة لتوليد فلتر الفيديو بناءً على نسبة الضبابية المختارة
def get_video_filter(blur_level: str) -> str:
    # الأساسيات: تدريج ألوان + مقاس + طبقة خريفية
    base_filter = (
        "hue=h='sin(n*0.1)*180':s=1.2,"
        "eq=brightness=0.03:contrast=1.1:saturation=1.15,"
        "scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
        "drawbox=x=0:y=0:w=iw:h=ih:color=#D2691E@0.12:t=fill,"
    )
    
    if blur_level == "none":
        blur_filter = ""
    elif blur_level == "light":
        # ضبابية خفيفة جداً
        blur_filter = "split[o][b];[b]boxblur=1.5:1[bl];[o][bl]blend=all_mode=normal:all_opacity=0.2,"
    elif blur_level == "medium":
        # ضبابية متوسطة (الافتراضية سابقاً)
        blur_filter = "split[o][b];[b]boxblur=2:1[bl];[o][bl]blend=all_mode=normal:all_opacity=0.4,"
    elif blur_level == "strong":
        # ضبابية قوية (تغبي الشاشة قليلاً)
        blur_filter = "split[o][b];[b]boxblur=3:1[bl];[o][bl]blend=all_mode=normal:all_opacity=0.6,"
    else:
        blur_filter = ""

    return f"{base_filter}{blur_filter}format=yuv420p"


def build_ffmpeg_command(
    source: str,
    target: str,
    logo_path: str | None,
    video_bitrate: str | None = None,
    blur_level: str = "medium",
) -> list[str]:
    vbitrate = video_bitrate or VIDEO_BITRATE
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning"]

    if urlparse(source).scheme.lower() in {"http", "https"}:
        cmd += [
            "-rw_timeout", "15000000",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "10",
            "-extension_picky", "0",
            "-allowed_extensions", "ALL",
        ]

    extension = Path(urlparse(source).path).suffix.lower().lstrip(".")
    if extension in STATIC_FILE_EXTENSIONS:
        cmd += ["-re"]

    cmd += ["-i", source]
    
    v_filter = get_video_filter(blur_level)

    if logo_path:
        cmd += ["-loop", "1", "-framerate", "25", "-i", logo_path]
        # تطبيق الفلاتر أولاً ثم إضافة الشعار
        cmd += [
            "-filter_complex",
            f"[0:v]{v_filter}[bg];"
            f"[1:v]scale={LOGO_WIDTH}:-1[logo];"
            f"[bg][logo]overlay=W-w-24:24:format=auto[v]",
            "-map", "[v]",
            "-map", "0:a:0?",
        ]
    else:
        cmd += ["-vf", v_filter, "-map", "0:v:0", "-map", "0:a:0?"]

    cmd += [
        "-c:v", "libx264",
        "-preset", FFMPEG_PRESET,
        "-tune", "zerolatency",
        "-b:v", vbitrate,
        "-maxrate", vbitrate,
        "-bufsize", "5000k",
        "-pix_fmt", "yuv420p",
        "-g", "50",
        "-af", VOICE_FILTERS,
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
    source: str,
    target: str,
    logo_path: str | None,
    log_path: str,
    video_bitrate: str | None = None,
    blur_level: str = "medium",
):
    cmd = build_ffmpeg_command(source, target, logo_path, video_bitrate, blur_level)
    with open(log_path, "a", encoding="utf-8", errors="replace") as log_file:
        log_file.write(
            f"\n\n===== {datetime.now().isoformat()} | "
            f"SOURCE: {source} | BITRATE: {video_bitrate or VIDEO_BITRATE} | BLUR: {blur_level} =====\n"
        )
        log_file.flush()
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

async def notify(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message: str):
    try:
        await context.bot.send_message(chat_id=chat_id, text=message)
    except Exception:
        logger.exception("Could not send Telegram notification")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_unauthorized(update):
        return
    await update.effective_message.reply_text(
        "🎥 بوت البث المباشر إلى Facebook\n\n"
        "/stream - إعداد بث جديد\n"
        "/stop - إيقاف البث\n"
        "/status - حالة البث\n"
        "/cancel - إلغاء الإعداد الحالي\n\n"
        "أرسل عدة روابط احتياطية، رابطاً في كل سطر، ويمكنك إضافة شعار اختياري."
    )

async def stream_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_unauthorized(update):
        return ConversationHandler.END

    user_id = update.effective_user.id
    current = active_streams.get(user_id)
    if current and current.get("running"):
        await update.effective_message.reply_text(
            "⚠️ لديك بث نشط أو تتم إعادة محاولته. أرسل /stop أولاً."
        )
        return ConversationHandler.END

    context.user_data.clear()
    await update.effective_message.reply_text(
        "🔑 أرسل مفتاح البث من Facebook Live Producer.\n"
        "لا تشارك هذا المفتاح مع أي شخص."
    )
    return WAIT_STREAM_KEY

async def receive_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = (update.effective_message.text or "").strip()
    if len(key) < 6 or any(char.isspace() for char in key):
        await update.effective_message.reply_text(
            "❌ المفتاح يبدو غير صالح. أرسله مرة أخرى."
        )
        return WAIT_STREAM_KEY

    context.user_data["stream_key"] = key
    await update.effective_message.reply_text(
        "🔗 أرسل روابط المصادر، رابطاً واحداً في كل سطر.\n"
        f"الحد الأقصى: {MAX_SOURCES} روابط.\n"
        "إذا تعطل مصدر، سينتقل البوت إلى الرابط التالي."
    )
    return WAIT_SOURCES

async def receive_sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sources, invalid = parse_sources(update.effective_message.text or "")
    if not sources:
        await update.effective_message.reply_text(
            "❌ لم أجد رابطاً صالحاً. أرسل رابطاً يبدأ بـ https:// أو rtmp:// مثلاً."
        )
        return WAIT_SOURCES

    context.user_data["sources"] = sources
    invalid_note = f"\nتم تجاهل {len(invalid)} رابط غير صالح." if invalid else ""
    await update.effective_message.reply_text(
        f"✅ تم قبول {len(sources)} مصدر.{invalid_note}\n\n"
        "🖼️ أرسل صورة الشعار JPG/PNG، أو أرسل /skip_logo للمتابعة بدونه."
    )
    return WAIT_LOGO

async def receive_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    try:
        if message.photo:
            telegram_file = await message.photo[-1].get_file()
            suffix = ".jpg"
        elif (
            message.document
            and (message.document.mime_type or "").lower() in {"image/jpeg", "image/png"}
        ):
            telegram_file = await message.document.get_file()
            suffix = ".png" if message.document.mime_type == "image/png" else ".jpg"
        else:
            await message.reply_text("❌ أرسل صورة JPG أو PNG، أو استخدم /skip_logo.")
            return WAIT_LOGO

        fd, logo_path = tempfile.mkstemp(prefix="moud_logo_", suffix=suffix)
        os.close(fd)
        await telegram_file.download_to_drive(custom_path=logo_path)
        context.user_data["logo_path"] = logo_path
        await ask_blur_level(message, context)
        return WAIT_BLUR
    except Exception:
        logger.exception("Logo download failed")
        await message.reply_text(
            "❌ تعذر تحميل الشعار. حاول مجدداً أو استخدم /skip_logo."
        )
        return WAIT_LOGO

async def skip_logo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["logo_path"] = None
    await ask_blur_level(update.effective_message, context)
    return WAIT_BLUR

# طلب اختيار مستوى الضبابية
async def ask_blur_level(message, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("بدون ضبابية (واضح جداً)", callback_data="blur_none")],
        [InlineKeyboardButton("خفيفة (تغيير بسيط)", callback_data="blur_light")],
        [InlineKeyboardButton("متوسطة (موصى بها)", callback_data="blur_medium")],
        [InlineKeyboardButton("قوية (تعتيم خفيف)", callback_data="blur_strong")],
    ])
    await message.reply_text(
        "🌫️ اختر مستوى الضبابية (Soft Glow) الذي تريده للشاشة:",
        reply_markup=keyboard,
    )

# استقبال اختيار الضبابية والانتقال للتأكيد
async def receive_blur_level(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    blur_level = query.data.replace("blur_", "")
    context.user_data["blur_level"] = blur_level
    
    blur_names = {
        "none": "بدون ضبابية",
        "light": "خفيفة",
        "medium": "متوسطة",
        "strong": "قوية"
    }
    
    await query.edit_message_text(f"✅ تم اختيار: {blur_names.get(blur_level, blur_level)}")
    await show_confirmation(query.message, context)
    return CONFIRM

async def show_confirmation(message, context: ContextTypes.DEFAULT_TYPE):
    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo = "نعم" if context.user_data.get("logo_path") else "لا"
    blur_level = context.user_data.get("blur_level", "medium")
    blur_names = {"none": "بدون", "light": "خفيفة", "medium": "متوسطة", "strong": "قوية"}
    blur_text = blur_names.get(blur_level, blur_level)
    
    source_lines = [
        f"{index}. {detect_format(source)} — {source[:85]}"
        for index, source in enumerate(sources, 1)
    ]
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ تأكيد وبدء البث", callback_data="start_stream")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_stream")],
    ])
    await message.reply_text(
        "📋 تأكيد إعداد البث\n\n"
        f"🔑 المفتاح: {key[:5]}…{key[-4:]}\n"
        f"📡 عدد المصادر: {len(sources)}\n"
        f"🖼️ إضافة شعار: {logo}\n"
        f"🌫️ مستوى الضبابية: {blur_text}\n\n"
        + "\n".join(source_lines)
        + "\n\nهل تريد بدء البث؟",
        reply_markup=keyboard,
    )

async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if not is_authorized(user_id):
        await query.edit_message_text("⛔ غير مصرح لك باستخدام هذا البوت.")
        return ConversationHandler.END

    if query.data == "cancel_stream":
        cleanup_temp_file(context.user_data.get("logo_path"))
        context.user_data.clear()
        await query.edit_message_text("❌ تم إلغاء إعداد البث.")
        return ConversationHandler.END

    if not shutil.which("ffmpeg"):
        await query.edit_message_text(
            "❌ FFmpeg غير مثبت. تأكد من إعداد Dockerfile عند النشر."
        )
        cleanup_temp_file(context.user_data.get("logo_path"))
        return ConversationHandler.END

    sources = context.user_data["sources"]
    key = context.user_data["stream_key"]
    logo_path = context.user_data.get("logo_path")
    blur_level = context.user_data.get("blur_level", "medium")
    target = f"rtmps://live-api-s.facebook.com:443/rtmp/{key}"

    log_fd, log_path = tempfile.mkstemp(prefix="moud_ffmpeg_", suffix=".log")
    os.close(log_fd)

    data = {
        "running": True,
        "stop_event": asyncio.Event(),
        "proc": None,
        "started": datetime.now(),
        "sources": sources,
        "source_index": 0,
        "current_source": None,
        "attempts": 0,
        "logo_path": logo_path,
        "target": target,
        "log": log_path,
        "chat_id": query.message.chat_id,
        "video_bitrate": VIDEO_BITRATE,
        "bitrate_retries": 0,
        "blur_level": blur_level,
    }
    active_streams[user_id] = data

    await query.edit_message_text(
        "🚀 بدأت محاولة تشغيل البث.\n"
        "سأراقب FFmpeg وأبدّل المصدر تلقائياً عند الفشل.\n\n"
        "استخدم /status لمعرفة الحالة أو /stop للإيقاف."
    )

    data["watch_task"] = asyncio.create_task(
        _watch_stream(user_id, data, context)
    )
    context.user_data.clear()
    return ConversationHandler.END

async def _watch_stream(user_id: int, data: dict, context: ContextTypes.DEFAULT_TYPE):
    sources = data["sources"]
    last_notice = 0.0

    try:
        while not data["stop_event"].is_set():
            index = data["source_index"] % len(sources)
            source = sources[index]
            data["current_source"] = source
            data["attempts"] += 1

            try:
                proc = start_ffmpeg(
                    source,
                    data["target"],
                    data["logo_path"],
                    data["log"],
                    data["video_bitrate"],
                    data["blur_level"],
                )
                data["proc"] = proc
                logger.info(
                    "Started FFmpeg user=%s source=%s attempt=%s bitrate=%s",
                    user_id, index + 1, data["attempts"], data["video_bitrate"],
                )
                return_code = await asyncio.to_thread(proc.wait)

            except FileNotFoundError:
                await notify(
                    context, data["chat_id"],
                    "❌ لم يتم العثور على FFmpeg. تحقق من إعداد Dockerfile."
                )
                break
            except Exception as exc:
                logger.exception("FFmpeg launch/wait error")
                return_code = -1
                await notify(
                    context, data["chat_id"],
                    f"⚠️ تعذر تشغيل المصدر رقم {index + 1}: {str(exc)[:180]}"
                )

            data["proc"] = None
            if data["stop_event"].is_set():
                break

            logger.warning("FFmpeg stopped user=%s code=%s", user_id, return_code)

            if return_code != 0 and is_bitrate_error(data["log"]):
                if data["bitrate_retries"] < MAX_BITRATE_RETRIES:
                    old_bitrate = data["video_bitrate"]
                    new_bitrate = lower_bitrate(old_bitrate)
                    if new_bitrate != old_bitrate:
                        data["video_bitrate"] = new_bitrate
                        data["bitrate_retries"] += 1
                        await notify(
                            context, data["chat_id"],
                            f"📉 خفضت معدل الفيديو من {old_bitrate} إلى {new_bitrate} "
                            f"({data['bitrate_retries']}/{MAX_BITRATE_RETRIES})."
                        )
                        await asyncio.sleep(RETRY_DELAY)
                        continue

            next_index = (index + 1) % len(sources)
            data["source_index"] = next_index

            if time.monotonic() - last_notice >= 60:
                await notify(
                    context, data["chat_id"],
                    f"⚠️ توقف المصدر الحالي (رمز الخروج: {return_code}). "
                    f"سأجرب المصدر {next_index + 1}/{len(sources)} بعد {RETRY_DELAY} ثوانٍ."
                )
                last_notice = time.monotonic()

            try:
                await asyncio.wait_for(
                    data["stop_event"].wait(), timeout=RETRY_DELAY
                )
            except asyncio.TimeoutError:
                pass
    finally:
        proc = data.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                await asyncio.to_thread(proc.wait, 8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        data["proc"] = None
        data["running"] = False
        cleanup_temp_file(data.get("logo_path"))
        logger.info("Stream watcher ended for user %s", user_id)

async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_unauthorized(update):
        return

    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.effective_message.reply_text("ℹ️ لا يوجد بث نشط.")
        return

    data["stop_event"].set()
    proc = data.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(asyncio.to_thread(proc.wait, 8), timeout=9)
            except (subprocess.TimeoutExpired, asyncio.TimeoutError):
                proc.kill()
        except Exception:
            logger.exception("Could not stop FFmpeg")
            try:
                proc.kill()
            except Exception:
                pass

    await update.effective_message.reply_text(
        "🛑 تم طلب إيقاف البث. لن تتم إعادة تشغيله تلقائياً."
    )

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_unauthorized(update):
        return

    user_id = update.effective_user.id
    data = active_streams.get(user_id)
    if not data or not data.get("running"):
        await update.effective_message.reply_text("📴 لا يوجد بث نشط حالياً.")
        return

    elapsed = datetime.now() - data["started"]
    minutes, seconds = divmod(int(elapsed.total_seconds()), 60)
    proc = data.get("proc")
    state = (
        "🟢 FFmpeg يعمل" if proc and proc.poll() is None
        else "🟠 انتظار إعادة المحاولة / تبديل المصدر"
    )
    source = data.get("current_source") or "لم يبدأ بعد"
    blur_level = data.get("blur_level", "medium")
    blur_names = {"none": "بدون", "light": "خفيفة", "medium": "متوسطة", "strong": "قوية"}
    
    await update.effective_message.reply_text(
        "📡 حالة البث\n\n"
        f"{state}\n"
        f"⏱ المدة: {minutes}د {seconds}ث\n"
        f"🔁 المحاولات: {data.get('attempts', 0)}\n"
        f"📚 المصدر: {data.get('source_index', 0) + 1}/{len(data['sources'])}\n"
        f"🎚 معدل الفيديو: {data.get('video_bitrate', VIDEO_BITRATE)}\n"
        f"📉 مرات خفض المعدل: {data.get('bitrate_retries', 0)}/{MAX_BITRATE_RETRIES}\n"
        f"🌫️ الضبابية: {blur_names.get(blur_level, blur_level)}\n"
        f"🔗 الرابط: {source[:180]}\n"
        f"🖼️ الشعار: {'مفعّل' if data.get('logo_path') else 'غير مفعّل'}"
    )

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_unauthorized(update):
        return ConversationHandler.END
    cleanup_temp_file(context.user_data.get("logo_path"))
    context.user_data.clear()
    await update.effective_message.reply_text("❌ تم إلغاء الإعداد.")
    return ConversationHandler.END

def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN غير موجود في متغيرات البيئة!")

    if not shutil.which("ffmpeg"):
        logger.warning("FFmpeg is not installed.")

    if not ALLOWED_USER_IDS:
        logger.warning(
            "ALLOWED_USER_IDS is empty: the bot is open to all Telegram users. "
            "Set this variable before public deployment."
        )

    app = Application.builder().token(BOT_TOKEN).build()

    conversation = ConversationHandler(
        entry_points=[CommandHandler("stream", stream_start)],
        states={
            WAIT_STREAM_KEY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_key)
            ],
            WAIT_SOURCES: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_sources)
            ],
            WAIT_LOGO: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_logo),
                CommandHandler("skip_logo", skip_logo),
            ],
            WAIT_BLUR: [
                CallbackQueryHandler(receive_blur_level, pattern="^blur_")
            ],
            CONFIRM: [
                CallbackQueryHandler(
                    confirm, pattern="^(start_stream|cancel_stream)$"
                )
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(conversation)

    logger.info("MOUD streaming bot is running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
