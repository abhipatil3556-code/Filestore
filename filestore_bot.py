"""
Telegram File Store Bot
- Admin sends a video/file to the bot -> gets a share link
- User opens link -> must join your channel -> must pay via UPI -> admin approves -> user gets file

Setup:  pip install python-telegram-bot==21.6
Env vars: BOT_TOKEN, ADMIN_ID, CHANNEL (e.g. @mychannel), UPI_ID, PRICE (default 1)
Bot must be ADMIN in your channel (needed to check who joined).
"""
import os
import sqlite3
import secrets
import logging

from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
CHANNEL = os.environ["CHANNEL"]          # @channelusername
UPI_ID = os.environ["UPI_ID"]
PRICE = os.environ.get("PRICE", "1")

db = sqlite3.connect(os.environ.get("DB_PATH", "store.db"), check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS files(code TEXT PRIMARY KEY, file_id TEXT, kind TEXT, caption TEXT);
CREATE TABLE IF NOT EXISTS paid(user_id INTEGER, code TEXT, PRIMARY KEY(user_id, code));
CREATE TABLE IF NOT EXISTS pending(user_id INTEGER PRIMARY KEY, code TEXT);
""")
db.commit()


async def is_member(ctx, user_id):
    try:
        m = await ctx.bot.get_chat_member(CHANNEL, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def send_file(ctx, user_id, code):
    row = db.execute("SELECT file_id, kind, caption FROM files WHERE code=?", (code,)).fetchone()
    if not row:
        await ctx.bot.send_message(user_id, "File not found.")
        return
    file_id, kind, caption = row
    send = {"video": ctx.bot.send_video, "audio": ctx.bot.send_audio,
            "photo": ctx.bot.send_photo}.get(kind, ctx.bot.send_document)
    # protect_content stops forwarding/saving from Telegram
    await send(user_id, file_id, caption=caption or None, protect_content=True)


async def gate(ctx, user_id, code):
    """Checks channel join, then payment, then delivers."""
    if not db.execute("SELECT 1 FROM files WHERE code=?", (code,)).fetchone():
        await ctx.bot.send_message(user_id, "This link is invalid or expired.")
        return
    if not await is_member(ctx, user_id):
        await ctx.bot.send_message(
            user_id, "Step 1: Join our channel, then tap *I've joined*.",
            parse_mode="Markdown",
            reply_markup=Markup([
                [Btn("Join Channel", url=f"https://t.me/{CHANNEL.lstrip('@')}")],
                [Btn("I've joined", callback_data=f"chk:{code}")],
            ]))
        return
    if db.execute("SELECT 1 FROM paid WHERE user_id=? AND code=?", (user_id, code)).fetchone():
        await send_file(ctx, user_id, code)
        return
    db.execute("INSERT OR REPLACE INTO pending VALUES(?,?)", (user_id, code))
    db.commit()
    await ctx.bot.send_message(
        user_id,
        f"Step 2: Pay Rs {PRICE} via UPI to:\n\n`{UPI_ID}`\n\n"
        "Then send the payment *screenshot* here. You will get the video after approval.",
        parse_mode="Markdown")


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.args:
        await gate(ctx, update.effective_user.id, ctx.args[0])
    else:
        await update.message.reply_text("Welcome! Open a video link shared by the channel to get started.")


async def admin_upload(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.message
    if m.video:
        file_id, kind = m.video.file_id, "video"
    elif m.audio:
        file_id, kind = m.audio.file_id, "audio"
    elif m.photo:
        file_id, kind = m.photo[-1].file_id, "photo"
    else:
        file_id, kind = m.document.file_id, "document"
    code = secrets.token_urlsafe(6)
    db.execute("INSERT INTO files VALUES(?,?,?,?)", (code, file_id, kind, m.caption))
    db.commit()
    me = await ctx.bot.get_me()
    await m.reply_text(f"Saved. Share this link:\nhttps://t.me/{me.username}?start={code}")


async def payment_proof(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    row = db.execute("SELECT code FROM pending WHERE user_id=?", (uid,)).fetchone()
    if not row:
        await update.message.reply_text("Open a video link first.")
        return
    code = row[0]
    u = update.effective_user
    await ctx.bot.send_photo(
        ADMIN, update.message.photo[-1].file_id,
        caption=f"Payment proof from {u.full_name} (id {uid})\nFile code: {code}\nAmount: Rs {PRICE}",
        reply_markup=Markup([[
            Btn("Approve", callback_data=f"ok:{uid}:{code}"),
            Btn("Reject", callback_data=f"no:{uid}:{code}"),
        ]]))
    await update.message.reply_text("Screenshot sent. Please wait for approval.")


async def callbacks(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    parts = q.data.split(":")
    if parts[0] == "chk":
        await gate(ctx, q.from_user.id, parts[1])
    elif parts[0] in ("ok", "no") and q.from_user.id == ADMIN:
        uid, code = int(parts[1]), parts[2]
        if parts[0] == "ok":
            db.execute("INSERT OR IGNORE INTO paid VALUES(?,?)", (uid, code))
            db.execute("DELETE FROM pending WHERE user_id=?", (uid,))
            db.commit()
            await send_file(ctx, uid, code)
            await q.edit_message_caption((q.message.caption or "") + "\n\nApproved")
        else:
            await ctx.bot.send_message(uid, "Payment not verified. Please pay and send a clear screenshot.")
            await q.edit_message_caption((q.message.caption or "") + "\n\nRejected")


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    media = filters.VIDEO | filters.AUDIO | filters.Document.ALL | filters.PHOTO
    app.add_handler(MessageHandler(filters.User(ADMIN) & media, admin_upload))
    app.add_handler(MessageHandler(filters.PHOTO & ~filters.User(ADMIN), payment_proof))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.run_polling()


if __name__ == "__main__":
    main()
