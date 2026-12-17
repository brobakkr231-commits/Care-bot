"""Care Shop — Telegram shop bot (merged single file)."""
import asyncio
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing
from io import BytesIO
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputProfilePhotoStatic,
    KeyboardButton,
    MenuButtonDefault,
    Message,
    ReplyKeyboardMarkup,
)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


# ==============================================================================
# 1. CONFIG & CONSTANTS
# ==============================================================================
BASE = Path(__file__).parent


def _env(k, d=""):
    return os.getenv(k, d).strip().strip("'\"").strip()


TOKEN = _env("BOT_TOKEN")
ADMINS = {int(x) for x in re.findall(r"-?\d+", _env("ADMIN_IDS"))}
ENV_ADMINS = set(ADMINS)  # admins added in the panel are stored in the DB
IS_ADMIN = F.func(lambda ev: bool(ev.from_user) and ev.from_user.id in ADMINS)
SHOP = _env("SHOP_NAME") or "Care Shop"
DB = _env("DB_PATH") or str(BASE / "shop.db")

# Main menu buttons
B_ACC, B_PROD, B_SUP = "🧑‍🚀 គណនី", "🛒 ផលិតផល", "✈️ Support"
B_DEP, B_ORD, B_HELP = "💲 បញ្ចូលទឹកប្រាក់", "🏪 ការបញ្ជាទិញ", "📖 របៀបប្រើប្រាស់"
B_ADM = "⚙️ Admin Panel"
B_LANG = "🌐 ភាសា / Language"


# ==============================================================================
# 2. STATES
# ==============================================================================
SUPPORT = set()  # user ids currently chatting with support
SUPPORT_CTX: dict = {}  # user id -> order id the chat is about


class Dep(StatesGroup):
    amount = State()
    photo = State()


class Buy(StatesGroup):
    quantity = State()  # waiting for the number of products
    user = State()  # waiting for the Roblox username


class Adm(StatesGroup):
    wait = State()
    reply = State()
    live = State()
    emoji = State()


# ==============================================================================
# 3. DATABASE (SQLite WAL + atomic purchase)
# ==============================================================================
def _conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    return c


def db(sql, args=(), one=False):
    with closing(_conn()) as c:
        rows = c.execute(sql, args).fetchall()
    return (rows[0] if rows else None) if one else rows


def run(sql, args=()):
    with closing(_conn()) as c, c:
        return c.execute(sql, args).lastrowid


def init_db():
    with closing(_conn()) as c, c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, balance REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY, name TEXT, icon TEXT DEFAULT '📁',
            banner TEXT, note TEXT, pos INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, cat_id INTEGER, name TEXT, price REAL, descr TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, product_id INTEGER, content TEXT, sold INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, user_id INTEGER, product TEXT, price REAL, content TEXT,
            qty INTEGER DEFAULT 1, created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY, user_id INTEGER, amount REAL, status TEXT DEFAULT 'pending', created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS broadcasts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT DEFAULT CURRENT_TIMESTAMP,
            preview TEXT DEFAULT '', recipients INTEGER DEFAULT 0, sent INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS broadcast_copies(
            id INTEGER PRIMARY KEY AUTOINCREMENT, broadcast_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS idx_broadcast_copies_batch ON broadcast_copies(broadcast_id);
        """)
        for sql in ("ALTER TABLE categories ADD COLUMN pic_mode TEXT DEFAULT 'same'",
                    "ALTER TABLE products ADD COLUMN active INTEGER DEFAULT 1",
                    "ALTER TABLE products ADD COLUMN banner TEXT",
                    "ALTER TABLE users ADD COLUMN username TEXT",
                    "ALTER TABLE users ADD COLUMN lang TEXT",
                    "ALTER TABLE users ADD COLUMN joined TEXT",
                    "ALTER TABLE deposits ADD COLUMN photo TEXT",
                    "ALTER TABLE deposits ADD COLUMN created TEXT",
                    "ALTER TABLE products ADD COLUMN check_mode INTEGER DEFAULT 0",
                    "ALTER TABLE products ADD COLUMN manual INTEGER DEFAULT 0",
                    "ALTER TABLE orders ADD COLUMN status TEXT",
                    "ALTER TABLE orders ADD COLUMN target TEXT",
                    "ALTER TABLE orders ADD COLUMN target_id TEXT",
                    "ALTER TABLE orders ADD COLUMN pid INTEGER",
                    "ALTER TABLE orders ADD COLUMN upd TEXT",
                    "ALTER TABLE orders ADD COLUMN qty INTEGER DEFAULT 1"):
            try:
                c.execute(sql)
            except sqlite3.OperationalError:
                pass


def get(k, d=""):
    x = db("SELECT v FROM settings WHERE k=?", (k,), one=True)
    return x["v"] if x else d


def put(k, v):
    run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def parse_profile_commands(text):
    if text.strip() == "-":
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or len(lines) > 100:
        raise ValueError("commands")
    result, seen = [], set()
    for line in lines:
        if " - " not in line:
            raise ValueError("command format")
        raw_command, descriptions = line.split(" - ", 1)
        command = raw_command.strip().lstrip("/").lower()
        if not re.fullmatch(r"[a-z0-9_]{1,32}", command) or command in seen:
            raise ValueError("command name")
        km, sep, en = descriptions.partition("|")
        km, en = km.strip(), en.strip() if sep else km.strip()
        if not km or not en or len(km) > 256 or len(en) > 256:
            raise ValueError("command description")
        seen.add(command)
        result.append({"command": command, "km": km, "en": en})
    return result


def command_sets():
    raw = get("bot_commands")
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, list):
                saved = [row for row in saved if str(row.get("command", "")).lower() != "cancel"]
                return (
                    [BotCommand(command=row["command"], description=row["km"]) for row in saved],
                    [BotCommand(command=row["command"], description=row["en"]) for row in saved],
                )
        except Exception:
            logging.exception("saved bot commands are invalid; using defaults")
    return (
        [BotCommand(command="start", description="🏠 ម៉ឺនុយមេ"),
         BotCommand(command="language", description="🌐 ភាសា / Language")],
        [BotCommand(command="start", description="🏠 Main menu"),
         BotCommand(command="language", description="🌐 Language")],
    )


def touch(u):
    new = not db("SELECT 1 FROM users WHERE id=?", (u.id,), one=True)
    run("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (u.id, u.full_name))
    run("UPDATE users SET name=?, username=?, joined=COALESCE(joined, datetime('now')) WHERE id=?",
        (u.full_name, u.username, u.id))
    if new:
        try:
            asyncio.get_running_loop()
        except RuntimeError:   # no event loop (tests / scripts)
            return
        bg(notify("user", card("👥 New customer", f"👤 {who(u)}")))


def stock_n(pid):
    return db("SELECT COUNT(*) c FROM stock WHERE product_id=? AND sold=0", (pid,))[0]["c"]


def buy(uid, pid, quantity=1, target=None, target_id=None):
    """Atomic purchase -> ('ok', content, order_id) | ('nostock'|'nomoney'|'badquantity', None, None).
    Manual products have no stock: the order waits (status 'pending') until an admin delivers it."""
    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        return "badquantity", None, None
    if quantity < 1 or quantity > 999:
        return "badquantity", None, None
    with closing(_conn()) as c:
        c.isolation_level = None
        c.execute("BEGIN IMMEDIATE")
        try:
            p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            u = c.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()
            if not p or not p["active"]:
                c.execute("ROLLBACK")
                return "nostock", None, None
            manual = bool(p["manual"])
            stocks = [] if manual else c.execute(
                "SELECT * FROM stock WHERE product_id=? AND sold=0 ORDER BY id LIMIT ?",
                (pid, quantity)).fetchall()
            if not manual and len(stocks) < quantity:
                c.execute("ROLLBACK")
                return "nostock", None, None
            total = round(float(p["price"]) * quantity, 2)
            if not u or round(u["balance"], 2) < total:
                c.execute("ROLLBACK")
                return "nomoney", None, None
            if stocks:
                ids = [row["id"] for row in stocks]
                placeholders = ",".join("?" for _ in ids)
                c.execute(f"UPDATE stock SET sold=1 WHERE id IN ({placeholders})", ids)
            c.execute("UPDATE users SET balance=ROUND(balance-?,2) WHERE id=?", (total, uid))
            content = "\n\n".join(row["content"] for row in stocks)
            oid = c.execute("INSERT INTO orders(user_id,product,price,content,qty,status,target,target_id,pid,upd) "
                            "VALUES(?,?,?,?,?,?,?,?,?,datetime('now'))",
                            (uid, p["name"], total, content, quantity, "pending" if manual else "delivered",
                             target, target_id, pid)).lastrowid
            c.execute("COMMIT")
            return "ok", content, oid
        except Exception:
            c.execute("ROLLBACK")
            raise

def add_balance(uid, amount):
    """Add balance. Returns False if the user does not exist."""
    with closing(_conn()) as c, c:
        cur = c.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?", (amount, uid))
        return cur.rowcount > 0


def deduct_balance(uid, amount):
    """Atomically deduct only when the user has enough balance. Never creates a negative balance."""
    with closing(_conn()) as c:
        c.isolation_level = None
        c.execute("BEGIN IMMEDIATE")
        try:
            user = c.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()
            if not user:
                c.execute("ROLLBACK")
                return "missing"
            if round(float(user["balance"] or 0), 2) < round(amount, 2):
                c.execute("ROLLBACK")
                return "insufficient"
            c.execute("UPDATE users SET balance=ROUND(balance-?,2) WHERE id=?", (amount, uid))
            c.execute("COMMIT")
            return "ok"
        except Exception:
            c.execute("ROLLBACK")
            raise


def deposit_set(did, status):
    """Atomically move a PENDING deposit to 'ok'/'no' (credits balance on 'ok')."""
    with closing(_conn()) as c:
        c.isolation_level = None
        c.execute("BEGIN IMMEDIATE")
        try:
            d = c.execute("SELECT * FROM deposits WHERE id=? AND status='pending'", (did,)).fetchone()
            if not d:
                c.execute("ROLLBACK")
                return None
            c.execute("UPDATE deposits SET status=? WHERE id=?", (status, did))
            if status == "ok":
                c.execute("INSERT OR IGNORE INTO users(id,name) VALUES(?,?)", (d["user_id"], ""))
                c.execute("UPDATE users SET balance=ROUND(balance+?,2) WHERE id=?", (d["amount"], d["user_id"]))
            c.execute("COMMIT")
            return d
        except Exception:
            c.execute("ROLLBACK")
            raise


def move(cid, d):
    ids = [x["id"] for x in db("SELECT id FROM categories ORDER BY pos,id")]
    if cid not in ids:
        return
    i = ids.index(cid)
    j = i + d
    if 0 <= j < len(ids):
        ids[i], ids[j] = ids[j], ids[i]
        for n, x in enumerate(ids):
            run("UPDATE categories SET pos=? WHERE id=?", (n, x))


# ==============================================================================
# 4. UI HELPERS
# ==============================================================================
LINE = "────────────────"


def card(title, *lines):
    return f"<b>{title}</b>\n{LINE}\n" + "\n".join(lines)


def esc(s):
    return html.escape(str(s if s is not None else ""))


def usd(x):
    return f"${(x or 0):,.2f}"


def parse_price(s):
    """'1', '1$', '$1.5', '1,5' -> float. Raises ValueError when there is no number."""
    v = float(re.sub(r"[^0-9.,]", "", str(s)).replace(",", "."))
    if not math.isfinite(v) or v < 0:
        raise ValueError("price")
    return round(v, 2)


def kb(rows):
    out = []
    for row in rows:
        line = []
        for t, d, *st in row:
            extra = {"style": st[0]} if st else {}
            if d.startswith(("http://", "https://", "tg://")):
                line.append(InlineKeyboardButton(text=t, url=d, **extra))
            else:
                line.append(InlineKeyboardButton(text=t, callback_data=d, **extra))
        out.append(line)
    return InlineKeyboardMarkup(inline_keyboard=out)


def T(b):
    """Match a menu button in Khmer or English, with or without its emoji (premium icons are not part of the text)."""
    en = tr(b, "en")
    opts = {b, b.split(" ", 1)[-1], en, en.split(" ", 1)[-1]}
    if b == B_SUP:
        opts.update({"✈️ Support", "Support"})
    return F.func(lambda m: m.text in opts)


async def ack(cq, *a, **kw):
    try:
        if a and isinstance(a[0], str):
            a = (tr(a[0], lang_of(cq.from_user.id)),) + a[1:]
        await cq.answer(*a, **kw)
    except Exception:
        pass


async def show(cq, text, markup=None, photo=None):
    chat = cq.message.chat.id if cq.message else cq.from_user.id
    try:
        await cq.message.delete()
    except Exception:
        pass
    sent = False
    if photo and len(text) <= 1024:
        try:
            await cq.bot.send_photo(chat, photo, caption=text, reply_markup=markup)
            sent = True
        except Exception as e:
            logging.warning("send_photo failed (%s), falling back to text", e)
    if not sent:
        await cq.bot.send_message(chat, text, reply_markup=markup)
    await ack(cq)


def main_kb(uid):
    rows = [[KeyboardButton(text=B_ACC), KeyboardButton(text=B_PROD)],
            [KeyboardButton(text=B_SUP)],
            [KeyboardButton(text=B_DEP), KeyboardButton(text=B_ORD)],
            [KeyboardButton(text=B_HELP)],
            [KeyboardButton(text=B_LANG)]]
    if uid in ADMINS:
        rows.append([KeyboardButton(text=B_ADM)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, input_field_placeholder="ចុចប៊ូតុងខាងក្រោម...")


def cats_kb():
    btns = [(f"{c['icon']} {c['name']}", f"c:{c['id']}") for c in db("SELECT * FROM categories ORDER BY pos,id")]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    return kb(rows or [[("(គ្មានប្រភេទ)", "noop")]])


async def close_customer_live_chat(uid: int, bot: Bot, notice: str):
    SUPPORT.discard(uid)
    SUPPORT_CTX.pop(uid, None)
    try:
        await bot.send_message(uid, notice)
    except Exception:
        pass


async def reset(m: Message, state: FSMContext):
    live_uid = None
    if m.from_user.id in ADMINS:
        live_uid = (await state.get_data()).get("live_uid")
    SUPPORT.discard(m.from_user.id)
    SUPPORT_CTX.pop(m.from_user.id, None)
    await state.clear()
    if live_uid:
        await close_customer_live_chat(int(live_uid), m.bot, "✅ Admin បានបញ្ចប់ Live Chat។")
    touch(m.from_user)


# ==============================================================================
# 4b. LANGUAGE (Khmer / English)
# ==============================================================================
# The bot is written in Khmer. Customers who pick English get every outgoing message / button / alert translated
# on the way out (phrase table below), so no handler needs to care about the language.
# Texts the admin edits in the panel have an English twin (welcome_en, help_text_en, pay_info_en).
LANGS = {"km": "🇰🇭 ខ្មែរ", "en": "🇬🇧 English"}
LANG_PROMPT = "🌐 <b>ភាសា / Language</b>\n\nជ្រើសរើសភាសារបស់អ្នក\nChoose your language"
_LANG: dict = {}

EN = {
    "🌐 ភាសា / Language": "🌐 Language",
    "⏳ រង់ចាំដឹកជូន": "⏳ Waiting for delivery",
    "📦 បានដឹកជូន": "📦 Delivered",
    "✅ បានទទួល": "✅ Received",
    "⚠️ មានបញ្ហា": "⚠️ Problem",
    "✅ រកឃើញគណនី Roblox": "✅ Roblox account found",
    "🚚 ដឹកជូនដោយ Admin": "🚚 Delivered by an Admin",
    "🔎 ត្រូវការ Roblox Username": "🔎 Roblox username required",
    "✅ អរគុណ!": "✅ Thank you!",
    "⚠️ បានជូនដំណឹង Admin — សូមសរសេរសារ": "⚠️ The Admin was notified — please write your message",
    "❌ រកមិនឃើញ Username នេះ — សូមពិនិត្យអក្ខរាវិរុទ្ធ ហើយផ្ញើម្តងទៀត": "❌ That username was not found — check the spelling and send it again",
    "សូមបញ្ចូល Username ម្តងទៀត": "Please enter the username again",
    "⏳ Admin មិនទាន់ដឹកជូនទេ": "⏳ The Admin has not delivered it yet",
    "សូមពិនិត្យ ហើយបញ្ជាក់ថាអ្នកបានទទួលហើយ": "Please check it and confirm that you received it",
    "សូមបញ្ចូល Roblox Username របស់អ្នក": "Enter your Roblox username",
    "⚠️ មិនអាចពិនិត្យបាន សូមព្យាយាមម្តងទៀត": "⚠️ Could not check right now, please try again",
    "✏️ ប្តូរ Username": "✏️ Change username",
    "Admin នឹងបញ្ជូនជូនឆាប់ៗ": "The Admin will deliver it soon",
    "អ្នកនឹងទទួលបានសារជូនដំណឹងនៅពេលរួចរាល់": "You will get a notification when it is done",
    "សូមបញ្ជាក់ថាបានទទួល": "Please confirm you received it",
    "📦 ការបញ្ជាទិញ #": "📦 Order #",
    "⏳ ការបញ្ជាទិញ #": "⏳ Order #",
    " ដឹកជូនរួចរាល់": " has been delivered",
    "✅ ទទួលបានហើយ": "✅ I received it",
    " ទទួលបានហើយ": " I received it",
    "⚠️ មិនទាន់ទទួល": "⚠️ Not received yet",
    "✅ បានបញ្ជាក់ទទួល": "✅ Receipt confirmed",
    "⚠️ Telegram មិនបង្ហាញ premium emoji ទេ។": "⚠️ Telegram is not showing premium emoji.",
    "មូលហេតុ៖ គណនី Telegram ដែលបង្កើត bot នេះក្នុង @BotFather (owner) មិនមាន <b>Telegram Premium</b> សកម្ម (ឬ bot មិនមាន Fragment username)។": "Reason: the Telegram account that created this bot in @BotFather (the owner) has no active <b>Telegram Premium</b> (or the bot has no Fragment username).",
    "ដំណោះស្រាយ៖ បើក Premium លើគណនី owner។ bot ពិនិត្យម្តងទៀតដោយស្វ័យប្រវត្តិរៀងរាល់ ១០ នាទី ឬផ្ញើ /emoji test។": "Fix: turn on Premium for the owner account. The bot re-checks automatically every 10 minutes, or send /emoji test.",
    "ពេលនេះ bot ប្រើ emoji ធម្មតា ដូច្នេះប៊ូតុងមិនបាត់ icon ទេ។": "For now the bot uses normal emoji, so buttons keep their icons.",
    "បើឃើញ emoji ធម្មតា → Telegram មិនទទួល premium emoji": "If you see normal emoji → Telegram does not accept premium emoji",
    "✅ Telegram ទទួល premium emoji (": "✅ Telegram accepted premium emoji (",
    ") — ដំណើរការ។ បើអ្នកនៅតែមិនឃើញ icon ផ្ញើ /emoji off": ") — it works. If you still see no icons, send /emoji off",
    "បន្ទាប់ពីទូទាត់ ផ្ញើរូបបង្កាន់ដៃមកទីនេះ": "After paying, send the receipt photo here",
    "ទម្រង់មិនត្រឹមត្រូវ សូមព្យាយាមម្តងទៀត": "Invalid format, please try again",
    "ចុចប៊ូតុងខាងក្រោមដើម្បីចាប់ផ្តើម": "Tap a button below to get started",
    "ការបញ្ចូលទឹកប្រាក់ត្រូវបានបដិសេធ": "Your deposit was rejected",
    "ផ្ញើរូបភាពផលិតផល (ឬ - ដើម្បីលុប)": "Send the product picture (or - to remove)",
    "លុបប្រភេទនេះ និងផលិតផលទាំងអស់?": "Delete this category and all its products?",
    "សមតុល្យរបស់អ្នកត្រូវបានកែប្រែ": "Your balance was adjusted by",
    "ចុចម៉ឺនុយណាមួយដើម្បីបញ្ចប់។": "Tap any menu button to finish.",
    "ហាងលក់គណនី និងផលិតផលឌីជីថល": "Accounts & digital products store",
    "មានបញ្ហា សូមព្យាយាមម្តងទៀត": "Something went wrong, please try again",
    "ជជែកជាមួយ Admin តាម": "Chat with the Admin in our",
    "អត្ថបទ រូបភាព និងសារសំឡេង។": "text, photos and voice messages.",
    "Order ទៅដល់ Admin ដោយស្វ័យប្រវត្តិ។": "Your order goes to the Admin by itself.",
    "ដោយស្វ័យប្រវត្តិ (កែឯកសារ": "automatically (edit the file",
    "ទាំងអស់ត្រូវបានដាក់ចូលពី": "are all loaded from",
    "ផ្ទុកថ្មីខ្លួនឯង)។": "reloads itself).",
    "សរសេរសាររបស់អ្នកនៅទីនេះ": "Write your message here",
    "បញ្ចូលទឹកប្រាក់ ម្តងទៀត": "Deposit again",
    "មកឥឡូវនេះ (ច្រើនក៏បាន)។": "now (as many as you like).",
    "ជ្រើសរើសប្រភេទខាងក្រោម": "Choose a category below",
    "សូមទូទាត់ទៅគណនីរបស់ហាង": "Please pay to the shop's account",
    "មិនទាន់មានការបញ្ជាទិញ": "No orders yet",
    "សមតុល្យមិនគ្រប់គ្រាន់": "Insufficient balance",
    "ជ្រើសរើស ឬបង្កើតថ្មី": "Choose or create new",
    "ការបញ្ជាទិញចុងក្រោយ": "Recent orders",
    "សរសេរចំនួនទឹកប្រាក់": "Enter the amount",
    " សូមរង់ចាំការបញ្ជាក់": ", please wait for confirmation",
    "ផ្ញើឈ្មោះប្រភេទថ្មី": "Send the new category name",
    "ហាងបិទបណ្តោះអាសន្ន": "The shop is temporarily closed",
    "មិនទាន់កំណត់ (ដាក់": "not set yet (put",
    "សូមបញ្ចូលទឹកប្រាក់": "please deposit",
    "ការបញ្ចូលទឹកប្រាក់": "Deposit",
    "ចុចប៊ូតុងខាងក្រោម": "Tap a button below",
    "សូមស្វាគមន៍មកកាន់": "Welcome to",
    "មិនទាន់មានផលិតផល)": "No products yet)",
    "ផ្ញើសារមួយដែលមាន": "Send one message containing",
    "បានបញ្ចប់ អរគុណ!": "ended. Thank you!",
    "បញ្ចូលទឹកប្រាក់": "Deposit",
    "នឹងឆ្លើយតបឆាប់ៗ": "will reply soon",
    "សូមផ្ញើជារូបភាព": "Please send a photo",
    "ត្រូវបានយល់ព្រម": "approved",
    "របៀបប្រើប្រាស់": "How to use",
    "ជ្រើសរើសផលិតផល": "Choose a product",
    "ដំណើរការរួចហើយ": "Already processed",
    "ឬ - ដើម្បីលុប)": "or - to remove)",
    "ផ្ញើអត្ថបទថ្មី": "Send the new text",
    "រកមិនឃើញប្រភេទ": "Category not found",
    "រកមិនឃើញផលិតផល": "Product not found",
    "ដើម្បីត្រឡប់ទៅ": "to go back to",
    "ផ្ញើសារដែលមាន": "Send a message containing",
    "ទទួលបានភ្លាមៗ": "Instant delivery",
    "គណនីរបស់ខ្ញុំ": "My account",
    "បញ្ជាក់ការទិញ": "Confirm purchase",
    "រក្សាទុកក្នុង": "Saved in",
    "សូមសរសេរលេខ ឧ": "Please enter a number, e.g.",
    "ព័ត៌មានទូទាត់": "Payment info",
    "ផ្ញើឈ្មោះថ្មី": "Send the new name",
    "ផ្ញើតម្លៃថ្មី": "Send the new price",
    "ផ្ញើសារដែលចង់": "Send the message you want to",
    "ត្រូវតែធ្លាប់": "must have used",
    "គ្មានប្រភេទ)": "No categories)",
    "ដើម្បីបោះបង់": "to cancel",
    "ត្រឡប់ទៅប្រើ": "back to using",
    "ការបញ្ជាទិញ": "Orders",
    "មកទីនេះ ឬកែ": "here or edit",
    "សរសេរចម្លើយ": "Write your reply",
    "សុវត្ថិភាព": "Secure",
    "ទទួលភ្លាមៗ": "Instant",
    "ទិញជោគជ័យ!": "Purchase successful!",
    "ការពិពណ៌នា": "description",
    "មួយបន្ទាត់": "one line",
    "អាចដាក់ដក)": "negative allowed)",
    "មិនបានប្រើ": "not used",
    "ផ្ញើមិនបាន": "Could not send",
    "បានបោះបង់": "Cancelled",
    "បានផ្ញើទៅ": "Sent to",
    "ចង់ប្តូរ": "To change",
    "រកមិនឃើញ": "Not found",
    "អស់ស្តុក": "Out of stock",
    "ឬដាក់ដោយ": "or set by",
    "ក្នុងសារ": "in the message",
    "រក្សាទុក": "Saved",
    "ម៉ឺនុយមេ": "Main menu",
    "ធម្មតា។": "normal.",
    "សមតុល្យ": "Balance",
    "បញ្ជាក់": "Confirm",
    "ទិញបន្ត": "Buy more",
    "ឧទាហរណ៍": "Example",
    "យល់ព្រម": "Approve",
    "ផ្ញើរូប": "Send the picture",
    "រួចរាល់": "Done",
    "ផ្ញើបាន": "Sent to",
    "សូមផ្ញើ": "Please send",
    "បោះបង់)": "cancel)",
    "បានផ្ញើ": "Sent",
    "ចំណាយសរុប": "Total spent",
    "ភាសា:": "Language:",
    "ផលិតផល": "Products",
    "ចុចទិញ": "tap Buy",
    "ត្រឡប់": "Back",
    "បោះបង់": "Cancel",
    "ហាងបិទ": "Shop closed",
    "សូមចុច": "Please tap",
    "បដិសេធ": "Reject",
    "បានលុប": "Deleted",
    "បន្ថែម": "Added",
    "នៅជាប់": "next to",
    "គ្មាន)": "none)",
    "ធម្មតា": "normal",
    "មិនមាន": "No",
    "ណាមួយ": "any",
    "ឈ្មោះ": "Name",
    "ក្នុង": "in",
    "តម្លៃ": "Price",
    "ស្តុក": "Stock",
    "ចំនួន": "Amount",
    "ផ្ញើ៖": "Send:",
    "គ្មាន": "none",
    "បើឃើញ": "If you see",
    "គណនី": "Account",
    "ប្រើ": "use",
    "ផ្ញើ": "Send",
    "នាក់": "users",
    "ទិញ": "Buy",
    "មួយ": "one",
    "ហាង": "Shop",
    "បើក": "Open",
    "បិទ": "Closed",
    "លុប": "Delete",
    "នេះ": "this",
    "រៀន": "Learned",
    "ទេ": "No",
    "។": ".",
    "ឧ": "e.g.",
    "ឬ": "or",
}
EN_RE = re.compile("|".join(re.escape(k) for k in sorted(EN, key=len, reverse=True)))


def tr(text, lang):
    """Khmer -> English phrase swap (only when lang == 'en')."""
    if lang != "en" or not text:
        return text
    return EN_RE.sub(lambda m: EN[m.group(0)], text)


def lang_of(uid):
    if not isinstance(uid, int) or uid <= 0:
        return "km"
    l = _LANG.get(uid)
    if l:
        return l
    r = db("SELECT lang FROM users WHERE id=?", (uid,), one=True)
    if r and r["lang"] in LANGS:
        _LANG[uid] = r["lang"]
        return r["lang"]
    d = get("default_lang", "km")
    return d if d in LANGS else "km"


def lang_chosen(uid):
    r = db("SELECT lang FROM users WHERE id=?", (uid,), one=True)
    return bool(r and r["lang"] in LANGS)


def set_lang(uid, l):
    run("UPDATE users SET lang=? WHERE id=?", (l, uid))
    _LANG[uid] = l


def ctext(uid, key, default):
    """Admin-editable text in the customer's language (English twin: key + '_en'; else the built-in default)."""
    if lang_of(uid) == "en":
        return get(key + "_en", default)
    return get(key, default)


def _tr_btn(b):
    n = tr(b.text, "en")
    return b if n == b.text else b.model_copy(update={"text": n})


def tr_markup(mk):
    if isinstance(mk, InlineKeyboardMarkup):
        return mk.model_copy(update={"inline_keyboard": [[_tr_btn(b) for b in row] for row in mk.inline_keyboard]})
    if isinstance(mk, ReplyKeyboardMarkup):
        upd = {"keyboard": [[_tr_btn(b) for b in row] for row in mk.keyboard]}
        ph = getattr(mk, "input_field_placeholder", None)
        if ph:
            upd["input_field_placeholder"] = tr(ph, "en")
        return mk.model_copy(update=upd)
    return mk


def tr_method(method):
    """Translate an outgoing request when its recipient chose English."""
    cid = getattr(method, "chat_id", None)
    if not isinstance(cid, int) or cid <= 0 or lang_of(cid) != "en":
        return method
    upd = {}
    for f in ("text", "caption"):
        v = getattr(method, f, None)
        if isinstance(v, str) and (nv := tr(v, "en")) != v:
            upd[f] = nv
    mk = getattr(method, "reply_markup", None)
    if mk is not None and (nm := tr_markup(mk)) != mk:
        upd["reply_markup"] = nm
    return method.model_copy(update=upd) if upd else method


# ==============================================================================
# 5. TELEGRAM PREMIUM EMOJI
# ==============================================================================
# Emoji_Premium.json (next to bot.py) holds  key -> custom emoji id  and is re-read automatically whenever the
# file changes, so it can be edited while the bot is running.   Priority:  Emoji_Premium.json  <  /emoji overrides.
# Every normal emoji listed in PE_SLOTS is swapped automatically:
#   - message text / captions -> <tg-emoji>
#   - button labels           -> icon_custom_emoji_id
# Telegram (Bot API 9.4) only shows them when the bot OWNER (the account that created the bot in @BotFather) has an
# active Telegram Premium subscription, or the bot owns a Fragment username. Otherwise Telegram silently drops them.
# The bot detects that from Telegram's reply (pe_judge) and then keeps normal emoji, so buttons never lose their icon.
PE_FILE = BASE / "Emoji_Premium.json"
PE_MAX_ENTITIES = 95    # Telegram allows 100 entities per message - keep a safety margin
PE_RELOAD_EVERY = 2.0   # seconds between "did the JSON file change?" checks

# JSON key -> the normal emoji(s) it replaces. Re-wire freely (an emoji may appear only once).
# A JSON key that is itself an emoji (e.g. "🔒": "5368...") is used directly - no code change needed.
PE_SLOTS = {
    # customer side
    "user_account": ["🧑‍🚀", "👤"],
    "user_games": ["🛒"],
    "user_support": ["✈️"],
    "user_deposit": ["💲"],
    "user_orders": ["🏪"],
    "user_welcome": ["🛍", "👋"],
    "user_wallet": ["💰"],
    "amount": ["💵"],
    "package": ["📦"],
    "confirm": ["✅"],
    "cancel": ["❌"],
    "games_back": ["⬅️"],
    # admin side
    "admin_welcome": ["⚙️"],
    "admin_services": ["📂", "📁"],
    "admin_stats": ["📊"],
    "admin_broadcast": ["📢"],
    "admin_qr": ["💳"],
    "admin_history": ["🕒"],
    "admin_user_menu": ["👥"],
    "admin_support": ["💬"],
    "admin_sync": ["🔄"],
    "admin_premium": ["✨"],
}

PE: dict = {}        # normal emoji (without U+FE0F) -> custom emoji id
PE_SRC: dict = {}    # normal emoji -> JSON key it came from, or "custom" (/emoji override)
PE_JSON: dict = {}   # last good content of Emoji_Premium.json
PE_RE = None
PE_ON = True
PE_OK = None            # did Telegram really keep our custom emoji? None = not known yet
PE_REPROBE_EVERY = 600  # seconds between re-checks while Telegram is ignoring them (owner may buy Premium later)
_PE_PROBE_AT = 0.0
_PE_MTIME = None
_PE_CHECKED = 0.0


def norm(e):
    return e.replace("\ufe0f", "")


def pe_id(v):
    v = str(v).strip()
    return v if re.fullmatch(r"[0-9]{5,25}", v) else None


def pe_read():
    """Emoji_Premium.json -> {key: id}. Returns None when the file is broken (caller keeps the previous data)."""
    try:
        raw = json.loads(PE_FILE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:           # e.g. an editor saving via delete+rename: keep what we have
        return None if PE_JSON else {}
    except (OSError, ValueError) as e:
        logging.warning("%s is not valid JSON (%s) - keeping the previous emoji", PE_FILE.name, e)
        return None
    if not isinstance(raw, dict):
        logging.warning("%s must be a JSON object {\"key\": \"emoji_id\"} - keeping the previous emoji", PE_FILE.name)
        return None
    out = {}
    for k, v in raw.items():
        k = str(k).strip()
        if not k or k.startswith("_"):      # "_comment": "..." entries are ignored
            continue
        if pe_id(v):
            out[k] = pe_id(v)
        else:
            logging.warning("%s: '%s' has an invalid emoji id %r - skipped", PE_FILE.name, k, v)
    return out


def pe_load():
    """(Re)build the emoji table: Emoji_Premium.json first, then /emoji overrides from the DB."""
    global PE, PE_SRC, PE_JSON, PE_RE, PE_ON, _PE_MTIME
    try:
        _PE_MTIME = PE_FILE.stat().st_mtime
    except OSError:
        _PE_MTIME = None
    data = pe_read()
    if data is not None:
        PE_JSON = data
    pe, src = {}, {}
    for key, i in PE_JSON.items():
        for g in PE_SLOTS.get(key) or ([key] if not key.isascii() else []):
            pe[norm(g)], src[norm(g)] = i, key
    for x in db("SELECT k,v FROM settings WHERE k LIKE 'pe:%'"):
        if pe_id(x["v"]):
            pe[x["k"][3:]], src[x["k"][3:]] = pe_id(x["v"]), "custom"
    PE, PE_SRC = pe, src
    keys = sorted(pe, key=len, reverse=True)
    PE_RE = re.compile("(" + "|".join(re.escape(k) for k in keys) + ")\ufe0f?") if keys else None
    PE_ON = get("pe_on", "1") == "1"


def pe_refresh():
    """Cheap hot-reload: reload when Emoji_Premium.json changed (checked at most every PE_RELOAD_EVERY s)."""
    global _PE_CHECKED
    now = time.monotonic()
    if now - _PE_CHECKED < PE_RELOAD_EVERY:
        return
    _PE_CHECKED = now
    try:
        mt = PE_FILE.stat().st_mtime
    except OSError:
        mt = None
    if mt != _PE_MTIME:
        pe_load()
        logging.info("%s reloaded - %d emoji active", PE_FILE.name, len(PE))


def pe_save(pairs):
    """Store /emoji overrides (normal emoji -> custom emoji id) and rebuild."""
    for ch, i in pairs:
        if pe_id(i) and ch.strip():
            put("pe:" + norm(ch.strip()), pe_id(i))
    pe_load()


def pe_set_on(on):
    global PE_ON, PE_OK, _PE_PROBE_AT
    put("pe_on", "1" if on else "0")
    PE_ON, PE_OK, _PE_PROBE_AT = bool(on), None, 0.0


def pe_status():
    if not PE_ON:
        return "OFF"
    return {None: "ON · checking…", True: "ON ✅ working",
            False: "ON ⚠️ Telegram ignores it (bot owner needs Premium)"}[PE_OK]


def pe_state_msg():
    if PE_ON:
        return (f"✅ Premium Emoji: <b>{pe_status()}</b>\n"
                "ចង់ប្តូរ icon ណាមួយ → ផ្ញើសារដែលមាន premium emoji មកទីនេះ ឬកែ <code>Emoji_Premium.json</code>។")
    return "Premium Emoji: <b>OFF</b> — ប្រើ emoji ធម្មតា។"


def pe_report():
    """(slots with no id in the JSON, JSON keys that no emoji uses)."""
    missing = [k for k in PE_SLOTS if k not in PE_JSON]
    unused = [k for k in PE_JSON if k not in PE_SLOTS and k.isascii()]
    return missing, unused


def pe_startup_log():
    miss, unused = pe_report()
    if not PE_FILE.exists():
        logging.warning("%s not found next to bot.py - premium emoji disabled until you add it", PE_FILE.name)
    logging.info("Premium emoji: %s - %d emoji loaded", "ON" if PE_ON else "OFF", len(PE))
    if miss:
        logging.info("No id in %s for: %s", PE_FILE.name, ", ".join(miss))
    if unused:
        logging.info("Keys in %s not used by this bot: %s", PE_FILE.name, ", ".join(unused))


_TAG_RE = re.compile(r"(<[^>]*>)")
_TAG_NAME = re.compile(r"<(/?)\s*([a-zA-Z][\w-]*)")


def pe_text(t):
    """Wrap known emoji in <tg-emoji>. HTML aware: never touches <code>/<pre>/existing <tg-emoji>, stays under
    Telegram's entity limit, and leaves tag attributes alone."""
    if not PE_RE or not t:
        return t
    budget = PE_MAX_ENTITIES - len(re.findall(r"<[a-zA-Z]", t))
    if budget <= 0:
        return t

    def sub(m):
        nonlocal budget
        if budget <= 0:
            return m.group(0)
        budget -= 1
        return f'<tg-emoji emoji-id="{PE[m.group(1)]}">{m.group(0)}</tg-emoji>'

    out, skip = [], 0
    for n, part in enumerate(_TAG_RE.split(t)):
        if n % 2:                                           # an HTML tag
            m = _TAG_NAME.match(part)
            if m and m.group(2).lower() in ("code", "pre", "tg-emoji"):
                skip = max(0, skip - 1) if m.group(1) else skip + 1
            out.append(part)
        else:
            out.append(part if skip else PE_RE.sub(sub, part))
    return "".join(out)


def pe_btn(b):
    """'🛒 Name' -> text 'Name' + icon_custom_emoji_id (the real Telegram button icon)."""
    if getattr(b, "icon_custom_emoji_id", None):
        return b
    m = PE_RE.match(b.text or "")
    rest = b.text[m.end():].strip() if m else ""
    if not rest:
        return b
    return b.model_copy(update={"text": rest, "icon_custom_emoji_id": PE[m.group(1)]})


def pe_markup(mk):
    if isinstance(mk, InlineKeyboardMarkup):
        return mk.model_copy(update={"inline_keyboard": [[pe_btn(b) for b in row] for row in mk.inline_keyboard]})
    if isinstance(mk, ReplyKeyboardMarkup):
        return mk.model_copy(update={"keyboard": [[pe_btn(b) for b in row] for row in mk.keyboard]})
    return mk


def pe_judge(res, injected):
    """Telegram silently drops custom emoji for bots that may not use them. The reply tells us: if we sent
    <tg-emoji> and the returned Message has no custom_emoji entity, they were dropped."""
    global PE_OK, _PE_PROBE_AT
    if not injected or not hasattr(res, "entities"):
        return
    # Bot API permits custom emoji only in private, group, and supergroup messages. A
    # channel notification must not make the bot think its owner lacks Premium.
    chat_type = getattr(getattr(res, "chat", None), "type", None)
    if chat_type not in {"private", "group", "supergroup"}:
        return
    ents = list(getattr(res, "entities", None) or []) + list(getattr(res, "caption_entities", None) or [])
    ok = any(getattr(e, "type", None) == "custom_emoji" for e in ents)
    if not ok and PE_OK is not False:
        _PE_PROBE_AT = time.monotonic() + PE_REPROBE_EVERY
    if ok != PE_OK:
        PE_OK = ok
        if ok:
            logging.info("Premium emoji: Telegram accepts them - active")
        else:
            logging.warning("Premium emoji: Telegram IGNORED the custom emoji, so the bot keeps normal emoji. The bot "
                            "OWNER (account that created it in @BotFather) needs an active Telegram Premium subscription "
                            "(or the bot needs a Fragment username). Re-checking every %d s.", PE_REPROBE_EVERY)


class PremiumEmoji(BaseRequestMiddleware):
    """Translates (English customers), swaps normal emoji for premium ones, and falls back to plain emoji."""

    async def __call__(self, make_request, bot, method):
        global _PE_PROBE_AT
        try:
            method = tr_method(method)
        except Exception:
            logging.exception("translation failed - sending the original text")
        orig = method
        injected = 0
        try:
            pe_refresh()
            chat_id = getattr(method, "chat_id", None)
            try:
                channel_ids = {str(c["id"]) for c in get_channels()}
            except Exception:
                channel_ids = set()
            # Channel posts cannot use custom emoji. Keep their original emoji and
            # avoid spending a failing API request on a transformation Telegram drops.
            channel_target = chat_id is not None and str(chat_id) in channel_ids
            if PE_ON and PE_RE and not channel_target:
                now = time.monotonic()
                probe = PE_OK is False and now >= _PE_PROBE_AT      # text-only re-check: harmless if ignored
                if probe:
                    _PE_PROBE_AT = now + PE_REPROBE_EVERY
                upd = {}
                if (PE_OK is not False or probe) and hasattr(method, "parse_mode"):
                    pm = method.parse_mode
                    if not (pm is None or (isinstance(pm, str) and pm.upper() != "HTML")):
                        for f in ("text", "caption"):
                            v = getattr(method, f, None)
                            if isinstance(v, str) and (nv := pe_text(v)) != v:
                                upd[f] = nv
                                injected += nv.count("<tg-emoji") - v.count("<tg-emoji")
                mk = getattr(method, "reply_markup", None)
                if PE_OK is not False and mk is not None and (nm := pe_markup(mk)) != mk:   # icons only when shown
                    upd["reply_markup"] = nm
                if upd:
                    method = method.model_copy(update=upd)
        except Exception:
            logging.exception("premium emoji swap failed - sending normal emoji")
            method, injected = orig, 0
        try:
            res = await make_request(bot, method)
        except TelegramBadRequest as e:
            if method is orig or "not modified" in str(e).lower():
                raise
            logging.warning("Telegram rejected premium emoji (%s) - resent with normal emoji. Check: bot owner has "
                            "Telegram Premium / bot has a Fragment username, or send /emoji off", e)
            return await make_request(bot, orig)
        pe_judge(res, injected)
        return res


async def pe_probe(bot):
    """At startup: send an admin one silent premium emoji, let pe_judge read Telegram's reply, delete it again."""
    g = "✨" if "✨" in PE else next(iter(PE), "")
    if not (PE_ON and PE_RE and g):
        return
    for adm in sorted(ADMINS):
        try:
            msg = await bot.send_message(adm, g, disable_notification=True)
        except Exception as e:
            logging.info("premium emoji probe to %s skipped: %s", adm, e)
            continue
        try:
            await bot.delete_message(adm, msg.message_id)
        except Exception:
            pass
        return


# ==============================================================================
# 6. SETTINGS, CHANNELS & NOTIFICATIONS
# ==============================================================================
BOT = None  # the running Bot (set in main) - lets background tasks send notifications
_BG: set = set()


def bg(coro):
    """Run a notification in the background so it never slows down (or breaks) the customer's action."""
    t = asyncio.ensure_future(coro)
    _BG.add(t)
    t.add_done_callback(_BG.discard)


def _json_list(key):
    try:
        v = json.loads(get(key, "[]"))
    except ValueError:
        v = []
    return v if isinstance(v, list) else []


def get_channels():
    return [c for c in _json_list("channels") if isinstance(c, dict) and isinstance(c.get("id"), int)]


def set_channels(v):
    put("channels", json.dumps(v, ensure_ascii=False))


def db_admins():
    return {x for x in _json_list("admins") if isinstance(x, int)}


def set_db_admins(ids):
    put("admins", json.dumps(sorted(ids)))


def contact_url():
    u = get("contact_admin", "").strip()
    if not u:
        return ""
    return u if u.startswith(("http://", "https://", "tg://")) else "https://t.me/" + u.lstrip("@")


def who_parts(uid, name, username):
    link = f'<a href="tg://user?id={uid}">{esc(name or uid)}</a>'
    return f"{link} · {'@' + esc(username) if username else '(no username)'} (<code>{uid}</code>)"


def who(u):
    return who_parts(u.id, u.full_name, u.username)


def who_id(uid):
    r = db("SELECT name,username FROM users WHERE id=?", (uid,), one=True)
    return who_parts(uid, r["name"] if r else None, r["username"] if r else None)


def default_welcome():
    return card(f"🛍 សូមស្វាគមន៍មកកាន់ {esc(SHOP)}!", "ហាងលក់គណនី និងផលិតផលឌីជីថល",
                "⚡ ទទួលបានភ្លាមៗ · 🔒 សុវត្ថិភាព", "", "ចុចប៊ូតុងខាងក្រោមដើម្បីចាប់ផ្តើម 👇")


# ---- alert events: which alert goes where (per channel and for the admins' DMs) -------------------------------
# key: (label, on by default for channels, on by default for admin DMs)
EVENTS = {
    "order": ("New orders", True, True),
    "delivered": ("Orders delivered", True, False),
    "received": ("Customer confirmed received", True, True),
    "problem": ("Customer reported a problem", True, True),
    "deposit_new": ("New deposit requests", True, True),
    "deposit_ok": ("Deposits approved", True, False),
    "deposit_no": ("Deposits rejected", True, False),
    "stock": ("Out of stock", True, True),
    "balance": ("Balance adjusted by an admin", False, False),
    "user": ("New customers", False, False),
    "support": ("Support messages (text)", False, True),
}
ALWAYS_ADMIN = {"deposit_new", "support"}   # admins must always get these in DM (they need the Approve / Reply buttons)


def ch_events(c):
    v = c.get("ev")
    return set(v) & set(EVENTS) if isinstance(v, list) else {k for k, e in EVENTS.items() if e[1]}


def admin_events():
    if get("ev_admin", "") == "":
        return {k for k, e in EVENTS.items() if e[2]}
    return (set(_json_list("ev_admin")) & set(EVENTS)) | ALWAYS_ADMIN


def set_events(target, evs):
    """target: 'adm' (admins' DMs) or a channel id."""
    evs = sorted(set(evs) & set(EVENTS))
    if target == "adm":
        put("ev_admin", json.dumps(evs))
    else:
        set_channels([{**c, "ev": evs} if c["id"] == target else c for c in get_channels()])


def events_of(target):
    if target == "adm":
        return admin_events()
    return next((ch_events(c) for c in get_channels() if c["id"] == target), set())


async def notify(event, text, photo=None, admins=True, markup=None):
    """Post an alert to every channel that listens to `event` (and to the admins' DMs). A dead channel never breaks
    anything."""
    if BOT is None or event not in EVENTS:
        return
    targets = [(c["id"], None) for c in get_channels() if event in ch_events(c)]
    if admins and (event in ALWAYS_ADMIN or event in admin_events()):
        targets += [(a, markup) for a in ADMINS if a not in [t for t, _ in targets]]
    for t, mk in targets:
        try:
            if photo:
                await BOT.send_photo(t, photo, caption=text, reply_markup=mk)
            else:
                await BOT.send_message(t, text, reply_markup=mk)
        except Exception as e:
            logging.warning("notify %s failed: %s", t, e)
        await asyncio.sleep(0.03)


ST_ICON = {"pending": "⏳", "delivered": "📦", "received": "✅", "problem": "⚠️"}
ST_LABEL = {"pending": "⏳ រង់ចាំដឹកជូន", "delivered": "📦 បានដឹកជូន", "received": "✅ បានទទួល", "problem": "⚠️ មានបញ្ហា"}


def o_status(o):
    return o["status"] or "delivered"


async def notify_order(oid, pid):
    try:
        o = db("SELECT * FROM orders WHERE id=?", (oid,), one=True)
        if not o:
            return
        qty = int(o["qty"] or 1)
        tgt = f"\n🎮 Roblox: <b>{esc(o['target'])}</b> · ID <code>{esc(o['target_id'])}</code>" if o["target"] else ""
        manual = o_status(o) == "pending"
        mk = kb([([("✅ Delivered", f"od:{oid}", "success")] if manual else [])
                 + [("⚙️ Status", f"a:ost:{oid}"), ("💬 Chat", f"sr:{o['user_id']}")]])
        await notify("order", card(f"🛒 New order #{oid}" + (" · ⏳ to deliver" if manual else ""),
                                   f"🆔 Order ID: <code>{order_ref(oid)}</code>",
                                   f"📦 {esc(o['product'])} × <b>{qty}</b>",
                                   f"💵 Total: {usd(o['price'])}", f"👤 {who_id(o['user_id'])}") + tgt, markup=mk)
        if pid and not manual and stock_n(pid) == 0:
            await notify("stock", card("⚠️ Out of stock", f"📦 {esc(o['product'])}"))
    except Exception:
        logging.exception("order notification failed")


def order_ref(oid):
    """Stable, easy-to-copy public reference for an internal order row ID."""
    return f"CS-{int(oid):06d}"


def order_line(o):
    """Customer-facing summary of an order (without the delivered content)."""
    qty = int(o["qty"] or 1)
    t = (f"📦 <b>#{o['id']} · {esc(o['product'])}</b>"
         f"\n🆔 Order ID: <code>{order_ref(o['id'])}</code>"
         f"\n🔢 Quantity: <b>{qty}</b>"
         f"\n💵 Total: {usd(o['price'])} · {ST_LABEL[o_status(o)]}")
    if o["target"]:
        t += f"\n🎮 {esc(o['target'])}"
    return t


async def deliver_order(bot, oid):
    """Admin marks a manual order as delivered without requiring customer confirmation."""
    with closing(_conn()) as c, c:
        n = c.execute("UPDATE orders SET status='delivered', upd=datetime('now') WHERE id=? AND status='pending'",
                      (oid,)).rowcount
    if not n:
        return None
    o = db("SELECT * FROM orders WHERE id=?", (oid,), one=True)
    try:
        await bot.send_message(o["user_id"],
                               card(f"🧾 Order #{oid}",
                                    f"🆔 Order ID: <code>{order_ref(oid)}</code>",
                                    f"📦 {esc(o['product'])}",
                                    f"🔢 Quantity: <b>{int(o['qty'] or 1)}</b>",
                                    f"🧾 Total: <b>{usd(o['price'])}</b>",
                                    ST_LABEL["delivered"]),
                               reply_markup=kb([[("💬 Chat Admin", "live")]]))
    except Exception as e:
        logging.warning("cannot tell customer %s about order %s: %s", o["user_id"], oid, e)
    bg(notify("delivered", card(f"📦 Order #{oid} delivered",
                                      f"🆔 Order ID: <code>{order_ref(oid)}</code>",
                                      f"📦 {esc(o['product'])} × {int(o['qty'] or 1)}",
                                      f"👤 {who_id(o['user_id'])}"), admins=False))
    return o


async def roblox_lookup(name):
    """Roblox username -> {'id','name','display','avatar'} | None when no such user. Raises on network problems."""
    name = (name or "").strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", name):
        return None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.post("https://users.roblox.com/v1/usernames/users",
                          json={"usernames": [name], "excludeBannedUsers": True}) as r:
            if r.status != 200:
                raise RuntimeError(f"Roblox users API answered {r.status}")
            data = await r.json()
        users = data.get("data") or []
        if not users:
            return None
        u = users[0]
        avatar = None
        try:
            async with s.get("https://thumbnails.roblox.com/v1/users/avatar-headshot",
                             params={"userIds": u["id"], "size": "150x150", "format": "Png", "isCircular": "false"}) as r:
                if r.status == 200:
                    avatar = ((await r.json()).get("data") or [{}])[0].get("imageUrl")
        except Exception:
            avatar = None
    return {"id": u["id"], "name": u.get("name") or name, "display": u.get("displayName") or u.get("name") or name,
            "avatar": avatar}


async def resolve_deposit(bot, did, ok):
    """Approve / reject a pending deposit, tell the customer and the channels. None = already processed."""
    d = deposit_set(did, "ok" if ok else "no")
    if not d:
        return None
    msg = (f"✅ ការបញ្ចូលទឹកប្រាក់ {usd(d['amount'])} ត្រូវបានយល់ព្រម" if ok
           else "❌ ការបញ្ចូលទឹកប្រាក់ត្រូវបានបដិសេធ")
    try:
        await bot.send_message(d["user_id"], msg)
    except Exception:
        pass
    bg(notify("deposit_ok" if ok else "deposit_no",
              card(f"{'✅ Deposit approved' if ok else '❌ Deposit rejected'} #{did}", f"💵 {usd(d['amount'])}",
                   f"👤 {who_id(d['user_id'])}"), admins=False))
    return d


# ==============================================================================
# 7. HANDLERS: USER
# ==============================================================================
user_router = Router()


@user_router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await reset(m, state)
    if not lang_chosen(m.from_user.id):
        return await ask_lang(m)
    await m.answer(ctext(m.from_user.id, "welcome", default_welcome()), reply_markup=main_kb(m.from_user.id))


async def ask_lang(m: Message):
    await m.answer(LANG_PROMPT, reply_markup=kb([[(LANGS["km"], "lg:km"), (LANGS["en"], "lg:en")]]))


@user_router.message(Command("language"))
async def lang_cmd(m: Message, state: FSMContext):
    await reset(m, state)
    await ask_lang(m)


@user_router.message(T(B_LANG))
async def lang_btn(m: Message, state: FSMContext):
    await reset(m, state)
    await ask_lang(m)


@user_router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await reset(m, state)
    await m.answer("បានបោះបង់", reply_markup=main_kb(m.from_user.id))


@user_router.message(T(B_ACC))
async def acc(m: Message, state: FSMContext):
    await reset(m, state)
    uid = m.from_user.id
    u = db("SELECT * FROM users WHERE id=?", (uid,), one=True)
    o = db("SELECT COUNT(*) c, COALESCE(SUM(price),0) s FROM orders WHERE user_id=?", (uid,))[0]
    uname = f"@{esc(m.from_user.username)}" if m.from_user.username else "—"
    await m.answer(card("👤 គណនីរបស់ខ្ញុំ", f"🆔 ID: <code>{u['id']}</code>", f"🏷 ឈ្មោះ: {esc(u['name'])}",
                        f"🔗 Username: {uname}", "", f"💰 សមតុល្យ: <b>{usd(u['balance'])}</b>",
                        f"🛍 ការបញ្ជាទិញ: <b>{o['c']}</b>", f"💵 ចំណាយសរុប: <b>{usd(o['s'])}</b>",
                        f"🌐 ភាសា: {LANGS.get(lang_of(uid), '')}"))


@user_router.message(T(B_PROD))
async def prod(m: Message, state: FSMContext):
    await reset(m, state)
    if get("shop_open", "1") != "1":
        return await m.answer("🔒 ហាងបិទបណ្តោះអាសន្ន")
    await m.answer(card("🛒 ផលិតផល", "ជ្រើសរើសប្រភេទខាងក្រោម 👇"), reply_markup=cats_kb())


@user_router.message(T(B_ORD))
async def orders(m: Message, state: FSMContext):
    await reset(m, state)
    rows = db("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10", (m.from_user.id,))
    if not rows:
        return await m.answer("មិនទាន់មានការបញ្ជាទិញ")
    chunks, cur = [], card("🏪 ការបញ្ជាទិញចុងក្រោយ", "")
    for o in rows:
        part = (f"\n{order_line(o)} · 🕒 {esc((o['created'] or '')[:16])}"
                + (f"\n<code>{esc(o['content'])}</code>" if o["content"] else "") + "\n")
        if len(cur) + len(part) > 3800:
            chunks.append(cur)
            cur = ""
        cur += part
    chunks.append(cur)
    todo = [o for o in rows if o_status(o) in ("pending", "delivered", "problem")][:5]
    btns = [[("💬 #" + str(o["id"]), f"oc:{o['id']}")] for o in todo]
    for i, c in enumerate(chunks):
        await m.answer(c, reply_markup=kb(btns) if btns and i == len(chunks) - 1 else None)


@user_router.message(T(B_HELP))
async def help_(m: Message, state: FSMContext):
    await reset(m, state)
    await m.answer(ctext(m.from_user.id, "help_text", card("📖 របៀបប្រើប្រាស់", "1️⃣ 💲 បញ្ចូលទឹកប្រាក់", "2️⃣ 🛒 ជ្រើសរើសផលិតផល", "3️⃣ ចុចទិញ → ទទួលភ្លាមៗ ⚡")))


@user_router.message(T(B_SUP))
async def sup(m: Message, state: FSMContext):
    await reset(m, state)
    rows = [[("💬 Live Chat", "live")]]
    if contact_url():
        rows.append([("Contact Admin", contact_url())])
    rows.append([("🏠 ម៉ឺនុយមេ", "home")])
    await m.answer(card("✈️ Support", "", "💬 ជជែកជាមួយ Admin តាម <b>Live Chat</b> — អត្ថបទ រូបភាព និងសារសំឡេង។",
                        "Order ទៅដល់ Admin ដោយស្វ័យប្រវត្តិ។"), reply_markup=kb(rows))


# ==============================================================================
# 8. HANDLERS: SHOP
# ==============================================================================
shop_router = Router()


@shop_router.callback_query(F.data.startswith("lg:"))
async def lang_pick(cq: CallbackQuery):
    l = cq.data[3:]
    if l not in LANGS:
        return await ack(cq)
    touch(cq.from_user)
    set_lang(cq.from_user.id, l)
    try:
        await cq.message.delete()
    except Exception:
        pass
    await cq.bot.send_message(cq.from_user.id, ctext(cq.from_user.id, "welcome", default_welcome()),
                              reply_markup=main_kb(cq.from_user.id))
    await ack(cq, "✅ " + LANGS[l])


@shop_router.callback_query(F.data == "live")
async def live_chat(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    touch(cq.from_user)
    SUPPORT.add(cq.from_user.id)
    await show(cq, card("✈️ Support", "សរសេរសាររបស់អ្នកនៅទីនេះ", "Admin នឹងឆ្លើយតបឆាប់ៗ 💬", "",
                        "ចុចម៉ឺនុយណាមួយដើម្បីបញ្ចប់។"))


@shop_router.callback_query(F.data == "home")
async def home(cq: CallbackQuery):
    SUPPORT.discard(cq.from_user.id)
    await show(cq, ctext(cq.from_user.id, "welcome", default_welcome()))


@shop_router.callback_query(F.data == "noop")
async def noop(cq: CallbackQuery):
    await ack(cq)


@shop_router.callback_query(F.data == "cats")
async def cats(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cq, card("🛒 ផលិតផល", "ជ្រើសរើសប្រភេទខាងក្រោម 👇"), cats_kb())


@shop_router.callback_query(F.data.startswith("c:"))
async def cat(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    c = db("SELECT * FROM categories WHERE id=?", (int(cq.data[2:]),), one=True)
    if not c:
        return await ack(cq, "រកមិនឃើញ")
    ps = db("SELECT * FROM products WHERE cat_id=? AND active=1 ORDER BY id", (c["id"],))
    rows = [[(f"{'' if (p['manual'] or stock_n(p['id'])) else '❌ '}{p['name']} · {usd(p['price'])}", f"p:{p['id']}")] for p in ps] + [[("⬅️ ត្រឡប់", "cats")]]
    body = [f"📌 {esc(c['note'])}"] if c["note"] else []
    txt = card(f"{esc(c['icon'])} {esc(c['name'])}", *(body or ["ជ្រើសរើសផលិតផល 👇"]))
    if not ps:
        txt += "\n\n(មិនទាន់មានផលិតផល)"
    await show(cq, txt, kb(rows), c["banner"])


@shop_router.callback_query(F.data.startswith("p:"))
async def product(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    p = db("SELECT * FROM products WHERE id=?", (int(cq.data[2:]),), one=True)
    if not p:
        return await ack(cq, "រកមិនឃើញ")
    c = db("SELECT * FROM categories WHERE id=?", (p["cat_id"],), one=True)
    if not c:
        return await ack(cq, "រកមិនឃើញ")
    n = stock_n(p["id"])
    lines = [f"💵 តម្លៃ: <b>{usd(p['price'])}</b>"]
    if p["manual"]:
        lines.append("🚚 ដឹកជូនដោយ Admin")
    else:
        lines.append(f"📊 ស្តុក: <b>{n}</b>" if n else "📊 ស្តុក: ❌ អស់ស្តុក")
    if p["check_mode"]:
        lines.append("🔎 ត្រូវការ Roblox Username")
    txt = card(f"📦 {esc(p['name'])}", *lines)
    if p["descr"]:
        txt += f"\n\n{esc(p['descr'])}"
    if c["note"]:
        txt += f"\n\n📌 {esc(c['note'])}"
    rows = ([[("🛒 ទិញ", f"buy:{p['id']}", "success")]] if (p["manual"] or n) else []) + [[("⬅️ ត្រឡប់", f"c:{p['cat_id']}")]]
    photo = c["banner"] if c["pic_mode"] != "each" else (p["banner"] or c["banner"])
    await show(cq, txt, kb(rows), photo)


@shop_router.callback_query(F.data.startswith("buy:"))
async def buy_ask(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    p = db("SELECT * FROM products WHERE id=?", (int(cq.data[4:]),), one=True)
    if not p:
        return await ack(cq, "រកមិនឃើញ")
    if not p["active"] or (not p["manual"] and stock_n(p["id"]) < 1):
        return await ack(cq, "❌ អស់ស្តុក", show_alert=True)
    await state.set_state(Buy.quantity)
    await state.update_data(pid=p["id"])
    stock_note = "ស្តុកមិនកំណត់" if p["manual"] else f"មានស្តុក {stock_n(p['id'])}"
    await show(cq, card("🛒 ចំនួនផលិតផល",
                        f"📦 {esc(p['name'])}",
                        f"💵 តម្លៃមួយ: <b>{usd(p['price'])}</b>",
                        f"📊 {stock_note}",
                        "",
                        "សូមផ្ញើចំនួនដែលចង់ទិញ (1–999)"),
               kb([[("❌ បោះបង់", f"p:{p['id']}", "danger")]]))


@shop_router.message(Buy.quantity)
async def buy_quantity(m: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("pid")
    p = db("SELECT * FROM products WHERE id=?", (pid,), one=True) if pid else None
    if not p or not p["active"]:
        await state.clear()
        return await m.answer("រកមិនឃើញផលិតផល ឬផលិតផលនេះត្រូវបានបិទ")
    try:
        quantity = int((m.text or "").strip())
    except (TypeError, ValueError):
        return await m.answer("សូមផ្ញើចំនួនជាលេខ ពី 1 ដល់ 999")
    if quantity < 1 or quantity > 999:
        return await m.answer("ចំនួនអាចជ្រើសពី 1 ដល់ 999")
    if not p["manual"]:
        available = stock_n(pid)
        if quantity > available:
            return await m.answer(f"ស្តុកមានតែ {available} ប៉ុណ្ណោះ — សូមបញ្ចូលចំនួនតិចជាងនេះ")
    u = db("SELECT balance FROM users WHERE id=?", (m.from_user.id,), one=True)
    balance = float(u["balance"]) if u else 0
    total = round(float(p["price"]) * quantity, 2)
    if balance < total:
        return await m.answer(f"❌ សមតុល្យមិនគ្រប់ទេ។ តម្លៃសរុប {usd(total)} · សមតុល្យ {usd(balance)}")
    await state.update_data(pid=pid, qty=quantity)
    if p["check_mode"]:
        await state.set_state(Buy.user)
        return await m.answer(card("🎮 Roblox Username",
                                   f"📦 {esc(p['name'])} × <b>{quantity}</b>",
                                   f"💵 តម្លៃមួយ: {usd(p['price'])}",
                                   f"🧾 តម្លៃសរុប: <b>{usd(total)}</b>",
                                   "",
                                   "សូមបញ្ចូល Roblox Username របស់អ្នក",
                                   "ឧ. <code>username123</code>"),
                              reply_markup=kb([[("❌ បោះបង់", f"p:{pid}", "danger")]]))
    await state.set_state(None)
    await m.answer(card("🧾 បញ្ជាក់ការទិញ",
                        f"📦 {esc(p['name'])} × <b>{quantity}</b>",
                        f"💵 តម្លៃមួយ: {usd(p['price'])}",
                        f"🧾 តម្លៃសរុប: <b>{usd(total)}</b>",
                        f"💰 សមតុល្យ: {usd(balance)}"),
                   reply_markup=kb([[("✅ បញ្ជាក់", f"buyok:{pid}:{quantity}", "success"),
                                     ("❌ បោះបង់", f"p:{pid}", "danger")]]))


@shop_router.callback_query(F.data.startswith("buyuser:"))
async def buy_user_again(cq: CallbackQuery, state: FSMContext):
    _, raw_pid, raw_qty = cq.data.split(":", 2)
    pid, quantity = int(raw_pid), int(raw_qty)
    p = db("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not p or not p["check_mode"] or quantity < 1 or quantity > 999:
        return await ack(cq, "រកមិនឃើញផលិតផល")
    await state.clear()
    await state.set_state(Buy.user)
    await state.update_data(pid=pid, qty=quantity)
    total = round(float(p["price"]) * quantity, 2)
    await show(cq, card("🎮 Roblox Username",
                        f"📦 {esc(p['name'])} × <b>{quantity}</b>",
                        f"🧾 តម្លៃសរុប: <b>{usd(total)}</b>",
                        "",
                        "សូមបញ្ចូល Roblox Username របស់អ្នក",
                        "ឧ. <code>username123</code>"),
               kb([[("❌ បោះបង់", f"p:{pid}", "danger")]]))


@shop_router.message(Buy.user)
async def buy_user(m: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("pid")
    quantity = int(data.get("qty") or 1)
    p = db("SELECT * FROM products WHERE id=?", (pid,), one=True) if pid else None
    if not p or not p["check_mode"]:
        await state.clear()
        return await m.answer("រកមិនឃើញផលិតផល")
    try:
        info = await roblox_lookup(m.text or "")
    except Exception as e:
        logging.warning("roblox lookup failed: %s", e)
        return await m.answer("⚠️ មិនអាចពិនិត្យបាន សូមព្យាយាមម្តងទៀត")
    if not info:
        return await m.answer("❌ រកមិនឃើញ Username នេះ — សូមពិនិត្យអក្ខរាវិរុទ្ធ ហើយផ្ញើម្តងទៀត")
    await state.set_state(None)
    await state.update_data(pid=pid, qty=quantity,
                            target=f"{info['display']} (@{info['name']})",
                            target_id=str(info["id"]))
    u = db("SELECT balance FROM users WHERE id=?", (m.from_user.id,), one=True)
    balance = float(u["balance"]) if u else 0
    total = round(float(p["price"]) * quantity, 2)
    cap = card("✅ រកឃើញគណនី Roblox",
               f"👤 <b>{esc(info['display'])}</b> (@{esc(info['name'])})",
               f"🆔 ID: <code>{info['id']}</code>",
               "",
               f"📦 {esc(p['name'])} × <b>{quantity}</b>",
               f"💵 តម្លៃមួយ: {usd(p['price'])}",
               f"🧾 តម្លៃសរុប: <b>{usd(total)}</b>",
               f"💰 សមតុល្យ: {usd(balance)}")
    mk = kb([[("✅ បញ្ជាក់ & ទិញ", f"buyc:{pid}:{quantity}", "success")],
             [("✏️ ប្តូរ Username", f"buyuser:{pid}:{quantity}"),
              ("❌ បោះបង់", f"p:{pid}", "danger")]])
    if info["avatar"]:
        try:
            return await m.answer_photo(info["avatar"], caption=cap, reply_markup=mk)
        except Exception as e:
            logging.warning("roblox avatar not sent: %s", e)
    await m.answer(cap, reply_markup=mk)


async def finish_buy(cq: CallbackQuery, state: FSMContext, pid, quantity=1, target=None, target_id=None):
    if get("shop_open", "1") != "1":
        return await ack(cq, "🔒 ហាងបិទ", show_alert=True)
    touch(cq.from_user)
    st, content, oid = buy(cq.from_user.id, pid, quantity, target, target_id)
    if st == "nomoney":
        return await ack(cq, "❌ សមតុល្យមិនគ្រប់គ្រាន់ — សូមបញ្ចូលទឹកប្រាក់", show_alert=True)
    if st == "nostock":
        return await ack(cq, "❌ ស្តុកមិនគ្រប់ចំនួន", show_alert=True)
    if st == "badquantity":
        return await ack(cq, "❌ ចំនួនមិនត្រឹមត្រូវ", show_alert=True)
    await state.clear()
    tgt = [f"🎮 {esc(target)}"] if target else []
    order = db("SELECT product,price,qty,status FROM orders WHERE id=?", (oid,), one=True)
    quantity_line = f"🔢 ចំនួន: <b>{int(order['qty'] or 1)}</b>"
    total_line = f"🧾 តម្លៃសរុប: <b>{usd(order['price'])}</b>"
    if not content and order["status"] == "pending":
        await show(cq, card(f"⏳ ការបញ្ជាទិញ #{oid}",
                            f"🆔 Order ID: <code>{order_ref(oid)}</code>",
                            f"📦 {esc(order['product'])}",
                            quantity_line, total_line, *tgt, "",
                            "Admin នឹងបញ្ជូនជូនឆាប់ៗ",
                            "អ្នកនឹងទទួលបានសារជូនដំណឹងនៅពេលរួចរាល់ 🔔"),
                   kb([[("💬 Chat", f"oc:{oid}")], [("🛒 ទិញបន្ត", "cats")]]))
    else:
        await show(cq, card("✅ ទិញជោគជ័យ!",
                            f"🆔 Order ID: <code>{order_ref(oid)}</code>",
                            f"📦 {esc(order['product'])}",
                            quantity_line, total_line,
                            f"<code>{esc(content)}</code>", *tgt, "",
                            "📥 រក្សាទុកក្នុង 🏪 ការបញ្ជាទិញ",
                            ST_LABEL["delivered"]),
                   kb([[("💬 Chat Admin", "live")], [("🛒 ទិញបន្ត", "cats")]]))
    bg(notify_order(oid, pid))


@shop_router.callback_query(F.data.startswith("buyok:"))
async def buy_ok(cq: CallbackQuery, state: FSMContext):
    parts = cq.data.split(":")
    pid = int(parts[1])
    quantity = int(parts[2]) if len(parts) > 2 else 1
    p = db("SELECT check_mode FROM products WHERE id=?", (pid,), one=True)
    if p and p["check_mode"]:
        return await ack(cq, "សូមបញ្ចូល Username ម្តងទៀត", show_alert=True)
    await finish_buy(cq, state, pid, quantity)


@shop_router.callback_query(F.data.startswith("buyc:"))
async def buy_checked(cq: CallbackQuery, state: FSMContext):
    parts = cq.data.split(":")
    pid = int(parts[1])
    quantity = int(parts[2]) if len(parts) > 2 else 1
    data = await state.get_data()
    if (data.get("pid") != pid or int(data.get("qty") or 1) != quantity
            or not data.get("target_id")):
        return await ack(cq, "សូមបញ្ចូល Username ម្តងទៀត", show_alert=True)
    await finish_buy(cq, state, pid, quantity, data["target"], data["target_id"])

def _own_order(cq, oid):
    return db("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, cq.from_user.id), one=True)


@shop_router.callback_query(F.data.startswith("rc:"))
async def order_received(cq: CallbackQuery):
    if cq.from_user.id not in ADMINS:
        return await ack(cq, "ស្ថានភាព order កំណត់ដោយ Admin", show_alert=True)
    oid = int(cq.data[3:])
    o = db("SELECT * FROM orders WHERE id=?", (oid,), one=True)
    if not o:
        return await ack(cq, "រកមិនឃើញ")
    run("UPDATE orders SET status='received', upd=datetime('now') WHERE id=?", (oid,))
    await ack(cq, "✅ Status set to received")

async def _open_order_chat(cq, state, oid, o, intro):
    await state.clear()
    SUPPORT.add(cq.from_user.id)
    SUPPORT_CTX[cq.from_user.id] = oid
    await cq.bot.send_message(cq.from_user.id, card("💬 Chat", f"🧾 #{oid} · {esc(o['product'])}", "", intro,
                                                    "Admin នឹងឆ្លើយតបឆាប់ៗ 💬", "", "ចុចម៉ឺនុយណាមួយដើម្បីបញ្ចប់។"))


@shop_router.callback_query(F.data.startswith("oc:"))
async def order_chat(cq: CallbackQuery, state: FSMContext):
    oid = int(cq.data[3:])
    o = _own_order(cq, oid)
    if not o:
        return await ack(cq, "រកមិនឃើញ")
    await _open_order_chat(cq, state, oid, o, "សរសេរសាររបស់អ្នកនៅទីនេះ")
    await ack(cq)


@shop_router.callback_query(F.data.startswith("rp:"))
async def order_problem(cq: CallbackQuery, state: FSMContext):
    oid = int(cq.data[3:])
    o = _own_order(cq, oid)
    if not o:
        return await ack(cq, "រកមិនឃើញ")
    bg(notify("problem", card(f"⚠️ Customer reported an issue on Order #{oid}",
                              f"🆔 Order ID: <code>{order_ref(oid)}</code>", f"📦 {esc(o['product'])}",
                              f"👤 {who(cq.from_user)}"),
              markup=kb([[("💬 Chat", f"sr:{cq.from_user.id}:{oid}")]])))
    await _open_order_chat(cq, state, oid, o, "⚠️ បានជូនដំណឹង Admin — សូមសរសេរសារ")
    await ack(cq)


# ==============================================================================
# 9. HANDLERS: DEPOSIT
# ==============================================================================
deposit_router = Router()


@deposit_router.message(T(B_DEP))
async def dep(m: Message, state: FSMContext):
    await reset(m, state)
    await state.set_state(Dep.amount)
    await m.answer(card("💲 បញ្ចូលទឹកប្រាក់", "សរសេរចំនួនទឹកប្រាក់ (USD)", "ឧទាហរណ៍: <code>5</code>", "", "/cancel ដើម្បីបោះបង់"))


@deposit_router.message(Dep.amount)
async def dep_amount(m: Message, state: FSMContext):
    try:
        a = round(float((m.text or "").replace("$", "").replace(",", ".").strip()), 2)
    except ValueError:
        a = 0
    if not math.isfinite(a) or a <= 0 or a > 100000:
        return await m.answer("❌ សូមសរសេរលេខ ឧ. 5")
    await state.update_data(amount=a)
    await state.set_state(Dep.photo)
    cap = card("💳 ព័ត៌មានទូទាត់", ctext(m.from_user.id, "pay_info", "សូមទូទាត់ទៅគណនីរបស់ហាង"), "",
               f"💵 ចំនួន: <b>{usd(a)}</b>", "📸 បន្ទាប់ពីទូទាត់ ផ្ញើរូបបង្កាន់ដៃមកទីនេះ")
    qr = get("qr_photo")
    if qr:
        try:
            if len(cap) <= 1024:
                return await m.answer_photo(qr, caption=cap)
            await m.answer_photo(qr)
        except Exception as e:
            logging.warning("QR photo not sent: %s", e)
    await m.answer(cap)


@deposit_router.message(Dep.photo, F.photo)
async def dep_photo(m: Message, state: FSMContext):
    a = (await state.get_data()).get("amount")
    if not a:
        await state.clear()
        return await m.answer("សូមចុច 💲 បញ្ចូលទឹកប្រាក់ ម្តងទៀត", reply_markup=main_kb(m.from_user.id))
    await state.clear()
    fid = m.photo[-1].file_id
    did = run("INSERT INTO deposits(user_id,amount,photo,created) VALUES(?,?,?,datetime('now'))",
               (m.from_user.id, a, fid))
    u = m.from_user
    cap = f'💲 Deposit #{did}\n👤 {who(u)}\n💵 {usd(a)}'
    for adm in ADMINS:
        try:
            await m.bot.send_photo(adm, m.photo[-1].file_id, caption=cap,
                                   reply_markup=kb([[("✅ យល់ព្រម", f"dp:ok:{did}", "success"), ("❌ បដិសេធ", f"dp:no:{did}", "danger")]]))
        except Exception as e:
            logging.warning("cannot notify admin %s: %s", adm, e)
    bg(notify("deposit_new", cap, photo=fid, admins=False))
    await m.answer("⏳ បានផ្ញើទៅ admin សូមរង់ចាំការបញ្ជាក់", reply_markup=main_kb(m.from_user.id))


@deposit_router.message(Dep.photo)
async def dep_photo_bad(m: Message):
    await m.answer("📸 សូមផ្ញើជារូបភាព")


@deposit_router.callback_query(F.data.startswith("dp:"), IS_ADMIN)
async def dp_cb(cq: CallbackQuery):
    try:
        _, ok, did = cq.data.split(":")
        did = int(did)
    except ValueError:
        return await ack(cq)
    d = await resolve_deposit(cq.bot, did, ok == "ok")
    if not d:
        return await ack(cq, "ដំណើរការរួចហើយ", show_alert=True)
    mark = "✅ APPROVED" if ok == "ok" else "❌ REJECTED"
    try:
        await cq.message.edit_caption(caption=(cq.message.caption or "") + f"\n\n{mark}", reply_markup=None)
    except Exception:
        try:
            await cq.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await ack(cq, mark)


# ==============================================================================
# 10. HANDLERS: ADMIN
# ==============================================================================
admin_router = Router()

FORMAT_HINT = {"pnew": "Robux 100 | 1$ | ការពិពណ៌នា", "pprice": "2.5", "bal": "123456789 5.5", "baldec": "123456789 5.5",
               "admadd": "123456789", "contact": "@your_admin"}
ASK = {"qr": "💳 Send the payment QR photo (or - to remove)",
       "contact": "☎️ Send the admin username customers should contact, e.g. <code>@kaize_admin</code> (or - to remove)",
       "chnew": "📡 Add this bot to your channel as an administrator (permission: Post messages), then send the channel "
                "<code>@username</code> or numeric ID — or forward any message from the channel here.",
       "admadd": "👮 Send the new admin's Telegram ID (they must have started the bot)",
       "ufind": "🔎 Send a user ID or @username",
       "ofind": "🔎 Send Order ID (e.g. <code>3</code>, <code>#3</code>, or <code>CS-000003</code>)",
       "dfind": "🔎 ផ្ញើ Deposit ID (ឧ. <code>25</code> ឬ <code>#25</code>)",
       "clive": "💬 ផ្ញើ Telegram ID ឬ @username របស់អតិថិជន (គាត់ត្រូវធ្លាប់ចុច /start ជាមួយ bot នេះ)",
       "catnew": "➕ ផ្ញើឈ្មោះប្រភេទថ្មី", "ren": "✏️ ផ្ញើឈ្មោះថ្មី", "ico": "😀 ផ្ញើ emoji icon",
       "ban": "🖼 ផ្ញើរូប banner (ឬ - ដើម្បីលុប)", "note": "📌 ផ្ញើ Note under ID (ឬ - ដើម្បីលុប)",
       "pban": "🖼 ផ្ញើរូបភាពផលិតផល (ឬ - ដើម្បីលុប)",
       "pnew": "➕ ផ្ញើ៖ <code>ឈ្មោះ | តម្លៃ | ការពិពណ៌នា</code>", "pprice": "💵 ផ្ញើតម្លៃថ្មី",
       "pstock": "📥 ផ្ញើ stock — មួយបន្ទាត់ = មួយ item (account/code) ឬផ្ញើតែ <code>Unlimited</code> ដើម្បីបើក stock គ្មានកំណត់ (admin ដឹកជូនដោយដៃ)",
       "bal": "➕ ផ្ញើ៖ <code>user_id ចំនួន</code> ឧ. <code>123456 5.5</code>",
       "baldec": "➖ ផ្ញើ៖ <code>user_id ចំនួន</code> ឧ. <code>123456 5.5</code>",
       "badd": "➕ ផ្ញើចំនួនលុយដែលចង់បញ្ចូល (ឧ. <code>5.5</code>)",
       "bdec": "➖ ផ្ញើចំនួនលុយដែលចង់ដក (ឧ. <code>5.5</code>)",
       "bc": "📢 ផ្ញើសារដែលចង់ broadcast", "set": "📝 ផ្ញើអត្ថបទថ្មី",
       "bname": "🤖 ផ្ញើឈ្មោះថ្មីសម្រាប់ bot (មិនលើស 64 តួអក្សរ)។ ផ្ញើ - ដើម្បីលុបឈ្មោះកំណត់ផ្ទាល់ខ្លួន។",
       "babout": "ℹ️ ផ្ញើ About ថ្មី (មិនលើស 120 តួអក្សរ)។ ផ្ញើ - ដើម្បីលុប។",
       "bdesc": "📝 ផ្ញើ Description ថ្មី (មិនលើស 512 តួអក្សរ)។ ផ្ញើ - ដើម្បីលុប។",
       "bphoto": "🖼 ផ្ញើរូប Profile ថ្មីរបស់ bot ជា Photo (JPG)។",
       "bcommands": ("⌨️ ផ្ញើ command មួយក្នុងមួយបន្ទាត់ តាមទម្រង់៖\n"
                     "<code>/start - ចាប់ផ្ដើម | Start</code>\n"
                     "ផ្នែកក្រោយ | ជាអត្ថន័យ English។ ផ្ញើ <code>-</code> ដើម្បីលុប command ទាំងអស់។")}


def admin_kb():
    op = get("shop_open", "1") == "1"
    premium = "✨ Premium Emoji: ON" if PE_ON else "✨ Premium Emoji: OFF"
    rows = [
        [KeyboardButton(text="📂 Categories"), KeyboardButton(text="🧾 Orders")],
        [KeyboardButton(text="💲 Deposits"), KeyboardButton(text="👥 Users")],
        [KeyboardButton(text="📢 Broadcast"), KeyboardButton(text="📊 Stats")],
        [KeyboardButton(text="💬 Chat Customer"), KeyboardButton(text="🤖 Bot Profile")],
        [KeyboardButton(text="🔓 Shop: OPEN" if op else "🔒 Shop: CLOSED"),
         KeyboardButton(text="⚙️ Settings")],
        [KeyboardButton(text=premium)],
        [KeyboardButton(text=B_ADM), KeyboardButton(text="🏠 Customer Menu")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True,
                               input_field_placeholder="Admin Panel...")


ADMIN_KEYBOARD_ACTIONS = {
    "📂 Categories", "🧾 Orders", "💲 Deposits", "👥 Users", "📢 Broadcast", "📊 Stats",
    "💬 Chat Customer", "🤖 Bot Profile", "🔓 Shop: OPEN", "🔒 Shop: CLOSED",
    "⚙️ Settings", "✨ Premium Emoji: ON", "✨ Premium Emoji: OFF", "🏠 Customer Menu",
}


def panel():
    op = get("shop_open", "1") == "1"
    nu = db("SELECT COUNT(*) c FROM users")[0]["c"]
    nd = db("SELECT COUNT(*) c FROM deposits WHERE status='pending'")[0]["c"]
    txt = card("⚙️ Admin Panel", f"👥 Users: <b>{nu}</b>", f"⏳ Pending deposits: <b>{nd}</b>",
               "🔓 ហាង: <b>បើក</b>" if op else "🔒 ហាង: <b>បិទ</b>", f"✨ Premium Emoji: <b>{pe_status()}</b>")
    return txt, admin_kb()


async def bot_profile_view(bot):
    name = await bot.get_my_name()
    about = await bot.get_my_short_description()
    description = await bot.get_my_description()
    commands = await bot.get_my_commands()
    command_lines = [f"/{esc(c.command)} — {esc(c.description[:80])}" for c in commands[:6]]
    if len(commands) > 6:
        command_lines.append(f"… and {len(commands) - 6} more")
    if not command_lines:
        command_lines = ["— none set"]
    txt = card("🤖 Bot Profile",
               f"Name: <b>{esc(name.name or '—')}</b>",
               f"About: <b>{esc(about.short_description or '—')}</b>",
               f"Description: <b>{esc(description.description or '—')}</b>",
               "Commands:", *command_lines)
    rows = [[("✏️ Name", "a:bname"), ("ℹ️ About", "a:babout")],
            [("📝 Description", "a:bdesc"), ("🖼 Bot Photo", "a:bphoto")],
            [("⌨️ Commands", "a:bcommands")],
            [("⬅️ Admin Panel", "a:panel")]]
    return txt, kb(rows)


def view_cfg():
    dl = LANGS.get(get("default_lang", "km"), LANGS["km"])
    txt = card("⚙️ Settings",
               f"💳 Payment QR: <b>{'✅ set' if get('qr_photo') else '— not set'}</b>",
               f"☎️ Contact admin: <b>{esc(get('contact_admin') or '— not set')}</b>",
               f"📡 Channels: <b>{len(get_channels())}</b>", f"👮 Admins: <b>{len(ADMINS)}</b>",
               f"🌐 Default language: <b>{dl}</b>")
    rows = [[("💳 Payment QR", "a:qr"), ("☎️ Contact admin", "a:contact")],
            [("📡 Channels", "a:chs"), ("🔔 Notifications", "a:nt")],
            [("👮 Admins", "a:adms")],
            [("📝 Texts", "a:texts"), ("🌐 Default language", "a:dlang")]]
    if get("qr_photo"):
        rows.append([("👁 View QR", "a:qrview")])
    return txt, kb(rows + [[("⬅️ Panel", "a:panel")]])


def view_channels():
    chs = get_channels()
    lines = [f"📡 {esc(c.get('title') or c['id'])} · <code>{c['id']}</code>" for c in chs] or ["(none connected yet)"]
    lines += ["", "Orders, deposits and out-of-stock alerts are posted to every connected channel.",
              "First add the bot to the channel as an administrator (permission: Post messages)."]
    rows = [[(f"🗑 {c.get('title') or c['id']}", f"a:chdel:{c['id']}", "danger")] for c in chs]
    return card("📡 Channels", *lines), kb(rows + [[("➕ Connect channel", "a:chnew"), ("🔔 Alerts", "a:nt")],
                                                   [("⬅️ Settings", "a:cfg")]])


def view_nt():
    chs = get_channels()
    rows = [[("📥 Admins (DM)", "a:nte:adm")]] + [[(f"📡 {c.get('title') or c['id']}", f"a:nte:{c['id']}")] for c in chs]
    txt = card("🔔 Notifications", "Choose which alerts each place receives.",
               f"📥 Admins (DM): <b>{len(admin_events())}/{len(EVENTS)}</b>",
               *[f"📡 {esc(c.get('title') or c['id'])}: <b>{len(ch_events(c))}/{len(EVENTS)}</b>" for c in chs])
    return txt, kb(rows + [[("⬅️ Settings", "a:cfg")]])


def view_nte(target):
    on = events_of(target)
    name = "Admins (DM)" if target == "adm" else next((c.get("title") or str(c["id"]) for c in get_channels()
                                                        if c["id"] == target), str(target))
    rows = [[(("✅ " if k in on else "❌ ") + e[0], f"a:ntt:{target}:{k}")] for k, e in EVENTS.items()
            if not (target == "adm" and k in ALWAYS_ADMIN)]
    rows.append([("✅ All on", f"a:nta:{target}:1"), ("❌ All off", f"a:nta:{target}:0")])
    rows.append([("⬅️ Back", "a:nt")])
    note = ["Tap an alert to turn it on / off."]
    if target == "adm":
        note.append("Deposit requests and support chats always reach admins (they need the buttons).")
    return card(f"🔔 {esc(name)}", *note), kb(rows)





def view_admins():
    extra = sorted(ADMINS - ENV_ADMINS)
    lines = [f"🔒 {who_id(i)} · .env" for i in sorted(ENV_ADMINS)] + [f"👮 {who_id(i)}" for i in extra]
    rows = [[(f"🗑 {i}", f"a:admdel:{i}", "danger")] for i in extra]
    return card("👮 Admins", *lines), kb(rows + [[("➕ Add admin", "a:admadd")], [("⬅️ Settings", "a:cfg")]])


def view_dlang():
    cur = get("default_lang", "km")
    return (card("🌐 Default language", "Used until a customer picks a language themselves."),
            kb([[(("✅ " if cur == k else "") + v, f"a:dlset:{k}") for k, v in LANGS.items()],
                [("⬅️ Settings", "a:cfg")]]))


def view_orders(page=0):
    total = db("SELECT COUNT(*) c FROM orders")[0]["c"]
    page_size = 7
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), pages - 1))
    rows = db("SELECT o.*, u.username, u.name FROM orders o LEFT JOIN users u ON u.id=o.user_id "
              "ORDER BY o.id DESC LIMIT ? OFFSET ?", (page_size, page * page_size))
    lines = [f"Orders: <b>{total}</b> · Page <b>{page + 1}/{pages}</b>",
             "ចុចលើ order ដើម្បីមើលព័ត៌មាន និងកែ status។",
             "⏳ waiting · 📦 delivered · ✅ received · ⚠️ problem"]
    btns = [[(f"{ST_ICON[o_status(o)]} #{o['id']} · {order_ref(o['id'])} · "
              f"{str(o['product'])[:18]} ×{int(o['qty'] or 1)} · {usd(o['price'])}",
              f"a:oview:{o['id']}:{page}")] for o in rows]
    nav = []
    if page > 0:
        nav.append(("⬅️ Newer", f"a:opg:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Older ➡️", f"a:opg:{page + 1}"))
    if nav:
        btns.append(nav)
    btns += [[("🔎 Search Order ID", "a:ofind")],
             [("⬅️ Panel", "a:panel")]]
    return card("🧾 Orders", *lines), kb(btns)


def view_order(q, page=0):
    raw = (q or "").strip().upper().replace(" ", "")
    match = re.fullmatch(r"(?:#|CS-?)?0*(\d+)", raw)
    if not match:
        return None
    oid = int(match.group(1))
    o = db("SELECT o.*, u.username, u.name FROM orders o LEFT JOIN users u ON u.id=o.user_id "
           "WHERE o.id=?", (oid,), one=True)
    if not o:
        return None
    lines = [f"🆔 Order ID: <code>{order_ref(oid)}</code>",
             f"📦 {esc(o['product'])}",
             f"🔢 Quantity: <b>{int(o['qty'] or 1)}</b>",
             f"💵 Total: <b>{usd(o['price'])}</b>",
             ST_LABEL[o_status(o)],
             f"👤 {who_parts(o['user_id'], o['name'], o['username'])}",
             f"🕒 {esc((o['created'] or '')[:16])}"]
    if o["target"]:
        lines.append(f"🎮 {esc(o['target'])} · Roblox ID <code>{esc(o['target_id'])}</code>")
    rows = [[("⚙️ Status", f"a:ost:{oid}:{page}"), ("💬 Chat", f"sr:{o['user_id']}:{oid}")],
            [("⬅️ Orders", f"a:opg:{page}")]]
    return card(f"🧾 Order #{oid}", *lines), kb(rows)


def view_deps(page=0, status="all"):
    status = status if status in ("all", "pending") else "all"
    pending = db("SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM deposits WHERE status='pending'")[0]
    where = " WHERE d.status='pending'" if status == "pending" else ""
    total = db("SELECT COUNT(*) c FROM deposits d" + where)[0]["c"]
    page_size = 7
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), pages - 1))
    rows = db("SELECT d.*, u.username, u.name FROM deposits d LEFT JOIN users u ON u.id=d.user_id"
              + where + " ORDER BY d.id DESC LIMIT ? OFFSET ?", (page_size, page * page_size))
    mark = {"pending": "⏳", "ok": "✅", "no": "❌"}
    lines = [f"Pending: <b>{pending['c']}</b> · <b>{usd(pending['s'])}</b>",
             f"Showing <b>{'pending only' if status == 'pending' else 'all deposits'}</b> · Page <b>{page + 1}/{pages}</b>",
             "ចុចលើ deposit ដើម្បីមើលព័ត៌មាន និងបង្កាន់ដៃ។"]
    btns = []
    for d in rows:
        name = re.sub(r"\s+", " ", str(d["name"] or "User")).strip()[:16]
        username = ("@" + str(d["username"])[:12]) if d["username"] else str(d["user_id"])
        btns.append([(f"{mark.get(d['status'], '•')} #{d['id']} · {usd(d['amount'])} · {name} {username}",
                      f"a:dview:{d['id']}:{page}:{status}")])
    if not rows:
        lines.append("មិនមាន deposit ក្នុងបញ្ជីនេះទេ។")
    nav = []
    if page > 0:
        nav.append(("⬅️ Newer", f"a:dpg:{page - 1}:{status}"))
    if page + 1 < pages:
        nav.append(("Older ➡️", f"a:dpg:{page + 1}:{status}"))
    if nav:
        btns.append(nav)
    btns += [[(("✅ " if status == "all" else "") + "All", "a:dfilter:all"),
              (("✅ " if status == "pending" else "") + "Pending only", "a:dfilter:pending")],
             [("🔎 Find Deposit ID", "a:dfind")],
             [("⬅️ Panel", "a:panel")]]
    return card("💲 Deposits", *lines), kb(btns)


def view_deposit(did, page=0, status="all"):
    d = db("SELECT d.*, u.username, u.name FROM deposits d LEFT JOIN users u ON u.id=d.user_id "
           "WHERE d.id=?", (int(did),), one=True)
    if not d:
        return None
    state = {"pending": "⏳ Pending", "ok": "✅ Approved", "no": "❌ Rejected"}
    lines = [f"🆔 Deposit ID: <code>#{d['id']}</code>",
             f"💵 Amount: <b>{usd(d['amount'])}</b>",
             f"👤 {who_parts(d['user_id'], d['name'], d['username'])}",
             f"Status: <b>{state.get(d['status'], esc(d['status']))}</b>",
             f"🕒 Requested: {esc((d['created'] or '—')[:16])}",
             f"🧾 Receipt: {'✅ available' if d['photo'] else '— not attached'}"]
    rows = []
    if d["status"] == "pending":
        rows.append([("✅ Approve", f"a:dok:{d['id']}:{page}:{status}", "success"),
                     ("❌ Reject", f"a:dno:{d['id']}:{page}:{status}", "danger")])
    if d["photo"]:
        rows.append([("🖼 View receipt", f"a:dpic:{d['id']}:{page}:{status}")])
    rows.append([("⬅️ Deposits", f"a:dpg:{page}:{status}")])
    return card(f"💲 Deposit #{d['id']}", *lines), kb(rows)


def find_deposit(q):
    raw = (q or "").strip().lstrip("#")
    if not raw.isdigit():
        return None
    return view_deposit(int(raw), 0, "all")


def view_broadcasts(page=0):
    total = db("SELECT COUNT(*) c FROM broadcasts")[0]["c"]
    page_size = 6
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), pages - 1))
    rows = db("SELECT b.*, COUNT(c.id) remaining FROM broadcasts b "
              "LEFT JOIN broadcast_copies c ON c.broadcast_id=b.id "
              "GROUP BY b.id ORDER BY b.id DESC LIMIT ? OFFSET ?", (page_size, page * page_size))
    lines = [f"Broadcasts: <b>{total}</b> · Page <b>{page + 1}/{pages}</b>",
             "ចុចសារមួយដើម្បីមើលចំនួនអ្នកទទួល និងលុបច្បាប់ចម្លងដែលបានផ្ញើ។"]
    btns = []
    for b in rows:
        preview = re.sub(r"\s+", " ", str(b["preview"] or "")).strip()[:17]
        sent = max(int(b["sent"] or 0), int(b["remaining"] or 0))
        btns.append([(f"📢 #{b['id']} · {sent}/{b['recipients']} · "
                      f"{(b['created'] or '')[:10]} · {preview}",
                      f"a:bview:{b['id']}:{page}")])
    if not rows:
        lines.append("មិនទាន់មាន broadcast ទេ។")
    nav = []
    if page > 0:
        nav.append(("⬅️ Newer", f"a:bpg:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Older ➡️", f"a:bpg:{page + 1}"))
    if nav:
        btns.append(nav)
    btns += [[("⬅️ Back", "a:panel")]]
    return card("📢 Broadcast History", *lines), kb(btns)


def view_broadcast(bid, page=0):
    b = db("SELECT * FROM broadcasts WHERE id=?", (int(bid),), one=True)
    if not b:
        return None
    remaining = db("SELECT COUNT(*) c FROM broadcast_copies WHERE broadcast_id=?", (int(bid),))[0]["c"]
    total_sent = max(int(b["sent"] or 0), int(remaining))
    deleted = max(0, total_sent - int(remaining))
    preview = str(b["preview"] or "")[:700]
    lines = [f"🕒 Sent: {esc((b['created'] or '—')[:16])}",
             f"👥 Recipients: <b>{b['recipients']}</b> · ✅ Delivered: <b>{total_sent}</b>",
             f"🗑 Deleted: <b>{deleted}</b> · Still in chats: <b>{remaining}</b>",
             "", "<b>Message preview</b>", esc(preview or "(no text / media)"),
             "", "Telegram permits deletion of bot-sent messages for 48 hours."]
    btns = []
    if remaining:
        btns.append([("🗑 Delete from recipients", f"a:bcdelete:{bid}:{page}", "danger")])
    else:
        lines.append("\n✅ មិនមានច្បាប់ចម្លងនៅសល់សម្រាប់លុបទេ។")
    btns.append([("⬅️ Broadcast History", f"a:bpg:{page}")])
    return card(f"📢 Broadcast #{bid}", *lines), kb(btns)


def view_users(page=0):
    n, bal = (lambda r: (r["c"], r["s"]))(db("SELECT COUNT(*) c, COALESCE(SUM(balance),0) s FROM users")[0])
    page_size = 8
    pages = max(1, (n + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), pages - 1))
    users = db("SELECT * FROM users ORDER BY COALESCE(joined,'') DESC, id DESC LIMIT ? OFFSET ?",
               (page_size, page * page_size))
    lines = [f"Users: <b>{n}</b> · Total balance: <b>{usd(bal)}</b>",
             f"Page <b>{page + 1}/{pages}</b> · ចុច user ដើម្បីមើលព័ត៌មាន និងកែ balance។"]
    btns = []
    for u in users:
        name = re.sub(r"\s+", " ", str(u["name"] or "User")).strip()[:18]
        username = ("@" + str(u["username"])[:14]) if u["username"] else str(u["id"])
        btns.append([(f"{name} · {username} · {usd(u['balance'])}", f"a:uv:{u['id']}:{page}")])
    nav = []
    if page > 0:
        nav.append(("⬅️ Newer", f"a:upg:{page - 1}"))
    if page + 1 < pages:
        nav.append(("Older ➡️", f"a:upg:{page + 1}"))
    if nav:
        btns.append(nav)
    btns += [[("🔎 Find user", "a:ufind")],
             [("➕ Add balance", "a:bal"), ("➖ Deduct balance", "a:baldec")],
             [("⬅️ Panel", "a:panel")]]
    return card("👥 Users", *lines), kb(btns)


def view_user_record(u, page=0):
    n = db("SELECT COUNT(*) c, COALESCE(SUM(price),0) s FROM orders WHERE user_id=?", (u["id"],))[0]
    uid = int(u["id"])
    return (card("👤 User", f"{who_parts(uid, u['name'], u['username'])}",
                 f"💰 Balance: <b>{usd(u['balance'])}</b>",
                 f"🛍 Orders: <b>{n['c']}</b> · {usd(n['s'])}",
                 f"🌐 Language: {LANGS.get(u['lang'] or '', '—')}",
                 f"🕒 Joined: {esc((u['joined'] or '—')[:16])}"),
            kb([[("➕ Add balance", f"a:badd:{uid}"), ("➖ Deduct balance", f"a:bdec:{uid}")],
                [("⬅️ Users", f"a:upg:{page}")]]))


def view_user(q, page=0):
    q = q.strip()
    if q.lstrip("@").isdigit():
        u = db("SELECT * FROM users WHERE id=?", (int(q.lstrip("@")),), one=True)
    else:
        u = db("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q.lstrip("@"),), one=True)
    if not u:
        return None
    return view_user_record(u, page)


def cat_menu(cid):
    c = db("SELECT * FROM categories WHERE id=?", (cid,), one=True)
    if not c:
        return "❌ រកមិនឃើញប្រភេទ", kb([[("⬅️ Categories", "a:cats")]]), None
    same = c["pic_mode"] != "each"
    rows = [[(f"{'✅' if p['active'] else '🔒'} {p['name']} · {usd(p['price'])} · [{'∞' if p['manual'] else stock_n(p['id'])}]"
              f"{' 🔎' if p['check_mode'] else ''}", f"a:prod:{p['id']}")]
            for p in db("SELECT * FROM products WHERE cat_id=? ORDER BY id", (cid,))]
    rows += [
        [("➕ Add product", f"a:pnew:{cid}")],
        [("🔒 Close all", f"a:closeall:{cid}", "danger"), ("🔓 Open all", f"a:openall:{cid}", "success")],
        [(("✅ " if same else "🖼 ") + "Same picture for all", f"a:pic:same:{cid}"),
         (("🖼 " if same else "✅ ") + "Pictures one by one", f"a:pic:each:{cid}")],
        [("✏️ Rename", f"a:ren:{cid}"), ("😀 Icon", f"a:ico:{cid}"), ("🖼 Banner", f"a:ban:{cid}")],
        [("📌 Note under ID", f"a:note:{cid}")],
        [("⬆️ Move up", f"a:up:{cid}"), ("⬇️ Move down", f"a:down:{cid}")],
        [("🗑 Delete", f"a:del:{cid}", "danger")],
        [("⬅️ Categories", "a:cats")]]
    txt = f"{esc(c['icon'])} <b>{esc(c['name'])}</b>\n🆔 ID: <code>{cid}</code>\n📌 {esc(c['note'] or '-')}"
    return txt, kb(rows), c["banner"]


def prod_menu(pid):
    x = db("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not x:
        return "❌ រកមិនឃើញផលិតផល", kb([[("⬅️ Categories", "a:cats")]]), None
    txt = (f"📦 <b>{esc(x['name'])}</b>\n💵 {usd(x['price'])}\n"
           f"📊 Stock: {'∞ (manual delivery)' if x['manual'] else stock_n(pid)}\n"
           f"🔎 Username check: <b>{'ON (Roblox)' if x['check_mode'] else 'OFF'}</b>\n"
           f"🚚 Delivery: <b>{'MANUAL (admin sends)' if x['manual'] else 'AUTO (from stock)'}</b>\n"
           f"{'✅ Visible' if x['active'] else '🔒 Hidden'}")
    return txt, kb([[("💵 Price", f"a:pprice:{pid}"), ("📥 Add stock", f"a:pstock:{pid}")],
                    [(f"🔎 Check username: {'ON' if x['check_mode'] else 'OFF'}", f"a:pchk:{pid}",
                      "success" if x["check_mode"] else "primary")],
                    [(f"♾️ Unlimited stock: {'ON' if x['manual'] else 'OFF'}", f"a:pman:{pid}",
                      "success" if x["manual"] else "primary")],
                    [("🖼 Picture", f"a:pban:{pid}"), ("🔓 Show / 🔒 Hide", f"a:ptog:{pid}")],
                    [("🗑 Delete", f"a:pdel:{pid}", "danger")], [("⬅️ Back", f"a:cat:{x['cat_id']}")]]), x["banner"]

@admin_router.callback_query(F.data.startswith("od:"), IS_ADMIN)
async def order_deliver(cq: CallbackQuery):
    oid = int(cq.data[3:])
    o = await deliver_order(cq.bot, oid)
    if not o:
        return await ack(cq, "Already delivered", show_alert=True)
    try:
        await cq.message.edit_reply_markup(reply_markup=kb([[("⚙️ Status", f"a:ost:{oid}")],
                                                            [("💬 Chat", f"sr:{o['user_id']}:{oid}")]]))
    except Exception:
        pass
    await ack(cq, "✅ Delivered — admin controls the order status")


@admin_router.message(T(B_ADM), IS_ADMIN)
async def adm_open(m: Message, state: FSMContext):
    await reset(m, state)
    t, k = panel()
    await m.answer(t, reply_markup=k)


@admin_router.message(F.func(lambda m: m.text in ADMIN_KEYBOARD_ACTIONS), IS_ADMIN)
async def admin_menu_action(m: Message, state: FSMContext):
    action = m.text
    await reset(m, state)
    if action == "📂 Categories":
        rows = [[(f"{c['icon']} {c['name']}", f"a:cat:{c['id']}")]
                for c in db("SELECT * FROM categories ORDER BY pos,id")]
        await m.answer(card("📂 Categories", "ជ្រើសរើស ឬបង្កើតថ្មី"),
                       reply_markup=kb(rows + [[("➕ New category", "a:catnew")],
                                               [("⬅️ Admin Panel", "a:panel")]]))
    elif action == "🧾 Orders":
        t, k = view_orders()
        await m.answer(t, reply_markup=k)
    elif action == "💲 Deposits":
        t, k = view_deps()
        await m.answer(t, reply_markup=k)
    elif action == "👥 Users":
        t, k = view_users()
        await m.answer(t, reply_markup=k)
    elif action == "📢 Broadcast":
        await state.set_state(Adm.wait)
        await state.update_data(act="bc")
        await m.answer(ASK["bc"] + "\n\n/cancel",
                       reply_markup=kb([[("🗂 Broadcast History / Delete", "a:bch")]]))
    elif action == "📊 Stats":
        u = db("SELECT COUNT(*) c FROM users")[0]["c"]
        o = db("SELECT COUNT(*) c, COALESCE(SUM(price),0) s FROM orders")[0]
        d = db("SELECT COUNT(*) c FROM deposits WHERE status='pending'")[0]["c"]
        await m.answer(card("📊 Stats", f"👥 Users: <b>{u}</b>", f"🛍 Orders: <b>{o['c']}</b>",
                            f"💵 Revenue: <b>{usd(o['s'])}</b>", f"⏳ Pending deposits: <b>{d}</b>"),
                       reply_markup=kb([[("⬅️ Admin Panel", "a:panel")]]))
    elif action == "💬 Chat Customer":
        await state.set_state(Adm.wait)
        await state.update_data(act="clive")
        await m.answer(ASK["clive"] + "\n\n/cancel", reply_markup=admin_kb())
    elif action == "🤖 Bot Profile":
        t, k = await bot_profile_view(m.bot)
        await m.answer(t, reply_markup=k)
    elif action == "⚙️ Settings":
        t, k = view_cfg()
        await m.answer(t, reply_markup=k)
    elif action in ("🔓 Shop: OPEN", "🔒 Shop: CLOSED"):
        put("shop_open", "0" if get("shop_open", "1") == "1" else "1")
        t, k = panel()
        await m.answer(t, reply_markup=k)
    elif action in ("✨ Premium Emoji: ON", "✨ Premium Emoji: OFF"):
        pe_set_on(not PE_ON)
        t, k = panel()
        await m.answer(t, reply_markup=k)
    elif action == "🏠 Customer Menu":
        await m.answer(ctext(m.from_user.id, "welcome", default_welcome()),
                       reply_markup=main_kb(m.from_user.id))


@admin_router.callback_query(F.data.startswith("a:"), IS_ADMIN)
async def admin_cb(cq: CallbackQuery, state: FSMContext):
    p = cq.data.split(":")
    if len(p) < 2:
        return await ack(cq)
    act, arg = p[1], (p[2] if len(p) > 2 else None)
    if act == "pic":
        arg = p[3]
    i = int(arg) if arg and arg.lstrip("-").isdigit() else None
    callback_state = await state.get_data()
    live_uid = callback_state.get("live_uid")
    await state.clear()
    if live_uid:
        await close_customer_live_chat(int(live_uid), cq.bot, "✅ Admin បានបញ្ចប់ Live Chat។")

    if act == "bcsend":
        if callback_state.get("act") != "bc_confirm":
            return await ack(cq, "No broadcast draft to send", show_alert=True)
        source_chat = callback_state.get("bc_chat_id")
        source_message = callback_state.get("bc_message_id")
        preview = callback_state.get("bc_preview", "")
        users = db("SELECT id FROM users")
        bid = run("INSERT INTO broadcasts(preview,recipients,sent) VALUES(?,?,0)",
                  (preview, len(users)))
        await ack(cq, "📢 Broadcast started")
        try:
            await cq.message.edit_text(f"📢 កំពុងផ្ញើ Broadcast #{bid} ទៅ {len(users)} នាក់…")
        except Exception:
            pass
        sent, failed = 0, 0
        for user in users:
            try:
                result = await cq.bot.copy_message(chat_id=user["id"], from_chat_id=source_chat,
                                                   message_id=source_message)
                run("INSERT INTO broadcast_copies(broadcast_id,user_id,message_id) VALUES(?,?,?)",
                    (bid, user["id"], result.message_id))
                run("UPDATE broadcasts SET sent=sent+1 WHERE id=?", (bid,))
                sent += 1
            except Exception as e:
                failed += 1
                logging.info("broadcast copy failed for user %s: %s", user["id"], e)
            await asyncio.sleep(0.05)
        summary = card(f"📢 Broadcast #{bid} complete",
                       f"✅ Sent: <b>{sent}</b>",
                       f"⚠️ Failed: <b>{failed}</b>",
                       "បើសារខុស អាចចូល History ដើម្បីលុបច្បាប់ចម្លងក្នុងរយៈពេល 48 ម៉ោង។")
        markup = kb([[("🗂 View / Delete", f"a:bview:{bid}:0")],
                     [("📢 Broadcast History", "a:bch")]])
        try:
            await cq.message.edit_text(summary, reply_markup=markup)
        except Exception:
            await cq.bot.send_message(cq.from_user.id, summary, reply_markup=markup)
        return
    elif act == "panel":
        t, k = panel()
        await show(cq, t, k)
    elif act == "cats":
        rows = [[(f"{c['icon']} {c['name']}", f"a:cat:{c['id']}")] for c in db("SELECT * FROM categories ORDER BY pos,id")]
        await show(cq, card("📂 Categories", "ជ្រើសរើស ឬបង្កើតថ្មី"), kb(rows + [[("➕ New category", "a:catnew")], [("⬅️ Panel", "a:panel")]]))
    elif act == "cat":
        t, k, banner = cat_menu(i)
        await show(cq, t, k, banner)
    elif act in ("up", "down"):
        move(i, -1 if act == "up" else 1)
        t, k, banner = cat_menu(i)
        await show(cq, t, k, banner)
    elif act == "del":
        await show(cq, "⚠️ លុបប្រភេទនេះ និងផលិតផលទាំងអស់?", kb([[("🗑 លុប", f"a:delok:{i}"), ("❌ ទេ", f"a:cat:{i}")]]))
    elif act == "delok":
        run("DELETE FROM stock WHERE product_id IN (SELECT id FROM products WHERE cat_id=?)", (i,))
        run("DELETE FROM products WHERE cat_id=?", (i,))
        run("DELETE FROM categories WHERE id=?", (i,))
        await show(cq, "✅ បានលុប", kb([[("⬅️ Categories", "a:cats")]]))
    elif act == "prod":
        t, k, banner = prod_menu(i)
        await show(cq, t, k, banner)
    elif act == "ptog":
        run("UPDATE products SET active=1-active WHERE id=?", (i,))
        t, k, banner = prod_menu(i)
        await show(cq, t, k, banner)
    elif act == "pdel":
        x = db("SELECT cat_id FROM products WHERE id=?", (i,), one=True)
        run("DELETE FROM stock WHERE product_id=?", (i,))
        run("DELETE FROM products WHERE id=?", (i,))
        t, k, banner = cat_menu(x["cat_id"]) if x else ("✅ បានលុប", kb([[("⬅️ Categories", "a:cats")]]), None)
        await show(cq, t, k, banner)
    elif act in ("closeall", "openall"):
        run("UPDATE products SET active=? WHERE cat_id=?", (0 if act == "closeall" else 1, i))
        t, k, banner = cat_menu(i)
        await show(cq, t, k, banner)
    elif act == "pic":
        run("UPDATE categories SET pic_mode=? WHERE id=?", (p[2], i))
        t, k, banner = cat_menu(i)
        await show(cq, t, k, banner)
    elif act == "toggle":
        put("shop_open", "0" if get("shop_open", "1") == "1" else "1")
        t, k = panel()
        await show(cq, t, k)
    elif act == "stats":
        u = db("SELECT COUNT(*) c FROM users")[0]["c"]
        o = db("SELECT COUNT(*) c, COALESCE(SUM(price),0) s FROM orders")[0]
        d = db("SELECT COUNT(*) c FROM deposits WHERE status='pending'")[0]["c"]
        await show(cq, card("📊 Stats", f"👥 Users: <b>{u}</b>", f"🛍 Orders: <b>{o['c']}</b>", f"💵 Revenue: <b>{usd(o['s'])}</b>",
                            f"⏳ Pending deposits: <b>{d}</b>"), kb([[("⬅️ Panel", "a:panel")]]))
    elif act == "texts":
        await show(cq, "📝 <b>Texts</b>  (🇰🇭 Khmer · 🇬🇧 English)",
                   kb([[("👋 Welcome 🇰🇭", "a:set:welcome"), ("👋 Welcome 🇬🇧", "a:set:welcome_en")],
                       [("💳 Payment 🇰🇭", "a:set:pay_info"), ("💳 Payment 🇬🇧", "a:set:pay_info_en")],
                       [("📖 How to use 🇰🇭", "a:set:help_text"), ("📖 How to use 🇬🇧", "a:set:help_text_en")],
                       [("⬅️ Settings", "a:cfg")]]))
    elif act == "cfg":
        await show(cq, *view_cfg())
    elif act == "bprof":
        t, k = await bot_profile_view(cq.bot)
        await show(cq, t, k)
    elif act == "ords":
        await show(cq, *view_orders())
    elif act == "opg":
        await show(cq, *view_orders(i or 0))
    elif act == "oview":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        found = view_order(str(i or ""), page)
        if not found:
            return await ack(cq, "Order not found", show_alert=True)
        await show(cq, *found)
    elif act == "ost":
        o = db("SELECT * FROM orders WHERE id=?", (i,), one=True)
        if not o:
            return await ack(cq, "Order not found", show_alert=True)
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        cur = o_status(o)
        choices = [
            [("⏳ Pending" + (" ✓" if cur == "pending" else ""), f"a:oset:{i}:pending:{page}"),
             ("📦 Delivered" + (" ✓" if cur == "delivered" else ""), f"a:oset:{i}:delivered:{page}")],
            [("✅ Received" + (" ✓" if cur == "received" else ""), f"a:oset:{i}:received:{page}"),
             ("⚠️ Problem" + (" ✓" if cur == "problem" else ""), f"a:oset:{i}:problem:{page}")],
            [("⬅️ Order", f"a:oview:{i}:{page}")]]
        await show(cq, card(f"🧾 Order #{i}", f"📦 {esc(o['product'])}",
                            f"Current status: {ST_LABEL[cur]}"), kb(choices))
    elif act == "oset":
        new_status = p[3] if len(p) > 3 else ""
        if new_status not in ST_LABEL:
            return await ack(cq, "Invalid status", show_alert=True)
        o = db("SELECT * FROM orders WHERE id=?", (i,), one=True)
        if not o:
            return await ack(cq, "Order not found", show_alert=True)
        previous = o_status(o)
        run("UPDATE orders SET status=?, upd=datetime('now') WHERE id=?", (new_status, i))
        if previous != new_status:
            try:
                await cq.bot.send_message(o["user_id"],
                    card(f"🧾 Order #{i}", f"🆔 Order ID: <code>{order_ref(i)}</code>",
                         f"📦 {esc(o['product'])}", ST_LABEL[new_status]),
                    reply_markup=kb([[("💬 Chat Admin", "live")]]))
            except Exception:
                pass
        page = int(p[4]) if len(p) > 4 and p[4].isdigit() else 0
        await show(cq, *view_order(str(i), page))
    elif act == "deps":
        await show(cq, *view_deps())
    elif act == "bch":
        await show(cq, *view_broadcasts())
    elif act == "bpg":
        await show(cq, *view_broadcasts(i or 0))
    elif act == "bview":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        found = view_broadcast(i, page)
        if not found:
            return await ack(cq, "Broadcast not found", show_alert=True)
        await show(cq, *found)
    elif act == "bcdelete":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        found = view_broadcast(i, page)
        if not found:
            return await ack(cq, "Broadcast not found", show_alert=True)
        await show(cq, card(f"🗑 Delete broadcast #{i}?",
                            "This removes the bot-sent copies from recipients' private chats.",
                            "Telegram only allows this within 48 hours."),
                   kb([[("🗑 Yes, delete", f"a:bcdeleteok:{i}:{page}", "danger")],
                       [("⬅️ Back", f"a:bview:{i}:{page}")]]))
    elif act == "bcdeleteok":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        batch = db("SELECT id FROM broadcasts WHERE id=?", (i,), one=True)
        if not batch:
            return await ack(cq, "Broadcast not found", show_alert=True)
        copies = db("SELECT id, user_id, message_id FROM broadcast_copies "
                    "WHERE broadcast_id=? ORDER BY id", (i,))
        await ack(cq, "🗑 Deleting broadcast copies…")
        try:
            await cq.message.edit_text(f"🗑 កំពុងលុបច្បាប់ចម្លងរបស់ Broadcast #{i}…")
        except Exception:
            pass
        deleted_now = failed = 0
        for copy in copies:
            try:
                await cq.bot.delete_message(chat_id=copy["user_id"], message_id=copy["message_id"])
                run("DELETE FROM broadcast_copies WHERE id=?", (copy["id"],))
                deleted_now += 1
            except Exception as e:
                failed += 1
                logging.info("could not delete broadcast copy %s for user %s: %s",
                             copy["message_id"], copy["user_id"], e)
            await asyncio.sleep(0.05)
        found = view_broadcast(i, page)
        if found:
            detail, markup = found
            result = card("🗑 Broadcast deletion",
                          f"✅ Deleted now: <b>{deleted_now}</b>",
                          f"⚠️ Could not delete: <b>{failed}</b>",
                          "ច្បាប់ចម្លងដែលមិនអាចលុបបាន អាចលើស 48 ម៉ោង ឬអ្នកទទួលមិនអាចចូលបាន។",
                          "", detail)
            try:
                await cq.message.edit_text(result, reply_markup=markup)
            except Exception:
                await cq.bot.send_message(cq.from_user.id, result, reply_markup=markup)
        return
    elif act == "bcedit":
        await state.set_state(Adm.wait)
        await state.update_data(act="bc")
        await show(cq, ASK["bc"] + "\n\n/cancel",
                   kb([[("🗂 Broadcast History", "a:bch")]]))
    elif act == "bccancel":
        await show(cq, "❌ Broadcast draft cancelled.",
                   kb([[("🗂 Broadcast History", "a:bch")], [("⬅️ Admin Panel", "a:panel")]]))
    elif act == "dpg":
        status = p[3] if len(p) > 3 else "all"
        await show(cq, *view_deps(i or 0, status))
    elif act == "dfilter":
        await show(cq, *view_deps(0, arg or "all"))
    elif act == "dview":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        status = p[4] if len(p) > 4 else "all"
        found = view_deposit(i, page, status)
        if not found:
            return await ack(cq, "Deposit not found", show_alert=True)
        await show(cq, *found)
    elif act in ("dok", "dno"):
        d = await resolve_deposit(cq.bot, i, act == "dok")
        if not d:
            return await ack(cq, "ដំណើរការរួចហើយ", show_alert=True)
        await ack(cq, "✅ APPROVED" if act == "dok" else "❌ REJECTED")
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        status = p[4] if len(p) > 4 else "all"
        await show(cq, *view_deps(page, status))
    elif act == "dpic":
        r = db("SELECT * FROM deposits WHERE id=?", (i,), one=True)
        if not (r and r["photo"]):
            return await ack(cq, "No receipt saved", show_alert=True)
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        status = p[4] if len(p) > 4 else "all"
        await cq.bot.send_photo(cq.from_user.id, r["photo"],
                                caption=card(f"💲 Deposit #{i}", f"💵 {usd(r['amount'])}",
                                             f"Status: {esc(r['status'])}"),
                                reply_markup=kb([[("⬅️ Deposit", f"a:dview:{i}:{page}:{status}")]]))
    elif act == "qrview":
        if not get("qr_photo"):
            return await ack(cq, "No QR set", show_alert=True)
        await cq.bot.send_photo(cq.from_user.id, get("qr_photo"), caption="💳 Payment QR")
    elif act == "usrs":
        await show(cq, *view_users())
    elif act == "upg":
        await show(cq, *view_users(i or 0))
    elif act == "uv":
        page = int(p[3]) if len(p) > 3 and p[3].isdigit() else 0
        u = db("SELECT * FROM users WHERE id=?", (i,), one=True)
        if not u:
            return await ack(cq, "User not found", show_alert=True)
        await show(cq, *view_user_record(u, page))
    elif act in ("badd", "bdec"):
        u = db("SELECT id FROM users WHERE id=?", (i,), one=True)
        if not u:
            return await ack(cq, "User not found", show_alert=True)
        await state.set_state(Adm.wait)
        await state.update_data(act=act, id=i)
        await show(cq, ASK[act] + "\n\n/cancel", None)
    elif act == "chs":
        await show(cq, *view_channels())
    elif act == "chdel":
        set_channels([c for c in get_channels() if c["id"] != i])
        await show(cq, *view_channels())
    elif act == "adms":
        await show(cq, *view_admins())
    elif act == "admdel":
        if i in ADMINS and i not in ENV_ADMINS:
            ADMINS.discard(i)
            set_db_admins(ADMINS - ENV_ADMINS)
        await show(cq, *view_admins())
    elif act == "dlang":
        await show(cq, *view_dlang())
    elif act == "dlset":
        if arg in LANGS:
            put("default_lang", arg)
        await show(cq, *view_dlang())
    elif act in ("pchk", "pman"):
        run(f"UPDATE products SET {'check_mode' if act == 'pchk' else 'manual'}=1-COALESCE({'check_mode' if act == 'pchk' else 'manual'},0) WHERE id=?", (i,))
        t, k, banner = prod_menu(i)
        await show(cq, t, k, banner)
    elif act == "odone":
        o = await deliver_order(cq.bot, i)
        await ack(cq, "✅ Delivered — admin controls the order status" if o else "Already delivered")
        await show(cq, *view_orders())
    elif act == "nt":
        await show(cq, *view_nt())
    elif act == "nte":
        await show(cq, *view_nte("adm" if arg == "adm" else i))
    elif act in ("ntt", "nta"):
        target = "adm" if arg == "adm" else i
        cur = events_of(target)
        if act == "ntt":
            cur = cur ^ {p[3]} if p[3] in EVENTS else cur
        else:
            cur = set(EVENTS) if p[3] == "1" else set()
        set_events(target, cur)
        await show(cq, *view_nte(target))
    elif act == "pe":
        pe_set_on(not PE_ON)
        t, k = panel()
        await show(cq, t, k)
        await cq.bot.send_message(cq.from_user.id, pe_state_msg(), reply_markup=main_kb(cq.from_user.id))
    elif act in ASK:
        await state.set_state(Adm.wait)
        await state.update_data(act=act, id=i if act != "set" else arg)
        await show(cq, ASK[act] + "\n\n/cancel", None)
    await ack(cq)


@admin_router.message(Adm.wait, IS_ADMIN)
async def adm_input(m: Message, state: FSMContext):
    d = await state.get_data()
    act, i = d["act"], d.get("id")
    t = (m.text or m.caption or "").strip()
    back, msg = "a:panel", "✅ រួចរាល់"
    try:
        if act == "bname":
            value = "" if t == "-" else t
            if len(value) > 64:
                raise ValueError("name length")
            await m.bot.set_my_name(name=value)
            msg, back = "✅ បានកែឈ្មោះ bot", "a:bprof"
        elif act == "babout":
            value = "" if t == "-" else t
            if len(value) > 120:
                raise ValueError("about length")
            await m.bot.set_my_short_description(short_description=value)
            msg, back = "✅ បានកែ About", "a:bprof"
        elif act == "bdesc":
            value = "" if t == "-" else t
            if len(value) > 512:
                raise ValueError("description length")
            await m.bot.set_my_description(description=value)
            msg, back = "✅ បានកែ Description", "a:bprof"
        elif act == "bphoto":
            if not m.photo:
                raise ValueError("photo required")
            remote = await m.bot.get_file(m.photo[-1].file_id)
            if not remote.file_path:
                raise ValueError("photo file unavailable")
            data = BytesIO()
            await m.bot.download_file(remote.file_path, destination=data)
            await m.bot.set_my_profile_photo(
                InputProfilePhotoStatic(photo=BufferedInputFile(data.getvalue(), filename="bot-profile.jpg")))
            msg, back = "✅ បានកែរូប Profile របស់ bot", "a:bprof"
        elif act == "bcommands":
            records = [row for row in parse_profile_commands(t) if row["command"] != "cancel"]
            km_commands = [BotCommand(command=row["command"], description=row["km"]) for row in records]
            en_commands = [BotCommand(command=row["command"], description=row["en"]) for row in records]
            await m.bot.set_my_commands(km_commands)
            await m.bot.set_my_commands(en_commands, language_code="en")
            put("bot_commands", json.dumps(records, ensure_ascii=False))
            msg, back = "✅ បានកែ Commands (រក្សាទុកសម្រាប់ពេល restart ផងដែរ; /cancel មិនបង្ហាញក្នុង Menu)", "a:bprof"
        elif act == "catnew":
            if not t:
                raise ValueError("name")
            cid = run("INSERT INTO categories(name,pos) VALUES(?,(SELECT COALESCE(MAX(pos),0)+1 FROM categories))", (t,))
            back = f"a:cat:{cid}"
        elif act == "ren":
            run("UPDATE categories SET name=? WHERE id=?", (t, i)); back = f"a:cat:{i}"
        elif act == "ico":
            run("UPDATE categories SET icon=? WHERE id=?", (t, i)); back = f"a:cat:{i}"
        elif act == "ban":
            fid = m.photo[-1].file_id if m.photo else None
            run("UPDATE categories SET banner=? WHERE id=?", (fid, i)); back = f"a:cat:{i}"
        elif act == "note":
            run("UPDATE categories SET note=? WHERE id=?", (None if t == "-" else t, i)); back = f"a:cat:{i}"
        elif act == "pnew":
            name, price, *desc = [s.strip() for s in t.split("|")]
            price = parse_price(price)
            if not name or not math.isfinite(price) or price < 0:
                raise ValueError("product")
            run("INSERT INTO products(cat_id,name,price,descr) VALUES(?,?,?,?)", (i, name, round(price, 2), " ".join(desc)))
            back = f"a:cat:{i}"
        elif act == "pprice":
            price = parse_price(t)
            if not math.isfinite(price) or price < 0:
                raise ValueError("price")
            run("UPDATE products SET price=? WHERE id=?", (round(price, 2), i)); back = f"a:prod:{i}"
        elif act == "pstock":
            lines = [s.strip() for s in t.splitlines() if s.strip()]
            unlimited = {"unlimited", "infinite", "infinity", "∞"}
            if any(s.casefold() in unlimited for s in lines):
                if len(lines) != 1:
                    raise ValueError("unlimited must be the only line")
                run("DELETE FROM stock WHERE product_id=? AND lower(trim(content)) IN "
                    "('unlimited','infinite','infinity','∞')", (i,))
                run("UPDATE products SET manual=1 WHERE id=?", (i,))
                msg = "♾️ Unlimited stock enabled — orders will be delivered manually by Admin."
            else:
                if not lines:
                    raise ValueError("stock")
                for s in lines:
                    run("INSERT INTO stock(product_id,content) VALUES(?,?)", (i, s))
                msg = f"✅ Added {len(lines)} items"
            back = f"a:prod:{i}"
        elif act == "pban":
            fid = m.photo[-1].file_id if m.photo else None
            run("UPDATE products SET banner=? WHERE id=?", (fid, i)); back = f"a:prod:{i}"
        elif act in ("bal", "baldec", "badd", "bdec"):
            if act in ("badd", "bdec"):
                uid = int(i)
                amt = parse_price(t)
            else:
                uid_text, amt_text = t.split()
                uid = int(uid_text)
                amt = parse_price(amt_text)
            if t.strip().startswith("-") or not math.isfinite(amt) or amt <= 0:
                raise ValueError("amount")
            if act in ("baldec", "bdec"):
                result = deduct_balance(uid, amt)
                if result == "missing":
                    return await m.answer("❌ រកមិនឃើញ user ID នេះ (user ត្រូវតែធ្លាប់ /start bot)")
                if result == "insufficient":
                    return await m.answer("❌ សមតុល្យ user មិនគ្រប់សម្រាប់ដកចំនួននេះទេ។")
                change = f"-{usd(amt)}"
            else:
                if not add_balance(uid, amt):
                    return await m.answer("❌ រកមិនឃើញ user ID នេះ (user ត្រូវតែធ្លាប់ /start bot)")
                change = f"+{usd(amt)}"
            current = db("SELECT balance FROM users WHERE id=?", (uid,), one=True)
            bg(notify("balance", card("💰 Balance adjusted", f"👤 {who_id(uid)}",
                                      f"💵 {change} · balance now {usd(current['balance'])}",
                                      f"By: {who(m.from_user)}"), admins=False))
            try:
                await m.bot.send_message(uid, f"💰 សមតុល្យរបស់អ្នកត្រូវបានកែប្រែ {change}\nសមតុល្យថ្មី: {usd(current['balance'])}")
            except Exception:
                pass
            back = f"a:uv:{uid}" if act in ("badd", "bdec") else "a:usrs"
        elif act == "qr":
            fid = m.photo[-1].file_id if m.photo else None
            if not fid and t != "-":
                raise ValueError("qr")
            put("qr_photo", fid or ""); back = "a:cfg"
        elif act == "contact":
            if t != "-" and not re.fullmatch(r"@?[A-Za-z0-9_]{4,32}|https?://\S+", t):
                raise ValueError("contact")
            put("contact_admin", "" if t == "-" else t); back = "a:cfg"
        elif act == "chnew":
            fo = getattr(m, "forward_origin", None)
            ch = getattr(fo, "chat", None) or getattr(m, "forward_from_chat", None)
            if ch:
                ref = ch.id
            elif t.lstrip("-").isdigit():
                ref = int(t)
            elif t:
                ref = "@" + t.split("t.me/")[-1].strip("/@ ")
            else:
                raise ValueError("channel")
            try:
                chat = await m.bot.get_chat(ref)
                await m.bot.send_message(chat.id, f"✅ <b>{esc(SHOP)}</b> connected — order and deposit alerts will appear here.")
            except Exception as e:
                return await m.answer(f"❌ Cannot post to that channel ({esc(e)}).\nMake sure the bot is an administrator "
                                      "with permission to post messages, then send it again. (/cancel)")
            set_channels([c for c in get_channels() if c["id"] != chat.id] + [{"id": chat.id, "title": chat.title or str(chat.id)}])
            back = "a:chs"
        elif act == "admadd":
            ADMINS.add(int(t)); set_db_admins(ADMINS - ENV_ADMINS); back = "a:adms"
        elif act == "ufind":
            found = view_user(t)
            if not found:
                return await m.answer("❌ User not found (they must have started the bot). /cancel")
            msg, markup = found
            await state.clear()
            return await m.answer(msg, reply_markup=markup)
        elif act == "ofind":
            found = view_order(t)
            if not found:
                return await m.answer("❌ Order មិនឃើញទេ។ ផ្ញើ 3, #3 ឬ CS-000003 ដើម្បីស្វែងរកម្ដងទៀត។ /cancel")
            msg, markup = found
            await state.clear()
            return await m.answer(msg, reply_markup=markup)
        elif act == "dfind":
            found = find_deposit(t)
            if not found:
                return await m.answer("❌ Deposit មិនឃើញទេ។ សូមផ្ញើលេខ Deposit ID ឧ. 25 ឬ #25 ម្ដងទៀត។ /cancel")
            msg, markup = found
            await state.clear()
            return await m.answer(msg, reply_markup=markup)
        elif act == "clive":
            q = t.strip().lstrip("@")
            if q.isdigit():
                customer = db("SELECT * FROM users WHERE id=?", (int(q),), one=True)
            else:
                customer = db("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (q,), one=True)
            if not customer:
                return await m.answer("❌ រកអតិថិជនមិនឃើញទេ។ សូមផ្ញើ Telegram ID ឬ @username ម្ដងទៀត។ /cancel")
            uid = int(customer["id"])
            SUPPORT.add(uid)
            SUPPORT_CTX.pop(uid, None)
            try:
                await m.bot.send_message(uid,
                    card("💬 Live Chat", "Admin ចាប់ផ្ដើមជជែកផ្ទាល់ជាមួយអ្នក។",
                         "ផ្ញើសារមកទីនេះ ដើម្បីឆ្លើយតប។"))
            except Exception:
                SUPPORT.discard(uid)
                return await m.answer("❌ មិនអាចផ្ញើសារទៅអតិថិជនបានទេ។ ពិនិត្យ ID ហើយឱ្យគាត់ /start bot មុន។")
            await state.set_state(Adm.live)
            await state.update_data(uid=uid, live_uid=uid)
            return await m.answer(
                card("💬 Live Chat", f"ជជែកជាមួយ {who_parts(uid, customer['name'], customer['username'])}",
                     "សរសេរសារបន្ទាប់នៅទីនេះ។ សាររបស់អតិថិជននឹងបញ្ជូនមក Admin ដោយស្វ័យប្រវត្តិ។"),
                reply_markup=kb([[("❌ End Chat", "ale:end")]]))
        elif act == "set":
            html_t = (m.html_text or "").strip()
            if not html_t:
                raise ValueError("text")
            put(i, html_t)
        elif act == "bc":
            preview = (m.text or m.caption or f"[{m.content_type}]").strip()
            await state.update_data(act="bc_confirm", bc_chat_id=m.chat.id,
                                    bc_message_id=m.message_id, bc_preview=preview[:700])
            recipients = db("SELECT COUNT(*) c FROM users")[0]["c"]
            return await m.answer(
                card("📢 Broadcast preview",
                     "ពិនិត្យសារដែលអ្នកទើបផ្ញើនៅខាងលើ។",
                     f"👥 Recipients: <b>{recipients}</b>",
                     "ចុច Confirm ដើម្បីផ្ញើទៅភ្ញៀវទាំងអស់។ បើសរសេរខុស ចុច Edit ឬ Cancel។"),
                reply_markup=kb([[("✅ Confirm send", "a:bcsend", "success")],
                                 [("✏️ Edit", "a:bcedit"), ("❌ Cancel", "a:bccancel")],
                                 [("🗂 Broadcast History", "a:bch")]]))
    except TelegramBadRequest as e:
        logging.exception("Telegram rejected admin input (act=%s)", act)
        return await m.answer(f"❌ Telegram មិនអនុញ្ញាតការកែនេះទេ: <code>{esc(str(e)[:250])}</code>\nសាកម្ដងទៀត ឬ /cancel")
    except Exception:
        logging.exception("admin input failed (act=%s)", act)
        hint = FORMAT_HINT.get(act)
        return await m.answer("❌ ទម្រង់មិនត្រឹមត្រូវ សូមពិនិត្យដែនកំណត់/ទម្រង់ ហើយសាកម្ដងទៀត (/cancel)"
                              + (f"\n\nឧទាហរណ៍: <code>{hint}</code>" if hint else ""))
    await state.clear()
    await m.answer(msg, reply_markup=kb([[("⬅️ ត្រឡប់", back)]]))


# ==============================================================================
# 11. HANDLERS: PREMIUM EMOJI (/emoji)
# ==============================================================================
emoji_router = Router()

EMOJI_HELP = ("✨ <b>Premium emoji</b>\n\n"
              "Emoji ទាំងអស់ត្រូវបានដាក់ចូលពី <code>Emoji_Premium.json</code> ដោយស្វ័យប្រវត្តិ (កែឯកសារ → bot ផ្ទុកថ្មីខ្លួនឯង)។\n"
              "ចង់ប្តូរ icon ណាមួយ → ផ្ញើសារមួយដែលមាន <b>premium emoji</b> មកឥឡូវនេះ (ច្រើនក៏បាន)។\n\n"
              "<code>/emoji list</code> · <code>/emoji test</code> · <code>/emoji on</code> · <code>/emoji off</code>\n"
              "<code>/emoji reload</code> · <code>/emoji clear 🛒</code> · <code>/emoji clear all</code>\n"
              "ឬដាក់ដោយ ID: <code>/emoji 🛒 5368324170671202286</code>\n/cancel បោះបង់")


def pe_learn(m):
    """[(normal emoji, custom emoji id)] found in an admin message."""
    src = m.text or m.caption or ""
    ents = [e for e in (m.entities or m.caption_entities or []) if e.type == "custom_emoji"]
    return [(c, e.custom_emoji_id) for e in ents if (c := e.extract_from(src).strip())]


def pe_list_text():
    rows = [f"{g} → <b>{esc(PE_SRC.get(g, '?'))}</b> · <code>{i}</code>"
            for g, i in sorted(PE.items(), key=lambda x: (PE_SRC.get(x[0]) == "custom", str(PE_SRC.get(x[0]))))]
    miss, unused = pe_report()
    head = f"✨ <b>Premium emoji: {pe_status()}</b> · {len(PE)} emoji"
    foot = []
    if not PE_FILE.exists():
        foot.append(f"⚠️ រកមិនឃើញ <code>{PE_FILE.name}</code> នៅជាប់ bot.py")
    if miss:
        foot.append("⚠️ គ្មាន ID ក្នុង JSON: " + ", ".join(miss))
    if unused:
        foot.append("ℹ️ Key មិនបានប្រើ: " + ", ".join(unused))
    return ("\n\n".join([head, "\n".join(rows) or "(គ្មាន)"] + foot))[:3900]


@emoji_router.message(Command("emoji"), IS_ADMIN)
async def emoji_cmd(m: Message, state: FSMContext, command: CommandObject):
    await reset(m, state)
    a = (command.args or "").split()
    cmd = a[0].lower() if a else ""
    if cmd in ("on", "off"):
        pe_set_on(cmd == "on")
        return await m.answer(pe_state_msg(), reply_markup=main_kb(m.from_user.id))
    if cmd == "list":
        return await m.answer(pe_list_text())
    if cmd == "reload":
        pe_load()
        return await m.answer(f"✅ Reload រួចរាល់ · {len(PE)} emoji")
    if cmd == "test":
        global _PE_PROBE_AT
        if not PE_ON:
            return await m.answer("Premium Emoji: OFF — /emoji on")
        _PE_PROBE_AT = 0.0
        sent = await m.answer(
            card("✨ Premium emoji test", "🛒 ✅ ❌ 💲 ✈️ 🧑‍🚀 📊 💰", "",
                 "បើឃើញ emoji ធម្មតា → Telegram មិនទទួល premium emoji"),
            reply_markup=kb([[("🛒 Products", "noop"), ("✅ OK", "noop", "success"), ("❌ Cancel", "noop", "danger")]]))
        n = sum(1 for e in (getattr(sent, "entities", None) or []) if getattr(e, "type", None) == "custom_emoji")
        if n:
            return await m.answer(f"✅ Telegram ទទួល premium emoji ({n}) — ដំណើរការ។ "
                                  "បើអ្នកនៅតែមិនឃើញ icon ផ្ញើ /emoji off")
        return await m.answer(
            "⚠️ Telegram មិនបង្ហាញ premium emoji ទេ។\n\n"
            "មូលហេតុ៖ គណនី Telegram ដែលបង្កើត bot នេះក្នុង @BotFather (owner) មិនមាន <b>Telegram Premium</b> សកម្ម "
            "(ឬ bot មិនមាន Fragment username)។\n\n"
            "ដំណោះស្រាយ៖ បើក Premium លើគណនី owner។ bot ពិនិត្យម្តងទៀតដោយស្វ័យប្រវត្តិរៀងរាល់ ១០ នាទី ឬផ្ញើ /emoji test។\n"
            "ពេលនេះ bot ប្រើ emoji ធម្មតា ដូច្នេះប៊ូតុងមិនបាត់ icon ទេ។")
    if cmd == "clear":
        if len(a) > 1 and a[1].lower() != "all":
            run("DELETE FROM settings WHERE k=?", ("pe:" + norm(a[1]),))
        else:
            run("DELETE FROM settings WHERE k LIKE 'pe:%'")
        pe_load()
        return await m.answer("✅ លុប override រួចរាល់ — ត្រឡប់ទៅប្រើ Emoji_Premium.json")
    if len(a) == 2 and pe_id(a[1]):
        pe_save([(a[0], a[1])])
        return await m.answer(f"✅ {a[0]} → <code>{pe_id(a[1])}</code>")
    await state.set_state(Adm.emoji)
    await m.answer(EMOJI_HELP)


@emoji_router.message(Adm.emoji, IS_ADMIN)
async def emoji_recv(m: Message, state: FSMContext):
    pairs = pe_learn(m)
    if not pairs:
        return await m.answer("❌ មិនមាន premium emoji ក្នុងសារ — សូមផ្ញើ premium emoji (/cancel បោះបង់)")
    pe_save(pairs)
    await state.clear()
    await m.answer(f"✅ រក្សាទុក {len(pairs)} premium emoji\n" + " ".join(c for c, _ in pairs))


# Premium Emoji ON: an admin who sends a premium emoji (outside any other flow) teaches the bot that icon.
@emoji_router.message(StateFilter(None), F.chat.type == "private", IS_ADMIN,
                      F.func(lambda m: PE_ON and m.from_user.id not in SUPPORT and bool(pe_learn(m))))
async def emoji_auto(m: Message):
    pairs = pe_learn(m)
    pe_save(pairs)
    await m.answer(f"✅ រៀន {len(pairs)} premium emoji\n" + " ".join(c for c, _ in pairs)
                   + "\n\n<code>/emoji clear all</code> ដើម្បីត្រឡប់ទៅ Emoji_Premium.json")


# ==============================================================================
# 12. HANDLERS: SUPPORT (MUST STAY LAST)
# ==============================================================================
support_router = Router()


@support_router.callback_query(F.data == "ale:end", IS_ADMIN)
async def admin_live_end(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    uid = data.get("live_uid")
    await state.clear()
    if uid:
        await close_customer_live_chat(int(uid), cq.bot, "✅ Admin បានបញ្ចប់ Live Chat។")
    try:
        await cq.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await ack(cq, "Chat ended")


@support_router.callback_query(F.data.startswith("al:"), IS_ADMIN)
async def admin_live_open(cq: CallbackQuery, state: FSMContext):
    uid = int(cq.data[3:])
    customer = db("SELECT id, name, username FROM users WHERE id=?", (uid,), one=True)
    if not customer:
        return await ack(cq, "Customer not found", show_alert=True)
    previous = (await state.get_data()).get("live_uid")
    await state.clear()
    if previous and int(previous) != uid and int(previous) in SUPPORT:
        await close_customer_live_chat(int(previous), cq.bot, "✅ Admin បានបញ្ចប់ Live Chat។")
    SUPPORT.add(uid)
    await state.set_state(Adm.live)
    await state.update_data(uid=uid, live_uid=uid)
    await cq.bot.send_message(
        cq.from_user.id,
        card("💬 Live Chat", f"ជជែកជាមួយ {who_parts(uid, customer['name'], customer['username'])}",
             "សរសេរសារបន្ទាប់នៅទីនេះ។ សាររបស់អតិថិជននឹងបញ្ជូនមក Admin ដោយស្វ័យប្រវត្តិ។"),
        reply_markup=kb([[("❌ End Chat", "ale:end")]]))
    await ack(cq, "Live Chat opened")


@support_router.callback_query(F.data.startswith("sr:"), IS_ADMIN)
async def sup_reply(cq: CallbackQuery, state: FSMContext):
    uid, _, oid = cq.data[3:].partition(":")
    previous = (await state.get_data()).get("live_uid")
    await state.clear()
    if previous and int(previous) in SUPPORT:
        await close_customer_live_chat(int(previous), cq.bot, "✅ Admin បានបញ្ចប់ Live Chat។")
    await state.set_state(Adm.reply)
    await state.update_data(uid=int(uid), oid=int(oid) if oid.isdigit() else None)
    await cq.bot.send_message(cq.from_user.id, "↩️ សរសេរចម្លើយ (/cancel បោះបង់)")
    await ack(cq)


@support_router.callback_query(F.data.startswith("se:"), IS_ADMIN)
async def sup_end(cq: CallbackQuery):
    uid = int(cq.data[3:])
    SUPPORT.discard(uid)
    SUPPORT_CTX.pop(uid, None)
    try:
        await cq.bot.send_message(uid, "✅ Support បានបញ្ចប់ អរគុណ!")
    except Exception:
        pass
    try:
        await cq.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await ack(cq, "Chat ended")


@support_router.message(Adm.live, IS_ADMIN)
async def admin_live_send(m: Message, state: FSMContext):
    data = await state.get_data()
    uid = int(data.get("live_uid") or 0)
    if not uid:
        await state.clear()
        return await m.answer("❌ មិនមាន Live Chat កំពុងបើកទេ។")
    if uid not in SUPPORT:
        await state.clear()
        return await m.answer("ℹ️ អតិថិជនបានបញ្ចប់ Live Chat ហើយ។")
    try:
        await m.copy_to(uid)
        await m.answer("✅ បានផ្ញើ។ អ្នកអាចសរសេរសារបន្ត ឬចុច End Chat។",
                       reply_markup=kb([[("❌ End Chat", "ale:end")]]))
    except Exception:
        await m.answer("❌ ផ្ញើសារទៅអតិថិជនមិនបានទេ។")


@support_router.message(Adm.reply, IS_ADMIN)
async def sup_send(m: Message, state: FSMContext):
    d = await state.get_data()
    uid, oid = d["uid"], d.get("oid")
    await state.clear()
    try:
        await m.copy_to(uid, reply_markup=kb([[("💬 Reply", f"oc:{oid}" if oid else "live")]]))
        await m.answer("✅ បានផ្ញើ")
    except Exception:
        await m.answer("❌ ផ្ញើមិនបាន")


@support_router.message(F.chat.type == "private", F.func(lambda m: m.from_user.id in SUPPORT))
async def sup_fwd(m: Message):
    u = m.from_user
    uname = f" · @{esc(u.username)}" if u.username else ""
    ctx = SUPPORT_CTX.get(u.id)
    o = db("SELECT product FROM orders WHERE id=?", (ctx,), one=True) if ctx else None
    head = f"💬 {who(u)}" + (f"\n🧾 Order #{ctx} · {esc(o['product'])}" if o else "")
    markup = kb([[("↩️ Reply", f"sr:{u.id}:{ctx}" if o else f"sr:{u.id}", "success"),
                  ("💬 Live Chat", f"al:{u.id}"), ("❌ End chat", f"se:{u.id}", "danger")]])
    if m.text:
        bg(notify("support", f"{head}\n\n{esc(m.text)}", admins=False))
    for adm in ADMINS:
        try:
            if m.text:
                await m.bot.send_message(adm, f"{head}\n\n{esc(m.text)}", reply_markup=markup)
            elif m.content_type in ("photo", "video", "audio", "voice", "document", "animation"):
                cap = head + (f"\n\n{esc(m.caption)}" if m.caption else "")
                await m.copy_to(adm, caption=cap, reply_markup=markup)
            else:
                await m.bot.send_message(adm, head)
                await m.copy_to(adm, reply_markup=markup)
        except Exception:
            pass


# ==============================================================================
# 13. ENTRY POINT
# ==============================================================================
async def on_error(event: ErrorEvent):
    logging.error("Unhandled error", exc_info=event.exception)
    upd = event.update
    try:
        if upd.callback_query:
            await upd.callback_query.answer("❌ មានបញ្ហា សូមព្យាយាមម្តងទៀត", show_alert=True)
        elif upd.message:
            await upd.message.answer("❌ មានបញ្ហា សូមព្យាយាមម្តងទៀត")
    except Exception:
        pass
    return True


async def main():
    global BOT
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not TOKEN:
        raise SystemExit("❌ Set BOT_TOKEN in .env")
    if not ADMINS:
        logging.warning("ADMIN_IDS is empty - nobody can use the admin panel or approve deposits")
    init_db()
    ADMINS.update(db_admins())
    pe_load()
    pe_startup_log()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    bot.session.middleware(PremiumEmoji())
    BOT = bot
    try:
        me_info = await bot.get_me()
        logging.info("Bot started: @%s", me_info.username)
    except Exception as e:
        await bot.session.close()
        raise SystemExit(f"❌ BOT_TOKEN invalid or no internet: {e}")
    try:
        km_commands, en_commands = command_sets()
        await bot.set_my_commands(km_commands)
        await bot.set_my_commands(en_commands, language_code="en")
    except Exception as e:
        logging.warning("commands not set: %s", e)
    try:  # remove the old "🛍 SHOP" menu button next to the message box
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception as e:
        logging.warning("menu button not reset: %s", e)
    bg(pe_probe(bot))
    dp = Dispatcher()
    dp.errors.register(on_error)
    dp.include_routers(user_router, shop_router, deposit_router, admin_router, emoji_router, support_router)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit) as e:
        if isinstance(e, SystemExit) and e.code:
            print(e.code)
