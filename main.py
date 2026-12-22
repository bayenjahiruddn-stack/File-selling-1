import asyncio
import html
import io
import json
import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    ChatJoinRequest,
    ChatMemberUpdated,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiohttp import web
from dotenv import load_dotenv

load_dotenv(override=False)

# ==============================================================================
# 1. CONFIGURATION & PATHS
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = (os.getenv("DATA_DIR") or BASE_DIR).strip()
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "file_sell_bot.db")
BACKUP_DB_PATH = os.path.join(DATA_DIR, "file_sell_bot_backup.db")
QR_IMAGE_PATH = os.path.join(BASE_DIR, "payment_qr.png")
LOG_PATH = os.path.join(BASE_DIR, "file_sell_bot.log")
AUTO_BACKUP_INTERVAL = 300

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()
try:
    ADMIN_ID = int((os.getenv("ADMIN_ID") or "0").strip())
except (TypeError, ValueError):
    ADMIN_ID = 0

DEFAULT_OWNER_USERNAME = (os.getenv("OWNER_USERNAME") or "@YourOwnerUsername").strip()

BUTTON_SLOTS = {
    "btn_store": {"text": "PRODUCT STORE", "emoji": "🛍️", "custom_emoji_id": "", "style": "success"},
    "btn_deposit": {"text": "ADD BALANCE", "emoji": "💰", "custom_emoji_id": "", "style": "primary"},
    "btn_refer": {"text": "REFER TO EARN", "emoji": "🚀", "custom_emoji_id": "", "style": "success"},
    "btn_tutorial": {"text": "TUTORIALS", "emoji": "📽️", "custom_emoji_id": "", "style": "primary"},
    "btn_profile": {"text": "MY PROFILE", "emoji": "👤", "custom_emoji_id": "", "style": "primary"},
    "btn_support": {"text": "SUPPORT", "emoji": "🆘", "custom_emoji_id": "", "style": "danger"},
    "btn_demo": {"text": "DEMO VIDEO", "emoji": "📺", "custom_emoji_id": "", "style": "danger"},
    "btn_coupon": {"text": "REDEEM COUPON", "emoji": "🔥", "custom_emoji_id": "", "style": "primary"},
    "btn_back": {"text": "BACK", "emoji": "◀️", "custom_emoji_id": "", "style": "danger"},
}

DEFAULT_MENU_LAYOUT: List[List[str]] = [
    ["btn_store"],
    ["btn_deposit", "btn_refer"],
    ["btn_tutorial", "btn_profile"],
    ["btn_support"],
    ["btn_coupon"],
]

DEFAULT_WELCOME = (
    "✨ <b>Welcome to {bot_title}!</b>\n\n"
    "👤 <b>Name:</b> {name}\n"
    "🆔 <b>ID:</b> <code>{user_id}</code>\n"
    "💰 <b>Balance:</b> {balance}\n"
    "🪙 <b>Coins:</b> {coins}\n"
    "👑 <b>Owner:</b> {owner}\n\n"
    "Neeche se koi option select karo:"
)

DEFAULT_TUTORIAL = (
    "📖 <b>Bot Use Karne Ka Tarika (Tutorial)</b>\n\n"
    "1️⃣ <b>Join Channels:</b> Sab required channels join karo, phir VERIFY dabao.\n"
    "2️⃣ <b>ADD BALANCE 💰:</b> Amount daalo, UPI link / QR check karo, pay karo, aur UTR + screenshot bhejo.\n"
    "3️⃣ <b>REFER TO EARN 🚀:</b> Link share karke coins kamao aur coin store se product/method lo.\n"
    "4️⃣ <b>REDEEM COUPON 🔥:</b> Valid coupon redeem karke instant cash ya coin pao.\n"
    "5️⃣ <b>PRODUCT STORE 🛍️:</b> Pehle DEMO VIDEO 📺 dekho, phir purchase confirm karo."
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
logger = logging.getLogger("FileSellingBot")

if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN":
    raise RuntimeError("BOT_TOKEN missing! Render Environment variable mein valid token set karo.")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()


def fmt_inr(amount: float) -> str:
    return f"₹{float(amount or 0.0):,.2f}"


def fmt_coins(coins: float) -> str:
    val = float(coins or 0.0)
    return f"{int(val)} 🪙" if val.is_integer() else f"{val:.2f} 🪙"


def format_product_price_label(price: float, coin_price: float) -> str:
    p = float(price or 0.0)
    c = float(coin_price or 0.0)
    if p > 0 and c > 0:
        return f"{fmt_inr(p)} | {fmt_coins(c)}"
    if c > 0:
        return fmt_coins(c)
    if p > 0:
        return fmt_inr(p)
    return ""


def esc(val: Any) -> str:
    return html.escape(str(val or ""))


def normalize_username_url(raw: str) -> Optional[str]:
    val = (raw or "").strip()
    if not val:
        return None
    if val.startswith(("https://t.me/", "http://t.me/")):
        return val
    handle = val.lstrip("@").strip()
    if not handle:
        return None
    return f"https://t.me/{handle}"


def normalize_link(raw: str) -> str:
    val = (raw or "").strip()
    if not val or val.lower() in {"none", "no", "skip", "-"}:
        return ""
    if val.startswith("@"):
        return f"https://t.me/{val.lstrip('@')}"
    if val.startswith(("http://", "https://")):
        rest = val.split("://", 1)[1]
        if "." not in rest and "/" not in rest:
            return f"https://t.me/{rest}"
        return val
    if "." not in val and "/" not in val:
        return f"https://t.me/{val}"
    return f"https://{val}"


def is_valid_tg_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    host_part = u.split("://", 1)[1].split("/", 1)[0]
    return "." in host_part


def build_upi_intent(upi_id: str, payee_name: str, amount: float, note: str) -> str:
    upi_clean = (upi_id or "").strip()
    if not upi_clean:
        return ""
    return (
        f"upi://pay?pa={quote(upi_clean)}&pn={quote(payee_name[:40])}"
        f"&am={float(amount):.2f}&cu=INR&tn={quote(note[:40])}"
    )


def build_btn(
    text: str,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: str = "primary",
    custom_emoji_id: str = "",
) -> InlineKeyboardButton:
    kwargs: Dict[str, Any] = {"text": text}
    if url is not None and str(url).strip():
        kwargs["url"] = str(url).strip()
    elif callback_data is not None:
        kwargs["callback_data"] = str(callback_data)

    if custom_emoji_id and str(custom_emoji_id).strip().isdigit():
        kwargs["icon_custom_emoji_id"] = str(custom_emoji_id).strip()
    if style in {"primary", "success", "danger"}:
        kwargs["style"] = style

    try:
        return InlineKeyboardButton(**kwargs)
    except TypeError:
        kwargs.pop("style", None)
        kwargs.pop("icon_custom_emoji_id", None)
        return InlineKeyboardButton(**kwargs)


async def fast_show(
    call: CallbackQuery,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    force_new: bool = False,
) -> None:
    if not force_new:
        try:
            await call.message.edit_text(text, reply_markup=reply_markup, disable_web_page_preview=True)
            return
        except Exception:
            try:
                await call.message.delete()
            except Exception:
                pass
    await call.message.answer(text, reply_markup=reply_markup, disable_web_page_preview=True)


# ==============================================================================
# 2. DATABASE, BACKUP & RESTORE
# ==============================================================================
def db_query(
    query: str,
    params: tuple = (),
    fetchone: bool = False,
    fetchall: bool = False,
    commit: bool = True,
) -> Any:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        cur = conn.cursor()
        cur.execute(query, params)
        res = cur.fetchone() if fetchone else (cur.fetchall() if fetchall else None)
        if commit:
            conn.commit()
        return res
    except Exception as exc:
        logger.error(f"DB error: {exc} | SQL: {query}")
        if commit:
            conn.rollback()
        return None
    finally:
        conn.close()


def create_backup_snapshot(target_path: str = BACKUP_DB_PATH) -> bool:
    if not os.path.exists(DB_PATH):
        return False
    src = None
    dst = None
    try:
        src = sqlite3.connect(DB_PATH, timeout=15)
        try:
            src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass
        dst = sqlite3.connect(target_path)
        src.backup(dst)
        dst.commit()
        return True
    except Exception as exc:
        logger.error(f"Backup snapshot failed: {exc}")
        return False
    finally:
        for conn in (dst, src):
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass


def restore_from_bytes(file_bytes: bytes) -> Tuple[bool, str]:
    if not file_bytes or not file_bytes.startswith(b"SQLite format 3\x00"):
        return False, "Not a valid SQLite (.db) file."

    tmp_path = os.path.join(BASE_DIR, f"restore_tmp_{int(time.time())}.db")
    try:
        with open(tmp_path, "wb") as f:
            f.write(file_bytes)

        chk = sqlite3.connect(tmp_path)
        try:
            integ = chk.execute("PRAGMA integrity_check;").fetchone()
            tables = [r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()]
            user_stats = (0, 0.0, 0.0)
            if "users" in tables:
                cols = [r[1] for r in chk.execute("PRAGMA table_info(users);").fetchall()]
                bal_expr = "COALESCE(SUM(balance), 0)" if "balance" in cols else "0"
                coin_expr = "COALESCE(SUM(coins), 0)" if "coins" in cols else "0"
                row = chk.execute(f"SELECT COUNT(*), {bal_expr}, {coin_expr} FROM users;").fetchone()
                if row:
                    user_stats = (int(row[0] or 0), float(row[1] or 0.0), float(row[2] or 0.0))
        finally:
            chk.close()

        if not integ or str(integ[0]).lower() != "ok":
            return False, "Database file is corrupted."
        if "users" not in tables:
            return False, "No 'users' table found in the database."

        if os.path.exists(DB_PATH):
            create_backup_snapshot(BACKUP_DB_PATH)

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = DB_PATH + suffix
            if os.path.exists(sidecar):
                try:
                    os.remove(sidecar)
                except Exception:
                    pass

        shutil.copy2(tmp_path, DB_PATH)
        init_db()
        create_backup_snapshot(BACKUP_DB_PATH)

        u_cnt, u_bal, u_coins = user_stats
        return True, f"Restore complete ({u_cnt} users, Bal: {fmt_inr(u_bal)}, Coins: {fmt_coins(u_coins)})."
    except Exception as exc:
        logger.error(f"Restore error: {exc}")
        return False, str(exc)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def get_setting(key: str, default: str = "") -> str:
    row = db_query("SELECT value FROM settings WHERE key=?", (key,), fetchone=True)
    return row[0] if row and row[0] is not None else default


def set_setting(key: str, value: str) -> None:
    db_query("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))


def get_btn_cfg(slot: str) -> Dict[str, str]:
    base = BUTTON_SLOTS.get(slot, {"text": slot, "emoji": "", "custom_emoji_id": "", "style": "primary"})
    return {
        "text": get_setting(f"{slot}_text", base["text"]),
        "emoji": get_setting(f"{slot}_emoji", base["emoji"]),
        "custom_emoji_id": get_setting(f"{slot}_custom_emoji", base["custom_emoji_id"]),
        "style": get_setting(f"{slot}_style", base["style"]),
    }


def make_slot_button(slot: str, callback_data: Optional[str] = None, url: Optional[str] = None) -> InlineKeyboardButton:
    cfg = get_btn_cfg(slot)
    label = f"{cfg['text']} {cfg['emoji']}".strip() if cfg["emoji"] else cfg["text"]
    return build_btn(
        text=label,
        callback_data=callback_data,
        url=url,
        style=cfg["style"],
        custom_emoji_id=cfg["custom_emoji_id"],
    )


def get_all_menu_keys() -> List[str]:
    keys = [
        "btn_store",
        "btn_deposit",
        "btn_refer",
        "btn_tutorial",
        "btn_profile",
        "btn_support",
        "btn_coupon",
    ]
    cbtns = db_query("SELECT id FROM custom_buttons ORDER BY is_panel DESC, id ASC", fetchall=True) or []
    for (bid,) in cbtns:
        keys.append(f"cbtn_{bid}")
    return keys


def get_menu_layout() -> List[List[str]]:
    raw = get_setting("menu_layout", "")
    all_keys = get_all_menu_keys()
    valid_set = set(all_keys)
    layout: List[List[str]] = []

    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                seen = set()
                for row in parsed:
                    if not isinstance(row, list):
                        continue
                    clean_row = []
                    for k in row:
                        if isinstance(k, str) and k in valid_set and k not in seen:
                            clean_row.append(k)
                            seen.add(k)
                    if clean_row:
                        layout.append(clean_row)
                for k in all_keys:
                    if k not in seen:
                        layout.append([k])
                return layout
        except Exception:
            pass

    seen = set()
    for row in DEFAULT_MENU_LAYOUT:
        clean_row = [k for k in row if k in valid_set and k not in seen]
        if clean_row:
            layout.append(clean_row)
            seen.update(clean_row)
    for k in all_keys:
        if k not in seen:
            layout.append([k])
    return layout


def save_menu_layout(layout: List[List[str]]) -> None:
    clean = [[k for k in row if isinstance(k, str)] for row in layout if row]
    set_setting("menu_layout", json.dumps(clean))


def init_db() -> None:
    db_existed = os.path.exists(DB_PATH)
    if not db_existed and os.path.exists(BACKUP_DB_PATH):
        try:
            shutil.copy2(BACKUP_DB_PATH, DB_PATH)
            db_existed = True
        except Exception as exc:
            logger.error(f"Auto-recover from backup failed: {exc}")

    conn = sqlite3.connect(DB_PATH)
    try:
        c = conn.cursor()
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                phone TEXT,
                balance REAL DEFAULT 0.0,
                coins REAL DEFAULT 0.0,
                referred_by INTEGER,
                referrals_count INTEGER DEFAULT 0,
                spent REAL DEFAULT 0.0,
                orders_count INTEGER DEFAULT 0,
                warnings INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0,
                joined_date TEXT
            )
            """
        )
        existing_user_cols = [r[1] for r in c.execute("PRAGMA table_info(users);").fetchall()]
        if "coins" not in existing_user_cols:
            c.execute("ALTER TABLE users ADD COLUMN coins REAL DEFAULT 0.0")
        if "referred_by" not in existing_user_cols:
            c.execute("ALTER TABLE users ADD COLUMN referred_by INTEGER")
        if "referrals_count" not in existing_user_cols:
            c.execute("ALTER TABLE users ADD COLUMN referrals_count INTEGER DEFAULT 0")

        c.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER,
                device_mode TEXT DEFAULT '',
                name TEXT NOT NULL,
                price REAL NOT NULL,
                coin_price REAL DEFAULT 0.0,
                caption TEXT DEFAULT '',
                post_text TEXT DEFAULT '',
                link TEXT DEFAULT '',
                demo_video_url TEXT DEFAULT '',
                file_id TEXT DEFAULT '',
                file_type TEXT DEFAULT '',
                file_name TEXT DEFAULT '',
                media_json TEXT DEFAULT '[]',
                is_active INTEGER DEFAULT 1
            )
            """
        )
        existing_prod_cols = [r[1] for r in c.execute("PRAGMA table_info(products);").fetchall()]
        if "demo_video_url" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN demo_video_url TEXT DEFAULT ''")
        if "category_id" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN category_id INTEGER")
        if "coin_price" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN coin_price REAL DEFAULT 0.0")
        if "device_mode" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN device_mode TEXT DEFAULT ''")
        if "media_json" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN media_json TEXT DEFAULT '[]'")
        if "post_text" not in existing_prod_cols:
            c.execute("ALTER TABLE products ADD COLUMN post_text TEXT DEFAULT ''")

        c.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                product_name TEXT,
                price_paid REAL,
                created_at TEXT
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS referrals (
                referred_id INTEGER PRIMARY KEY,
                referrer_id INTEGER NOT NULL,
                coins_awarded REAL DEFAULT 0.0,
                created_at TEXT
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS coupons (
                code TEXT PRIMARY KEY,
                coupon_type TEXT DEFAULT 'cash',
                amount REAL NOT NULL,
                uses_left INTEGER NOT NULL
            )
            """
        )
        existing_coupon_cols = [r[1] for r in c.execute("PRAGMA table_info(coupons);").fetchall()]
        if "coupon_type" not in existing_coupon_cols:
            c.execute("ALTER TABLE coupons ADD COLUMN coupon_type TEXT DEFAULT 'cash'")

        c.execute(
            """
            CREATE TABLE IF NOT EXISTS redeemed_coupons (
                user_id INTEGER,
                code TEXT,
                UNIQUE(user_id, code)
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS deposits (
                deposit_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                utr TEXT DEFAULT '',
                screenshot_file_id TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                created_at TEXT,
                reviewed_at TEXT
            )
            """
        )
        existing_dep_cols = [r[1] for r in c.execute("PRAGMA table_info(deposits);").fetchall()]
        if "utr" not in existing_dep_cols:
            c.execute("ALTER TABLE deposits ADD COLUMN utr TEXT DEFAULT ''")
        if "screenshot_file_id" not in existing_dep_cols:
            c.execute("ALTER TABLE deposits ADD COLUMN screenshot_file_id TEXT DEFAULT ''")

        c.execute(
            """
            CREATE TABLE IF NOT EXISTS custom_buttons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                url TEXT NOT NULL,
                style TEXT DEFAULT 'success',
                is_panel INTEGER DEFAULT 0
            )
            """
        )

        c.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        defaults = {
            "bot_title": "FILE SELLING STORE",
            "payment_method": "UPI",
            "upi_id": "",
            "qr_file_id": "",
            "owner_username": DEFAULT_OWNER_USERNAME,
            "welcome_message": DEFAULT_WELCOME,
            "store_prompt": "Category / Product select karo:",
            "tutorial_text": DEFAULT_TUTORIAL,
            "tutorial_video_id": "",
            "demo_video_id": "",
            "demo_video_url": "",
            "paid_panel_url": "",
            "refer_reward_coins": "1.0",
            "bot_status": "ON",
            "menu_layout": json.dumps(DEFAULT_MENU_LAYOUT),
        }
        for slot, cfg in BUTTON_SLOTS.items():
            defaults[f"{slot}_text"] = cfg["text"]
            defaults[f"{slot}_emoji"] = cfg["emoji"]
            defaults[f"{slot}_custom_emoji"] = cfg["custom_emoji_id"]
            defaults[f"{slot}_style"] = cfg["style"]

        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        c.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", ("General",))

        has_panel = c.execute("SELECT id FROM custom_buttons WHERE is_panel=1 LIMIT 1").fetchone()
        if not has_panel:
            panel_seed_url = (
                c.execute("SELECT value FROM settings WHERE key='paid_panel_url'").fetchone() or ("",)
            )[0] or "https://t.me"
            c.execute(
                "INSERT INTO custom_buttons (label, url, style, is_panel) VALUES (?, ?, ?, 1)",
                ("PAID PANEL STORE 🚀", normalize_link(panel_seed_url) or "https://t.me", "success"),
            )

        conn.commit()
        if not db_existed:
            logger.info(f"Created new database at {DB_PATH}")
    finally:
        conn.close()


async def auto_backup_loop() -> None:
    while True:
        try:
            await asyncio.sleep(AUTO_BACKUP_INTERVAL)
            create_backup_snapshot(BACKUP_DB_PATH)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Auto backup loop error: {exc}")


# ==============================================================================
# 3. MIDDLEWARE (BAN & MAINTENANCE GUARD)
# ==============================================================================
class AccessGuardMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user:
            return await handler(event, data)

        uid = user.id
        if uid != ADMIN_ID:
            row = db_query("SELECT is_banned FROM users WHERE user_id=?", (uid,), fetchone=True)
            if row and int(row[0]) == 1:
                txt = "🚫 <b>Aapka account ban ho chuka hai.</b> Owner se contact karo."
                if isinstance(event, Message):
                    await event.answer(txt)
                elif isinstance(event, CallbackQuery):
                    await event.answer("Account banned hai!", show_alert=True)
                return

            if get_setting("bot_status", "ON") != "ON":
                txt = "⚠️ <b>Bot abhi maintenance mein hai.</b> Thodi der baad try karo."
                if isinstance(event, Message):
                    await event.answer(txt)
                elif isinstance(event, CallbackQuery):
                    await event.answer("Bot maintenance mein hai!", show_alert=True)
                return

        return await handler(event, data)


dp.message.middleware(AccessGuardMiddleware())
dp.callback_query.middleware(AccessGuardMiddleware())


# ==============================================================================
# 4. FSM STATES
# ==============================================================================
class UserStates(StatesGroup):
    wait_for_coupon = State()
    wait_for_deposit_amount = State()
    wait_for_deposit_utr = State()
    wait_for_deposit_screenshot = State()


class AdminStates(StatesGroup):
    wait_for_qr_photo = State()
    wait_for_upi_id = State()
    wait_for_owner_username = State()
    wait_for_welcome_text = State()
    wait_for_store_prompt = State()
    wait_for_tutorial_content = State()
    wait_for_demo_video = State()
    wait_for_bot_title = State()
    wait_for_refer_coins = State()

    wait_for_btn_name_emoji = State()
    wait_for_btn_text = State()
    wait_for_btn_emoji = State()
    wait_for_btn_custom_emoji = State()

    add_cbtn_label = State()
    add_cbtn_style = State()
    add_cbtn_url = State()

    edit_cbtn_label = State()
    edit_cbtn_url = State()

    add_cat_name = State()
    edit_cat_name = State()

    add_prod_mode = State()
    add_prod_name = State()
    add_prod_price = State()
    add_prod_coin_price = State()
    add_prod_caption = State()
    add_prod_link = State()
    add_prod_demo_url = State()
    add_prod_file = State()

    edit_prod_name = State()
    edit_prod_price = State()
    edit_prod_coin_price = State()
    edit_prod_caption = State()
    edit_prod_link = State()
    edit_prod_demo_url = State()
    edit_prod_file = State()

    add_coupon_type = State()
    add_coupon_code = State()
    add_coupon_amount = State()
    add_coupon_uses = State()

    lookup_user_query = State()
    wait_for_add_balance = State()
    wait_for_minus_balance = State()
    wait_for_add_coins = State()
    wait_for_minus_coins = State()
    wait_for_warning_msg = State()

    wait_for_broadcast_content = State()
    wait_for_restore_file = State()


# ==============================================================================
# 5. KEYBOARDS & MENU RENDERING
# ==============================================================================
def phone_request_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Share Phone Number", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def back_to_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[make_slot_button("btn_back", callback_data="back_main")]]
    )


def get_menu_key_label(key: str) -> str:
    if key in BUTTON_SLOTS:
        cfg = get_btn_cfg(key)
        return f"{cfg['text']} {cfg['emoji']}".strip() if cfg["emoji"] else cfg["text"]
    if key.startswith("cbtn_"):
        bid = int(key.split("_", 1)[1])
        row = db_query("SELECT label FROM custom_buttons WHERE id=?", (bid,), fetchone=True)
        return str(row[0]) if row else key
    return key


def render_menu_key_button(key: str) -> Optional[InlineKeyboardButton]:
    cb_map = {
        "btn_store": "user_buy_menu",
        "btn_deposit": "user_deposit_start",
        "btn_refer": "user_refer_menu",
        "btn_tutorial": "user_tutorial",
        "btn_profile": "user_profile",
        "btn_demo": "user_demo_video",
        "btn_coupon": "user_coupon_start",
    }
    if key == "btn_support":
        owner_url = normalize_username_url(get_setting("owner_username", DEFAULT_OWNER_USERNAME))
        return (
            make_slot_button("btn_support", url=owner_url)
            if owner_url
            else make_slot_button("btn_support", callback_data="user_owner_info")
        )
    if key in cb_map:
        return make_slot_button(key, callback_data=cb_map[key])
    if key.startswith("cbtn_"):
        bid = int(key.split("_", 1)[1])
        row = db_query("SELECT label, url, style FROM custom_buttons WHERE id=?", (bid,), fetchone=True)
        if not row:
            return None
        final_url = normalize_link(row[1])
        if not final_url or not is_valid_tg_url(final_url):
            return None
        return build_btn(str(row[0]), url=final_url, style=str(row[2] or "success"))
    return None


def main_menu_kb() -> InlineKeyboardMarkup:
    layout = get_menu_layout()
    keyboard: List[List[InlineKeyboardButton]] = []
    for row in layout:
        built_row = [b for k in row if (b := render_menu_key_button(k)) is not None]
        if built_row:
            keyboard.append(built_row)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def admin_main_kb() -> InlineKeyboardMarkup:
    bot_status = get_setting("bot_status", "ON")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("📈 Bot Stats", callback_data="adm_stats", style="success"),
                build_btn("📜 History", callback_data="adm_history", style="primary"),
            ],
            [
                build_btn("➕ Add Product", callback_data="adm_add_prod", style="success"),
                build_btn("🛠 Manage Products", callback_data="adm_list_prods", style="primary"),
            ],
            [
                build_btn("📁 Categories", callback_data="adm_cat_menu", style="success"),
                build_btn("🔗 Custom Buttons", callback_data="adm_cbtn_menu", style="primary"),
            ],
            [
                build_btn("➕ Add Custom Btn", callback_data="adm_cbtn_add", style="success"),
                build_btn("📐 Button Layout", callback_data="adm_layout_menu", style="primary"),
            ],
            [
                build_btn("🎨 Button Editor", callback_data="adm_btn_menu", style="primary"),
                build_btn("🪙 Refer Coin", callback_data="adm_set_refer_coins", style="success"),
            ],
            [
                build_btn("🖼 Set QR", callback_data="adm_set_qr", style="success"),
                build_btn("💳 Set UPI ID", callback_data="adm_set_upi", style="primary"),
            ],
            [
                build_btn("💼 Wallet Log", callback_data="adm_wallet_log", style="primary"),
                build_btn("📽️ Set Tutorial", callback_data="adm_set_tutorial", style="primary"),
            ],
            [
                build_btn("🎟 Create Coupon", callback_data="adm_create_coupon", style="primary"),
                build_btn("👤 User Control", callback_data="adm_user_lookup", style="primary"),
            ],
            [
                build_btn("👑 Owner Username", callback_data="adm_set_owner", style="primary"),
                build_btn("👋 Welcome Msg", callback_data="adm_set_welcome", style="primary"),
            ],
            [
                build_btn("🛒 Store Msg", callback_data="adm_set_store_prompt", style="primary"),
                build_btn("🏷 Bot Title", callback_data="adm_set_title", style="primary"),
            ],
            [
                build_btn("💀 ALL MANAGEMENT", callback_data="adm_all_mgmt", style="danger"),
                build_btn("📢 Broadcast", callback_data="adm_broadcast", style="success"),
            ],
            [
                build_btn("🔒 Force Join", callback_data="adm_fj_menu", style="success"),
            ],
            [
                build_btn("💾 Backup DB", callback_data="adm_backup_db", style="primary"),
                build_btn("♻️ Restore DB", callback_data="adm_restore_db", style="danger"),
            ],
            [
                build_btn(
                    f"Status: {bot_status}",
                    callback_data="adm_toggle_bot",
                    style="success" if bot_status == "ON" else "danger",
                ),
            ],
        ]
    )


def admin_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[build_btn("BACK ◀️", callback_data="adm_home", style="danger")]]
    )


async def send_admin_home(target: Any, success_msg: str = "") -> None:
    banner = f"✅ <b>{esc(success_msg)}</b>\n\n" if success_msg else ""
    text = f"{banner}⚙️ <b>Admin Panel</b>"
    kb = admin_main_kb()
    if isinstance(target, CallbackQuery):
        await fast_show(target, text, kb)
    else:
        await target.answer(text, reply_markup=kb)


def build_welcome_text(user_id: int, first_name: str = "User") -> Tuple[str, InlineKeyboardMarkup]:
    row = db_query(
        "SELECT first_name, balance, coins, phone FROM users WHERE user_id=?",
        (user_id,),
        fetchone=True,
    )
    name = (row[0] if row and row[0] else first_name) or "User"
    bal = fmt_inr(row[1] if row else 0.0)
    coins = fmt_coins(row[2] if row else 0.0)
    owner = get_setting("owner_username", DEFAULT_OWNER_USERNAME) or "@Admin"
    title = get_setting("bot_title", "FILE SELLING STORE")
    template = get_setting("welcome_message", DEFAULT_WELCOME)

    try:
        text = template.format(
            name=esc(name),
            user_id=user_id,
            balance=bal,
            coins=coins,
            owner=esc(owner),
            bot_title=esc(title),
        )
    except Exception:
        text = DEFAULT_WELCOME.format(
            name=esc(name),
            user_id=user_id,
            balance=bal,
            coins=coins,
            owner=esc(owner),
            bot_title=esc(title),
        )
    return text, main_menu_kb()


MENU_MSG: Dict[int, int] = {}


async def clear_old_menu(uid: int) -> None:
    mid = MENU_MSG.pop(int(uid), None)
    if mid:
        try:
            await bot.delete_message(chat_id=int(uid), message_id=mid)
        except Exception:
            pass


async def send_menu_notice(message: Message, text: str, **kwargs: Any) -> None:
    uid = int(message.chat.id)
    await clear_old_menu(uid)
    sent = await message.answer(text, reply_markup=main_menu_kb(), **kwargs)
    MENU_MSG[uid] = sent.message_id


async def send_user_home(target: Any, user_id: int, first_name: str = "User", edit: bool = False) -> None:
    text, kb = build_welcome_text(user_id, first_name)
    await clear_old_menu(user_id)
    if edit and isinstance(target, CallbackQuery):
        try:
            await target.message.delete()
        except Exception:
            pass
    img = get_setting("menu_image_id", "").strip()
    if img:
        sent = await bot.send_photo(chat_id=user_id, photo=img, caption=text, reply_markup=kb)
    else:
        sent = await bot.send_message(chat_id=user_id, text=text, reply_markup=kb, disable_web_page_preview=True)
    MENU_MSG[int(user_id)] = sent.message_id


# ==============================================================================
# 6. START, REFERRAL REWARD, PROFILE, DEMO, TUTORIAL
# ==============================================================================
async def award_referral_if_eligible(user_id: int, user_name: str) -> None:
    row = db_query(
        "SELECT referred_by, phone FROM users WHERE user_id=?",
        (user_id,),
        fetchone=True,
    )
    if not row:
        return
    referrer_id = row[0]
    if not referrer_id or int(referrer_id) == int(user_id):
        return
    if await get_missing_channels(user_id):
        return

    already = db_query("SELECT 1 FROM referrals WHERE referred_id=?", (user_id,), fetchone=True)
    if already:
        return

    try:
        reward = max(0.0, float(get_setting("refer_reward_coins", "1.0") or "1.0"))
    except ValueError:
        reward = 1.0

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "INSERT OR IGNORE INTO referrals (referred_id, referrer_id, coins_awarded, created_at) VALUES (?, ?, ?, ?)",
            (user_id, int(referrer_id), reward, now_str),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return
        cur.execute(
            "UPDATE users SET coins = COALESCE(coins, 0) + ?, referrals_count = COALESCE(referrals_count, 0) + 1 WHERE user_id=?",
            (reward, int(referrer_id)),
        )
        conn.commit()
    finally:
        conn.close()

    log_wallet(int(referrer_id), "COIN", reward, f"Referral reward: {user_name or user_id}")
    create_backup_snapshot(BACKUP_DB_PATH)
    try:
        await bot.send_message(
            int(referrer_id),
            f"🎉 <b>New Referral!</b>\n👤 User: <b>{esc(user_name or 'User')}</b> (<code>{user_id}</code>)\n🪙 Earned: <b>{fmt_coins(reward)}</b>",
        )
    except Exception:
        pass


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    u = message.from_user
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = db_query("SELECT phone, referred_by FROM users WHERE user_id=?", (u.id,), fetchone=True)

    ref_id: Optional[int] = None
    if command and command.args:
        arg = command.args.strip()
        if arg.isdigit() and int(arg) != u.id:
            ref_id = int(arg)

    if not existing:
        db_query(
            "INSERT INTO users (user_id, first_name, username, referred_by, joined_date) VALUES (?, ?, ?, ?, ?)",
            (u.id, u.first_name or "", u.username or "", ref_id, now_str),
        )
        create_backup_snapshot(BACKUP_DB_PATH)
    else:
        # Purane user ko kisi bhi referral link se refer nahi kiya ja sakta
        db_query(
            "UPDATE users SET first_name=?, username=? WHERE user_id=?",
            (u.first_name or "", u.username or "", u.id),
        )

    missing = await get_missing_channels(u.id)
    if missing:
        await send_force_join(message.chat.id, missing)
        return

    await award_referral_if_eligible(u.id, u.first_name or "User")
    await send_user_home(message, u.id, u.first_name or "User", edit=False)





@dp.callback_query(F.data == "user_refer_menu")
async def cb_user_refer_menu(call: CallbackQuery) -> None:
    await call.answer()
    uid = call.from_user.id
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start={uid}" if me.username else f"ID: <code>{uid}</code>"
    row = db_query("SELECT coins, referrals_count FROM users WHERE user_id=?", (uid,), fetchone=True)
    coins = float(row[0] or 0.0) if row else 0.0
    ref_cnt = int(row[1] or 0) if row else 0
    try:
        reward = float(get_setting("refer_reward_coins", "1.0") or "1.0")
    except ValueError:
        reward = 1.0

    btn_label = get_menu_key_label("btn_refer")
    text = (
        f"🚀 <b>{esc(btn_label)}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🪙 <b>Per Refer Reward:</b> <b>{fmt_coins(reward)}</b>\n"
        f"👥 <b>Total Referrals:</b> <b>{ref_cnt}</b>\n"
        f"💰 <b>Your Coins:</b> <b>{fmt_coins(coins)}</b>\n\n"
        f"🔗 <b>Your Refer Link:</b>\n<code>{esc(ref_link)}</code>\n\n"
        "Friend required channels join karte hi coins add ho jayenge. Coins se Coin Store ka method/product buy kar sakte ho!"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("🪙 Coin Store (Buy Method)", callback_data="user_coin_store", style="success")],
            [make_slot_button("btn_back", callback_data="back_main")],
        ]
    )
    await fast_show(call, text, kb)


@dp.callback_query(F.data == "user_coin_store")
async def cb_user_coin_store(call: CallbackQuery) -> None:
    await call.answer()
    uid = call.from_user.id
    row = db_query("SELECT coins FROM users WHERE user_id=?", (uid,), fetchone=True)
    coins = float(row[0] or 0.0) if row else 0.0
    prods = (
        db_query(
            "SELECT id, name, coin_price FROM products WHERE is_active=1 AND COALESCE(coin_price, 0) > 0 ORDER BY id DESC",
            fetchall=True,
        )
        or []
    )
    if not prods:
        await fast_show(
            call,
            f"🪙 <b>COIN STORE</b>\nYour Coins: <b>{fmt_coins(coins)}</b>\n\n⚠️ Abhi koi coin product/method set nahi hai.",
            InlineKeyboardMarkup(inline_keyboard=[[make_slot_button("btn_back", callback_data="user_refer_menu")]]),
        )
        return
    rows = [
        [build_btn(f"{p[1]} — {fmt_coins(p[2])}", callback_data=f"prod_view_{p[0]}", style="success")]
        for p in prods
    ]
    rows.append([make_slot_button("btn_back", callback_data="user_refer_menu")])
    await fast_show(
        call,
        f"🪙 <b>COIN STORE</b>\nYour Coins: <b>{fmt_coins(coins)}</b>\n\nSelect karo:",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.callback_query(F.data == "back_main")
async def cb_back_main(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.clear()
    await send_user_home(call, call.from_user.id, call.from_user.first_name or "User", edit=True)


@dp.callback_query(F.data == "user_profile")
async def cb_user_profile(call: CallbackQuery) -> None:
    await call.answer()
    uid = call.from_user.id
    row = db_query(
        "SELECT first_name, username, phone, balance, coins, referrals_count, spent, orders_count, warnings, joined_date FROM users WHERE user_id=?",
        (uid,),
        fetchone=True,
    )
    if not row:
        await fast_show(call, "❌ Profile nahi mila.", back_to_main_kb())
        return
    fname, uname, phone, bal, coins, ref_cnt, spent, orders, warns, joined = row
    text = (
        "👤 <b>MY PROFILE</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📛 <b>Name:</b> {esc(fname or 'N/A')}\n"
        f"🔗 <b>Username:</b> {'@' + esc(uname) if uname else 'None'}\n"
        f"🆔 <b>User ID:</b> <code>{uid}</code>\n"
        f"📞 <b>Phone:</b> <code>{esc(phone or 'None')}</code>\n"
        f"💰 <b>Balance:</b> <b>{fmt_inr(bal)}</b>\n"
        f"🪙 <b>Coins:</b> <b>{fmt_coins(coins)}</b>\n"
        f"👥 <b>Referrals:</b> {int(ref_cnt or 0)}\n"
        f"🛒 <b>Total Spent:</b> <b>{fmt_inr(spent)}</b>\n"
        f"📦 <b>Orders:</b> {int(orders or 0)}\n"
        f"⚠️ <b>Warnings:</b> {int(warns or 0)}\n"
        f"📅 <b>Joined:</b> <code>{esc(joined or 'N/A')}</code>"
    )
    await fast_show(call, text, back_to_main_kb())


@dp.callback_query(F.data == "user_tutorial")
async def cb_user_tutorial(call: CallbackQuery) -> None:
    await call.answer()
    tut_text = get_setting("tutorial_text", DEFAULT_TUTORIAL)
    tut_vid = get_setting("tutorial_video_id", "").strip()
    if tut_vid:
        try:
            await call.message.answer_video(video=tut_vid, caption=tut_text, reply_markup=back_to_main_kb())
            return
        except Exception:
            pass
    await fast_show(call, tut_text, back_to_main_kb())


async def send_demo_video_to_user(
    user_id: int,
    back_cb: str = "back_main",
    product_name: str = "",
    product_demo_url: str = "",
) -> None:
    clean_prod_url = normalize_link(product_demo_url)
    back_row = [make_slot_button("btn_back", callback_data=back_cb)]

    if product_name and clean_prod_url and is_valid_tg_url(clean_prod_url):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [build_btn(f"📺 {product_name}", url=clean_prod_url, style="danger")],
                back_row,
            ]
        )
        await bot.send_message(
            chat_id=user_id,
            text=f"📺 <b>DEMO VIDEO</b>\n📦 <b>Product:</b> <b>{esc(product_name)}</b>",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return

    vid_id = get_setting("demo_video_id", "").strip()
    vid_url = normalize_link(get_setting("demo_video_url", ""))

    if vid_id:
        try:
            caption = "📺 <b>DEMO VIDEO</b>" + (
                f"\n📦 <b>Product:</b> <b>{esc(product_name)}</b>" if product_name else ""
            )
            await bot.send_video(
                chat_id=user_id,
                video=vid_id,
                caption=caption,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[back_row]),
            )
            return
        except Exception as exc:
            logger.error(f"Demo video send_video failed: {exc}")

    if vid_url and is_valid_tg_url(vid_url):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [build_btn("DEMO VIDEO 📺", url=vid_url, style="danger")],
                back_row,
            ]
        )
        header = "📺 <b>DEMO VIDEO</b>" + (
            f"\n📦 <b>Product:</b> <b>{esc(product_name)}</b>" if product_name else ""
        )
        await bot.send_message(
            chat_id=user_id,
            text=f"{header}\n\nDemo video link kholne ke liye neeche tap karo.",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return

    await bot.send_message(
        chat_id=user_id,
        text="⚠️ <b>Admin ne abhi tak demo video set nahi kiya hai.</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[back_row]),
    )


@dp.callback_query(F.data == "user_demo_video")
async def cb_user_demo_video(call: CallbackQuery) -> None:
    uid = call.from_user.id
    try:
        await call.answer("Demo videos load ho rahe hain...")
    except Exception:
        pass

    try:
        prods = (
            db_query(
                "SELECT id, name, demo_video_url FROM products WHERE is_active=1 AND (COALESCE(price,0)>0 OR COALESCE(coin_price,0)>0) AND TRIM(COALESCE(demo_video_url, '')) != '' ORDER BY id DESC",
                fetchall=True,
            )
            or []
        )

        rows: List[List[InlineKeyboardButton]] = []
        for pid, name, demo_url in prods:
            clean_url = normalize_link(demo_url or "")
            if clean_url and is_valid_tg_url(clean_url):
                rows.append([build_btn(f"📺 {name}", url=clean_url, style="danger")])

        if rows:
            rows.append([make_slot_button("btn_back", callback_data="back_main")])
            text = "📺 <b>DEMO VIDEO</b>\n\nDemo video dekhne ke liye product select karo:"
            kb = InlineKeyboardMarkup(inline_keyboard=rows)
            try:
                await call.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
            except Exception:
                await bot.send_message(chat_id=uid, text=text, reply_markup=kb, disable_web_page_preview=True)
            return

        await send_demo_video_to_user(user_id=uid, back_cb="back_main")
    except Exception as exc:
        logger.exception(f"cb_user_demo_video error: {exc}")
        await bot.send_message(
            chat_id=uid,
            text=f"❌ <b>Demo video load error:</b> <code>{esc(exc)}</code>",
            reply_markup=back_to_main_kb(),
        )


@dp.callback_query(F.data == "user_owner_info")
async def cb_user_owner_info(call: CallbackQuery) -> None:
    await call.answer()
    owner = get_setting("owner_username", DEFAULT_OWNER_USERNAME)
    await fast_show(call, f"🆘 <b>Support / Owner:</b> {esc(owner)}", back_to_main_kb())


# ==============================================================================
# 7. COUPON CODE SYSTEM (CASH / TAKA + COIN COUPON)
# ==============================================================================
@dp.callback_query(F.data == "user_coupon_start")
async def cb_coupon_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(UserStates.wait_for_coupon)
    await fast_show(
        call,
        "🔥 <b>REDEEM COUPON</b>\n\nApna Cash ya Coin coupon code daalo:",
        back_to_main_kb(),
    )


@dp.message(UserStates.wait_for_coupon)
async def msg_redeem_coupon(message: Message, state: FSMContext) -> None:
    code = (message.text or "").strip().upper()
    uid = message.from_user.id
    await state.clear()

    if not code:
        await send_menu_notice(message, "❌ Valid coupon code daalo.")
        return

    if db_query("SELECT 1 FROM redeemed_coupons WHERE user_id=? AND code=?", (uid, code), fetchone=True):
        await send_menu_notice(message, "⚠️ Ye coupon code aap pehle hi redeem kar chuke ho.")
        return

    coupon = db_query("SELECT coupon_type, amount, uses_left FROM coupons WHERE code=?", (code,), fetchone=True)
    if not coupon or int(coupon[2]) <= 0:
        await send_menu_notice(message, "❌ Invalid ya expired coupon code hai.")
        return

    ctype = (str(coupon[0] or "cash")).strip().lower()
    amount = float(coupon[1])
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("UPDATE coupons SET uses_left = uses_left - 1 WHERE code=? AND uses_left > 0", (code,))
        if cur.rowcount != 1:
            conn.rollback()
            await send_menu_notice(message, "❌ Coupon limit khatam ho gayi.")
            return
        cur.execute("INSERT INTO redeemed_coupons (user_id, code) VALUES (?, ?)", (uid, code))
        if ctype == "coin":
            cur.execute("UPDATE users SET coins = COALESCE(coins, 0) + ? WHERE user_id=?", (amount, uid))
        else:
            cur.execute("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id=?", (amount, uid))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        logger.error(f"Coupon redeem error: {exc}")
        await send_menu_notice(message, "❌ Coupon redeem nahi ho paya.")
        return
    finally:
        conn.close()

    log_wallet(uid, "COIN" if ctype == "coin" else "INR", amount, f"Coupon redeem: {code}")
    create_backup_snapshot(BACKUP_DB_PATH)
    reward_str = fmt_coins(amount) if ctype == "coin" else fmt_inr(amount)
    type_str = "Coin Coupon 🪙" if ctype == "coin" else "Cash Coupon 💰"
    await send_menu_notice(message, 
        f"🔥 <b>Coupon Redeemed!</b>\nType: <b>{type_str}</b>\nCode: <code>{esc(code)}</code>\nAdded: <b>{reward_str}</b>")


# ==============================================================================
# 8. MANUAL DEPOSIT (QR + UPI DEEP LINK AMOUNT + UTR + SCREENSHOT)
# ==============================================================================
@dp.callback_query(F.data == "user_deposit_start")
async def cb_deposit_start(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    qr_file_id = get_setting("qr_file_id", "").strip()
    upi_id = get_setting("upi_id", "").strip()
    if not qr_file_id and not os.path.exists(QR_IMAGE_PATH) and not upi_id:
        await fast_show(call, "⚠️ <b>Deposit QR / UPI abhi set nahi hai.</b>", back_to_main_kb())
        return

    await state.set_state(UserStates.wait_for_deposit_amount)
    await fast_show(call, "💰 <b>ADD BALANCE</b>\n\nINR mein amount daalo (e.g., <code>100</code>):", back_to_main_kb())


@dp.message(UserStates.wait_for_deposit_amount)
async def msg_deposit_amount(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip().replace("₹", "").replace(",", "")
    try:
        amount = round(float(raw), 2)
    except ValueError:
        await message.answer("❌ Valid amount daalo.", reply_markup=back_to_main_kb())
        return

    if amount <= 0:
        await message.answer("❌ Amount 0 se zyada hona chahiye.", reply_markup=back_to_main_kb())
        return

    await state.clear()
    uid = message.from_user.id
    dep_id = f"DEP{uid}{int(time.time())}"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_query(
        "INSERT INTO deposits (deposit_id, user_id, amount, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
        (dep_id, uid, amount, now_str),
    )
    create_backup_snapshot(BACKUP_DB_PATH)

    upi_id = get_setting("upi_id", "").strip()
    title = get_setting("bot_title", "FILE SELLING STORE")
    upi_url = build_upi_intent(upi_id, title, amount, dep_id)

    caption = (
        f"💰 <b>UPI Deposit Request</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>ID:</b> <code>{dep_id}</code>\n"
        f"💵 <b>Auto Amount:</b> <b>{fmt_inr(amount)}</b>\n"
        + (f"🏦 <b>UPI ID:</b> <code>{esc(upi_id)}</code>\n" if upi_id else "")
        + (f"🔗 <b>UPI Intent:</b> <code>{esc(upi_url)}</code>\n" if upi_url else "")
        + "\nQR scan karo ya UPI link kholo, phir <b>Verify Payment</b> tap karo."
    )

    verify_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("✅ Verify Payment", callback_data=f"dep_verify_{dep_id}", style="success")],
            [make_slot_button("btn_back", callback_data="back_main")],
        ]
    )

    qr_file_id = get_setting("qr_file_id", "").strip()
    try:
        if qr_file_id:
            await message.answer_photo(photo=qr_file_id, caption=caption, reply_markup=verify_kb)
        elif os.path.exists(QR_IMAGE_PATH):
            with open(QR_IMAGE_PATH, "rb") as f:
                photo = BufferedInputFile(f.read(), filename="payment_qr.png")
            await message.answer_photo(photo=photo, caption=caption, reply_markup=verify_kb)
        else:
            await message.answer(caption, reply_markup=verify_kb)
    except Exception:
        await message.answer(caption, reply_markup=verify_kb)


@dp.callback_query(F.data.startswith("dep_verify_"))
async def cb_deposit_verify(call: CallbackQuery, state: FSMContext) -> None:
    dep_id = call.data.split("dep_verify_", 1)[1]
    row = db_query("SELECT user_id, amount, status FROM deposits WHERE deposit_id=?", (dep_id,), fetchone=True)
    if not row:
        await call.answer("Deposit nahi mila!", show_alert=True)
        return
    uid, amount, status = int(row[0]), float(row[1]), str(row[2])
    if uid != call.from_user.id:
        await call.answer("Ye aapka deposit nahi hai!", show_alert=True)
        return
    if status != "pending":
        await call.answer(f"Already {status}!", show_alert=True)
        return

    await call.answer()
    await state.update_data(dep_id=dep_id, dep_amount=amount)
    await state.set_state(UserStates.wait_for_deposit_utr)
    await call.message.answer(
        f"🔢 <b>UTR Number Daalo</b>\nID: <code>{dep_id}</code> | Amount: <b>{fmt_inr(amount)}</b>",
        reply_markup=back_to_main_kb(),
    )


@dp.message(UserStates.wait_for_deposit_utr)
async def msg_deposit_utr(message: Message, state: FSMContext) -> None:
    utr = (message.text or "").strip()
    if len(utr) < 4:
        await message.answer("❌ Valid UTR daalo.", reply_markup=back_to_main_kb())
        return
    data = await state.get_data()
    dep_id = data.get("dep_id", "")
    amount = float(data.get("dep_amount", 0.0))
    db_query("UPDATE deposits SET utr=? WHERE deposit_id=?", (utr, dep_id))
    await state.update_data(dep_utr=utr)
    await state.set_state(UserStates.wait_for_deposit_screenshot)
    await message.answer(
        f"📸 <b>Payment Screenshot Bhejo</b>\nID: <code>{dep_id}</code> | UTR: <code>{esc(utr)}</code> | Amount: <b>{fmt_inr(amount)}</b>",
        reply_markup=back_to_main_kb(),
    )


@dp.message(UserStates.wait_for_deposit_screenshot)
async def msg_deposit_screenshot(message: Message, state: FSMContext) -> None:
    if not message.photo:
        await message.answer("❌ Please screenshot photo bhejo.", reply_markup=back_to_main_kb())
        return
    photo = message.photo[-1]
    ss_file_id = photo.file_id
    data = await state.get_data()
    dep_id = data.get("dep_id", "")
    utr = data.get("dep_utr", "")
    uid = message.from_user.id

    row = db_query("SELECT amount, status FROM deposits WHERE deposit_id=?", (dep_id,), fetchone=True)
    if not row:
        await state.clear()
        await send_menu_notice(message, "❌ Deposit nahi mila.")
        return

    amount, status = float(row[0]), str(row[1])
    await state.clear()
    if status != "pending":
        await send_menu_notice(message, f"ℹ️ Already <b>{status}</b>.")
        return

    db_query("UPDATE deposits SET utr=?, screenshot_file_id=? WHERE deposit_id=?", (utr, ss_file_id, dep_id))
    create_backup_snapshot(BACKUP_DB_PATH)

    await send_menu_notice(message, 
        f"⏳ <b>Approval Ke Liye Submit Ho Gaya</b>\nID: <code>{dep_id}</code>\nUTR: <code>{esc(utr)}</code>\nAmount: <b>{fmt_inr(amount)}</b>")

    if ADMIN_ID:
        urow = db_query("SELECT first_name, username, phone FROM users WHERE user_id=?", (uid,), fetchone=True)
        ufname = esc(urow[0] if urow else (message.from_user.first_name or "User"))
        uuname = f"@{esc(urow[1])}" if (urow and urow[1]) else "None"
        uphone = esc(urow[2] if (urow and urow[2]) else "None")
        admin_review_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    build_btn("Approve ✅", callback_data=f"adm_dep_ok_{dep_id}", style="success"),
                    build_btn("Reject ❌", callback_data=f"adm_dep_no_{dep_id}", style="danger"),
                ]
            ]
        )
        try:
            await bot.send_photo(
                chat_id=ADMIN_ID,
                photo=ss_file_id,
                caption=(
                    "🔔 <b>MANUAL DEPOSIT</b>\n"
                    f"🆔 ID: <code>{dep_id}</code>\n"
                    f"👤 User: {ufname} ({uuname}) | <code>{uid}</code>\n"
                    f"📞 Phone: <code>{uphone}</code>\n"
                    f"🔢 UTR: <code>{esc(utr)}</code>\n"
                    f"💰 Amount: <b>{fmt_inr(amount)}</b>"
                ),
                reply_markup=admin_review_kb,
            )
        except Exception:
            pass


@dp.callback_query(F.data.startswith("adm_dep_ok_"))
async def cb_admin_approve_deposit(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    dep_id = call.data.split("adm_dep_ok_", 1)[1]
    row = db_query("SELECT user_id, amount, status FROM deposits WHERE deposit_id=?", (dep_id,), fetchone=True)
    if not row or str(row[2]) != "pending":
        await call.answer("Already processed", show_alert=True)
        return
    uid, amount = int(row[0]), float(row[1])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE deposits SET status='approved', reviewed_at=? WHERE deposit_id=? AND status='pending'",
            (now_str, dep_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return
        cur.execute("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id=?", (amount, uid))
        conn.commit()
    finally:
        conn.close()

    create_backup_snapshot(BACKUP_DB_PATH)
    log_wallet(uid, "INR", amount, "Deposit approved")
    await call.answer("Approved ✅", show_alert=True)
    try:
        await clear_old_menu(uid)
        sent = await bot.send_message(
            uid,
            f"✅ <b>Deposit Approved!</b> <b>{fmt_inr(amount)}</b> add ho gaya.",
            reply_markup=main_menu_kb(),
        )
        MENU_MSG[int(uid)] = sent.message_id
    except Exception:
        pass


@dp.callback_query(F.data.startswith("adm_dep_no_"))
async def cb_admin_reject_deposit(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    dep_id = call.data.split("adm_dep_no_", 1)[1]
    row = db_query("SELECT user_id, amount, status FROM deposits WHERE deposit_id=?", (dep_id,), fetchone=True)
    if not row or str(row[2]) != "pending":
        await call.answer("Already processed", show_alert=True)
        return
    uid, amount = int(row[0]), float(row[1])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_query(
        "UPDATE deposits SET status='rejected', reviewed_at=? WHERE deposit_id=? AND status='pending'",
        (now_str, dep_id),
    )
    create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Rejected ❌", show_alert=True)
    try:
        await bot.send_message(
            uid,
            f"❌ <b>Deposit Rejected!</b> ID: <code>{dep_id}</code> ({fmt_inr(amount)})",
            reply_markup=back_to_main_kb(),
        )
    except Exception:
        pass


# ==============================================================================
# 9. PRODUCT STORE (LOCKED PREVIEW + FULL POST DELIVERY AFTER BUY)
# ==============================================================================
def parse_media_items(media_json_raw: str, file_id: str, file_type: str, file_name: str) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    if media_json_raw:
        try:
            parsed = json.loads(media_json_raw)
            if isinstance(parsed, list):
                for m in parsed:
                    if isinstance(m, dict) and m.get("file_id"):
                        items.append({
                            "file_id": str(m["file_id"]),
                            "file_type": str(m.get("file_type") or "document"),
                            "file_name": str(m.get("file_name") or "file"),
                        })
        except Exception:
            pass
    if not items and file_id:
        items.append({
            "file_id": file_id,
            "file_type": file_type or "document",
            "file_name": file_name or "file",
        })
    return items


def extract_media_from_message(message: Message) -> Optional[Dict[str, str]]:
    if message.document:
        return {"file_id": message.document.file_id, "file_type": "document", "file_name": message.document.file_name or "file.bin"}
    if message.photo:
        return {"file_id": message.photo[-1].file_id, "file_type": "photo", "file_name": "photo.jpg"}
    if message.video:
        return {"file_id": message.video.file_id, "file_type": "video", "file_name": message.video.file_name or "video.mp4"}
    if message.audio:
        return {"file_id": message.audio.file_id, "file_type": "audio", "file_name": message.audio.file_name or "audio.mp3"}
    return None


def extract_rich_text_from_message(message: Message) -> str:
    if message.caption:
        return message.html_text or message.caption
    if message.text:
        return message.html_text or message.text
    return ""


async def deliver_file_product(
    chat_id: int,
    name: str,
    price_label: str,
    caption: str,
    link: str,
    file_id: str,
    file_type: str,
    file_name: str = "",
    media_json_raw: str = "[]",
    post_text: str = "",
) -> None:
    header = f"✅ <b>YOU NOW OWN: {esc(name)}</b>" + (f" ({esc(price_label)})" if price_label else "")
    lines = [header]
    combined_body = "\n\n".join([x.strip() for x in (caption or "", post_text or "") if x and x.strip()])
    if combined_body:
        lines.append(combined_body)
    clean_link = normalize_link(link)
    if clean_link and clean_link not in combined_body:
        lines.append(f"🔗 <b>Link:</b> <a href=\"{esc(clean_link)}\">{esc(clean_link)}</a>")
    full_text = "\n\n".join(lines)

    media_items = parse_media_items(media_json_raw, file_id, file_type, file_name)

    if len(media_items) > 1:
        visuals = [m for m in media_items if m["file_type"] in {"photo", "video"}]
        others = [m for m in media_items if m["file_type"] not in {"photo", "video"}]

        if len(visuals) >= 2:
            group: List[Any] = []
            for idx, m in enumerate(visuals[:10]):
                cap = full_text if (idx == 0 and len(full_text) <= 1024) else None
                if m["file_type"] == "photo":
                    group.append(InputMediaPhoto(media=m["file_id"], caption=cap))
                else:
                    group.append(InputMediaVideo(media=m["file_id"], caption=cap))
            try:
                await bot.send_media_group(chat_id=chat_id, media=group)
                if len(full_text) > 1024:
                    await bot.send_message(chat_id=chat_id, text=full_text, disable_web_page_preview=False)
            except Exception:
                for m in visuals:
                    await deliver_file_product(chat_id, name, "", "", "", m["file_id"], m["file_type"], m["file_name"], "[]", "")
            for m in others:
                await deliver_file_product(chat_id, name, "", "", "", m["file_id"], m["file_type"], m["file_name"], "[]", "")
            await bot.send_message(chat_id=chat_id, text="✅ Delivery complete.", reply_markup=back_to_main_kb())
            return

        first = True
        for m in media_items:
            cap = full_text if (first and len(full_text) <= 1024) else ""
            first = False
            await deliver_file_product(chat_id, name, "", cap, "", m["file_id"], m["file_type"], m["file_name"], "[]", "")
        if len(full_text) > 1024:
            await bot.send_message(chat_id=chat_id, text=full_text, disable_web_page_preview=False)
        await bot.send_message(chat_id=chat_id, text="✅ Delivery complete.", reply_markup=back_to_main_kb())
        return

    if len(media_items) == 1:
        m = media_items[0]
        m_id, m_type = m["file_id"], m["file_type"]
        try:
            if len(full_text) <= 1024:
                if m_type == "photo":
                    await bot.send_photo(chat_id=chat_id, photo=m_id, caption=full_text, reply_markup=back_to_main_kb())
                    return
                if m_type == "video":
                    await bot.send_video(chat_id=chat_id, video=m_id, caption=full_text, reply_markup=back_to_main_kb())
                    return
                if m_type == "audio":
                    await bot.send_audio(chat_id=chat_id, audio=m_id, caption=full_text, reply_markup=back_to_main_kb())
                    return
                await bot.send_document(chat_id=chat_id, document=m_id, caption=full_text, reply_markup=back_to_main_kb())
                return
            else:
                if m_type == "photo":
                    await bot.send_photo(chat_id=chat_id, photo=m_id)
                elif m_type == "video":
                    await bot.send_video(chat_id=chat_id, video=m_id)
                elif m_type == "audio":
                    await bot.send_audio(chat_id=chat_id, audio=m_id)
                else:
                    await bot.send_document(chat_id=chat_id, document=m_id)
                await bot.send_message(chat_id=chat_id, text=full_text, reply_markup=back_to_main_kb(), disable_web_page_preview=False)
                return
        except Exception:
            pass

    await bot.send_message(chat_id=chat_id, text=full_text, reply_markup=back_to_main_kb(), disable_web_page_preview=False)


def render_store_products_kb(prods: List[tuple], back_cb: str = "user_buy_menu") -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for p in prods:
        pid, pname, price, coin_price = p[0], p[1], float(p[2] or 0.0), float(p[3] or 0.0)
        label_price = format_product_price_label(price, coin_price)
        if not label_price:
            continue
        rows.append([build_btn(f"{pname} — {label_price}", callback_data=f"prod_view_{pid}", style="success")])
    rows.append([make_slot_button("btn_back", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "user_buy_menu")
async def cb_user_buy_menu(call: CallbackQuery) -> None:
    await call.answer()
    cats = db_query("SELECT id, name FROM categories ORDER BY id ASC", fetchall=True) or []
    prompt_txt = get_setting("store_prompt", "Category / Product select karo:")
    rows: List[List[InlineKeyboardButton]] = [
        [build_btn(f"{cname}", callback_data=f"store_cat_{cid}", style="primary")]
        for cid, cname in cats
    ]
    rows.append([make_slot_button("btn_back", callback_data="back_main")])
    await fast_show(
        call,
        f"🛍️ <b>PRODUCT STORE</b>\n\n{esc(prompt_txt)}",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.callback_query(F.data.startswith("store_cat_raw_"))
async def cb_store_cat_raw(call: CallbackQuery) -> None:
    await call.answer()
    cid = int(call.data.split("store_cat_raw_", 1)[1])
    cat_row = db_query("SELECT name FROM categories WHERE id=?", (cid,), fetchone=True)
    cname = esc(cat_row[0]) if cat_row else f"Category #{cid}"
    prods = (
        db_query(
            "SELECT id, name, price, coin_price FROM products WHERE is_active=1 AND category_id=? AND (COALESCE(price,0)>0 OR COALESCE(coin_price,0)>0) ORDER BY id DESC",
            (cid,),
            fetchall=True,
        )
        or []
    )
    if not prods:
        await fast_show(
            call,
            f"<b>{cname}</b>\n\n📦 <b>Is category mein koi product nahi hai.</b>",
            InlineKeyboardMarkup(inline_keyboard=[[make_slot_button("btn_back", callback_data=f"store_cat_{cid}")]]),
        )
        return
    await fast_show(call, f"<b>{cname}</b>\n\nProduct select karo:", render_store_products_kb(prods, back_cb=f"store_cat_{cid}"))


@dp.callback_query(F.data.startswith("store_mode_"))
async def cb_store_mode(call: CallbackQuery) -> None:
    await call.answer()
    _, _, cid_s, mode = call.data.split("_", 3)
    cid = int(cid_s)
    prods = (
        db_query(
            "SELECT id, name, price, coin_price FROM products WHERE is_active=1 AND category_id=? AND LOWER(device_mode)=? AND (COALESCE(price,0)>0 OR COALESCE(coin_price,0)>0) ORDER BY id DESC",
            (cid, mode.lower()),
            fetchall=True,
        )
        or []
    )
    title = "🔓 <b>ROOT PROJECTS</b>" if mode == "root" else "🔒 <b>NON-ROOT PROJECTS</b>"
    if not prods:
        await fast_show(
            call,
            f"{title}\n\n📦 <b>Is mode mein koi product nahi hai.</b>",
            InlineKeyboardMarkup(inline_keyboard=[[make_slot_button("btn_back", callback_data=f"store_cat_{cid}")]]),
        )
        return
    await fast_show(call, f"{title}\n\nProduct select karo:", render_store_products_kb(prods, back_cb=f"store_cat_{cid}"))


@dp.callback_query(F.data.startswith("store_cat_"))
async def cb_store_cat(call: CallbackQuery) -> None:
    await call.answer()
    token = call.data.split("store_cat_", 1)[1]
    prompt_txt = get_setting("store_prompt", "Product select karo:")
    cid = int(token)
    cat_row = db_query("SELECT name FROM categories WHERE id=?", (cid,), fetchone=True)
    cname = esc(cat_row[0]) if cat_row else f"Category #{cid}"

    if cat_row and "SKETCHWARE" in str(cat_row[0]).upper():
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [build_btn("🔓 Root Projects", callback_data=f"store_mode_{cid}_root", style="danger")],
                [build_btn("🔒 Non-Root Projects", callback_data=f"store_mode_{cid}_nonroot", style="success")],
                [build_btn("📦 All Sketchware", callback_data=f"store_cat_raw_{cid}", style="primary")],
                [make_slot_button("btn_back", callback_data="user_buy_menu")],
            ]
        )
        await fast_show(call, f"<b>{cname}</b>\n\nMode select karo:", kb)
        return

    prods = (
        db_query(
            "SELECT id, name, price, coin_price FROM products WHERE is_active=1 AND category_id=? AND (COALESCE(price,0)>0 OR COALESCE(coin_price,0)>0) ORDER BY id DESC",
            (cid,),
            fetchall=True,
        )
        or []
    )
    if not prods:
        await fast_show(
            call,
            f"<b>{cname}</b>\n\n📦 <b>Is category mein koi product nahi hai.</b>",
            InlineKeyboardMarkup(inline_keyboard=[[make_slot_button("btn_back", callback_data="user_buy_menu")]]),
        )
        return

    await fast_show(
        call,
        f"<b>{cname}</b>\n\n{esc(prompt_txt)}",
        render_store_products_kb(prods, back_cb="user_buy_menu"),
    )


@dp.callback_query(F.data.startswith("prod_view_"))
async def cb_prod_view(call: CallbackQuery) -> None:
    pid = int(call.data.split("prod_view_", 1)[1])
    row = db_query(
        """
        SELECT p.id, p.name, p.price, p.coin_price, p.caption, p.demo_video_url, p.file_name, p.media_json, c.name, p.device_mode
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.id=? AND p.is_active=1
        """,
        (pid,),
        fetchone=True,
    )
    if not row:
        await call.answer("Not found!", show_alert=True)
        return
    _, name, price, coin_price, caption, demo_url, file_name, media_json_raw, cat_name, dmode = row
    price = float(price or 0.0)
    coin_price = float(coin_price or 0.0)
    if price <= 0 and coin_price <= 0:
        await call.answer("Product unavailable!", show_alert=True)
        return

    await call.answer()
    media_cnt = len(parse_media_items(media_json_raw or "[]", "", "", ""))
    parts = [
        f"📦 <b>{esc(name)}</b>",
        f"<b>Category:</b> {esc(cat_name or 'General')}" + (f" ({esc(dmode.upper())})" if dmode else ""),
    ]
    if price > 0:
        parts.append(f"💰 <b>Price:</b> <b>{fmt_inr(price)}</b>")
    if coin_price > 0:
        parts.append(f"🪙 <b>Coin Price:</b> <b>{fmt_coins(coin_price)}</b>")
    if caption:
        parts.append(f"📝 {caption}")
    if media_cnt > 1:
        parts.append(f"📎 Content: <b>{media_cnt} items (unlocked after buy)</b>")
    elif file_name:
        parts.append("📎 Content: <b>Locked (unlocked after buy)</b>")
    has_demo = bool(normalize_link(demo_url or ""))
    if has_demo:
        parts.append("\n⚠️ <b>CONFIRM BUY</b> se pehle <b>DEMO VIDEO 📺</b> zaroor dekho.")

    clean_demo_url = normalize_link(demo_url or "")
    demo_btn = (
        build_btn("DEMO VIDEO 📺", url=clean_demo_url, style="danger")
        if (clean_demo_url and is_valid_tg_url(clean_demo_url))
        else build_btn("DEMO VIDEO 📺", callback_data=f"prod_demo_{pid}", style="danger")
    )

    buy_rows: List[List[InlineKeyboardButton]] = []
    if price > 0:
        buy_rows.append([build_btn(f"✅ CONFIRM BUY ({fmt_inr(price)})", callback_data=f"prod_buy_{pid}", style="success")])
    if coin_price > 0:
        buy_rows.append([build_btn(f"🪙 BUY WITH COINS ({fmt_coins(coin_price)})", callback_data=f"prod_buy_coin_{pid}", style="primary")])

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            *([[demo_btn]] if has_demo else []),
            *buy_rows,
            [make_slot_button("btn_back", callback_data="user_buy_menu")],
        ]
    )
    await fast_show(call, "\n".join(parts), kb)


@dp.callback_query(F.data.startswith("prod_demo_"))
async def cb_prod_demo(call: CallbackQuery) -> None:
    uid = call.from_user.id
    await call.answer("Demo load ho raha hai...")
    try:
        pid = int(call.data.split("prod_demo_", 1)[1])
    except ValueError:
        await bot.send_message(uid, "⚠️ Invalid product ID.", reply_markup=back_to_main_kb())
        return

    row = db_query("SELECT name, demo_video_url FROM products WHERE id=?", (pid,), fetchone=True)
    pname = str(row[0]) if row else f"Product #{pid}"
    purl = str(row[1] or "") if row else ""
    await send_demo_video_to_user(
        user_id=uid,
        back_cb=f"prod_view_{pid}",
        product_name=pname,
        product_demo_url=purl,
    )


@dp.callback_query(F.data.startswith("prod_buy_coin_"))
async def cb_prod_buy_coin(call: CallbackQuery) -> None:
    pid = int(call.data.split("prod_buy_coin_", 1)[1])
    uid = call.from_user.id
    prod = db_query(
        "SELECT name, coin_price, caption, link, file_id, file_type, file_name, media_json, post_text FROM products WHERE id=? AND is_active=1",
        (pid,),
        fetchone=True,
    )
    user = db_query("SELECT first_name, username, phone, coins FROM users WHERE user_id=?", (uid,), fetchone=True)
    if not prod or not user:
        await call.answer("Not found!", show_alert=True)
        return

    name, coin_price, caption, link, file_id, file_type, file_name, media_json_raw, post_text = (
        prod[0],
        float(prod[1] or 0.0),
        str(prod[2] or ""),
        str(prod[3] or ""),
        str(prod[4] or ""),
        str(prod[5] or ""),
        str(prod[6] or ""),
        str(prod[7] or "[]"),
        str(prod[8] or ""),
    )
    if coin_price <= 0:
        await call.answer("Coin buy enabled nahi hai!", show_alert=True)
        return

    ufname, uuname, uphone, ucoins = (
        user[0] or (call.from_user.first_name or "User"),
        user[1] or (call.from_user.username or ""),
        user[2] or "None",
        float(user[3] or 0.0),
    )
    if ucoins < coin_price:
        await call.answer(f"Coins kam hai! {fmt_coins(coin_price)} chahiye", show_alert=True)
        return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE users SET coins = coins - ?, orders_count = COALESCE(orders_count, 0) + 1 WHERE user_id=? AND coins >= ?",
            (coin_price, uid, coin_price),
        )
        if cur.rowcount != 1:
            conn.rollback()
            await call.answer("Coin error!", show_alert=True)
            return
        cur.execute(
            "INSERT INTO orders (user_id, product_name, price_paid, created_at) VALUES (?, ?, ?, ?)",
            (uid, f"{name} [COINS]", 0.0, now_str),
        )
        conn.commit()
    finally:
        conn.close()

    create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Redeemed ✅", show_alert=True)
    await deliver_file_product(uid, name, fmt_coins(coin_price), caption, link, file_id, file_type, file_name, media_json_raw, post_text)

    if ADMIN_ID:
        uname_txt = f"@{esc(uuname)}" if uuname else "None"
        try:
            await bot.send_message(
                ADMIN_ID,
                "🪙 <b>COIN PURCHASE</b>\n"
                f"👤 User: {esc(ufname)} ({uname_txt}) | <code>{uid}</code>\n"
                f"📞 Phone: <code>{esc(uphone)}</code>\n"
                f"📦 Product: {esc(name)} | <b>{fmt_coins(coin_price)}</b>",
            )
        except Exception:
            pass


@dp.callback_query(F.data.startswith("prod_buy_"))
async def cb_prod_buy(call: CallbackQuery) -> None:
    pid = int(call.data.split("prod_buy_", 1)[1])
    uid = call.from_user.id
    prod = db_query(
        "SELECT name, price, caption, link, file_id, file_type, file_name, media_json, post_text FROM products WHERE id=? AND is_active=1",
        (pid,),
        fetchone=True,
    )
    user = db_query("SELECT first_name, username, phone, balance FROM users WHERE user_id=?", (uid,), fetchone=True)
    if not prod or not user:
        await call.answer("Not found!", show_alert=True)
        return

    name, price, caption, link, file_id, file_type, file_name, media_json_raw, post_text = (
        prod[0],
        float(prod[1] or 0.0),
        str(prod[2] or ""),
        str(prod[3] or ""),
        str(prod[4] or ""),
        str(prod[5] or ""),
        str(prod[6] or ""),
        str(prod[7] or "[]"),
        str(prod[8] or ""),
    )
    if price <= 0:
        await call.answer("INR purchase disabled!", show_alert=True)
        return

    ufname, uuname, uphone, ubal = (
        user[0] or (call.from_user.first_name or "User"),
        user[1] or (call.from_user.username or ""),
        user[2] or "None",
        float(user[3] or 0.0),
    )
    if ubal < price:
        await call.answer(f"Balance kam hai! {fmt_inr(price)} chahiye", show_alert=True)
        return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            "UPDATE users SET balance = balance - ?, spent = COALESCE(spent, 0) + ?, orders_count = COALESCE(orders_count, 0) + 1 WHERE user_id=? AND balance >= ?",
            (price, price, uid, price),
        )
        if cur.rowcount != 1:
            conn.rollback()
            await call.answer("Balance error!", show_alert=True)
            return
        cur.execute(
            "INSERT INTO orders (user_id, product_name, price_paid, created_at) VALUES (?, ?, ?, ?)",
            (uid, name, price, now_str),
        )
        conn.commit()
    finally:
        conn.close()

    create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Confirmed ✅", show_alert=True)
    await deliver_file_product(uid, name, fmt_inr(price), caption, link, file_id, file_type, file_name, media_json_raw, post_text)

    if ADMIN_ID:
        uname_txt = f"@{esc(uuname)}" if uuname else "None"
        cred_lines = [
            "🧾 <b>NEW PURCHASE CREDENTIALS</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"📛 <b>Name:</b> {esc(ufname)}",
            f"🔗 <b>Username:</b> {uname_txt}",
            f"🆔 <b>User ID:</b> <code>{uid}</code>",
            f"📞 <b>Phone Number:</b> <code>{esc(uphone)}</code>",
            f"📦 <b>Product Name:</b> {esc(name)}",
            f"💰 <b>Price:</b> <b>{fmt_inr(price)}</b>",
            f"🕒 <b>Time:</b> <code>{now_str}</code>",
        ]
        if link:
            cred_lines.append(f"🔗 <b>Link:</b> {esc(link)}")
        if file_id:
            cred_lines.append(f"📎 <b>File Type:</b> <code>{esc(file_type or 'file')}</code>")
        try:
            await bot.send_message(ADMIN_ID, "\n".join(cred_lines))
        except Exception:
            pass


# ==============================================================================
# 10. ADMIN PANEL (/admin)
# ==============================================================================
@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await send_admin_home(message)


@dp.callback_query(F.data == "adm_home")
async def cb_adm_home(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.clear()
    await send_admin_home(call)


@dp.callback_query(F.data == "adm_stats")
async def cb_adm_stats(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    total_users = (db_query("SELECT COUNT(*) FROM users", fetchone=True) or [0])[0]
    phone_users = (db_query("SELECT COUNT(*) FROM users WHERE phone IS NOT NULL AND phone != ''", fetchone=True) or [0])[0]
    banned_users = (db_query("SELECT COUNT(*) FROM users WHERE COALESCE(is_banned, 0)=1", fetchone=True) or [0])[0]
    total_prods = (db_query("SELECT COUNT(*) FROM products", fetchone=True) or [0])[0]
    total_orders = (db_query("SELECT COUNT(*) FROM orders", fetchone=True) or [0])[0]
    total_sales = float((db_query("SELECT COALESCE(SUM(price_paid), 0) FROM orders", fetchone=True) or [0])[0])
    total_balance = float((db_query("SELECT COALESCE(SUM(balance), 0) FROM users", fetchone=True) or [0])[0])
    total_coins = float((db_query("SELECT COALESCE(SUM(coins), 0) FROM users", fetchone=True) or [0])[0])
    total_refs = (db_query("SELECT COUNT(*) FROM referrals", fetchone=True) or [0])[0]
    dep_ok = (db_query("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM deposits WHERE status='approved'", fetchone=True) or (0, 0))
    dep_pending = (db_query("SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM deposits WHERE status='pending'", fetchone=True) or (0, 0))

    text = (
        "📈 <b>BOT STATISTICS</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Total Users:</b> <b>{int(total_users)}</b>\n"
        f"📱 <b>Verified Phones:</b> <b>{int(phone_users)}</b>\n"
        f"🚫 <b>Banned Users:</b> <b>{int(banned_users)}</b>\n"
        f"🚀 <b>Total Referrals:</b> <b>{int(total_refs)}</b>\n"
        f"🪙 <b>Users Coins Sum:</b> <b>{fmt_coins(total_coins)}</b>\n"
        f"📦 <b>Products:</b> <b>{int(total_prods)}</b>\n"
        f"🛒 <b>Total Orders:</b> <b>{int(total_orders)}</b>\n"
        f"💵 <b>Total Sales:</b> <b>{fmt_inr(total_sales)}</b>\n"
        f"💰 <b>Users Balance Sum:</b> <b>{fmt_inr(total_balance)}</b>\n"
        f"✅ <b>Approved Deposits:</b> {int(dep_ok[0])} ({fmt_inr(dep_ok[1])})\n"
        f"⏳ <b>Pending Deposits:</b> {int(dep_pending[0])} ({fmt_inr(dep_pending[1])})"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("🔄 Refresh", callback_data="adm_stats", style="success")],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await fast_show(call, text, kb)


@dp.callback_query(F.data == "adm_history")
async def cb_adm_history(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    deps = db_query(
        "SELECT deposit_id, user_id, amount, utr, status, created_at FROM deposits ORDER BY rowid DESC LIMIT 8",
        fetchall=True,
    ) or []
    ords = db_query(
        "SELECT id, user_id, product_name, price_paid, created_at FROM orders ORDER BY id DESC LIMIT 8",
        fetchall=True,
    ) or []

    dep_lines = ["<b>Recent Deposits:</b>"]
    if deps:
        for did, uid, amt, utr, st, dt in deps:
            dep_lines.append(f"• <code>{uid}</code> | <b>{fmt_inr(amt)}</b> | <code>{esc(st)}</code> | UTR: <code>{esc(utr or '-')}</code>")
    else:
        dep_lines.append("• None")

    ord_lines = ["\n<b>Recent Purchases:</b>"]
    if ords:
        for oid, uid, pname, paid, dt in ords:
            ord_lines.append(f"• #{oid} | <code>{uid}</code> | {esc(pname)} — <b>{fmt_inr(paid)}</b>")
    else:
        ord_lines.append("• None")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("🔄 Refresh", callback_data="adm_history", style="primary")],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await fast_show(call, "📜 <b>ADMIN HISTORY</b>\n━━━━━━━━━━━━━━━━━━\n" + "\n".join(dep_lines + ord_lines), kb)


@dp.callback_query(F.data == "adm_toggle_bot")
async def cb_adm_toggle_bot(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    cur = get_setting("bot_status", "ON")
    nxt = "OFF" if cur == "ON" else "ON"
    set_setting("bot_status", nxt)
    await call.answer(f"Status: {nxt}", show_alert=True)
    await send_admin_home(call, f"Status set to {nxt}!")


@dp.callback_query(F.data == "adm_set_refer_coins")
async def cb_adm_set_refer_coins(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    cur = esc(get_setting("refer_reward_coins", "1.0"))
    await state.set_state(AdminStates.wait_for_refer_coins)
    await fast_show(call, f"🪙 Current Per-Refer Coin: <b>{cur}</b>\nEnter new coin amount (e.g., <code>1</code>):", admin_back_kb())


@dp.message(AdminStates.wait_for_refer_coins)
async def msg_adm_save_refer_coins(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        val = max(0.0, round(float((message.text or "").strip()), 2))
    except ValueError:
        await message.answer("❌ Enter a valid number.")
        return
    set_setting("refer_reward_coins", str(val))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Per-refer coin set to {val}!")


# --- Category Manager ---
@dp.callback_query(F.data == "adm_cat_menu")
async def cb_adm_cat_menu(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    cats = (
        db_query(
            """
            SELECT c.id, c.name, COUNT(p.id)
            FROM categories c
            LEFT JOIN products p ON p.category_id = c.id
            GROUP BY c.id, c.name
            ORDER BY c.id ASC
            """,
            fetchall=True,
        )
        or []
    )
    lines = [f"• #{cid}: <b>{esc(cname)}</b> ({cnt} products)" for cid, cname, cnt in cats]
    rows: List[List[InlineKeyboardButton]] = []
    for cid, cname, cnt in cats:
        rows.append([
            build_btn(f"✏️ {cname}", callback_data=f"adm_cat_edit_{cid}", style="primary"),
            build_btn("🗑", callback_data=f"adm_cat_del_{cid}", style="danger"),
        ])
    rows.append([build_btn("➕ Add Category", callback_data="adm_cat_add", style="success")])
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    body = "\n".join(lines) if lines else "No categories yet."
    await fast_show(call, f"{top}📁 <b>CATEGORIES</b>\n━━━━━━━━━━━━━━━━━━\n{body}", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data == "adm_cat_add")
async def cb_adm_cat_add(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.add_cat_name)
    await fast_show(call, "➕ Enter new category name:", admin_back_kb())


@dp.message(AdminStates.add_cat_name)
async def msg_adm_cat_add(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    cname = (message.text or "").strip()
    if not cname:
        await message.answer("❌ Enter a category name.")
        return
    db_query("INSERT OR IGNORE INTO categories (name) VALUES (?)", (cname,))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Category '{cname}' added!")


@dp.callback_query(F.data.startswith("adm_cat_edit_"))
async def cb_adm_cat_edit(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    cid = int(call.data.split("adm_cat_edit_", 1)[1])
    row = db_query("SELECT name FROM categories WHERE id=?", (cid,), fetchone=True)
    if not row:
        await call.answer("Not found!", show_alert=True)
        return
    await call.answer()
    await state.update_data(edit_cat_id=cid)
    await state.set_state(AdminStates.edit_cat_name)
    await fast_show(call, f"✏️ Current: <b>{esc(row[0])}</b>\nEnter new category name:", admin_back_kb())


@dp.message(AdminStates.edit_cat_name)
async def msg_adm_cat_edit(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    cid = int((await state.get_data())["edit_cat_id"])
    cname = (message.text or "").strip()
    if not cname:
        await message.answer("❌ Enter a valid category name.")
        return
    db_query("UPDATE categories SET name=? WHERE id=?", (cname, cid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Category name '{cname}' updated!")


@dp.callback_query(F.data.startswith("adm_cat_del_"))
async def cb_adm_cat_del(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    cid = int(call.data.split("adm_cat_del_", 1)[1])
    row = db_query("SELECT name FROM categories WHERE id=?", (cid,), fetchone=True)
    cname = str(row[0]) if row else f"#{cid}"
    db_query("UPDATE products SET category_id=NULL WHERE category_id=?", (cid,))
    db_query("DELETE FROM categories WHERE id=?", (cid,))
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_cat_menu(call, banner=f"Category '{cname}' deleted!")


# --- Button Layout Editor ---
def move_layout_key(layout: List[List[str]], key: str, direction: str) -> Tuple[List[List[str]], str]:
    r_idx = c_idx = -1
    for r, row in enumerate(layout):
        if key in row:
            r_idx, c_idx = r, row.index(key)
            break
    if r_idx == -1:
        return layout, "Button not found."

    label = get_menu_key_label(key)

    if direction == "up":
        if r_idx == 0:
            return layout, f"'{label}' is already in the top row."
        layout[r_idx].pop(c_idx)
        layout[r_idx - 1].append(key)
        if not layout[r_idx]:
            layout.pop(r_idx)
        return layout, f"'{label}' moved UP to row {r_idx}!"

    if direction == "down":
        if r_idx >= len(layout) - 1:
            return layout, f"'{label}' is already in the bottom row."
        layout[r_idx].pop(c_idx)
        if r_idx + 1 < len(layout):
            layout[r_idx + 1].insert(0, key)
        else:
            layout.append([key])
        if not layout[r_idx]:
            layout.pop(r_idx)
        return layout, f"'{label}' moved DOWN to the next row!"

    if direction == "left":
        if c_idx > 0:
            layout[r_idx][c_idx - 1], layout[r_idx][c_idx] = layout[r_idx][c_idx], layout[r_idx][c_idx - 1]
            return layout, f"'{label}' moved LEFT!"
        if r_idx > 0 and len(layout[r_idx - 1]) < 4:
            layout[r_idx].pop(c_idx)
            layout[r_idx - 1].append(key)
            if not layout[r_idx]:
                layout.pop(r_idx)
            return layout, f"'{label}' moved to the end of the row above!"
        return layout, f"'{label}' cannot move LEFT any further."

    if direction == "right":
        if c_idx < len(layout[r_idx]) - 1:
            layout[r_idx][c_idx + 1], layout[r_idx][c_idx] = layout[r_idx][c_idx], layout[r_idx][c_idx + 1]
            return layout, f"'{label}' moved RIGHT!"
        if r_idx < len(layout) - 1 and len(layout[r_idx + 1]) < 4:
            layout[r_idx].pop(c_idx)
            layout[r_idx + 1].insert(0, key)
            if not layout[r_idx]:
                layout.pop(r_idx)
            return layout, f"'{label}' moved to the start of the row below!"
        return layout, f"'{label}' cannot move RIGHT any further."

    if direction == "split":
        if len(layout[r_idx]) <= 1:
            return layout, f"'{label}' is already in its own row."
        layout[r_idx].pop(c_idx)
        layout.insert(r_idx + 1, [key])
        return layout, f"'{label}' split into its own row!"

    return layout, "Unknown move."


@dp.callback_query(F.data == "adm_layout_menu")
async def cb_adm_layout_menu(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    layout = get_menu_layout()
    lines = []
    rows: List[List[InlineKeyboardButton]] = []
    for r_i, row in enumerate(layout):
        labels = [get_menu_key_label(k) for k in row]
        lines.append(f"Row {r_i + 1}: " + " | ".join(f"<b>{esc(x)}</b>" for x in labels))
        btn_row = [build_btn(f"⚙️ {get_menu_key_label(k)}", callback_data=f"lay_pick_{k}", style="primary") for k in row]
        rows.append(btn_row)
    rows.append([build_btn("🔄 Reset Layout", callback_data="lay_reset", style="danger")])
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(
        call,
        f"{top}📐 <b>BUTTON LAYOUT (Single Button Move)</b>\n━━━━━━━━━━━━━━━━━━\n" + "\n".join(lines),
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.callback_query(F.data.startswith("lay_pick_"))
async def cb_lay_pick(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    key = call.data.split("lay_pick_", 1)[1]
    await call.answer()
    layout = get_menu_layout()
    pos = "N/A"
    for r_i, row in enumerate(layout):
        if key in row:
            pos = f"Row {r_i + 1}, Col {row.index(key) + 1}"
            break
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("⬆️ UP (Single Btn)", callback_data=f"lay_mv_up_{key}", style="primary")],
            [
                build_btn("⬅️ LEFT", callback_data=f"lay_mv_left_{key}", style="success"),
                build_btn("➡️ RIGHT", callback_data=f"lay_mv_right_{key}", style="success"),
            ],
            [build_btn("⬇️ DOWN (Single Btn)", callback_data=f"lay_mv_down_{key}", style="primary")],
            [build_btn("↔️ Split Own Row", callback_data=f"lay_mv_split_{key}", style="danger")],
            [build_btn("BACK ◀️", callback_data="adm_layout_menu", style="danger")],
        ]
    )
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(call, f"{top}📐 <b>{esc(get_menu_key_label(key))}</b> (<code>{key}</code>)\nPosition: <b>{pos}</b>", kb)


@dp.callback_query(F.data.startswith("lay_mv_"))
async def cb_lay_move(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    rest = call.data.split("lay_mv_", 1)[1]
    direction, key = rest.split("_", 1)
    layout = get_menu_layout()
    new_layout, msg = move_layout_key(layout, key, direction)
    save_menu_layout(new_layout)
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_lay_pick(call, banner=msg)


@dp.callback_query(F.data == "lay_reset")
async def cb_lay_reset(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    save_menu_layout(DEFAULT_MENU_LAYOUT)
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_layout_menu(call, banner="All buttons reset to the default layout!")


# --- Custom Buttons Manager ---
@dp.callback_query(F.data == "adm_cbtn_menu")
async def cb_adm_cbtn_menu(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    btns = db_query(
        "SELECT id, label, url, style, is_panel FROM custom_buttons ORDER BY is_panel DESC, id ASC",
        fetchall=True,
    ) or []
    rows: List[List[InlineKeyboardButton]] = []
    lines = []
    for bid, label, url, style, is_panel in btns:
        tag = " [PANEL]" if int(is_panel or 0) == 1 else ""
        lines.append(f"• <b>{esc(label)}</b>{tag} [{esc(style)}] → <code>{esc(url)}</code>")
        rows.append([
            build_btn(f"✏️ {label}", callback_data=f"adm_cbtn_edit_{bid}", style=str(style or "primary")),
            build_btn("🗑 Remove", callback_data=f"adm_cbtn_del_{bid}", style="danger"),
        ])
    rows.append([build_btn("➕ Add Custom Button", callback_data="adm_cbtn_add", style="success")])
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    body = "\n".join(lines) if lines else "No custom buttons yet."
    await fast_show(call, f"{top}🔗 <b>CUSTOM BUTTONS</b>\n━━━━━━━━━━━━━━━━━━\n{body}", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("adm_cbtn_edit_"))
async def cb_adm_cbtn_edit(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    bid = int(call.data.split("adm_cbtn_edit_", 1)[1])
    row = db_query("SELECT label, url, style FROM custom_buttons WHERE id=?", (bid,), fetchone=True)
    if not row:
        await call.answer("Not found!", show_alert=True)
        return
    await call.answer()
    label, url, style = row
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("✏️ Name + Emoji", callback_data=f"cbtn_elbl_{bid}", style="primary")],
            [build_btn("🔗 Link (https://)", callback_data=f"cbtn_eurl_{bid}", style="primary")],
            [
                build_btn("🔵 Primary", callback_data=f"cbtn_esty_{bid}_primary", style="primary"),
                build_btn("🟢 Success", callback_data=f"cbtn_esty_{bid}_success", style="success"),
                build_btn("🔴 Danger", callback_data=f"cbtn_esty_{bid}_danger", style="danger"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_cbtn_menu", style="danger")],
        ]
    )
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(
        call,
        f"{top}✏️ <b>Edit Custom Button #{bid}</b>\nName: <b>{esc(label)}</b> | Color: <b>{esc(style)}</b>\nLink: <code>{esc(url)}</code>",
        kb,
    )


@dp.callback_query(F.data.startswith("cbtn_elbl_"))
async def cb_cbtn_elbl(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_cbtn_id=int(call.data.split("cbtn_elbl_", 1)[1]))
    await state.set_state(AdminStates.edit_cbtn_label)
    await fast_show(call, "✏️ Enter new name + emoji:", admin_back_kb())


@dp.message(AdminStates.edit_cbtn_label)
async def msg_cbtn_elbl(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    bid = int((await state.get_data())["edit_cbtn_id"])
    lbl = (message.text or "").strip()
    if lbl:
        db_query("UPDATE custom_buttons SET label=? WHERE id=?", (lbl, bid))
        create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Custom button '{lbl}' updated!")


@dp.callback_query(F.data.startswith("cbtn_eurl_"))
async def cb_cbtn_eurl(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_cbtn_id=int(call.data.split("cbtn_eurl_", 1)[1]))
    await state.set_state(AdminStates.edit_cbtn_url)
    await fast_show(call, "🔗 Enter new <code>https://</code> link:", admin_back_kb())


@dp.message(AdminStates.edit_cbtn_url)
async def msg_cbtn_eurl(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    bid = int((await state.get_data())["edit_cbtn_id"])
    url = normalize_link(message.text or "")
    if not url or not is_valid_tg_url(url):
        await message.answer("❌ Enter a valid <code>https://</code> link.")
        return
    db_query("UPDATE custom_buttons SET url=? WHERE id=?", (url, bid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Custom button #{bid} link updated!")


@dp.callback_query(F.data.startswith("cbtn_esty_"))
async def cb_cbtn_esty(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    parts = call.data.split("_")
    style = parts[-1]
    bid = int(parts[2])
    row = db_query("SELECT label FROM custom_buttons WHERE id=?", (bid,), fetchone=True)
    lbl = str(row[0]) if row else f"#{bid}"
    if style in {"primary", "success", "danger"}:
        db_query("UPDATE custom_buttons SET style=? WHERE id=?", (style, bid))
        create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_cbtn_menu(call, banner=f"Button '{lbl}' colour set to {style}!")


@dp.callback_query(F.data == "adm_cbtn_add")
async def cb_adm_cbtn_add(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.add_cbtn_label)
    await fast_show(call, "➕ Step 1/3: Enter button name + emoji (e.g., <code>PAID PANEL STORE 🚀</code>):", admin_back_kb())


@dp.message(AdminStates.add_cbtn_label)
async def msg_adm_cbtn_label(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    label = (message.text or "").strip()
    if not label:
        await message.answer("❌ Enter a button name.")
        return
    await state.update_data(cbtn_label=label)
    await state.set_state(AdminStates.add_cbtn_style)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("🔵 Primary", callback_data="cbtn_sty_primary", style="primary"),
                build_btn("🟢 Success", callback_data="cbtn_sty_success", style="success"),
                build_btn("🔴 Danger", callback_data="cbtn_sty_danger", style="danger"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await message.answer("🎨 Step 2/3: Button colour chuno:", reply_markup=kb)


@dp.callback_query(AdminStates.add_cbtn_style, F.data.startswith("cbtn_sty_"))
async def cb_adm_cbtn_style(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    style = call.data.split("cbtn_sty_", 1)[1]
    if style not in {"primary", "success", "danger"}:
        style = "success"
    await call.answer()
    await state.update_data(cbtn_style=style)
    await state.set_state(AdminStates.add_cbtn_url)
    await fast_show(call, "🔗 Step 3/3: Enter <code>https://</code> link:", admin_back_kb())


@dp.message(AdminStates.add_cbtn_url)
async def msg_adm_cbtn_url(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    url = normalize_link(message.text or "")
    if not url or not is_valid_tg_url(url):
        await message.answer("❌ Enter a valid <code>https://</code> link.")
        return
    data = await state.get_data()
    label = data["cbtn_label"]
    style = data.get("cbtn_style", "success")
    db_query(
        "INSERT INTO custom_buttons (label, url, style, is_panel) VALUES (?, ?, ?, 0)",
        (label, url, style),
    )
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Custom button '{label}' added!")


@dp.callback_query(F.data.startswith("adm_cbtn_del_"))
async def cb_adm_cbtn_del(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    bid = int(call.data.split("adm_cbtn_del_", 1)[1])
    row = db_query("SELECT label FROM custom_buttons WHERE id=?", (bid,), fetchone=True)
    lbl = str(row[0]) if row else f"#{bid}"
    db_query("DELETE FROM custom_buttons WHERE id=?", (bid,))
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_cbtn_menu(call, banner=f"Button '{lbl}' removed!")


# --- ALL MANAGEMENT 💀 ---
@dp.callback_query(F.data == "adm_all_mgmt")
async def cb_adm_all_mgmt(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    panel_btn = db_query("SELECT url FROM custom_buttons WHERE is_panel=1 LIMIT 1", fetchone=True)
    checks = {
        "QR Code": bool(get_setting("qr_file_id") or os.path.exists(QR_IMAGE_PATH)),
        "UPI ID": bool(get_setting("upi_id").strip()),
        "Demo Video": bool(get_setting("demo_video_id").strip() or get_setting("demo_video_url").strip()),
        "Paid Panel Btn": bool(panel_btn and str(panel_btn[0]).strip()),
        "Tutorial Content": bool(get_setting("tutorial_text").strip()),
        "Owner Username": bool(get_setting("owner_username").strip()),
    }
    added = [f"✅ {k}" for k, v in checks.items() if v]
    missing = [f"❌ {k}" for k, v in checks.items() if not v]

    btn_summary = []
    for slot in BUTTON_SLOTS:
        cfg = get_btn_cfg(slot)
        btn_summary.append(f"• <code>{slot}</code>: {esc(cfg['emoji'])} {esc(cfg['text'])} [{cfg['style']}]")

    text = (
        "💀 <b>ALL MANAGEMENT STATUS</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "<b>Added:</b>\n" + ("\n".join(added) if added else "None") + "\n\n"
        "<b>Missing:</b>\n" + ("\n".join(missing) if missing else "None") + "\n\n"
        "<b>Button Styles:</b>\n" + "\n".join(btn_summary)
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("🎨 Edit Button Text / Emoji / Color", callback_data="adm_btn_menu", style="success")],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await fast_show(call, text, kb)


# --- QR, UPI, Owner, Welcome, Store Msg, Tutorial, Demo, Title ---
@dp.callback_query(F.data == "adm_set_qr")
async def cb_adm_set_qr(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_qr_photo)
    await fast_show(call, "🖼 Send QR image:", admin_back_kb())


@dp.message(AdminStates.wait_for_qr_photo, F.photo)
async def msg_adm_save_qr(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    photo = message.photo[-1]
    set_setting("qr_file_id", photo.file_id)
    buf = io.BytesIO()
    await bot.download(photo, destination=buf)
    with open(QR_IMAGE_PATH, "wb") as f:
        f.write(buf.getvalue())
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "QR code saved!")


@dp.callback_query(F.data == "adm_set_upi")
async def cb_adm_set_upi(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_upi_id)
    await fast_show(call, f"💳 Current UPI: <code>{esc(get_setting('upi_id') or 'None')}</code>\nEnter new UPI ID:", admin_back_kb())


@dp.message(AdminStates.wait_for_upi_id)
async def msg_adm_save_upi(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip()
    set_setting("upi_id", "" if txt.lower() == "clear" else txt)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "UPI ID saved!")


@dp.callback_query(F.data == "adm_set_demo")
async def cb_adm_set_demo(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_demo_video)
    await fast_show(call, "📺 Send a <b>Demo Video</b> or <code>https://</code> link:", admin_back_kb())


@dp.message(AdminStates.wait_for_demo_video)
async def msg_adm_save_demo(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    if message.video:
        set_setting("demo_video_id", message.video.file_id)
        set_setting("demo_video_url", "")
    else:
        url = normalize_link(message.text or "")
        set_setting("demo_video_url", url)
        set_setting("demo_video_id", "")
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "Demo video updated!")


@dp.callback_query(F.data == "adm_set_tutorial")
async def cb_adm_set_tutorial(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_tutorial_content)
    await fast_show(call, "📽️ Send tutorial <b>text</b> or <b>video</b> (with caption):", admin_back_kb())


@dp.message(AdminStates.wait_for_tutorial_content)
async def msg_adm_save_tutorial(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    if message.video:
        set_setting("tutorial_video_id", message.video.file_id)
        if message.caption:
            set_setting("tutorial_text", message.caption)
    else:
        set_setting("tutorial_video_id", "")
        set_setting("tutorial_text", message.html_text or message.text or DEFAULT_TUTORIAL)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "Tutorial updated!")


@dp.callback_query(F.data == "adm_set_owner")
async def cb_adm_set_owner(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_owner_username)
    await fast_show(call, "👑 Enter owner <code>@username</code>:", admin_back_kb())


@dp.message(AdminStates.wait_for_owner_username)
async def msg_adm_save_owner(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    raw = (message.text or "").strip()
    handle = raw if raw.startswith("@") else f"@{raw.lstrip('@')}"
    set_setting("owner_username", handle)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Owner set: {handle}")


@dp.callback_query(F.data == "adm_set_welcome")
async def cb_adm_set_welcome(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_welcome_text)
    await fast_show(call, "👋 Enter welcome message:", admin_back_kb())


@dp.message(AdminStates.wait_for_welcome_text)
async def msg_adm_save_welcome(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    set_setting("welcome_message", message.html_text or message.text or DEFAULT_WELCOME)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "Welcome message updated!")


@dp.callback_query(F.data == "adm_set_store_prompt")
async def cb_adm_set_store_prompt(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_store_prompt)
    cur = esc(get_setting("store_prompt", "Product select karo:"))
    await fast_show(call, f"🛒 Current: <code>{cur}</code>\nEnter new store text:", admin_back_kb())


@dp.message(AdminStates.wait_for_store_prompt)
async def msg_adm_save_store_prompt(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip() or "Product select karo:"
    set_setting("store_prompt", txt)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, "Store text updated!")


@dp.callback_query(F.data == "adm_set_title")
async def cb_adm_set_title(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_bot_title)
    await fast_show(call, "🏷 Enter bot title:", admin_back_kb())


@dp.message(AdminStates.wait_for_bot_title)
async def msg_adm_save_title(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    title = (message.text or "").strip() or "FILE SELLING STORE"
    set_setting("bot_title", title)
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Bot title updated: {title}")


# --- Button Editor ---
@dp.callback_query(F.data == "adm_btn_menu")
async def cb_adm_btn_menu(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    rows = []
    for slot in BUTTON_SLOTS:
        cfg = get_btn_cfg(slot)
        lbl = f"{cfg['text']} {cfg['emoji']}".strip()
        rows.append([build_btn(f"{lbl} [{cfg['style']}]", callback_data=f"adm_btn_pick_{slot}", style=cfg["style"])])
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(call, f"{top}🎨 <b>Button Editor</b>:", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("adm_btn_pick_"))
async def cb_adm_btn_pick(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    slot = call.data.split("adm_btn_pick_", 1)[1]
    if slot not in BUTTON_SLOTS:
        return
    await call.answer()
    cfg = get_btn_cfg(slot)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("✏️ Name + Emoji", callback_data=f"adm_bname_{slot}", style="success")],
            [
                build_btn("✏️ Text Only", callback_data=f"adm_btxt_{slot}", style="primary"),
                build_btn("😀 Emoji Only", callback_data=f"adm_bemo_{slot}", style="primary"),
            ],
            [build_btn("✨ Custom Emoji ID", callback_data=f"adm_bcemo_{slot}", style="primary")],
            [
                build_btn("🔵 Primary", callback_data=f"adm_bsty_{slot}_primary", style="primary"),
                build_btn("🟢 Success", callback_data=f"adm_bsty_{slot}_success", style="success"),
                build_btn("🔴 Danger", callback_data=f"adm_bsty_{slot}_danger", style="danger"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_btn_menu", style="danger")],
        ]
    )
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(
        call,
        f"{top}🎨 <b>{slot}</b>\nText: <b>{esc(cfg['text'])}</b> | Emoji: <b>{esc(cfg['emoji'])}</b> | Color: <b>{cfg['style']}</b>",
        kb,
    )


@dp.callback_query(F.data.startswith("adm_bname_"))
async def cb_adm_bname(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    slot = call.data.split("adm_bname_", 1)[1]
    await state.update_data(edit_slot=slot)
    await state.set_state(AdminStates.wait_for_btn_name_emoji)
    await fast_show(call, f"✏️ <code>{slot}</code> - enter new <b>Name + Emoji</b> (e.g., <code>REFER TO EARN 🚀</code>):", admin_back_kb())


@dp.message(AdminStates.wait_for_btn_name_emoji)
async def msg_adm_bname(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    slot = (await state.get_data()).get("edit_slot")
    raw = (message.text or "").strip()
    if slot and raw:
        set_setting(f"{slot}_text", raw)
        set_setting(f"{slot}_emoji", "")
        create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Button '{raw}' saved!")


@dp.callback_query(F.data.startswith("adm_btxt_"))
async def cb_adm_btxt(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_slot=call.data.split("adm_btxt_", 1)[1])
    await state.set_state(AdminStates.wait_for_btn_text)
    await fast_show(call, "✏️ Enter new text:", admin_back_kb())


@dp.message(AdminStates.wait_for_btn_text)
async def msg_adm_btxt(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    slot = (await state.get_data()).get("edit_slot")
    txt = (message.text or "").strip()
    if slot and txt:
        set_setting(f"{slot}_text", txt)
        create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Button text '{txt}' set!")


@dp.callback_query(F.data.startswith("adm_bemo_"))
async def cb_adm_bemo(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_slot=call.data.split("adm_bemo_", 1)[1])
    await state.set_state(AdminStates.wait_for_btn_emoji)
    await fast_show(call, "😀 Enter emoji (or <code>none</code>):", admin_back_kb())


@dp.message(AdminStates.wait_for_btn_emoji)
async def msg_adm_bemo(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    slot = (await state.get_data()).get("edit_slot")
    txt = (message.text or "").strip()
    val = "" if txt.lower() == "none" else txt
    if slot:
        set_setting(f"{slot}_emoji", val)
        create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Button emoji '{val or 'none'}' set!")


@dp.callback_query(F.data.startswith("adm_bcemo_"))
async def cb_adm_bcemo(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_slot=call.data.split("adm_bcemo_", 1)[1])
    await state.set_state(AdminStates.wait_for_btn_custom_emoji)
    await fast_show(call, "✨ Enter numeric custom emoji ID (or <code>none</code>):", admin_back_kb())


@dp.message(AdminStates.wait_for_btn_custom_emoji)
async def msg_adm_bcemo(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    slot = (await state.get_data()).get("edit_slot")
    txt = (message.text or "").strip()
    val = ""
    if slot:
        if txt.lower() == "none":
            set_setting(f"{slot}_custom_emoji", "")
        elif txt.isdigit():
            val = txt
            set_setting(f"{slot}_custom_emoji", txt)
        create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Button custom emoji '{val or 'none'}' set!")


@dp.callback_query(F.data.startswith("adm_bsty_"))
async def cb_adm_bsty(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    parts = call.data.split("_")
    style = parts[-1]
    slot = "_".join(parts[2:-1])
    if slot in BUTTON_SLOTS and style in {"primary", "success", "danger"}:
        set_setting(f"{slot}_style", style)
        create_backup_snapshot(BACKUP_DB_PATH)
    lbl = get_menu_key_label(slot)
    await cb_adm_btn_menu(call, banner=f"Button '{lbl}' colour set to {style}!")


# --- Add & Edit Products (Rich Post: Text + Caption + Link + Mention + Photo/Video/File) ---
@dp.callback_query(F.data == "adm_add_prod")
async def cb_adm_add_prod(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    cats = db_query("SELECT id, name FROM categories ORDER BY id ASC", fetchall=True) or []
    rows = [[build_btn(cname, callback_data=f"aprod_cat_{cid}", style="primary")] for cid, cname in cats]
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    await state.set_state(AdminStates.add_prod_mode)
    await fast_show(call, "➕ Step 1/9: Select a category:", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(AdminStates.add_prod_mode, F.data.startswith("aprod_cat_"))
async def cb_adm_prod_pick_cat(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    cid = int(call.data.split("aprod_cat_", 1)[1])
    await state.update_data(p_cat_id=cid if cid > 0 else None, p_media=[], p_post_text="")
    await call.answer()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("🔒 Non-Root", callback_data="aprod_mode_nonroot", style="success"),
                build_btn("🔓 Root", callback_data="aprod_mode_root", style="danger"),
                build_btn("⚪ None", callback_data="aprod_mode_none", style="primary"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await fast_show(call, "➕ Step 2/9: Select a mode (Non-Root / Root / None):", kb)


@dp.callback_query(AdminStates.add_prod_mode, F.data.startswith("aprod_mode_"))
async def cb_adm_prod_pick_mode(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    mode = call.data.split("aprod_mode_", 1)[1].lower()
    if mode not in {"root", "nonroot"}:
        mode = ""
    await state.update_data(p_mode=mode)
    await state.set_state(AdminStates.add_prod_name)
    await call.answer()
    await fast_show(call, "➕ Step 3/9: Product Name:", admin_back_kb())


@dp.message(AdminStates.add_prod_name)
async def msg_adm_prod_name(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.update_data(p_name=(message.text or "").strip())
    await state.set_state(AdminStates.add_prod_price)
    await message.answer("💰 Step 4/9: Price (INR) — <code>0</code> doge to INR hide ho jayega:")


@dp.message(AdminStates.add_prod_price)
async def msg_adm_prod_price(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        price = max(0.0, round(float((message.text or "").strip()), 2))
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    await state.update_data(p_price=price)
    await state.set_state(AdminStates.add_prod_coin_price)
    await message.answer("🪙 Step 5/9: Coin Price (ya <code>0</code>):")


@dp.message(AdminStates.add_prod_coin_price)
async def msg_adm_prod_coin_price(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        coin_price = max(0.0, round(float((message.text or "").strip()), 2))
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    data = await state.get_data()
    if float(data.get("p_price", 0.0)) <= 0 and coin_price <= 0:
        await message.answer("⚠️ If both Price and Coin Price are 0, the product will not show in the store. Enter one value > 0:")
        return
    await state.update_data(p_coin_price=coin_price)
    await state.set_state(AdminStates.add_prod_caption)
    await message.answer("📝 Step 6/9: Caption (ya <code>none</code>):")


@dp.message(AdminStates.add_prod_caption)
async def msg_adm_prod_caption(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip()
    await state.update_data(p_caption="" if txt.lower() == "none" else (message.html_text or txt))
    await state.set_state(AdminStates.add_prod_link)
    await message.answer("🔗 Step 7/9: Product Link (ya <code>none</code>):")


@dp.message(AdminStates.add_prod_link)
async def msg_adm_prod_link(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.update_data(p_link=normalize_link(message.text or ""))
    await state.set_state(AdminStates.add_prod_demo_url)
    await message.answer("🎬 Step 8/9: Demo Video Link (<code>https://</code> ya <code>none</code>):")


@dp.message(AdminStates.add_prod_demo_url)
async def msg_adm_prod_demo_url(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.update_data(p_demo_url=normalize_link(message.text or ""), p_media=[], p_post_text="")
    await state.set_state(AdminStates.add_prod_file)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("✅ Save Product", callback_data="aprod_save_now", style="success")],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await message.answer(
        "📎 Step 9/9: Send the full post (<b>text + caption + link + @mention + photo/video/file</b>) one by one. When done, tap <b>Save Product</b>:",
        reply_markup=kb,
    )


async def finalize_add_product(target_msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    media_list: List[Dict[str, str]] = list(data.get("p_media") or [])
    first_m = media_list[0] if media_list else {"file_id": "", "file_type": "", "file_name": ""}
    post_text = (data.get("p_post_text") or "").strip()

    db_query(
        """
        INSERT INTO products
        (category_id, device_mode, name, price, coin_price, caption, post_text, link, demo_video_url, file_id, file_type, file_name, media_json, is_active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            data.get("p_cat_id"),
            data.get("p_mode", ""),
            data["p_name"],
            data["p_price"],
            data.get("p_coin_price", 0.0),
            data.get("p_caption", ""),
            post_text,
            data.get("p_link", ""),
            data.get("p_demo_url", ""),
            first_m["file_id"],
            first_m["file_type"],
            first_m["file_name"],
            json.dumps(media_list),
        ),
    )
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(target_msg, f"Product '{data['p_name']}' ({len(media_list)} media, post saved) added!")


@dp.callback_query(AdminStates.add_prod_file, F.data == "aprod_save_now")
async def cb_aprod_save_now(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await finalize_add_product(call.message, state)


@dp.message(AdminStates.add_prod_file)
async def msg_adm_prod_file(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    plain_cmd = (message.text or "").strip().lower()
    if not message.content_type or plain_cmd in {"none", "skip", "no", "-", "done", "save"}:
        await finalize_add_product(message, state)
        return

    data = await state.get_data()
    media_list = list(data.get("p_media") or [])
    post_parts = [x for x in [str(data.get("p_post_text") or "").strip()] if x]

    media_item = extract_media_from_message(message)
    if media_item:
        media_list.append(media_item)

    rich_txt = extract_rich_text_from_message(message).strip()
    if rich_txt and rich_txt not in post_parts:
        post_parts.append(rich_txt)

    merged_post = "\n\n".join(post_parts)
    await state.update_data(p_media=media_list, p_post_text=merged_post)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn(f"✅ Save Product ({len(media_list)} media)", callback_data="aprod_save_now", style="success")],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await message.answer(
        f"📎 Post saved! Media: <b>{len(media_list)}</b> | Text/Link/Mention: <b>{'Yes' if merged_post else 'No'}</b>.\n"
        "Send more if needed, otherwise tap <b>Save Product</b>:",
        reply_markup=kb,
    )


@dp.callback_query(F.data == "adm_list_prods")
async def cb_adm_list_prods(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    prods = db_query("SELECT id, name, price, coin_price FROM products ORDER BY id DESC", fetchall=True) or []
    if not prods:
        await fast_show(call, "📦 No products yet.", admin_back_kb())
        return
    rows = []
    for p in prods:
        lbl_p = format_product_price_label(float(p[2] or 0.0), float(p[3] or 0.0)) or "HIDDEN (0/0)"
        rows.append([
            build_btn(f"✏️ {p[1]} ({lbl_p})", callback_data=f"adm_pedit_{p[0]}", style="primary"),
            build_btn("🗑", callback_data=f"adm_del_prod_{p[0]}", style="danger"),
        ])
    rows.append([build_btn("BACK ◀️", callback_data="adm_home", style="danger")])
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(call, f"{top}🛠 <b>Manage Products</b>:", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("adm_pedit_"))
async def cb_adm_pedit(call: CallbackQuery, banner: str = "") -> None:
    if call.from_user.id != ADMIN_ID:
        return
    pid = int(call.data.split("adm_pedit_", 1)[1])
    row = db_query(
        """
        SELECT p.name, p.price, p.coin_price, p.demo_video_url, c.name, p.device_mode, p.media_json, p.file_id, p.post_text
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.id=?
        """,
        (pid,),
        fetchone=True,
    )
    pname = esc(row[0]) if row else f"#{pid}"
    pprice = float(row[1] or 0.0) if row else 0.0
    pcoins = float(row[2] or 0.0) if row else 0.0
    pdemo = esc(row[3] or "Not set") if row else "Not set"
    pcat = esc(row[4] or "General") if row else "General"
    pmode = esc((row[5] or "none").upper()) if row else "NONE"
    mcnt = len(parse_media_items(row[6] or "[]", row[7] or "", "", "")) if row else 0
    has_post = "Yes" if (row and (row[8] or "").strip()) else "No"
    price_info = format_product_price_label(pprice, pcoins) or "HIDDEN (0 & 0)"
    await call.answer()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("✏️ Edit Name", callback_data=f"adm_pname_{pid}", style="primary"),
                build_btn("📁 Change Category", callback_data=f"adm_pcat_{pid}", style="success"),
            ],
            [
                build_btn("🔓 Set Root", callback_data=f"adm_pmode_{pid}_root", style="danger"),
                build_btn("🔒 Set Non-Root", callback_data=f"adm_pmode_{pid}_nonroot", style="success"),
                build_btn("⚪ Set None", callback_data=f"adm_pmode_{pid}_none", style="primary"),
            ],
            [
                build_btn("💰 Edit Price", callback_data=f"adm_pprice_{pid}", style="success"),
                build_btn("🪙 Coin Price", callback_data=f"adm_pcoin_{pid}", style="primary"),
            ],
            [
                build_btn("📝 Edit Caption", callback_data=f"adm_pcap_{pid}", style="primary"),
                build_btn("🔗 Edit Link", callback_data=f"adm_plink_{pid}", style="primary"),
            ],
            [build_btn("🎬 Demo Video Link", callback_data=f"adm_pdemo_{pid}", style="danger")],
            [build_btn("📎 Replace Post / Media", callback_data=f"adm_pfile_{pid}", style="primary")],
            [build_btn("BACK ◀️", callback_data="adm_list_prods", style="danger")],
        ]
    )
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    await fast_show(
        call,
        f"{top}🛠 Editing <b>{pname}</b> (ID <code>{pid}</code>)\nCategory: <b>{pcat}</b> | Mode: <b>{pmode}</b>\nPrice: <b>{price_info}</b> | Media: <b>{mcnt}</b> | PostText: <b>{has_post}</b>\n🎬 Demo Link: <code>{pdemo}</code>",
        kb,
    )


@dp.callback_query(F.data.startswith("adm_pmode_"))
async def cb_adm_pmode(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    _, _, pid_s, mode = call.data.split("_", 3)
    pid = int(pid_s)
    clean_mode = "" if mode.lower() == "none" else mode.lower()
    db_query("UPDATE products SET device_mode=? WHERE id=?", (clean_mode, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_pedit(call, banner=f"Mode '{(clean_mode or 'none').upper()}' set!")


@dp.callback_query(F.data.startswith("adm_pcat_"))
async def cb_adm_pcat(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    pid = int(call.data.split("adm_pcat_", 1)[1])
    await call.answer()
    cats = db_query("SELECT id, name FROM categories ORDER BY id ASC", fetchall=True) or []
    rows = [[build_btn(cname, callback_data=f"adm_psetcat_{pid}_{cid}", style="primary")] for cid, cname in cats]
    rows.append([build_btn("BACK ◀️", callback_data=f"adm_pedit_{pid}", style="danger")])
    await fast_show(call, f"Select a category for product #{pid}:", InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("adm_psetcat_"))
async def cb_adm_psetcat(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    parts = call.data.split("_")
    pid = int(parts[2])
    cid = int(parts[3])
    new_cat = cid if cid > 0 else None
    db_query("UPDATE products SET category_id=? WHERE id=?", (new_cat, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    cat_row = db_query("SELECT name FROM categories WHERE id=?", (cid,), fetchone=True) if cid > 0 else None
    cname = str(cat_row[0]) if cat_row else "General"
    await cb_adm_pedit(call, banner=f"Category '{cname}' set!")


@dp.callback_query(F.data.startswith("adm_pcoin_"))
async def cb_adm_pcoin(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    pid = int(call.data.split("adm_pcoin_", 1)[1])
    await state.update_data(edit_pid=pid)
    await state.set_state(AdminStates.edit_prod_coin_price)
    await fast_show(call, "🪙 Enter new coin price (or <code>0</code>):", admin_back_kb())


@dp.message(AdminStates.edit_prod_coin_price)
async def msg_adm_pcoin(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    try:
        coin_price = max(0.0, round(float((message.text or "").strip()), 2))
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    db_query("UPDATE products SET coin_price=? WHERE id=?", (coin_price, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product #{pid} coin price set to {fmt_coins(coin_price)}!")


@dp.callback_query(F.data.startswith("adm_pdemo_"))
async def cb_adm_pdemo(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    pid = int(call.data.split("adm_pdemo_", 1)[1])
    row = db_query("SELECT name, demo_video_url FROM products WHERE id=?", (pid,), fetchone=True)
    cur_url = esc(row[1] or "None") if row else "None"
    await state.update_data(edit_pid=pid)
    await state.set_state(AdminStates.edit_prod_demo_url)
    await fast_show(
        call,
        f"🎬 Current Demo Link: <code>{cur_url}</code>\nEnter new demo video link (<code>https://</code> or <code>none</code> to clear):",
        admin_back_kb(),
    )


@dp.message(AdminStates.edit_prod_demo_url)
async def msg_adm_pdemo(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    demo_url = normalize_link(message.text or "")
    db_query("UPDATE products SET demo_video_url=? WHERE id=?", (demo_url, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product #{pid} demo video link updated!")


@dp.callback_query(F.data.startswith("adm_pname_"))
async def cb_adm_pname(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_pid=int(call.data.split("adm_pname_", 1)[1]))
    await state.set_state(AdminStates.edit_prod_name)
    await fast_show(call, "Enter new name:", admin_back_kb())


@dp.message(AdminStates.edit_prod_name)
async def msg_adm_pname(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    new_name = (message.text or "").strip()
    db_query("UPDATE products SET name=? WHERE id=?", (new_name, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product '{new_name}' updated!")


@dp.callback_query(F.data.startswith("adm_pprice_"))
async def cb_adm_pprice(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_pid=int(call.data.split("adm_pprice_", 1)[1]))
    await state.set_state(AdminStates.edit_prod_price)
    await fast_show(call, "Enter new price (<code>0</code> will hide the INR price):", admin_back_kb())


@dp.message(AdminStates.edit_prod_price)
async def msg_adm_pprice(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    try:
        price = max(0.0, round(float((message.text or "").strip()), 2))
    except ValueError:
        await message.answer("❌ Invalid price.")
        return
    db_query("UPDATE products SET price=? WHERE id=?", (price, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product #{pid} price set to {fmt_inr(price)}!")


@dp.callback_query(F.data.startswith("adm_pcap_"))
async def cb_adm_pcap(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_pid=int(call.data.split("adm_pcap_", 1)[1]))
    await state.set_state(AdminStates.edit_prod_caption)
    await fast_show(call, "📝 Enter new caption (or <code>none</code> to clear):", admin_back_kb())


@dp.message(AdminStates.edit_prod_caption)
async def msg_adm_pcap(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    txt = (message.text or "").strip()
    cap = "" if txt.lower() == "none" else (message.html_text or txt)
    db_query("UPDATE products SET caption=? WHERE id=?", (cap, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product #{pid} caption updated!")


@dp.callback_query(F.data.startswith("adm_plink_"))
async def cb_adm_plink(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.update_data(edit_pid=int(call.data.split("adm_plink_", 1)[1]))
    await state.set_state(AdminStates.edit_prod_link)
    await fast_show(call, "🔗 Enter new link (or <code>none</code> to clear):", admin_back_kb())


@dp.message(AdminStates.edit_prod_link)
async def msg_adm_plink(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    pid = (await state.get_data())["edit_pid"]
    link = normalize_link(message.text or "")
    db_query("UPDATE products SET link=? WHERE id=?", (link, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(message, f"Product #{pid} link updated!")


@dp.callback_query(F.data.startswith("adm_pfile_"))
async def cb_adm_pfile(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    pid = int(call.data.split("adm_pfile_", 1)[1])
    await state.update_data(edit_pid=pid, edit_media=[], edit_post_text="")
    await state.set_state(AdminStates.edit_prod_file)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("✅ Save Post & Files", callback_data="eprod_save_now", style="success")],
            [build_btn("BACK ◀️", callback_data=f"adm_pedit_{pid}", style="danger")],
        ]
    )
    await fast_show(call, "Send the new post (<b>text + link + @mention + photo/video/file</b>). When done, tap <b>Save Post & Files</b>:", kb)


@dp.callback_query(AdminStates.edit_prod_file, F.data == "eprod_save_now")
async def cb_eprod_save_now(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    pid = int(data["edit_pid"])
    media_list = list(data.get("edit_media") or [])
    post_text = (data.get("edit_post_text") or "").strip()
    await call.answer()
    if media_list:
        first_m = media_list[0]
        db_query(
            "UPDATE products SET file_id=?, file_type=?, file_name=?, media_json=?, post_text=CASE WHEN ? != '' THEN ? ELSE post_text END WHERE id=?",
            (first_m["file_id"], first_m["file_type"], first_m["file_name"], json.dumps(media_list), post_text, post_text, pid),
        )
    elif post_text:
        db_query("UPDATE products SET post_text=? WHERE id=?", (post_text, pid))
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    await send_admin_home(call, f"Product #{pid} post & files updated!")


@dp.message(AdminStates.edit_prod_file)
async def msg_adm_pfile(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    pid = int(data["edit_pid"])
    media_list = list(data.get("edit_media") or [])
    post_parts = [x for x in [str(data.get("edit_post_text") or "").strip()] if x]

    media_item = extract_media_from_message(message)
    if media_item:
        media_list.append(media_item)
    rich_txt = extract_rich_text_from_message(message).strip()
    if rich_txt and rich_txt not in post_parts:
        post_parts.append(rich_txt)

    if not media_item and not rich_txt:
        await message.answer("❌ Send Text, Link, @mention, Photo, Video, Audio, or Document.")
        return

    merged_post = "\n\n".join(post_parts)
    await state.update_data(edit_media=media_list, edit_post_text=merged_post)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn(f"✅ Save Post & Files ({len(media_list)})", callback_data="eprod_save_now", style="success")],
            [build_btn("BACK ◀️", callback_data=f"adm_pedit_{pid}", style="danger")],
        ]
    )
    await message.answer(f"📎 Added! Media: <b>{len(media_list)}</b> | Text: <b>{'Yes' if merged_post else 'No'}</b>.", reply_markup=kb)


@dp.callback_query(F.data.startswith("adm_del_prod_"))
async def cb_adm_del_prod(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    pid = int(call.data.split("adm_del_prod_", 1)[1])
    row = db_query("SELECT name FROM products WHERE id=?", (pid,), fetchone=True)
    pname = str(row[0]) if row else f"#{pid}"
    db_query("DELETE FROM products WHERE id=?", (pid,))
    create_backup_snapshot(BACKUP_DB_PATH)
    await cb_adm_list_prods(call, banner=f"Product '{pname}' deleted!")


# --- Coupons (Coin Coupon + Cash Coupon) ---
@dp.callback_query(F.data == "adm_create_coupon")
async def cb_adm_create_coupon(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.add_coupon_type)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("🪙 Coin Coupon", callback_data="cpn_type_coin", style="primary"),
                build_btn("💰 Cash Coupon (INR)", callback_data="cpn_type_cash", style="success"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    await fast_show(call, "🎟 <b>Select Coupon Type</b>:\n\n• <b>Coin Coupon:</b> coins will be added\n• <b>Cash Coupon:</b> INR balance will be added", kb)


@dp.callback_query(AdminStates.add_coupon_type, F.data.in_({"cpn_type_coin", "cpn_type_cash"}))
async def cb_adm_coupon_type(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    ctype = "coin" if call.data.endswith("coin") else "cash"
    await call.answer()
    await state.update_data(c_type=ctype)
    await state.set_state(AdminStates.add_coupon_code)
    label = "Coin Coupon 🪙" if ctype == "coin" else "Cash Coupon 💰"
    await fast_show(call, f"🎟 Type: <b>{label}</b>\nEnter coupon code:", admin_back_kb())


@dp.message(AdminStates.add_coupon_code)
async def msg_adm_cpn_code(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    code = (message.text or "").strip().upper()
    if not code:
        await message.answer("❌ Valid coupon code daalo.")
        return
    await state.update_data(c_code=code)
    await state.set_state(AdminStates.add_coupon_amount)
    ctype = (await state.get_data()).get("c_type", "cash")
    prompt = "🪙 Kitne coins dene hain?" if ctype == "coin" else "💰 Kitna INR amount dena hai?"
    await message.answer(prompt)


@dp.message(AdminStates.add_coupon_amount)
async def msg_adm_cpn_amt(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amt = round(float((message.text or "").strip()), 2)
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    if amt <= 0:
        await message.answer("❌ Amount 0 se zyada hona chahiye.")
        return
    await state.update_data(c_amt=amt)
    await state.set_state(AdminStates.add_coupon_uses)
    await message.answer("👥 Enter max uses:")


@dp.message(AdminStates.add_coupon_uses)
async def msg_adm_cpn_uses(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        uses = max(1, int((message.text or "").strip()))
    except ValueError:
        await message.answer("❌ Invalid integer.")
        return
    data = await state.get_data()
    ctype = data.get("c_type", "cash")
    db_query(
        "INSERT OR REPLACE INTO coupons (code, coupon_type, amount, uses_left) VALUES (?, ?, ?, ?)",
        (data["c_code"], ctype, data["c_amt"], uses),
    )
    create_backup_snapshot(BACKUP_DB_PATH)
    await state.clear()
    val_str = fmt_coins(data["c_amt"]) if ctype == "coin" else fmt_inr(data["c_amt"])
    await send_admin_home(message, f"{'Coin' if ctype == 'coin' else 'Cash'} coupon {data['c_code']} ({val_str}) ban gaya!")


# --- User Lookup ---
@dp.callback_query(F.data == "adm_user_lookup")
async def cb_adm_user_lookup(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.lookup_user_query)
    await fast_show(call, "👤 Enter user ID or @username:", admin_back_kb())


async def render_user_admin_card(
    target_msg: Message,
    query_str: str,
    call: Optional[CallbackQuery] = None,
    banner: str = "",
) -> None:
    clean = query_str.strip().lstrip("@")
    row = db_query(
        "SELECT user_id, first_name, username, phone, balance, coins, warnings, is_banned FROM users WHERE user_id=?"
        if clean.isdigit()
        else "SELECT user_id, first_name, username, phone, balance, coins, warnings, is_banned FROM users WHERE LOWER(username)=LOWER(?)",
        (int(clean) if clean.isdigit() else clean,),
        fetchone=True,
    )
    if not row:
        await target_msg.answer("❌ User not found.", reply_markup=admin_back_kb())
        return
    uid, fname, uname, phone, bal, coins, warns, banned = row
    uid = int(uid)
    ban_label = "Unban ✅" if int(banned or 0) == 1 else "Ban 🚫"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                build_btn("➕ Add Balance", callback_data=f"uact_add_{uid}", style="success"),
                build_btn("➖ Deduct Balance", callback_data=f"uact_sub_{uid}", style="danger"),
            ],
            [
                build_btn("🪙 Add Coin", callback_data=f"uact_cadd_{uid}", style="success"),
                build_btn("🪙 Deduct Coin", callback_data=f"uact_csub_{uid}", style="danger"),
            ],
            [
                build_btn(ban_label, callback_data=f"uact_ban_{uid}", style="danger"),
                build_btn("⚠️ Warn", callback_data=f"uact_warn_{uid}", style="primary"),
            ],
            [build_btn("BACK ◀️", callback_data="adm_home", style="danger")],
        ]
    )
    top = f"✅ <b>{esc(banner)}</b>\n\n" if banner else ""
    text = (
        f"{top}👤 ID: <code>{uid}</code> | Name: {esc(fname or 'N/A')} | @{esc(uname or 'None')}\n"
        f"📞 Phone: <code>{esc(phone or 'None')}</code>\n"
        f"💰 Balance: <b>{fmt_inr(bal)}</b> | 🪙 Coins: <b>{fmt_coins(coins)}</b> | Banned: {bool(banned)}"
    )
    if call is not None:
        await fast_show(call, text, kb)
    else:
        await target_msg.answer(text, reply_markup=kb)


@dp.message(AdminStates.lookup_user_query)
async def msg_adm_user_lookup(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    await render_user_admin_card(message, message.text or "")


@dp.callback_query(F.data.startswith("uact_"))
async def cb_user_admin_action(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    _, act, uid_s = call.data.split("_", 2)
    uid = int(uid_s)
    await call.answer()
    if act == "add":
        await state.update_data(act_uid=uid)
        await state.set_state(AdminStates.wait_for_add_balance)
        await fast_show(call, "Enter amount to add:", admin_back_kb())
    elif act == "sub":
        await state.update_data(act_uid=uid)
        await state.set_state(AdminStates.wait_for_minus_balance)
        await fast_show(call, "Enter amount to deduct:", admin_back_kb())
    elif act == "cadd":
        await state.update_data(act_uid=uid)
        await state.set_state(AdminStates.wait_for_add_coins)
        await fast_show(call, "Enter coin amount to add:", admin_back_kb())
    elif act == "csub":
        await state.update_data(act_uid=uid)
        await state.set_state(AdminStates.wait_for_minus_coins)
        await fast_show(call, "Enter coin amount to deduct:", admin_back_kb())
    elif act == "ban":
        cur = db_query("SELECT is_banned FROM users WHERE user_id=?", (uid,), fetchone=True)
        nxt = 0 if (cur and int(cur[0] or 0) == 1) else 1
        db_query("UPDATE users SET is_banned=? WHERE user_id=?", (nxt, uid))
        create_backup_snapshot(BACKUP_DB_PATH)
        await render_user_admin_card(
            call.message,
            str(uid),
            call=call,
            banner=f"User {uid} banned!" if nxt else f"User {uid} unbanned!",
        )
    elif act == "warn":
        await state.update_data(act_uid=uid)
        await state.set_state(AdminStates.wait_for_warning_msg)
        await fast_show(call, "Enter warning message:", admin_back_kb())


@dp.message(AdminStates.wait_for_add_balance)
async def msg_adm_add_bal(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amt = round(float((message.text or "").strip()), 2)
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    if amt < 0:
        await message.answer("❌ Negative balance is not allowed.")
        return
    uid = int((await state.get_data())["act_uid"])
    await state.clear()
    db_query("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id=?", (amt, uid))
    await wallet_change(uid, "INR", amt, "Admin added balance")
    create_backup_snapshot(BACKUP_DB_PATH)
    await send_admin_home(message, f"{fmt_inr(amt)} added to user {uid}!")


@dp.message(AdminStates.wait_for_minus_balance)
async def msg_adm_sub_bal(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amt = round(float((message.text or "").strip()), 2)
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    if amt < 0:
        await message.answer("❌ Negative balance is not allowed.")
        return
    uid = int((await state.get_data())["act_uid"])
    await state.clear()
    db_query("UPDATE users SET balance = MAX(COALESCE(balance, 0) - ?, 0) WHERE user_id=?", (amt, uid))
    await wallet_change(uid, "INR", -amt, "Admin deducted balance")
    create_backup_snapshot(BACKUP_DB_PATH)
    await send_admin_home(message, f"{fmt_inr(amt)} deducted from user {uid}!")


@dp.message(AdminStates.wait_for_add_coins)
async def msg_adm_add_coins(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amt = round(float((message.text or "").strip()), 2)
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    if amt < 0:
        await message.answer("❌ Negative coins are not allowed.")
        return
    uid = int((await state.get_data())["act_uid"])
    await state.clear()
    db_query("UPDATE users SET coins = COALESCE(coins, 0) + ? WHERE user_id=?", (amt, uid))
    await wallet_change(uid, "COIN", amt, "Admin added coins")
    create_backup_snapshot(BACKUP_DB_PATH)
    await send_admin_home(message, f"{fmt_coins(amt)} added to user {uid}!")


@dp.message(AdminStates.wait_for_minus_coins)
async def msg_adm_sub_coins(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amt = round(float((message.text or "").strip()), 2)
    except ValueError:
        await message.answer("❌ Invalid number.")
        return
    if amt < 0:
        await message.answer("❌ Negative coins are not allowed.")
        return
    uid = int((await state.get_data())["act_uid"])
    await state.clear()
    db_query("UPDATE users SET coins = MAX(COALESCE(coins, 0) - ?, 0) WHERE user_id=?", (amt, uid))
    await wallet_change(uid, "COIN", -amt, "Admin deducted coins")
    create_backup_snapshot(BACKUP_DB_PATH)
    await send_admin_home(message, f"{fmt_coins(amt)} deducted from user {uid}!")


@dp.message(AdminStates.wait_for_warning_msg)
async def msg_adm_warn_send(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    uid = int((await state.get_data())["act_uid"])
    warn_txt = (message.text or "").strip()
    await state.clear()
    db_query("UPDATE users SET warnings = COALESCE(warnings, 0) + 1 WHERE user_id=?", (uid,))
    try:
        await bot.send_message(uid, f"⚠️ <b>WARNING</b>\n\n{esc(warn_txt)}")
    except Exception:
        pass
    await send_admin_home(message, f"User {uid} ko warning bhej di gayi!")


# --- Broadcast & Backup/Restore ---
@dp.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_broadcast_content)
    await fast_show(call, "📢 Send the broadcast content:", admin_back_kb())


@dp.message(AdminStates.wait_for_broadcast_content)
async def msg_adm_do_broadcast(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    await state.clear()
    rows = db_query("SELECT user_id FROM users WHERE COALESCE(is_banned, 0)=0", fetchall=True) or []
    sent = failed = 0
    for (uid,) in rows:
        try:
            await message.copy_to(chat_id=int(uid))
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await send_admin_home(message, f"Broadcast complete! Sent: {sent} | Failed: {failed}")


async def send_db_file_to_admin(target_msg: Message) -> None:
    create_backup_snapshot(BACKUP_DB_PATH)
    src = BACKUP_DB_PATH if os.path.exists(BACKUP_DB_PATH) else DB_PATH
    with open(src, "rb") as f:
        raw = f.read()
    fname = f"file_sell_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    await target_msg.answer_document(document=BufferedInputFile(raw, filename=fname), caption="💾 DB Backup")


@dp.callback_query(F.data == "adm_backup_db")
async def cb_adm_backup(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer("Backup ho raha hai...")
    await send_db_file_to_admin(call.message)


@dp.callback_query(F.data == "adm_restore_db")
async def cb_adm_restore(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(AdminStates.wait_for_restore_file)
    await fast_show(call, "♻️ Send the backup <code>.db</code> file:", admin_back_kb())


@dp.message(AdminStates.wait_for_restore_file, F.document)
async def msg_adm_restore_file(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    buf = io.BytesIO()
    await bot.download(message.document, destination=buf)
    ok, info = restore_from_bytes(buf.getvalue())
    if ok:
        # পুরনো backup-এ নতুন table/column না থাকলে সেগুলো যোগ করে দেওয়া
        init_db()
        ensure_fj_setup()
    await state.clear()
    await send_admin_home(message, f"{'Restore OK: ' if ok else 'Restore Failed: '}{info}")


# ==============================================================================
# 10B. FORCE JOIN, REFERRAL REVOKE, WELCOME IMAGE & TELEGRAM AUTO BACKUP
# ==============================================================================
FJ_DEFAULTS: Dict[str, str] = {
    "fj_enabled": "1",
    "fj_channels": "[]",
    "fj_text": (
        "🔒 <b>Bot use karne ke liye neeche di gayi sab channels join karo.</b>\n\n"
        "Sab join karne ke baad <b>VERIFY</b> button tap karo."
    ),
    "fj_verify_btn": "VERIFY",
    "fj_verify_emoji": "✅",
    "fj_popup_text": "❌ Please join all required channels first, then press VERIFY again.",
    "fj_revoke_text": "⚠️ A user you referred left a required channel, so {coins} has been deducted from your wallet.",
    "backup_interval_hours": "6",
    "menu_image_id": "",
}

FJ_HTML_KEYS = {"fj_text", "fj_popup_text", "fj_revoke_text"}

FJ_LABELS: Dict[str, str] = {
    "fj_text": "Force-join message",
    "fj_verify_btn": "Verify button text",
    "fj_verify_emoji": "Verify button emoji",
    "fj_popup_text": "Popup text (not joined)",
    "fj_revoke_text": "Revoke message ({coins} = deducted amount)",
    "backup_interval_hours": "Auto backup interval (hours)",
}

BUTTON_STYLES: Dict[str, str] = {"primary": "🔵 Blue", "success": "🟢 Green", "danger": "🔴 Red"}


class FJStates(StatesGroup):
    wait_value = State()
    wait_menu_image = State()
    add_id = State()
    add_link = State()
    add_name = State()
    add_emoji = State()
    add_color = State()


def ensure_fj_setup() -> None:
    db_query(
        "CREATE TABLE IF NOT EXISTS join_requests (chat_id TEXT, user_id INTEGER, "
        "PRIMARY KEY (chat_id, user_id))"
    )
    for k, v in FJ_DEFAULTS.items():
        db_query("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    db_query(
        "CREATE TABLE IF NOT EXISTS wallet_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER, currency TEXT, amount REAL, reason TEXT, created_at TEXT)"
    )
    cols = db_query("PRAGMA table_info(referrals)", fetchall=True) or []
    if "revoked" not in [r[1] for r in cols]:
        db_query("ALTER TABLE referrals ADD COLUMN revoked INTEGER DEFAULT 0")


def get_fj_channels() -> List[Dict[str, str]]:
    try:
        data = json.loads(get_setting("fj_channels", "[]") or "[]")
    except (ValueError, TypeError):
        return []
    return [c for c in data if isinstance(c, dict) and str(c.get("id", "")).strip()]


def fj_chat_id(raw: Any) -> Any:
    s = str(raw).strip()
    return int(s) if s.lstrip("-").isdigit() else s


async def get_missing_channels(user_id: int) -> List[Dict[str, str]]:
    if get_setting("fj_enabled", "1") != "1":
        return []
    missing: List[Dict[str, str]] = []
    for ch in get_fj_channels():
        if db_query(
            "SELECT 1 FROM join_requests WHERE chat_id=? AND user_id=?",
            (str(ch["id"]).strip(), int(user_id)),
            fetchone=True,
        ):
            continue
        try:
            m = await bot.get_chat_member(chat_id=fj_chat_id(ch["id"]), user_id=int(user_id))
            joined = m.status in {"creator", "administrator", "member"} or (
                m.status == "restricted" and bool(getattr(m, "is_member", False))
            )
            if not joined:
                missing.append(ch)
        except Exception as exc:
            # Fail open: bot channel-এ admin না হলে সব user block হবে না
            logger.error(f"Force-join check failed for {ch.get('id')}: {exc}")
    return missing


def force_join_kb(missing: List[Dict[str, str]]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for i, ch in enumerate(missing, 1):
        link = normalize_link(str(ch.get("link", "")))
        if not link:
            continue
        name = (ch.get("name") or f"Channel {i}").strip()
        emoji = (ch.get("emoji") or "").strip()
        label = f"{emoji} {name}".strip()
        style = ch.get("style") if ch.get("style") in BUTTON_STYLES else "primary"
        rows.append([build_btn(label, url=link, style=style)])
    ver_txt = get_setting("fj_verify_btn", FJ_DEFAULTS["fj_verify_btn"])
    ver_emo = get_setting("fj_verify_emoji", FJ_DEFAULTS["fj_verify_emoji"])
    rows.append([build_btn(f"{ver_emo} {ver_txt}", callback_data="fj_verify", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_force_join(chat_id: int, missing: List[Dict[str, str]]) -> None:
    await bot.send_message(
        chat_id,
        get_setting("fj_text", FJ_DEFAULTS["fj_text"]),
        reply_markup=force_join_kb(missing),
    )


class ForceJoinMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.id == ADMIN_ID:
            return await handler(event, data)
        if isinstance(event, Message) and (event.text or "").startswith("/start"):
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and event.data == "fj_verify":
            return await handler(event, data)
        missing = await get_missing_channels(user.id)
        if not missing:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer(get_setting("fj_popup_text", FJ_DEFAULTS["fj_popup_text"]), show_alert=True)
        elif isinstance(event, Message):
            await send_force_join(event.chat.id, missing)
        return None


dp.message.middleware(ForceJoinMiddleware())
dp.callback_query.middleware(ForceJoinMiddleware())


@dp.callback_query(F.data == "fj_verify")
async def cb_fj_verify(call: CallbackQuery) -> None:
    uid = call.from_user.id
    name = call.from_user.first_name or "User"
    missing = await get_missing_channels(uid)
    if missing:
        logger.info(f"VERIFY failed: user={uid} still missing={[m.get('id') for m in missing]}")
        await call.answer(get_setting("fj_popup_text", FJ_DEFAULTS["fj_popup_text"]), show_alert=True)
        return
    await call.answer("✅ Verified!")
    await award_referral_if_eligible(uid, name)
    await send_user_home(call, uid, name, edit=True)



def fj_match_channel(chat: Any) -> Optional[str]:
    uname = (getattr(chat, "username", None) or "").lower()
    for ch in get_fj_channels():
        cid = str(ch["id"]).strip()
        if cid == str(chat.id):
            return cid
        if uname and cid.lstrip("@").lower() == uname:
            return cid
    return None


@dp.chat_join_request()
async def handle_join_request(req: ChatJoinRequest) -> None:
    # Approval সম্পূর্ণ admin-এর হাতে থাকবে। Bot শুধু request মনে রাখে,
    # যাতে request পাঠানো user VERIFY-এ পাস করতে পারে।
    cid = fj_match_channel(req.chat)
    if cid is None:
        logger.info(f"Join request ignored (channel not in list): chat={req.chat.id} user={req.from_user.id}")
        return
    db_query(
        "INSERT OR IGNORE INTO join_requests (chat_id, user_id) VALUES (?, ?)",
        (cid, int(req.from_user.id)),
    )
    logger.info(f"Join request recorded: user={req.from_user.id} channel={cid}")


@dp.chat_member()
async def handle_chat_member_update(upd: ChatMemberUpdated) -> None:
    # User channel ছাড়লে বা বের হয়ে গেলে request record মুছে যাবে, যাতে leave ধরা পড়ে
    cid = fj_match_channel(upd.chat)
    if cid is None:
        return
    if upd.new_chat_member.status in {"left", "kicked"}:
        db_query(
            "DELETE FROM join_requests WHERE chat_id=? AND user_id=?",
            (cid, int(upd.new_chat_member.user.id)),
        )

async def check_referred_users_left() -> None:
    if get_setting("fj_enabled", "1") != "1" or not get_fj_channels():
        return
    rows = db_query(
        "SELECT referred_id, referrer_id, coins_awarded FROM referrals WHERE COALESCE(revoked, 0)=0",
        fetchall=True,
    ) or []
    for referred_id, referrer_id, coins in rows:
        if not await get_missing_channels(int(referred_id)):
            continue
        amount = float(coins or 0)
        db_query(
            "UPDATE users SET coins = MAX(COALESCE(coins, 0) - ?, 0), "
            "referrals_count = MAX(COALESCE(referrals_count, 0) - 1, 0) WHERE user_id=?",
            (amount, int(referrer_id)),
        )
        db_query("UPDATE referrals SET revoked=1 WHERE referred_id=?", (int(referred_id),))
        log_wallet(int(referrer_id), "COIN", -amount, f"Referral deducted (user {referred_id} left channel)")
        create_backup_snapshot(BACKUP_DB_PATH)
        msg = get_setting("fj_revoke_text", FJ_DEFAULTS["fj_revoke_text"]).replace("{coins}", fmt_coins(amount))
        try:
            await bot.send_message(int(referrer_id), msg)
        except Exception:
            pass
        await asyncio.sleep(0.1)


async def referral_leave_check_loop() -> None:
    while True:
        await asyncio.sleep(300)
        try:
            await check_referred_users_left()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Referral leave check error: {exc}")


async def send_backup_to_admin() -> None:
    if not ADMIN_ID:
        return
    create_backup_snapshot(BACKUP_DB_PATH)
    with open(BACKUP_DB_PATH, "rb") as f:
        raw = f.read()
    fname = f"auto_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    sent = await bot.send_document(ADMIN_ID, BufferedInputFile(raw, filename=fname), caption="💾 Automatic DB Backup")
    try:
        await bot.pin_chat_message(chat_id=ADMIN_ID, message_id=sent.message_id, disable_notification=True)
    except Exception as exc:
        logger.error(f"Backup pin failed: {exc}")


async def telegram_backup_loop() -> None:
    while True:
        try:
            hours = max(0.1, float(get_setting("backup_interval_hours", "6") or 6))
        except ValueError:
            hours = 6.0
        await asyncio.sleep(hours * 3600)
        try:
            await send_backup_to_admin()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"Telegram backup error: {exc}")


# --- Admin: Force Join panel ---
def fj_menu_text() -> str:
    enabled = get_setting("fj_enabled", "1") == "1"
    has_img = bool(get_setting("menu_image_id", "").strip())
    return (
        "🔒 <b>FORCE JOIN SETTINGS</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"Status: <b>{'ON' if enabled else 'OFF'}</b>\n"
        f"Channels: <b>{len(get_fj_channels())}</b>\n"
        f"Auto backup: <b>every {esc(get_setting('backup_interval_hours', '6'))} hour(s)</b>\n"
        f"Welcome image: <b>{'Set' if has_img else 'None'}</b>"
    )


def fj_menu_kb() -> InlineKeyboardMarkup:
    enabled = get_setting("fj_enabled", "1") == "1"
    rows: List[List[InlineKeyboardButton]] = [
        [build_btn(f"Status: {'ON' if enabled else 'OFF'}", callback_data="fj_toggle",
                   style="success" if enabled else "danger")],
        [build_btn("📝 Join Message", callback_data="fj_edit:fj_text", style="primary")],
        [
            build_btn("✅ Verify Button Text", callback_data="fj_edit:fj_verify_btn", style="primary"),
            build_btn("✅ Verify Emoji", callback_data="fj_edit:fj_verify_emoji", style="primary"),
        ],
        [build_btn("⚠️ Popup Text (English)", callback_data="fj_edit:fj_popup_text", style="primary")],
        [build_btn("🪙 Revoke Message", callback_data="fj_edit:fj_revoke_text", style="primary")],
        [build_btn("📢 Manage Channels", callback_data="fj_chan_menu", style="success")],
        [
            build_btn("🖼 Welcome Image", callback_data="fj_menu_img", style="success"),
            build_btn("⏱ Backup Interval", callback_data="fj_edit:backup_interval_hours", style="primary"),
        ],
    ]
    rows.extend(admin_back_kb().inline_keyboard)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def fj_chan_text() -> str:
    chans = get_fj_channels()
    if not chans:
        body = "No channels added yet."
    else:
        lines = []
        for i, ch in enumerate(chans, 1):
            emoji = esc(ch.get("emoji") or "-")
            name = esc(ch.get("name") or f"Channel {i}")
            style = BUTTON_STYLES.get(ch.get("style"), "🔵 Blue")
            lines.append(f"{i}. {emoji} <b>{name}</b> | <code>{esc(ch['id'])}</code> | {style}")
        body = "\n".join(lines)
    return (
        "📢 <b>REQUIRED CHANNELS</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"{body}\n\nEach channel is shown as its own button, one per row."
    )


def fj_chan_kb() -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [build_btn("➕ Add Channel", callback_data="fj_chan_add", style="success")],
        [build_btn("🔍 Check Channels", callback_data="fj_check", style="primary")],
    ]
    for i, ch in enumerate(get_fj_channels(), 1):
        name = (ch.get("name") or f"Channel {i}")[:20]
        rows.append([build_btn(f"❌ Remove {i}: {name}", callback_data=f"fj_chan_del:{i - 1}", style="danger")])
    rows.append([build_btn("◀️ Back", callback_data="adm_fj_menu", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "adm_fj_menu")
async def cb_adm_fj_menu(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.clear()
    await fast_show(call, fj_menu_text(), fj_menu_kb())


@dp.callback_query(F.data == "fj_toggle")
async def cb_fj_toggle(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    cur = get_setting("fj_enabled", "1")
    set_setting("fj_enabled", "0" if cur == "1" else "1")
    create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Updated")
    await fast_show(call, fj_menu_text(), fj_menu_kb())


@dp.callback_query(F.data == "fj_chan_menu")
async def cb_fj_chan_menu(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.clear()
    await fast_show(call, fj_chan_text(), fj_chan_kb())


@dp.callback_query(F.data.startswith("fj_edit:"))
async def cb_fj_edit(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    key = call.data.split(":", 1)[1]
    if key not in FJ_LABELS:
        await call.answer("Invalid option", show_alert=True)
        return
    await call.answer()
    await state.update_data(fj_key=key)
    await state.set_state(FJStates.wait_value)
    cur = esc(get_setting(key, FJ_DEFAULTS.get(key, "")))
    await fast_show(
        call,
        f"✏️ <b>{esc(FJ_LABELS[key])}</b>\nCurrent: <code>{cur}</code>\n\nSend the new value:",
        admin_back_kb(),
    )


@dp.message(FJStates.wait_value)
async def msg_fj_value(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    key = (await state.get_data()).get("fj_key", "")
    if key not in FJ_LABELS:
        await state.clear()
        return
    raw = ((message.html_text if key in FJ_HTML_KEYS else message.text) or "").strip()
    if key == "backup_interval_hours":
        try:
            hours = float(raw)
            if hours <= 0:
                raise ValueError
            raw = str(hours)
        except ValueError:
            await message.answer("❌ Enter a valid number of hours (e.g. 6).")
            return
    if not raw:
        await message.answer("❌ Empty value is not allowed.")
        return
    set_setting(key, raw)
    await state.clear()
    create_backup_snapshot(BACKUP_DB_PATH)
    await message.answer("✅ Saved!\n\n" + fj_menu_text(), reply_markup=fj_menu_kb())


# --- Channel add (step by step) ---
@dp.callback_query(F.data == "fj_chan_add")
async def cb_fj_chan_add(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.clear()
    await state.set_state(FJStates.add_id)
    await fast_show(
        call,
        "➕ <b>Step 1/5: Channel ID or @username</b>\n"
        "Bot must be an admin in that channel.\n"
        "Example: <code>-1001234567890</code> or <code>@mychannel</code>",
        admin_back_kb(),
    )


@dp.message(FJStates.add_id)
async def msg_fj_add_id(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("❌ Send a channel ID or @username.")
        return
    await state.update_data(new_ch={"id": raw})
    await state.set_state(FJStates.add_link)
    await message.answer(
        "🔗 <b>Step 2/5: Join link</b>\nExample: <code>https://t.me/mychannel</code>",
        reply_markup=admin_back_kb(),
    )


@dp.message(FJStates.add_link)
async def msg_fj_add_link(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    link = normalize_link((message.text or "").strip())
    if not link or not is_valid_tg_url(link):
        await message.answer("❌ Enter a valid link, e.g. <code>https://t.me/mychannel</code>.")
        return
    data = await state.get_data()
    ch = dict(data.get("new_ch") or {})
    ch["link"] = link
    await state.update_data(new_ch=ch)
    await state.set_state(FJStates.add_name)
    await message.answer(
        "🏷 <b>Step 3/5: Button name</b> (max 32 characters)\nExample: <code>JOIN CHANNEL 1</code>",
        reply_markup=admin_back_kb(),
    )


@dp.message(FJStates.add_name)
async def msg_fj_add_name(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    name = (message.text or "").strip()[:32]
    if not name:
        await message.answer("❌ Send a button name.")
        return
    data = await state.get_data()
    ch = dict(data.get("new_ch") or {})
    ch["name"] = name
    await state.update_data(new_ch=ch)
    await state.set_state(FJStates.add_emoji)
    await message.answer(
        "😀 <b>Step 4/5: Button emoji</b>\nSend an emoji, or <code>none</code> for no emoji.",
        reply_markup=admin_back_kb(),
    )


@dp.message(FJStates.add_emoji)
async def msg_fj_add_emoji(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    raw = (message.text or "").strip()
    emoji = "" if raw.lower() in {"none", "-", ""} else raw[:8]
    data = await state.get_data()
    ch = dict(data.get("new_ch") or {})
    ch["emoji"] = emoji
    await state.update_data(new_ch=ch)
    await state.set_state(FJStates.add_color)
    color_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [build_btn("🔵 Blue", callback_data="fj_color:primary", style="primary")],
            [build_btn("🟢 Green", callback_data="fj_color:success", style="success")],
            [build_btn("🔴 Red", callback_data="fj_color:danger", style="danger")],
        ]
    )
    await message.answer("🎨 <b>Step 5/5: Choose the button colour.</b>", reply_markup=color_kb)


@dp.callback_query(F.data.startswith("fj_color:"), FJStates.add_color)
async def cb_fj_color(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    style = call.data.split(":", 1)[1]
    if style not in BUTTON_STYLES:
        await call.answer("Invalid colour", show_alert=True)
        return
    data = await state.get_data()
    ch = dict(data.get("new_ch") or {})
    if not ch.get("id") or not ch.get("link"):
        await state.clear()
        await call.answer("Session expired, please add the channel again.", show_alert=True)
        return
    ch["style"] = style
    chans = get_fj_channels()
    chans.append(ch)
    set_setting("fj_channels", json.dumps(chans))
    await state.clear()
    create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Channel added!")
    await fast_show(call, "✅ <b>Channel added!</b>\n\n" + fj_chan_text(), fj_chan_kb())


@dp.callback_query(F.data == "fj_check")
async def cb_fj_check(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer("Checking...")
    me = await bot.get_me()
    lines: List[str] = []
    for i, ch in enumerate(get_fj_channels(), 1):
        raw_id = str(ch["id"]).strip()
        try:
            chat = await bot.get_chat(fj_chat_id(raw_id))
            bm = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
            bot_status = bm.status
            invite = getattr(bm, "can_invite_users", None)
            pending = (db_query(
                "SELECT COUNT(*) FROM join_requests WHERE chat_id=?", (raw_id,), fetchone=True
            ) or [0])[0]
            lines.append(
                f"{i}. <b>{esc(chat.title or raw_id)}</b>\n"
                f"   Bot status: <b>{esc(bot_status)}</b> | Invite users: <b>{esc(invite)}</b>\n"
                f"   Recorded join requests: <b>{int(pending)}</b>"
            )
        except Exception as exc:
            lines.append(f"{i}. <b>{esc(raw_id)}</b>\n   ❌ Error: <code>{esc(str(exc)[:200])}</code>")
    body = "\n".join(lines) if lines else "No channels added yet."
    await fast_show(
        call,
        "🔍 <b>CHANNEL CHECK</b>\n━━━━━━━━━━━━━━━━━━\n" + body
        + "\n\nBot must be <b>administrator</b> with <b>Invite users</b> enabled in each channel.",
        fj_chan_kb(),
    )


@dp.callback_query(F.data.startswith("fj_chan_del:"))
async def cb_fj_chan_del(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    try:
        idx = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Invalid", show_alert=True)
        return
    chans = get_fj_channels()
    if 0 <= idx < len(chans):
        chans.pop(idx)
        set_setting("fj_channels", json.dumps(chans))
        create_backup_snapshot(BACKUP_DB_PATH)
    await call.answer("Removed")
    await fast_show(call, fj_chan_text(), fj_chan_kb())


# --- Welcome image ---
@dp.callback_query(F.data == "fj_menu_img")
async def cb_fj_menu_img(call: CallbackQuery, state: FSMContext) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    await state.set_state(FJStates.wait_menu_image)
    await fast_show(
        call,
        "🖼 Send a <b>photo</b>. This image will show with the main menu after the user joins all channels.\n"
        "To remove it, send <code>clear</code>.",
        admin_back_kb(),
    )


@dp.message(FJStates.wait_menu_image)
async def msg_fj_menu_img(message: Message, state: FSMContext) -> None:
    if message.from_user.id != ADMIN_ID:
        return
    if message.photo:
        set_setting("menu_image_id", message.photo[-1].file_id)
    elif (message.text or "").strip().lower() == "clear":
        set_setting("menu_image_id", "")
    else:
        await message.answer("❌ Send a photo, or <code>clear</code>.")
        return
    await state.clear()
    create_backup_snapshot(BACKUP_DB_PATH)
    await message.answer("✅ Welcome image updated!\n\n" + fj_menu_text(), reply_markup=fj_menu_kb())


# ==============================================================================
# 10C. WALLET LOG & USER WALLET NOTIFICATIONS
# ==============================================================================
def log_wallet(uid: Any, currency: str, delta: float, reason: str) -> None:
    db_query(
        "INSERT INTO wallet_logs (user_id, currency, amount, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (int(uid), currency, float(delta), str(reason), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )


async def wallet_change(uid: Any, currency: str, delta: float, reason: str, notify: bool = True) -> None:
    log_wallet(uid, currency, delta, reason)
    if not notify:
        return
    row = db_query("SELECT balance, coins FROM users WHERE user_id=?", (int(uid),), fetchone=True) or (0, 0)
    amt_txt = fmt_inr(abs(delta)) if currency == "INR" else fmt_coins(abs(delta))
    sign = "+" if delta >= 0 else "-"
    text = (
        "💼 <b>WALLET UPDATE</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"<b>{sign}{amt_txt}</b>\n📝 {esc(reason)}\n\n"
        f"💰 <b>Balance:</b> {fmt_inr(row[0])}\n"
        f"🪙 <b>Coins:</b> {fmt_coins(row[1])}"
    )
    try:
        await bot.send_message(int(uid), text)
    except Exception:
        pass


@dp.callback_query(F.data == "adm_wallet_log")
async def cb_adm_wallet_log(call: CallbackQuery) -> None:
    if call.from_user.id != ADMIN_ID:
        return
    await call.answer()
    rows = db_query(
        "SELECT user_id, currency, amount, reason, created_at FROM wallet_logs ORDER BY id DESC LIMIT 25",
        fetchall=True,
    ) or []
    if not rows:
        body = "No wallet entries yet."
    else:
        lines = []
        for uid, cur, amt, reason, ts in rows:
            sign = "+" if float(amt or 0) >= 0 else "-"
            val = fmt_inr(abs(float(amt or 0))) if cur == "INR" else fmt_coins(abs(float(amt or 0)))
            lines.append(
                f"{esc(str(ts)[5:16])} | <code>{uid}</code> | <b>{sign}{val}</b>\n   {esc(str(reason)[:80])}"
            )
        body = "\n".join(lines)
    await fast_show(call, "💼 <b>WALLET LOG (last 25)</b>\n━━━━━━━━━━━━━━━━━━\n" + body, admin_back_kb())


# ==============================================================================
# 11. RENDER PORT HEALTH SERVER & MAIN ENTRYPOINT
# ==============================================================================
async def start_health_server() -> web.AppRunner:
    app = web.Application()

    async def health_handler(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int((os.getenv("PORT") or "10000").strip())
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"Health server listening on 0.0.0.0:{port}")
    return runner


async def restore_from_telegram_on_boot() -> None:
    if os.path.exists(DB_PATH) or not ADMIN_ID:
        return
    try:
        chat = await bot.get_chat(ADMIN_ID)
        pm = chat.pinned_message
        if pm and pm.document:
            buf = io.BytesIO()
            await bot.download(pm.document, destination=buf)
            ok, info = restore_from_bytes(buf.getvalue())
            logger.info(f"Auto-restore from Telegram backup: {ok} {info}")
        else:
            logger.info("No pinned backup found in admin chat; starting with a fresh database.")
    except Exception as exc:
        logger.error(f"Auto-restore from Telegram failed: {exc}")


async def main() -> None:
    await restore_from_telegram_on_boot()
    init_db()
    ensure_fj_setup()
    create_backup_snapshot(BACKUP_DB_PATH)
    runner = await start_health_server()
    backup_task = asyncio.create_task(auto_backup_loop())
    tg_backup_task = asyncio.create_task(telegram_backup_loop())
    fj_task = asyncio.create_task(referral_leave_check_loop())
    logger.info("Bot running...")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot)
    finally:
        backup_task.cancel()
        tg_backup_task.cancel()
        fj_task.cancel()
        try:
            await backup_task
        except asyncio.CancelledError:
            pass
        create_backup_snapshot(BACKUP_DB_PATH)
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        create_backup_snapshot(BACKUP_DB_PATH)
