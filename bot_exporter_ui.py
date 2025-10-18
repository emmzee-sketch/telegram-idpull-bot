# bot_exporter_ui.py
# One-file Telegram bot: DM /start → buttons; DM Export → CSV; Boosters list.
# aiogram v3, Telethon, aiosqlite

import asyncio
import csv
import logging
import os
import re
import tempfile
from contextlib import suppress

import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from telethon import TelegramClient, errors as terrors
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest

# ========= CONFIG: FILL THESE =========
BOT_TOKEN = "8329164403:AAE2wjzFJyGWsiaj8GWAB95fUK5sn9znAOo"      # from @BotFather (revoke old/leaked first)
API_ID    = 28445667                        # your app api_id (number)
API_HASH  = "d20b1b7e42ff92a03d56c4667c06c71"  # your app api_hash (string)
BOT_USERNAME = "IDPULL_BOT"                 # your bot's @username without @
DB_FILE   = "bot_state.sqlite"              # tiny DB next to the script
SESSION   = "user_session"                  # Telethon user session filename
# ======================================

# Optional very light per-user export limit
MAX_EXPORTS_PER_USER = 10

# Logging so you can see activity
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("idpull-bot")

# Deep link to open the “add to group” UI
ADD_TO_GROUP_URL = f"https://t.me/{BOT_USERNAME}?startgroup=add"

# Create clients
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
tclient = TelegramClient(SESSION, API_ID, API_HASH)

# Regex helpers
JOINABLE_LINK_RE = re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat/)([A-Za-z0-9_\-]+)", re.I)
PUBLIC_HANDLE_RE = re.compile(r"^@?([A-Za-z0-9_]{5,})$")

# ------- SQLite storage -------
async def init_db():
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                title   TEXT,
                type    TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_admin_in_chat (
                user_id INTEGER,
                chat_id INTEGER,
                PRIMARY KEY(user_id, chat_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_quotas (
                user_id INTEGER PRIMARY KEY,
                exports INTEGER DEFAULT 0
            )
        """)
        await db.commit()

async def remember_chat(chat_id: int, title: str, type_: str):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "INSERT OR REPLACE INTO chats(chat_id,title,type) VALUES(?,?,?)",
            (chat_id, title or "", type_ or "")
        )
        await db.commit()

async def remember_user_admin(user_id: int, chat_id: int):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute(
            "INSERT OR REPLACE INTO user_admin_in_chat(user_id,chat_id) VALUES(?,?)",
            (user_id, chat_id)
        )
        await db.commit()

async def list_user_admin_chats(user_id: int, limit=10, offset=0):
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("""
            SELECT c.chat_id, c.title
            FROM chats c
            JOIN user_admin_in_chat u ON u.chat_id = c.chat_id
            WHERE u.user_id = ?
            ORDER BY c.title COLLATE NOCASE
            LIMIT ? OFFSET ?
        """, (user_id, limit, offset))
        return await cur.fetchall()

async def add_quota(user_id: int, delta: int):
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
            INSERT INTO user_quotas(user_id, exports)
            VALUES(?, ?)
            ON CONFLICT(user_id) DO UPDATE SET exports = exports + excluded.exports
        """, (user_id, delta))
        await db.commit()

async def get_quota(user_id: int) -> int:
    async with aiosqlite.connect(DB_FILE) as db:
        cur = await db.execute("SELECT exports FROM user_quotas WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        return row[0] if row else 0

# ------- Keyboards -------
def start_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add me to a group", url=ADD_TO_GROUP_URL)],
        [InlineKeyboardButton(text="📤 Export members", callback_data="export_menu")],
        [InlineKeyboardButton(text="💎 Who boosted?", callback_data="boosters_menu")],
        [InlineKeyboardButton(text="🆘 Help", callback_data="help")],
    ])

def export_kb(chats_rows):
    rows = [
        [InlineKeyboardButton(text=f"📂 {title or chat_id}", callback_data=f"export_chat:{chat_id}")]
        for (chat_id, title) in chats_rows
    ]
    rows.append([InlineKeyboardButton(text="🔗 Paste handle/invite", callback_data="export_paste")])
    rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="back_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def boosters_kb(chats_rows):
    rows = [
        [InlineKeyboardButton(text=f"💎 {title or chat_id}", callback_data=f"boosters_chat:{chat_id}")]
        for (chat_id, title) in chats_rows
    ]
    rows.append([InlineKeyboardButton(text="🔗 Paste handle/invite", callback_data="boosters_paste")])
    rows.append([InlineKeyboardButton(text="⬅️ Back", callback_data="back_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ------- Telethon helpers -------
async def ensure_join_or_resolve(chat_ref: str):
    """
    Accepts:
      - @handle
      - t.me/handle
      - t.me/+invite or t.me/joinchat/<hash>
    Ensures Telethon user can access the chat (joins public if needed).
    Returns entity.
    """
    await tclient.start()  # first time: console prompts for code / 2FA

    # Invite link?
    m = JOINABLE_LINK_RE.search(chat_ref)
    if m:
        invite_hash = m.group(1)
        with suppress(terrors.UserAlreadyParticipantError):
            try:
                await tclient(ImportChatInviteRequest(invite_hash))
            except terrors.InviteRequestSentError:
                raise RuntimeError("Join request sent — wait for admin approval.")
            except terrors.InviteHashInvalidError:
                raise RuntimeError("Invite link invalid or expired.")

    # Handle / username?
    h = chat_ref.strip()
    if h.startswith("https://t.me/"):
        h = h.rsplit("/", 1)[-1]
    if h.startswith("@"):
        h = h[1:]

    entity = None
    if PUBLIC_HANDLE_RE.match(h):
        entity = await tclient.get_entity(h)
        with suppress(terrors.UserAlreadyParticipantError):
            with suppress(terrors.ChannelPrivateError):
                await tclient(JoinChannelRequest(entity))

    if not entity:
        # Last resort: let Telethon resolve the original ref
        entity = await tclient.get_entity(chat_ref)

    return entity

async def export_csv(entity):
    rows = []
    async for u in tclient.iter_participants(entity, aggressive=True):
        uname = f"@{u.username}" if getattr(u, "username", None) else ""
        rows.append([u.id, uname])

    fd, path = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["user_id", "username"])
        w.writerows(rows)
    return path, len(rows)

# ------- Handlers -------
@dp.message(CommandStart())
async def on_start(m: Message):
    await init_db()
    text = (
        "👋 <b>Welcome!</b>\n\n"
        "I export group members to CSV (<i>user_id, @username</i>) and can list current boosters.\n\n"
        "1) Tap <b>Add me to a group</b> and add me.\n"
        "2) Come back here → <b>Export members</b>.\n"
        "3) Pick your group or paste @handle / invite.\n\n"
        "• I will DM the CSV here.\n"
        "• Private groups need a <b>joinable</b> invite link."
    )
    await m.answer(text, reply_markup=start_kb(), parse_mode=ParseMode.HTML)

@dp.callback_query(F.data == "help")
async def on_help(cq: CallbackQuery):
    text = (
        "🆘 <b>Help</b>\n\n"
        "• <b>Export members</b> → choose a known group or paste @handle / invite.\n"
        "• <b>Who boosted?</b> → requires that I’m admin in that chat.\n"
        "• I never post in groups — results arrive here in DM."
    )
    await cq.message.edit_text(text, reply_markup=start_kb(), parse_mode=ParseMode.HTML)

@dp.callback_query(F.data == "back_home")
async def on_back(cq: CallbackQuery):
    await cq.message.edit_text("Home", reply_markup=start_kb())

@dp.callback_query(F.data == "export_menu")
async def on_export_menu(cq: CallbackQuery):
    rows = await list_user_admin_chats(cq.from_user.id)
    kb = export_kb(rows) if rows else InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Paste handle/invite", callback_data="export_paste")],
        [InlineKeyboardButton(text="⬅️ Back", callback_data="back_home")]
    ])
    await cq.message.edit_text("Pick a group or paste a link/handle:", reply_markup=kb)

@dp.callback_query(F.data.startswith("export_chat:"))
async def on_export_pick(cq: CallbackQuery):
    chat_id = int(cq.data.split(":")[1])
    used = await get_quota(cq.from_user.id)
    if used >= MAX_EXPORTS_PER_USER:
        await cq.message.answer("Rate limit reached. Try again later.")
        return
    await cq.message.answer("Export started… I’ll DM the CSV here.")
    entity = await tclient.get_entity(chat_id)
    path, total = await export_csv(entity)
    await bot.send_document(cq.from_user.id, open(path, "rb"), caption=f"Exported {total} members.")
    os.remove(path)
    await add_quota(cq.from_user.id, 1)

@dp.callback_query(F.data == "export_paste")
async def on_export_paste(cq: CallbackQuery):
    await cq.message.edit_text(
        "Send me the <b>@handle</b> or <b>invite link</b> of the group.",
        parse_mode=ParseMode.HTML
    )

@dp.message(F.chat.type == "private", F.text.regexp(r"^(@\w{5,}|https?://t\.me/.+)"))
async def on_export_text(m: Message):
    used = await get_quota(m.from_user.id)
    if used >= MAX_EXPORTS_PER_USER:
        await m.answer("Rate limit reached. Try again later.")
        return

    ref = m.text.strip()
    await m.answer("Working…")
    try:
        entity = await ensure_join_or_resolve(ref)
        path, total = await export_csv(entity)
        await m.answer_document(open(path, "rb"), caption=f"Exported {total} members.\nTarget: {ref}")
        os.remove(path)
        await add_quota(m.from_user.id, 1)
    except Exception as e:
        await m.answer(f"Failed: {e}")

# Remember chats where the bot is present + who is admin there
@dp.my_chat_member()
async def on_my_chat_member(upd):
    chat = upd.chat
    await remember_chat(chat.id, getattr(chat, "title", None), chat.type)

@dp.chat_member()
async def on_chat_member(upd):
    # mark human admins in chats with our bot
    try:
        status = getattr(upd.new_chat_member, "status", "")
        if status in {"administrator", "creator"} and upd.from_user:
            await remember_user_admin(upd.from_user.id, upd.chat.id)
    except Exception:
        pass

# ------- Boosters (DM) -------
@dp.callback_query(F.data == "boosters_menu")
async def on_boosters_menu(cq: CallbackQuery):
    rows = await list_user_admin_chats(cq.from_user.id)
    kb = boosters_kb(rows) if rows else InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Paste handle/invite", callback_data="boosters_paste")],
        [InlineKeyboardButton(text="⬅️ Back", callback_data="back_home")]
    ])
    await cq.message.edit_text("Pick a group for boosters or paste a link:", reply_markup=kb)

@dp.callback_query(F.data == "boosters_paste")
async def on_boosters_paste(cq: CallbackQuery):
    await cq.message.edit_text(
        "Send me the <b>@handle</b> or <b>invite link</b> of the group (I should be admin there).",
        parse_mode=ParseMode.HTML
    )

@dp.callback_query(F.data.startswith("boosters_chat:"))
async def on_boosters_pick(cq: CallbackQuery):
    chat_id = int(cq.data.split(":")[1])
    await cq.message.answer("Collecting current boosters…")
    await tclient.start()
    try:
        # Try Telethon raw API for boosts list (requires admin)
        from telethon.tl import functions
        res = await tclient(functions.premium.GetBoostsList(chat=chat_id, offset="", limit=200))
        boosters = getattr(res, "boosts", []) if res else []
        if not boosters:
            await cq.message.answer("No active boosters found or insufficient rights.")
            return
        lines = [f"• {getattr(b, 'user_id', 'unknown')}" for b in boosters][:200]
        await cq.message.answer("Active boosters:\n" + "\n".join(lines))
    except Exception as e:
        await cq.message.answer(f"Couldn’t fetch boosters: {e}")

# ------- Main -------
if __name__ == "__main__":
    asyncio.run(dp.start_polling(bot))
