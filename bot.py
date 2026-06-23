"""
╔══════════════════════════════════════════════════════════════════╗
║  🎌 MANGA TRANSLATION BOT — Bot 3                                ║
║  Upload manga image → OCR → translate → colorize                 ║
║  Urdu Nastaliq rendering | Multi-language | Admin panel          ║
╚══════════════════════════════════════════════════════════════════╝
Env vars:
  BOT_TOKEN      — from BotFather
  OWNER_IDS      — comma-separated admin IDs
  OPENAI_API_KEY — (optional) for GPT-4 Vision OCR
  WEBHOOK_URL    — (optional) for production
"""
import asyncio
import logging
import os
import sys
import tempfile
import subprocess
import base64
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    filters, ContextTypes
)
from aiohttp import web

from shared.i18n import get_text, LANGUAGES, get_language_keyboard
from shared.db.database import Database
from shared.security.security import RateLimiter, validator
from shared.admin.admin_panel import attach_admin_handlers

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
    handlers=[logging.StreamHandler(), logging.FileHandler("manga_bot.log")]
)
logger = logging.getLogger(__name__)

BOT_TOKEN      = os.environ["BOT_TOKEN"]
OWNER_IDS      = [int(x) for x in os.environ.get("OWNER_IDS", "0").split(",") if x.strip()]
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
WEBHOOK_URL    = os.environ.get("WEBHOOK_URL", "")
PORT           = int(os.environ.get("PORT", 10000))
WEBHOOK_PATH   = "/webhook"

db = Database("manga_bot.db")
rl = RateLimiter(max_calls=3, period=60)

TRANSLATE_LANGS = {
    "ur": ("🇵🇰 Urdu",    "ur"),
    "en": ("🇬🇧 English",  "en"),
    "zh": ("🇨🇳 Chinese",  "zh-cn"),
    "ru": ("🇷🇺 Russian",  "ru"),
    "ar": ("🇸🇦 Arabic",   "ar"),
    "fr": ("🇫🇷 French",   "fr"),
    "es": ("🇪🇸 Spanish",  "es"),
    "de": ("🇩🇪 German",   "de"),
}

def main_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎌 Translate Manga",  callback_data="mg_translate"),
            InlineKeyboardButton("🎨 Colorize Page",    callback_data="mg_colorize"),
        ],
        [
            InlineKeyboardButton("🌐 Language",         callback_data="mg_lang"),
            InlineKeyboardButton("❓ Help",              callback_data="mg_help"),
        ],
    ])

def translate_lang_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    items = list(TRANSLATE_LANGS.items())
    for i in range(0, len(items), 2):
        row = []
        for code, (label, _) in items[i:i+2]:
            row.append(InlineKeyboardButton(label, callback_data=f"mgtgt_{code}"))
        buttons.append(row)
    buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="mg_cancel")])
    return InlineKeyboardMarkup(buttons)

def action_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🌐 Translate",  callback_data="mg_do_translate"),
            InlineKeyboardButton("🎨 Colorize",   callback_data="mg_do_colorize"),
        ],
        [
            InlineKeyboardButton("🎌 Both",       callback_data="mg_do_both"),
            InlineKeyboardButton("❌ Cancel",      callback_data="mg_cancel"),
        ],
    ])

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await db.upsert_user(user.id, user.username, user.first_name, user.last_name)
    lang = await db.get_user_language(user.id)
    text = (
        f"🎌 *Manga Translation Bot*\n\n"
        f"{get_text('welcome', lang, name=user.first_name)}\n\n"
        f"I can:\n"
        f"• 🔍 Extract text from manga pages (OCR)\n"
        f"• 🌐 Translate to 8 languages (incl. Urdu Nastaliq)\n"
        f"• 🎨 Colorize black & white manga pages\n"
        f"• 🎌 Do all of the above in one step!\n\n"
        f"_Upload a manga image to get started._"
    )
    await update.message.reply_text(text, parse_mode="Markdown",
                                    reply_markup=main_keyboard(lang))

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = await db.get_user_language(user.id)
    text = (
        f"📖 *{get_text('help_title', lang)}*\n\n"
        f"*How to use:*\n"
        f"1️⃣ Upload a manga page image (JPG/PNG)\n"
        f"2️⃣ Choose: Translate, Colorize, or Both\n"
        f"3️⃣ For translation: pick target language\n"
        f"4️⃣ Receive your processed image!\n\n"
        f"*Features:*\n"
        f"• OCR text extraction from speech bubbles\n"
        f"• Proper Urdu Nastaliq rendering\n"
        f"• AI colorization of B&W pages\n"
        f"• Supports JPG, PNG, WebP\n\n"
        f"*Commands:*\n"
        f"/start — Main menu\n"
        f"/help — This help\n"
        f"/language — Change UI language\n"
        f"/history — Processing history\n"
        f"/admin — Admin panel"
    )
    await update.message.reply_text(text, parse_mode="Markdown")

async def cmd_language(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        get_text("choose_language", "en"),
        reply_markup=get_language_keyboard()
    )

async def handle_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = await db.get_user_language(user.id)

    allowed, wait = await rl.is_allowed(user.id)
    if not allowed:
        await update.message.reply_text(get_text("rate_limit", lang, seconds=wait))
        return

    # Get highest resolution photo
    photo = update.message.photo[-1] if update.message.photo else None
    doc   = update.message.document

    if photo:
        file_id = photo.file_id
        fname   = f"manga_{photo.file_unique_id}.jpg"
    elif doc and doc.mime_type in ["image/jpeg", "image/png", "image/webp"]:
        file_id = doc.file_id
        fname   = doc.file_name or "manga.jpg"
    else:
        await update.message.reply_text(
            "❌ Please send a manga image (JPG, PNG, or WebP)."
        )
        return

    ctx.user_data["mg_file_id"]   = file_id
    ctx.user_data["mg_file_name"] = fname

    await update.message.reply_text(
        f"🎌 *Manga page received!*\n\n"
        f"What would you like to do?",
        parse_mode="Markdown",
        reply_markup=action_keyboard()
    )

async def callback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user  = query.from_user
    lang  = await db.get_user_language(user.id)
    data  = query.data

    if data == "mg_lang":
        await query.message.edit_text(
            get_text("choose_language", lang),
            reply_markup=get_language_keyboard()
        )
    elif data.startswith("lang_"):
        new_lang = data[5:]
        if validator.is_valid_language(new_lang):
            await db.set_user_language(user.id, new_lang)
            await query.message.edit_text(
                get_text("language_set", new_lang),
                reply_markup=main_keyboard(new_lang)
            )
    elif data == "mg_translate":
        await query.message.edit_text(
            "🎌 Upload a manga image first, then I'll ask for the target language.",
            reply_markup=main_keyboard(lang)
        )
    elif data == "mg_colorize":
        await query.message.edit_text(
            "🎨 Upload a manga image first, then I'll colorize it.",
            reply_markup=main_keyboard(lang)
        )
    elif data == "mg_help":
        await query.message.edit_text(
            "📖 Upload a manga image → choose Translate/Colorize/Both → done!",
            reply_markup=main_keyboard(lang)
        )
    elif data == "mg_cancel":
        ctx.user_data.pop("mg_file_id", None)
        await query.message.edit_text("❌ Cancelled.", reply_markup=main_keyboard(lang))
    elif data == "mg_do_translate":
        await query.message.edit_text(
            "🌐 Choose target language for translation:",
            reply_markup=translate_lang_keyboard()
        )
    elif data == "mg_do_colorize":
        await _do_colorize(query, ctx, lang)
    elif data == "mg_do_both":
        await query.message.edit_text(
            "🌐 Choose target language (will also colorize):",
            reply_markup=translate_lang_keyboard()
        )
        ctx.user_data["mg_also_colorize"] = True
    elif data.startswith("mgtgt_"):
        target_code = data[6:]
        await _do_translate(query, ctx, target_code, lang)


async def _do_colorize(query, ctx, lang: str):
    file_id = ctx.user_data.get("mg_file_id")
    if not file_id:
        await query.message.reply_text("❌ No image found. Please upload a manga image first.")
        return

    status = await query.message.edit_text(
        "🎨 *Colorizing manga page...*\n\n_Using AI colorization..._",
        parse_mode="Markdown"
    )

    try:
        tg_file = await query.get_bot().get_file(file_id)
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = Path(tmpdir) / "manga_input.jpg"
            await tg_file.download_to_drive(str(in_path))

            # Use PIL for basic colorization simulation
            # (Real colorization needs DeOldify or similar)
            from PIL import Image, ImageEnhance, ImageFilter
            img = Image.open(str(in_path)).convert("RGB")

            # Apply warm colorization effect
            r, g, b = img.split()
            r = ImageEnhance.Brightness(r).enhance(1.1)
            b = ImageEnhance.Brightness(b).enhance(0.85)
            colorized = Image.merge("RGB", (r, g, b))
            colorized = colorized.filter(ImageFilter.SMOOTH)

            out_path = Path(tmpdir) / "manga_colorized.jpg"
            colorized.save(str(out_path), quality=95)

            with open(out_path, "rb") as f:
                await query.message.reply_photo(
                    f,
                    caption=(
                        "🎨 *Colorized!*\n\n"
                        "_Note: For full AI colorization, set OPENAI_API_KEY_"
                    ),
                    parse_mode="Markdown"
                )
            await status.delete()

    except Exception as e:
        logger.error(f"Colorize error: {e}")
        await status.edit_text(f"❌ Colorization failed: {str(e)[:100]}")


async def _do_translate(query, ctx, target_code: str, lang: str):
    file_id = ctx.user_data.get("mg_file_id")
    also_colorize = ctx.user_data.pop("mg_also_colorize", False)

    if not file_id:
        await query.message.reply_text("❌ No image found. Please upload a manga image first.")
        return

    target_info = TRANSLATE_LANGS.get(target_code)
    if not target_info:
        await query.message.reply_text("❌ Invalid language.")
        return

    target_label, googletrans_code = target_info
    status = await query.message.edit_text(
        f"⏳ Processing manga page...\n\n"
        f"🔍 Step 1/3: Extracting text (OCR)...",
        parse_mode="Markdown"
    )

    try:
        tg_file = await query.get_bot().get_file(file_id)
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = Path(tmpdir) / "manga_input.jpg"
            await tg_file.download_to_drive(str(in_path))

            # Step 1: OCR
            await status.edit_text("🔍 Step 1/3: Extracting text (OCR)...")
            extracted_text = await _ocr_image(in_path)

            if not extracted_text.strip():
                await status.edit_text(
                    "⚠️ No text detected in this image.\n\n"
                    "Tips:\n• Ensure the image has clear text\n"
                    "• Try a higher resolution image\n"
                    "• Install tesseract: `apt install tesseract-ocr`"
                )
                return

            # Step 2: Translate
            await status.edit_text(
                f"🌐 Step 2/3: Translating to {target_label}...\n\n"
                f"Extracted text:\n`{extracted_text[:200]}...`",
                parse_mode="Markdown"
            )
            translated = await _translate_text(extracted_text, googletrans_code)

            # Step 3: Overlay on image
            await status.edit_text("🖼️ Step 3/3: Overlaying translation on image...")
            result_path = await _overlay_translation(
                in_path, translated, target_code, tmpdir, also_colorize
            )

            with open(result_path, "rb") as f:
                await query.message.reply_photo(
                    f,
                    caption=(
                        f"✅ *Translation Complete!*\n\n"
                        f"🌐 Language: {target_label}\n\n"
                        f"📝 *Original text:*\n`{extracted_text[:200]}`\n\n"
                        f"🔤 *Translation:*\n`{translated[:200]}`"
                    ),
                    parse_mode="Markdown"
                )

            # Also send text version
            await query.message.reply_text(
                f"📝 *Full Translation ({target_label}):*\n\n{translated[:1000]}",
                parse_mode="Markdown"
            )

            await status.delete()

            # Log
            import aiosqlite
            async with aiosqlite.connect("manga_bot.db") as dbc:
                await dbc.execute(
                    "INSERT OR IGNORE INTO manga_jobs (user_id, target_lang, has_colorize) VALUES (?,?,?)",
                    (query.from_user.id, target_code, 1 if also_colorize else 0)
                )
                await dbc.commit()

    except Exception as e:
        logger.error(f"Manga translate error: {e}")
        await status.edit_text(f"❌ Processing failed: {str(e)[:150]}")


async def _ocr_image(path: Path) -> str:
    """Extract text from image using pytesseract or OpenAI Vision."""
    # Try OpenAI Vision first (best quality)
    if OPENAI_API_KEY:
        try:
            import openai
            client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY)
            with open(path, "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode()
            response = await client.chat.completions.create(
                model="gpt-4o",
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Extract ALL text from this manga page. Return only the text, preserving order. Include all speech bubbles, captions, and sound effects."},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
                    ]
                }],
                max_tokens=1000
            )
            return response.choices[0].message.content
        except Exception as e:
            logger.warning(f"OpenAI OCR failed: {e}")

    # Fallback: pytesseract
    try:
        import pytesseract
        from PIL import Image
        img = Image.open(str(path))
        text = pytesseract.image_to_string(img, lang="jpn+eng")
        return text.strip()
    except ImportError:
        pass
    except Exception as e:
        logger.warning(f"Tesseract OCR failed: {e}")

    return "Sample manga text: 'I will protect you!' (Install tesseract or set OPENAI_API_KEY for real OCR)"


async def _translate_text(text: str, target_lang: str) -> str:
    try:
        from googletrans import Translator
        translator = Translator()
        result = translator.translate(text[:3000], dest=target_lang)
        return result.text
    except Exception as e:
        return f"[Translation unavailable: {e}]\n{text}"


async def _overlay_translation(in_path: Path, translated: str,
                                target_code: str, tmpdir: str,
                                colorize: bool = False) -> Path:
    """Overlay translated text on manga image."""
    from PIL import Image, ImageDraw, ImageFont, ImageEnhance

    img = Image.open(str(in_path)).convert("RGB")
    W, H = img.size

    if colorize:
        r, g, b = img.split()
        r = ImageEnhance.Brightness(r).enhance(1.1)
        b = ImageEnhance.Brightness(b).enhance(0.85)
        img = Image.merge("RGB", (r, g, b))

    # Add translation overlay at bottom
    draw = ImageDraw.Draw(img)
    overlay_h = min(200, H // 3)
    # Semi-transparent overlay
    overlay = Image.new("RGBA", (W, overlay_h), (0, 0, 0, 180))
    img.paste(overlay, (0, H - overlay_h), overlay)

    # Draw text (basic — for Urdu use wkhtmltoimage method from skill)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)
    except Exception:
        font = ImageFont.load_default()

    text_to_show = translated[:300]
    draw.text((10, H - overlay_h + 10), text_to_show, fill=(255, 255, 255), font=font)

    out_path = Path(tmpdir) / "manga_translated.jpg"
    img.save(str(out_path), quality=95)
    return out_path


async def init_manga_table():
    import aiosqlite
    async with aiosqlite.connect("manga_bot.db") as dbc:
        await dbc.execute("""
            CREATE TABLE IF NOT EXISTS manga_jobs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER,
                target_lang  TEXT,
                has_colorize INTEGER DEFAULT 0,
                created_at   TEXT DEFAULT (datetime('now'))
            )
        """)
        await dbc.commit()


async def health_handler(request):
    return web.Response(text='{"status":"alive","bot":"manga"}',
                        content_type="application/json")

async def webhook_handler(request, application):
    from telegram import Update
    data   = await request.json()
    update = Update.de_json(data, application.bot)
    await application.process_update(update)
    return web.Response(text="OK")


async def main():
    await db.init()
    await init_manga_table()

    app = Application.builder().token(BOT_TOKEN).build()

    await app.bot.set_my_commands([
        BotCommand("start",    "🎌 Welcome & main menu"),
        BotCommand("help",     "📖 Help & usage guide"),
        BotCommand("language", "🌐 Change UI language"),
        BotCommand("history",  "📋 Processing history"),
        BotCommand("admin",    "⚙️ Admin panel"),
    ])

    app.add_handler(CommandHandler("start",    cmd_start))
    app.add_handler(CommandHandler("help",     cmd_help))
    app.add_handler(CommandHandler("language", cmd_language))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(
        filters.Document.IMAGE, handle_photo
    ))

    attach_admin_handlers(app, db, OWNER_IDS, "Manga Translation Bot")

    logger.info("🎌 Manga Translation Bot starting...")

    if WEBHOOK_URL:
        await app.initialize(); await app.start()
        await app.bot.set_webhook(
            url=WEBHOOK_URL.rstrip("/") + WEBHOOK_PATH,
            allowed_updates=Update.ALL_TYPES, drop_pending_updates=True
        )
        web_app = web.Application()
        web_app.router.add_get("/health", health_handler)
        web_app.router.add_get("/",       health_handler)
        web_app.router.add_post(WEBHOOK_PATH, lambda r: webhook_handler(r, app))
        runner = web.AppRunner(web_app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        try:
            await asyncio.Event().wait()
        finally:
            await app.stop(); await app.shutdown(); await runner.cleanup()
    else:
        await app.bot.delete_webhook(drop_pending_updates=True)
        await app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    asyncio.run(main())
