"""
Телеграм-бот для уникализации фотографий.
Зависимости: pip install python-telegram-bot Pillow piexif numpy rembg
"""

import io
import os
import random
import logging
import asyncio
import zipfile
import numpy as np
from PIL import Image, ImageEnhance
from rembg import remove as rembg_remove
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ConversationHandler, CallbackQueryHandler, filters, ContextTypes,
)

# ── Настройки ─────────────────────────────────────────────────────────────────
BOT_TOKEN   = os.environ.get("BOT_TOKEN", "8718624157:AAHOz8yAdkg7ASJT-oYTxc3bTfyUdWBQAJA")
ALBUM_WAIT  = 1.5   # секунд ждём дополнительные фото

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Состояния
CHOOSE_MODE, WAIT_PHOTOS, CHOOSE_PACKS, WAIT_BG, WAIT_BG_PHOTOS, CHOOSE_BG_PACKS = range(6)

MAIN_KB = ReplyKeyboardMarkup(
    [["✨ Уникализировать", "🖼 Заменить фон"]],
    resize_keyboard=True,
)

# Хранилище для фоновых задач
PENDING: dict = {}  # chat_id → {photos, bg, bot, task}

DEFAULT_SETTINGS = {
    "crop":      3,
    "rotate":    3,
    "brightness":7,
    "contrast":  7,
    "saturation":7,
    "sharpness": 15,
    "noise":     5,
    "mirror":    50,
}


# ── Уникализация ──────────────────────────────────────────────────────────────
def contour_crop(img: Image.Image, max_trim_pct: float = 0.03) -> Image.Image:
    w, h = img.size
    gray = img.convert("L")
    arr  = np.array(gray)

    threshold = 10
    content_rows = np.where(np.any((arr > threshold) & (arr < 255 - threshold), axis=1))[0]
    content_cols = np.where(np.any((arr > threshold) & (arr < 255 - threshold), axis=0))[0]

    if len(content_rows) == 0 or len(content_cols) == 0:
        t_pct = random.uniform(0, max_trim_pct)
        bbox = (int(w * t_pct), int(h * t_pct),
                int(w * (1 - t_pct)), int(h * (1 - t_pct)))
    else:
        top, bottom = int(content_rows[0]), int(content_rows[-1])
        left, right = int(content_cols[0]), int(content_cols[-1])

        pad_x = int(w * random.uniform(0, max_trim_pct))
        pad_y = int(h * random.uniform(0, max_trim_pct))

        bbox = (
            max(0,     left   - pad_x),
            max(0,     top    - pad_y),
            min(w - 1, right  + pad_x),
            min(h - 1, bottom + pad_y),
        )

    cropped = img.crop(bbox)
    return cropped.resize((w, h), Image.LANCZOS)


def uniquify(img: Image.Image, s: dict) -> Image.Image:
    img = img.convert("RGB")
    img = contour_crop(img, max_trim_pct=0.03)

    w, h = img.size
    c = s["crop"] / 100

    l = int(w * random.uniform(0, c))
    t = int(h * random.uniform(0, c))
    r = w - int(w * random.uniform(0, c))
    b = h - int(h * random.uniform(0, c))
    img = img.crop((l, t, r, b)).resize((w, h), Image.LANCZOS)

    if s.get("packs", 1) > 3:
        img = img.rotate(random.uniform(-s["rotate"], s["rotate"]),
                         expand=False, resample=Image.BICUBIC)

    def rr(p): return (1 - p/100, 1 + p/100)
    img = ImageEnhance.Brightness(img).enhance(random.uniform(*rr(s["brightness"])))
    img = ImageEnhance.Contrast(img).enhance(random.uniform(*rr(s["contrast"])))
    img = ImageEnhance.Color(img).enhance(random.uniform(*rr(s["saturation"])))
    img = ImageEnhance.Sharpness(img).enhance(random.uniform(*rr(s["sharpness"])))

    n = s["noise"]
    if n > 0:
        arr = np.array(img, dtype=np.int16)
        arr = np.clip(arr + np.random.randint(-n, n+1, arr.shape, dtype=np.int16), 0, 255).astype(np.uint8)
        img = Image.fromarray(arr)

    if random.random() < s["mirror"] / 100:
        img = img.transpose(Image.FLIP_LEFT_RIGHT)

    return img


def to_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=random.randint(88, 95), exif=b"")
    return buf.getvalue()


def make_pack_zip(photos: list[bytes], s: dict, bg: bytes | None = None) -> bytes:
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, photo_bytes in enumerate(photos, 1):
            if bg:
                subject = Image.open(io.BytesIO(rembg_remove(photo_bytes))).convert("RGBA")
                bg_img  = Image.open(io.BytesIO(bg)).convert("RGBA").resize(subject.size, Image.LANCZOS)
                img     = Image.alpha_composite(bg_img, subject).convert("RGB")
            else:
                img = Image.open(io.BytesIO(photo_bytes))

            result = to_jpeg(uniquify(img, s))
            zf.writestr(f"photo_{i}.jpg", result)

    return zip_buf.getvalue()


# ── Фоновая обработка ─────────────────────────────────────────────────────────
async def run_packs(chat_id: int, packs: int, fmt: str = "zip"):
    data   = PENDING.get(chat_id, {})
    photos = data.get("photos", [])
    bg     = data.get("bg")
    bot    = data.get("bot")
    s      = DEFAULT_SETTINGS.copy()
    s["packs"] = packs

    if not photos or not bot:
        return

    status = await bot.send_message(chat_id, f"⏳ Генерирую {packs} пачек для {len(photos)} фото...")

    for pack_num in range(1, packs + 1):
        await bot.edit_message_text(
            f"⏳ Пачка {pack_num}/{packs}...",
            chat_id=chat_id,
            message_id=status.message_id,
        )
        try:
            if fmt == "zip":
                zip_bytes = make_pack_zip(photos, s, bg)
                await bot.send_document(
                    chat_id=chat_id,
                    document=io.BytesIO(zip_bytes),
                    filename=f"pack_{pack_num}.zip",
                    caption=f"📦 Пачка {pack_num} — {len(photos)} фото",
                )
            else:
                from telegram import InputMediaDocument
                media = []
                for i, photo_bytes in enumerate(photos, 1):
                    if bg:
                        subject = Image.open(io.BytesIO(rembg_remove(photo_bytes))).convert("RGBA")
                        bg_img  = Image.open(io.BytesIO(bg)).convert("RGBA").resize(subject.size, Image.LANCZOS)
                        img     = Image.alpha_composite(bg_img, subject).convert("RGB")
                    else:
                        img = Image.open(io.BytesIO(photo_bytes))

                    result = to_jpeg(uniquify(img, s))
                    caption = f"📦 Пачка {pack_num}, фото {i}" if i == 1 else None
                    media.append(InputMediaDocument(
                        media=io.BytesIO(result),
                        filename=f"pack{pack_num}_photo{i}.jpg",
                        caption=caption,
                    ))

                for chunk_start in range(0, len(media), 10):
                    await bot.send_media_group(
                        chat_id=chat_id,
                        media=media[chunk_start:chunk_start + 10],
                    )

        except Exception as e:
            logger.error(f"Ошибка пачки {pack_num}: {e}")
            await bot.send_message(chat_id, f"❌ Ошибка при создании пачки {pack_num}")

    await bot.delete_message(chat_id=chat_id, message_id=status.message_id)
    await bot.send_message(
        chat_id=chat_id,
        text=f"🎉 Готово! {packs} пачек × {len(photos)} фото = {packs * len(photos)} уникальных фото.",
        reply_markup=MAIN_KB,
    )
    PENDING.pop(chat_id, None)


# ── Сбор фото с таймером ──────────────────────────────────────────────────────
async def wait_and_ask_packs(chat_id: int):
    await asyncio.sleep(ALBUM_WAIT)

    data = PENDING.get(chat_id, {})
    bot  = data.get("bot")
    if not bot or not data.get("photos"):
        return

    count = len(data["photos"])
    mode  = data.get("mode", "only")

    label = "с заменой фона" if mode == "bg" else "уникализированных"

    fmt_buttons = [[
        InlineKeyboardButton("📦 ZIP-архив",    callback_data="fmt_zip"),
        InlineKeyboardButton("🖼 Медиагруппа",  callback_data="fmt_media"),
    ]]
    await bot.send_message(
        chat_id=chat_id,
        text=f"📸 Получено {count} фото.\n\nКак отправить пачку?\n"
             f"• ZIP — один файл, скачать одним кликом\n"
             f"• Медиагруппа — фото сразу видны в чате, скачать одним свайпом",
        reply_markup=InlineKeyboardMarkup(fmt_buttons),
    )


async def get_file_bytes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bytes | None:
    msg = update.message
    if msg.photo:
        file = await context.bot.get_file(msg.photo[-1].file_id)
    elif msg.document and msg.document.mime_type.startswith("image/"):
        file = await context.bot.get_file(msg.document.file_id)
    else:
        return None
    return bytes(await file.download_as_bytearray())


# ── Хэндлеры ──────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "👋 Привет! Выбери что хочешь сделать:",
        reply_markup=MAIN_KB,
    )
    return CHOOSE_MODE


async def choose_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    if "Уникализировать" in text:
        context.user_data["mode"] = "only"
        await update.message.reply_text(
            "📸 Отправь фото (можно несколько сразу).\n"
            "После того как пришлёшь все — я спрошу сколько пачек нужно.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return WAIT_PHOTOS

    elif "Заменить фон" in text:
        context.user_data["mode"] = "bg"
        await update.message.reply_text(
            "📁 Сначала пришли фото своего фона.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return WAIT_BG

    return CHOOSE_MODE


# ── Режим: только уникализация ────────────────────────────────────────────────
async def receive_photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    image_bytes = await get_file_bytes(update, context)
    if not image_bytes:
        await update.message.reply_text("Пожалуйста, пришли изображение.")
        return WAIT_PHOTOS

    chat_id = update.effective_chat.id

    if chat_id not in PENDING:
        PENDING[chat_id] = {"photos": [], "bg": None, "mode": "only"}
    PENDING[chat_id]["photos"].append(image_bytes)
    PENDING[chat_id]["bot"]  = context.bot
    PENDING[chat_id]["mode"] = context.user_data.get("mode", "only")

    old_task = context.user_data.get("task")
    if old_task:
        old_task.cancel()
    context.user_data["task"] = asyncio.create_task(wait_and_ask_packs(chat_id))

    return WAIT_PHOTOS


async def packs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    data    = query.data

    if data.startswith("fmt_"):
        fmt = data[4:]
        if chat_id not in PENDING:
            PENDING[chat_id] = {}
        PENDING[chat_id]["fmt"] = fmt

        count = len(PENDING.get(chat_id, {}).get("photos", []))
        buttons = [
            [InlineKeyboardButton(str(i), callback_data=f"packs_{i}") for i in range(1, 6)],
            [InlineKeyboardButton(str(i), callback_data=f"packs_{i}") for i in range(6, 11)],
        ]
        fmt_label = "ZIP-архивами" if fmt == "zip" else "медиагруппами"
        await query.edit_message_text(
            f"Формат: {fmt_label}\n\nСколько пачек сделать?\n_(1 пачка = {count} фото)_",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if not data.startswith("packs_"):
        return

    packs = int(data[6:])
    fmt   = PENDING.get(chat_id, {}).get("fmt", "zip")

    await query.edit_message_text(f"▶️ Запускаю генерацию {packs} пачек...")
    asyncio.create_task(run_packs(chat_id, packs, fmt))


# ── Режим: замена фона ────────────────────────────────────────────────────────
async def receive_bg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    image_bytes = await get_file_bytes(update, context)
    if not image_bytes:
        await update.message.reply_text("Пожалуйста, пришли изображение фона.")
        return WAIT_BG

    chat_id = update.effective_chat.id
    if chat_id not in PENDING:
        PENDING[chat_id] = {"photos": [], "mode": "bg"}
    PENDING[chat_id]["bg"]  = image_bytes
    PENDING[chat_id]["bot"] = context.bot

    await update.message.reply_text(
        "✅ Фон сохранён!\n\n📸 Теперь пришли фото одежды (можно несколько)."
    )
    return WAIT_BG_PHOTOS


async def receive_bg_photos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    image_bytes = await get_file_bytes(update, context)
    if not image_bytes:
        await update.message.reply_text("Пожалуйста, пришли изображение.")
        return WAIT_BG_PHOTOS

    chat_id = update.effective_chat.id
    PENDING[chat_id]["photos"].append(image_bytes)
    PENDING[chat_id]["bot"]  = context.bot
    PENDING[chat_id]["mode"] = "bg"

    old_task = context.user_data.get("task")
    if old_task:
        old_task.cancel()
    context.user_data["task"] = asyncio.create_task(wait_and_ask_packs(chat_id))

    return WAIT_BG_PHOTOS


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    PENDING.pop(chat_id, None)
    context.user_data.clear()
    await update.message.reply_text("Сброс.", reply_markup=MAIN_KB)
    return CHOOSE_MODE


# ── Запуск ────────────────────────────────────────────────────────────────────
def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            CHOOSE_MODE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_mode),
            ],
            WAIT_PHOTOS: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_photos),
                CallbackQueryHandler(packs_callback, pattern=r"^(packs_|fmt_)"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_mode),
            ],
            WAIT_BG: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_bg),
            ],
            WAIT_BG_PHOTOS: [
                MessageHandler(filters.PHOTO | filters.Document.IMAGE, receive_bg_photos),
                CallbackQueryHandler(packs_callback, pattern=r"^(packs_|fmt_)"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, choose_mode),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
        per_message=False,
    )

    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(packs_callback, pattern=r"^(packs_|fmt_)"))

    logger.info("Бот запущен...")
    app.run_polling()


if __name__ == "__main__":
    main()
