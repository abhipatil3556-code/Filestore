"""
Telegram File Store Bot v2
- Single videos, bundles (one payment unlocks many files), and free demo links
- Force-join channel, UPI payment with admin approval
- Broadcast to all bot users, stats

Env vars: BOT_TOKEN, ADMIN_ID, CHANNEL, UPI_ID, PRICE (default price, e.g. 1),
          DB_PATH (e.g. /data/store.db), FREE_NEEDS_JOIN (1 = free links also
          require joining the channel, 0 = no join needed; default 1)
The bot must be ADMIN in your channel.

ADMIN COMMANDS
  Send any file            -> creates a single link at the default price
  /bundle <price> <title>  -> start a bundle, then send files, then /done
  /done                    -> finish bundle and get its link
  /price <code> <amount>   -> change price (0 = free demo link)
  /items                   -> list links, prices, sales
  /delete <code>           -> delete a link
  /broadcast               -> reply to any message with this to send it to all users
  /stats                   -> users, sales, revenue
"""
import os
import html
import sqlite3
import secrets
import asyncio
import logging

from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the bot token out of logs

TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
CHANNEL = os.environ["CHANNEL"]
UPI_ID = os.environ["UPI_ID"]
DEFAULT_PRICE = int(os.environ.get("PRICE", "1"))
FREE_NEEDS_JOIN = os.environ.get("FREE_NEEDS_JOIN", "1") == "1"

db = sqlite3.connect(os.environ.get("DB_PATH", "store.db"), check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS items(code TEXT PRIMARY KEY, title TEXT, price INTEGER, is_bundle INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS item_files(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, file_id TEXT, kind TEXT, caption TEXT);
CREATE TABLE IF NOT EXISTS purchases(user_id INTEGER, code TEXT, amount INTEGER, PRIMARY KEY(user_id, code));
CREATE TABLE IF NOT EXISTS pending(user_id INTEGER PRIMARY KEY, code TEXT);
CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY);
""")
db.commit()

# Migrate links made with the old version (table "files"), if it exists
try:
    for code, fid, kind, cap in db.execute("SELECT code, file_id, kind, caption FROM files").fetchall():
        cur = db.execute("INSERT OR IGNORE INTO items VALUES(?,?,?,0)",
                         (code, (cap or "Video")[:60], DEFAULT_PRICE))
        if cur.rowcount:
            db.execute("INSERT INTO item_files(code,file_id,kind,caption) VALUES(?,?,?,?)",
                       (code, fid, kind, cap))
    db.commit()
except sqlite3.OperationalError:
    pass


# ---------- helpers ----------
def get_item(code):
    return db.execute("SELECT title, price, is_bundle FROM items WHERE code=?", (code,)).fetchone()


async def link_for(ctx, code):
    me = await ctx.bot.get_me()
    return f"https://t.me/{me.username}?start={code}"


async def is_member(ctx, user_id):
    try:
        m = await ctx.bot.get_chat_member(CHANNEL, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


async def send_item(ctx, uid, code):
    title, price, is_bundle = get_item(code)
    files = db.execute("SELECT file_id, kind, caption FROM item_files WHERE code=? ORDER BY id",
                       (code,)).fetchall()
    if is_bundle:
        await ctx.bot.send_message(uid, f"Sending {len(files)} files: {title}")
    for file_id, kind, caption in files:
        send = {"video": ctx.bot.send_video, "audio": ctx.bot.send_audio,
                "photo": ctx.bot.send_photo}.get(kind, ctx.bot.send_document)
        await send(uid, file_id, caption=caption or None, protect_content=True)
        await asyncio.sleep(0.3)


async def gate(ctx, uid, code):
    """Join check -> payment (if not free) -> delivery."""
    item = get_item(code)
    if not item:
        await ctx.bot.send_message(uid, "This link is invalid or expired.")
        return
    title, price, is_bundle = item
    if (price > 0 or FREE_NEEDS_JOIN) and not await is_member(ctx, uid):
        await ctx.bot.send_message(
            uid, "Step 1: Join our channel, then tap I've joined.",
            reply_markup=Markup([
                [Btn("Join Channel", url=f"https://t.me/{CHANNEL.lstrip('@')}")],
                [Btn("I've joined", callback_data=f"chk:{code}")],
            ]))
        return
    if price == 0 or db.execute("SELECT 1 FROM purchases WHERE user_id=? AND code=?", (uid, code)).fetchone():
        await send_item(ctx, uid, code)
        return
    db.execute("INSERT OR REPLACE INTO pending VALUES(?,?)", (uid, code))
    db.commit()
    kind = "bundle" if is_bundle else "video"
    await ctx.bot.send_message(
        uid,
        f"<b>{html.escape(title)}</b> ({kind})\n\nStep 2: Pay Rs {price} via UPI to:\n\n"
        f"<code>{html.escape(UPI_ID)}</code>\n\n"
        "Then send the payment <b>screenshot</b> here. You will get it after approval.",
        parse_mode="HTML")


# ---------- user handlers ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    db.execute("INSERT OR IGNORE INTO users VALUES(?)", (uid,))
    db.commit()
    if ctx.args:
        await gate(ctx, uid, ctx.args[0])
    else:
        txt = "Welcome! Open a link shared on our channel to get started."
        if uid == ADMIN:
            txt += "\n\nAdmin: send me a file to make a link, or use /bundle, /items, /broadcast, /stats."
        await update.message.reply_text(txt)


async def payment_proof(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    row = db.execute("SELECT code FROM pending WHERE user_id=?", (u.id,)).fetchone()
    if not row:
        await update.message.reply_text("Open a link first.")
        return
    code = row[0]
    title, price, _ = get_item(code)
    await ctx.bot.send_photo(
        ADMIN, update.message.photo[-1].file_id,
        caption=f"Payment proof from {u.full_name} (id {u.id})\nItem: {title}\nAmount: Rs {price}",
        reply_markup=Markup([[
            Btn("Approve", callback_data=f"ok:{u.id}:{code}"),
            Btn("Reject", callback_data=f"no:{u.id}:{code}"),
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
            item = get_item(code)
            db.execute("INSERT OR IGNORE INTO purchases VALUES(?,?,?)", (uid, code, item[1] if item else 0))
            db.execute("DELETE FROM pending WHERE user_id=?", (uid,))
            db.commit()
            await send_item(ctx, uid, code)
            await q.edit_message_caption((q.message.caption or "") + "\n\nApproved")
        else:
            await ctx.bot.send_message(uid, "Payment not verified. Please pay and send a clear screenshot.")
            await q.edit_message_caption((q.message.caption or "") + "\n\nRejected")


# ---------- admin handlers ----------
async def admin_upload(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.message
    if m.video:
        fid, kind = m.video.file_id, "video"
    elif m.audio:
        fid, kind = m.audio.file_id, "audio"
    elif m.photo:
        fid, kind = m.photo[-1].file_id, "photo"
    else:
        fid, kind = m.document.file_id, "document"

    bundle = ctx.user_data.get("bundle")
    if bundle:
        db.execute("INSERT INTO item_files(code,file_id,kind,caption) VALUES(?,?,?,?)",
                   (bundle, fid, kind, m.caption))
        db.commit()
        n = db.execute("SELECT COUNT(*) FROM item_files WHERE code=?", (bundle,)).fetchone()[0]
        await m.reply_text(f"Added. Bundle has {n} file(s). Send more, or /done to finish.")
        return

    code = secrets.token_urlsafe(6)
    db.execute("INSERT INTO items VALUES(?,?,?,0)", (code, (m.caption or "Video")[:60], DEFAULT_PRICE))
    db.execute("INSERT INTO item_files(code,file_id,kind,caption) VALUES(?,?,?,?)",
               (code, fid, kind, m.caption))
    db.commit()
    await m.reply_text(
        f"Saved (price Rs {DEFAULT_PRICE}). Share this link:\n{await link_for(ctx, code)}\n\n"
        f"Make it a free demo link:\n/price {code} 0")


async def cmd_bundle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2 or not ctx.args[0].isdigit():
        await update.message.reply_text("Usage: /bundle <price> <title>\nExample: /bundle 29 Biology Chapter 1")
        return
    price, title = int(ctx.args[0]), " ".join(ctx.args[1:])[:60]
    code = secrets.token_urlsafe(6)
    db.execute("INSERT INTO items VALUES(?,?,?,1)", (code, title, price))
    db.commit()
    ctx.user_data["bundle"] = code
    await update.message.reply_text(f"Bundle '{title}' (Rs {price}) started. Now send the files one by one, then /done.")


async def cmd_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    code = ctx.user_data.pop("bundle", None)
    if not code:
        await update.message.reply_text("No bundle in progress.")
        return
    n = db.execute("SELECT COUNT(*) FROM item_files WHERE code=?", (code,)).fetchone()[0]
    if n == 0:
        db.execute("DELETE FROM items WHERE code=?", (code,))
        db.commit()
        await update.message.reply_text("Bundle was empty, so it was removed.")
        return
    await update.message.reply_text(f"Bundle ready with {n} files. Share this link:\n{await link_for(ctx, code)}")


async def cmd_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) != 2 or not ctx.args[1].isdigit() or not get_item(ctx.args[0]):
        await update.message.reply_text("Usage: /price <code> <amount>   (0 = free)")
        return
    db.execute("UPDATE items SET price=? WHERE code=?", (int(ctx.args[1]), ctx.args[0]))
    db.commit()
    await update.message.reply_text(f"Price set to Rs {ctx.args[1]}" + (" (free)" if ctx.args[1] == "0" else ""))


async def cmd_items(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = db.execute("""
        SELECT i.code, i.title, i.price, i.is_bundle,
               (SELECT COUNT(*) FROM item_files f WHERE f.code=i.code),
               (SELECT COUNT(*) FROM purchases p WHERE p.code=i.code)
        FROM items i ORDER BY i.rowid DESC LIMIT 30""").fetchall()
    if not rows:
        await update.message.reply_text("No items yet.")
        return
    lines = []
    for code, title, price, b, nf, sales in rows:
        kind = f"bundle, {nf} files" if b else "single"
        lines.append(f"{title} ({kind})\nRs {price if price else 'FREE'} | sales: {sales}\ncode: {code}")
    await update.message.reply_text("\n\n".join(lines))


async def cmd_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) != 1 or not get_item(ctx.args[0]):
        await update.message.reply_text("Usage: /delete <code>")
        return
    for t in ("items", "item_files", "purchases", "pending"):
        db.execute(f"DELETE FROM {t} WHERE code=?", (ctx.args[0],))
    db.commit()
    await update.message.reply_text("Deleted.")


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    users = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    sales, revenue = db.execute("SELECT COUNT(*), COALESCE(SUM(amount),0) FROM purchases").fetchone()
    await update.message.reply_text(f"Users: {users}\nSales: {sales}\nRevenue: Rs {revenue}")


async def cmd_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.message
    src = m.reply_to_message
    text = " ".join(ctx.args)
    if not src and not text:
        await m.reply_text("Reply to the message you want to send with /broadcast\n(or: /broadcast your text)")
        return
    ids = [r[0] for r in db.execute("SELECT user_id FROM users").fetchall()]
    await m.reply_text(f"Sending to {len(ids)} users...")
    ok = fail = 0
    for uid in ids:
        try:
            if src:
                await ctx.bot.copy_message(uid, src.chat_id, src.message_id)
            else:
                await ctx.bot.send_message(uid, text)
            ok += 1
        except TelegramError:
            fail += 1
        await asyncio.sleep(0.06)  # stay under Telegram's rate limit
    await m.reply_text(f"Broadcast done. Sent: {ok}, failed: {fail} (users who blocked the bot)")


def main():
    app = Application.builder().token(TOKEN).build()
    admin = filters.User(ADMIN)
    app.add_handler(CommandHandler("start", start))
    for name, fn in [("bundle", cmd_bundle), ("done", cmd_done), ("price", cmd_price),
                     ("items", cmd_items), ("delete", cmd_delete), ("stats", cmd_stats),
                     ("broadcast", cmd_broadcast)]:
        app.add_handler(CommandHandler(name, fn, filters=admin))
    media = filters.VIDEO | filters.AUDIO | filters.Document.ALL | filters.PHOTO
    app.add_handler(MessageHandler(admin & media, admin_upload))
    app.add_handler(MessageHandler(filters.PHOTO & ~admin, payment_proof))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.run_polling()


if __name__ == "__main__":
    main()
