import html
import os
import secrets
import shutil
import sqlite3
import string
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    import libsql
except ImportError:
    libsql = None

# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
BOT_USERNAME = "PrimeGC_Topup_Bot"
SUPPORT_USERNAME = "@PrimeGC_6"

TURSO_DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_AUTH_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()

# Admin handles without '@'
ADMIN_USERNAMES = {
    "primegc_6",
}

# Fallback numeric Telegram ID
ADMIN_CHAT_ID = 1123404836

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "codes.db"
REPLICA_DB_PATH = os.path.join("turso_replica", "codes.db")

STAR_PACKS = [50, 100, 250, 500, 1000, 2500, 5000, 10000]
PREMIUM_DURATIONS = [3, 6, 12]
PLATFORMS = ["Kinguin", "BSV", "G2A"]
MAX_CUSTOM_QTY = 100

# ============================================================
# MINI WEB SERVER (To satisfy Render & UptimeRobot HEAD/GET requests)
# ============================================================


class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        self.wfile.write(b"Bot is active and running!")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()

    def log_message(self, format, *args):
        return


def run_dummy_server():
    try:
        port = int(os.environ.get("PORT", 10000))
        server = HTTPServer(("0.0.0.0", port), SimpleHandler)
        print(f"🌐 Dummy HTTP server listening on port {port}")
        server.serve_forever()
    except Exception as e:
        print(f"⚠️ Dummy web server error: {e}")


# ============================================================
# DATABASE UTILITIES (TURSO EMBEDDED REPLICA + SQLITE FALLBACK)
# ============================================================


def _using_turso() -> bool:
    return bool(TURSO_DATABASE_URL)


def _rows_to_dicts(cursor, rows) -> list[dict]:
    if not rows:
        return []
    cols = [d[0] for d in (cursor.description or [])]
    result = []
    for r in rows:
        if isinstance(r, sqlite3.Row):
            result.append(dict(r))
        elif isinstance(r, dict):
            result.append(r)
        else:
            result.append({cols[i]: r[i] for i in range(len(cols))})
    return result


class DBHandle:
    """Thin wrapper over sqlite3 / libsql connection with context-manager support."""

    def __init__(self, conn, is_remote: bool):
        self._conn = conn
        self._is_remote = is_remote

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.commit()
        finally:
            self.close()
        return False

    def execute(self, sql: str, params: list | tuple = ()):
        return self._conn.execute(sql, list(params))

    def executemany(self, sql: str, seq_of_params):
        for params in seq_of_params:
            self._conn.execute(sql, list(params))

    def fetchone_dict(self, sql: str, params: list | tuple = ()) -> dict | None:
        cur = self._conn.execute(sql, list(params))
        row = cur.fetchone()
        if row is None:
            return None
        parsed = _rows_to_dicts(cur, [row])
        return parsed[0] if parsed else None

    def fetchall_dicts(self, sql: str, params: list | tuple = ()) -> list[dict]:
        cur = self._conn.execute(sql, list(params))
        rows = cur.fetchall()
        return _rows_to_dicts(cur, rows)

    def fetchval(self, sql: str, params: list | tuple = (), default=0):
        cur = self._conn.execute(sql, list(params))
        row = cur.fetchone()
        if row is None:
            return default
        if isinstance(row, sqlite3.Row):
            return row[0]
        if isinstance(row, dict):
            return next(iter(row.values()), default)
        return row[0]

    def commit(self):
        self._conn.commit()
        if self._is_remote and hasattr(self._conn, "sync"):
            try:
                self._conn.sync()
            except Exception:
                pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


def _reset_replica_dir():
    replica_dir = os.path.dirname(REPLICA_DB_PATH)
    if replica_dir and os.path.exists(replica_dir):
        shutil.rmtree(replica_dir, ignore_errors=True)
    if replica_dir:
        os.makedirs(replica_dir, exist_ok=True)


def get_db_connection() -> DBHandle:
    """Use Turso Embedded Replica (instant local reads + cloud sync) or local SQLite."""
    if _using_turso():
        if libsql is None:
            raise RuntimeError(
                "libsql package is not installed. Add 'libsql' to requirements.txt."
            )
        replica_dir = os.path.dirname(REPLICA_DB_PATH)
        if replica_dir:
            os.makedirs(replica_dir, exist_ok=True)

        try:
            conn = libsql.connect(
                database=REPLICA_DB_PATH,
                sync_url=TURSO_DATABASE_URL,
                auth_token=TURSO_AUTH_TOKEN,
            )
            return DBHandle(conn, is_remote=True)
        except Exception as e:
            if "invalid local state" in str(e).lower():
                _reset_replica_dir()
                conn = libsql.connect(
                    database=REPLICA_DB_PATH,
                    sync_url=TURSO_DATABASE_URL,
                    auth_token=TURSO_AUTH_TOKEN,
                )
                return DBHandle(conn, is_remote=True)
            raise

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return DBHandle(conn, is_remote=False)


def init_db():
    try:
        conn = get_db_connection()
    except Exception as e:
        if _using_turso() and "invalid local state" in str(e).lower():
            _reset_replica_dir()
            conn = get_db_connection()
        else:
            raise

    with conn:
        if _using_turso() and hasattr(conn._conn, "sync"):
            try:
                conn._conn.sync()
            except Exception as e:
                if "invalid local state" in str(e).lower():
                    conn.close()
                    _reset_replica_dir()
                    conn = get_db_connection()
                    conn._conn.sync()
                else:
                    print(f"⚠️ Initial Turso sync warning: {e}")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS codes (
            code TEXT PRIMARY KEY,
            order_name TEXT NOT NULL,
            duration_months INTEGER NOT NULL,
            item_type TEXT DEFAULT 'premium',
            item_value INTEGER,
            activated INTEGER DEFAULT 0,
            activated_by TEXT,
            activated_user_id INTEGER,
            activated_at TEXT,
            expires_at TEXT,
            fulfilled INTEGER DEFAULT 0,
            fulfilled_at TEXT
        )
        """)
        info_rows = conn.fetchall_dicts("PRAGMA table_info(codes)")
        cols = {str(row["name"]) for row in info_rows if "name" in row}
        if "item_type" not in cols:
            conn.execute(
                "ALTER TABLE codes ADD COLUMN item_type TEXT DEFAULT 'premium'"
            )
        if "item_value" not in cols:
            conn.execute("ALTER TABLE codes ADD COLUMN item_value INTEGER")
        if "fulfilled" not in cols:
            conn.execute("ALTER TABLE codes ADD COLUMN fulfilled INTEGER DEFAULT 0")
        if "fulfilled_at" not in cols:
            conn.execute("ALTER TABLE codes ADD COLUMN fulfilled_at TEXT")

        conn.execute(
            """
            UPDATE codes
            SET item_type = 'premium',
                item_value = duration_months
            WHERE item_type IS NULL OR item_value IS NULL
            """
        )
        conn.execute(
            """
            UPDATE codes
            SET fulfilled = 0
            WHERE activated = 1 AND fulfilled IS NULL
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_codes_activated ON codes(activated);"
        )
        conn.commit()


# ============================================================
# HELPERS
# ============================================================


def is_admin(user) -> bool:
    """Check if user has an admin username or matching admin chat ID."""
    if not user:
        return False
    if ADMIN_CHAT_ID and user.id == ADMIN_CHAT_ID:
        return True
    if not user.username:
        return False
    clean_username = user.username.lstrip("@").lower()
    return clean_username in {u.lstrip("@").lower() for u in ADMIN_USERNAMES}


def get_user_display_name(user) -> str:
    if user.username:
        return f"@{user.username}"
    return user.full_name or str(user.id)


def generate_code(length: int = 10) -> str:
    chars = string.ascii_uppercase + string.digits
    while True:
        code = "KNG-" + "".join(secrets.choice(chars) for _ in range(length))
        with get_db_connection() as conn:
            row = conn.fetchone_dict(
                "SELECT 1 AS ok FROM codes WHERE code = ?", (code,)
            )
            if not row:
                return code


def format_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S IST")


def describe_row_item(row: dict) -> tuple[str, str]:
    """Return (short_tag, full_label) for a database row dict."""
    item_type = row.get("item_type") or "premium"
    raw_val = (
        row.get("item_value")
        if row.get("item_value") is not None
        else row.get("duration_months")
    )
    val = int(raw_val or 0)

    if item_type == "stars":
        formatted_stars = f"{val:,} Stars"
        return formatted_stars, f"Telegram Stars ({formatted_stars})"
    return f"{val}M", f"Telegram Premium ({val} Months)"


def format_spec_label(spec_key: str) -> tuple[str, str]:
    """Convert filter spec_key (e.g. 'all', 'p:3', 's:100') into (button_text, display_text)."""
    if spec_key == "all":
        return "All Durations / Packs", "All Durations / Packs"
    if spec_key.startswith("p:"):
        m = int(spec_key.split(":", 1)[1])
        return f"{m} Months", f"{m} Months (Telegram Premium)"
    if spec_key.startswith("s:"):
        st = int(spec_key.split(":", 1)[1])
        return f"⭐ {st:,} Stars", f"{st:,} Stars (Telegram Stars)"
    return spec_key, spec_key


def build_spec_filter_sql(platform: str, spec_key: str) -> tuple[str, list]:
    """Return SQL WHERE clause fragment (starting with AND) and parameters for unused codes."""
    clauses = ["activated = 0"]
    params: list = []

    if platform != "ALL":
        clauses.append("order_name = ?")
        params.append(platform)

    if spec_key.startswith("p:"):
        m = int(spec_key.split(":", 1)[1])
        clauses.append("COALESCE(item_type, 'premium') = 'premium'")
        clauses.append("COALESCE(item_value, duration_months) = ?")
        params.append(m)
    elif spec_key.startswith("s:"):
        st = int(spec_key.split(":", 1)[1])
        clauses.append("item_type = 'stars'")
        clauses.append("COALESCE(item_value, duration_months) = ?")
        params.append(st)

    return " AND " + " AND ".join(clauses), params


def _platform_title(platform: str) -> str:
    return "All Platforms" if platform == "ALL" else platform


def _get_saved_avail_filter(context: ContextTypes.DEFAULT_TYPE) -> tuple[str, str, int]:
    saved = context.user_data.get("avail_filter") or {}
    return (
        saved.get("platform", "ALL"),
        saved.get("spec_key", "all"),
        int(saved.get("page", 0)),
    )


async def _create_and_send_links(
    reply_func,
    context: ContextTypes.DEFAULT_TYPE,
    category: str,
    order_name: str,
    pack_val: int,
    qty: int,
):
    duration_col_val = pack_val if category == "premium" else 0
    codes_to_insert = []
    generated_links = []

    for _ in range(qty):
        code = generate_code()
        codes_to_insert.append(
            (code, order_name, duration_col_val, category, pack_val)
        )
        link = f"https://t.me/{BOT_USERNAME}?start={code}"
        generated_links.append(link)

    with get_db_connection() as conn:
        conn.executemany(
            """
            INSERT INTO codes (code, order_name, duration_months, item_type, item_value, fulfilled)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            codes_to_insert,
        )
        conn.commit()

    context.user_data.pop("awaiting_custom_qty", None)
    links_text = "\n".join(generated_links)
    await reply_func(links_text, disable_web_page_preview=True)


# ============================================================
# /START HANDLER
# ============================================================


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ADMIN_CHAT_ID
    user = update.effective_user
    if not update.message or not user:
        return

    context.user_data.pop("awaiting_custom_qty", None)

    if is_admin(user) and not ADMIN_CHAT_ID:
        ADMIN_CHAT_ID = update.effective_chat.id

    # Case 1: Plain /start without parameters
    if not context.args:
        if is_admin(user):
            with get_db_connection() as conn:
                stats = (
                    conn.fetchone_dict(
                        """
                    SELECT
                        COUNT(*) AS total_codes,
                        SUM(CASE WHEN activated = 1 THEN 1 ELSE 0 END) AS activated_codes,
                        SUM(CASE WHEN activated = 1 AND COALESCE(fulfilled, 0) = 0 THEN 1 ELSE 0 END) AS pending_fulfill
                    FROM codes
                    """
                    )
                    or {}
                )

            total_codes = int(stats.get("total_codes") or 0)
            activated_codes = int(stats.get("activated_codes") or 0)
            pending_fulfill = int(stats.get("pending_fulfill") or 0)
            available_codes_count = total_codes - activated_codes

            await update.message.reply_text(
                "👋 <b>Admin Dashboard</b>\n\n"
                "📊 <b>Link Report:</b>\n"
                f"• Total Links: {total_codes}\n"
                f"• Activated: {activated_codes} (⏳ Pending: {pending_fulfill})\n"
                f"• Available: {available_codes_count}\n\n"
                "<b>Commands:</b>\n"
                "• /genlinks - Generate links (Premium / Stars)\n"
                "• /available - Browse by platform & duration/pack\n"
                "• /activated - View & fulfill activated orders\n"
                "• /delcode CODE1 CODE2 - Delete unused codes",
                parse_mode="HTML",
            )
            return

        # Regular user landing page
        await update.message.reply_text(
            "👋 Welcome!\n\n"
            "This bot activates your Telegram Premium & Telegram Stars gifts.\n"
            "Please click the activation link you received after purchase.\n\n"
            f"If you have any issues, contact {SUPPORT_USERNAME}",
        )
        return

    # Case 2: Link opened with code parameter
    code = context.args[0].strip().upper()

    if not is_admin(user) and not user.username:
        await update.message.reply_text(
            "⚠️ <b>Username Required!</b>\n\n"
            "To activate your gift, you need to have a public Telegram username.\n\n"
            "Please go to your <b>Telegram Settings</b> ➡️ <b>Set a Username</b> (e.g., <code>@yourname</code>), and then click your activation link again!",
            parse_mode="HTML",
        )
        return

    with get_db_connection() as conn:
        row = conn.fetchone_dict("SELECT * FROM codes WHERE code = ?", (code,))

    if not row:
        await update.message.reply_text(
            "❌ Invalid or expired code.\n\n"
            f"If you believe this is an error, please contact support: {SUPPORT_USERNAME}",
        )
        return

    if row["activated"]:
        safe_order = html.escape(str(row["order_name"]))
        safe_activated_by = html.escape(str(row["activated_by"]))
        _, full_label = describe_row_item(row)
        safe_label = html.escape(full_label)

        expire_line = (
            f"📅 Expire at: {row['expires_at']}\n"
            if row.get("expires_at")
            else ""
        )
        await update.message.reply_text(
            "⚠️ <b>This code has already been activated.</b>\n"
            f"📦 Order: {safe_order}\n"
            f"🎁 Gift: {safe_label}\n"
            f"👤 Activated by: {safe_activated_by}\n"
            f"🕒 Activated at: {row['activated_at']}\n"
            f"{expire_line}\n"
            f"If you believe this is an error, please contact support: {SUPPORT_USERNAME}",
            parse_mode="HTML",
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Confirm & Activate Now", callback_data=f"confirm_claim:{code}"
            )
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel_claim")],
    ]

    safe_order_name = html.escape(str(row["order_name"]))
    safe_user_name = html.escape(get_user_display_name(user))
    _, full_label = describe_row_item(row)
    safe_label = html.escape(full_label)

    await update.message.reply_text(
        "🎁 <b>Gift Found!</b>\n\n"
        f"📦 <b>Source:</b> {safe_order_name}\n"
        f"✨ <b>Package:</b> {safe_label}\n"
        f"👤 <b>Target Account:</b> {safe_user_name}\n\n"
        "Click the button below to confirm and activate this gift on your current account:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )


# ============================================================
# CLAIM CALLBACKS
# ============================================================


async def confirm_claim_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = query.from_user
    code = query.data.split(":", 1)[1]

    username = get_user_display_name(user)
    activated_dt = datetime.now(IST)
    activated_time = format_time(activated_dt)

    with get_db_connection() as conn:
        row = conn.fetchone_dict("SELECT * FROM codes WHERE code = ?", (code,))
        if not row:
            await query.edit_message_text("❌ This code does not exist.")
            return

        if row["activated"]:
            await query.edit_message_text("⚠️ This code has already been claimed.")
            return

        item_type = row.get("item_type") or "premium"
        if item_type == "stars":
            expires_time = None
        else:
            months = int(
                row.get("item_value")
                if row.get("item_value") is not None
                else (row.get("duration_months") or 0)
            )
            expires_dt = activated_dt + relativedelta(months=months)
            expires_time = format_time(expires_dt)

        cursor = conn.execute(
            """
            UPDATE codes
            SET activated = 1,
                activated_by = ?,
                activated_user_id = ?,
                activated_at = ?,
                expires_at = ?,
                fulfilled = 0
            WHERE code = ? AND activated = 0
            """,
            (username, user.id, activated_time, expires_time, code),
        )
        conn.commit()

        if getattr(cursor, "rowcount", 1) == 0:
            await query.edit_message_text(
                "⚠️ This code was just claimed by another session."
            )
            return

    _, full_label = describe_row_item(row)
    safe_label = html.escape(full_label)

    await query.edit_message_text(
        "✅ <b>Activation Successful!</b>\n\n"
        f"Your <b>{safe_label}</b> request has been received.\n\n"
        "⏳ It will be processed and activated within a few hours.\n\n"
        f"If you have any questions, please contact {SUPPORT_USERNAME}",
        parse_mode="HTML",
    )

    if ADMIN_CHAT_ID:
        safe_username = html.escape(username)
        safe_order = html.escape(str(row["order_name"]))
        admin_alert = (
            "🔔 <b>New Link Activated!</b>\n\n"
            f"🔑 <b>Code:</b> <code>{code}</code>\n"
            f"📦 <b>Order:</b> {safe_order}\n"
            f"✨ <b>Package:</b> {safe_label}\n"
            f"👤 <b>Activated by:</b> {safe_username} (ID: <code>{user.id}</code>)\n"
            f"🕒 <b>Date & Time:</b> {activated_time}"
        )
        try:
            await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=admin_alert,
                parse_mode="HTML",
            )
        except Exception as e:
            print(f"Failed to alert admin: {e}")


async def cancel_claim_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "❌ Activation cancelled. Your code has not been used."
    )


# ============================================================
# /GENLINKS & STEPPED CALLBACKS (WITH CUSTOM QTY)
# ============================================================


async def genlinks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ADMIN_CHAT_ID
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized to use this command.")
        return

    context.user_data.pop("awaiting_custom_qty", None)

    if not ADMIN_CHAT_ID:
        ADMIN_CHAT_ID = update.effective_chat.id

    keyboard = [
        [
            InlineKeyboardButton("👑 Telegram Premium", callback_data="category:premium"),
            InlineKeyboardButton("⭐ Telegram Stars", callback_data="category:stars"),
        ]
    ]

    await update.message.reply_text(
        "🗂 Select category:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def category_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    category = query.data.split(":", 1)[1]
    context.user_data["selected_category"] = category
    category_label = "Telegram Stars" if category == "stars" else "Telegram Premium"

    keyboard = [
        [
            InlineKeyboardButton("📦 Kinguin", callback_data="order:Kinguin"),
            InlineKeyboardButton("📦 BSV", callback_data="order:BSV"),
            InlineKeyboardButton("📦 G2A", callback_data="order:G2A"),
        ]
    ]

    await query.edit_message_text(
        f"🗂 Category: {category_label}\n\n📦 Select the order source:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def order_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    order_name = query.data.split(":", 1)[1]
    context.user_data["selected_order"] = order_name
    category = context.user_data.get("selected_category", "premium")

    if category == "stars":
        keyboard = [
            [
                InlineKeyboardButton("⭐ 50 Stars", callback_data="pack:50"),
                InlineKeyboardButton("⭐ 100 Stars", callback_data="pack:100"),
                InlineKeyboardButton("⭐ 250 Stars", callback_data="pack:250"),
            ],
            [
                InlineKeyboardButton("⭐ 500 Stars", callback_data="pack:500"),
                InlineKeyboardButton("⭐ 1,000 Stars", callback_data="pack:1000"),
                InlineKeyboardButton("⭐ 2,500 Stars", callback_data="pack:2500"),
            ],
            [
                InlineKeyboardButton("⭐ 5,000 Stars", callback_data="pack:5000"),
                InlineKeyboardButton("⭐ 10,000 Stars", callback_data="pack:10000"),
            ],
        ]
        prompt = f"🗂 Category: Telegram Stars\n📦 Order: {order_name}\n\n⭐ Select Stars pack:"
    else:
        keyboard = [
            [
                InlineKeyboardButton("3 Months", callback_data="pack:3"),
                InlineKeyboardButton("6 Months", callback_data="pack:6"),
                InlineKeyboardButton("12 Months", callback_data="pack:12"),
            ]
        ]
        prompt = f"🗂 Category: Telegram Premium\n📦 Order: {order_name}\n\n⏳ Select duration:"

    await query.edit_message_text(prompt, reply_markup=InlineKeyboardMarkup(keyboard))


async def pack_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    pack_val = int(query.data.split(":", 1)[1])
    context.user_data["selected_pack"] = pack_val
    context.user_data.pop("awaiting_custom_qty", None)

    order_name = context.user_data.get("selected_order", "N/A")
    category = context.user_data.get("selected_category", "premium")

    pack_text = (
        f"{pack_val:,} Stars" if category == "stars" else f"{pack_val} Months"
    )
    cat_text = "Telegram Stars" if category == "stars" else "Telegram Premium"

    keyboard = [
        [
            InlineKeyboardButton("1x", callback_data="qty:1"),
            InlineKeyboardButton("3x", callback_data="qty:3"),
            InlineKeyboardButton("5x", callback_data="qty:5"),
            InlineKeyboardButton("10x", callback_data="qty:10"),
        ],
        [
            InlineKeyboardButton("✏️ Custom Qty", callback_data="qty:custom"),
        ],
    ]

    await query.edit_message_text(
        f"🗂 Category: {cat_text}\n"
        f"📦 Order: {order_name}\n"
        f"✨ Package: {pack_text}\n\n"
        "🔢 Select quantity to generate:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def quantity_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    raw_qty = query.data.split(":", 1)[1]
    category = context.user_data.get("selected_category")
    order_name = context.user_data.get("selected_order")
    pack_val = context.user_data.get("selected_pack")

    if not category or not order_name or not pack_val:
        await query.edit_message_text("❌ Session expired. Please use /genlinks again.")
        return

    if raw_qty == "custom":
        context.user_data["awaiting_custom_qty"] = True
        keyboard = [
            [InlineKeyboardButton("❌ Cancel", callback_data="cancel_custom_qty")]
        ]
        await query.edit_message_text(
            f"✏️ Enter custom quantity (1 to {MAX_CUSTOM_QTY}):",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    qty = int(raw_qty)
    context.user_data.pop("selected_category", None)
    context.user_data.pop("selected_order", None)
    context.user_data.pop("selected_pack", None)
    context.user_data.pop("awaiting_custom_qty", None)

    await _create_and_send_links(
        query.edit_message_text, context, category, order_name, pack_val, qty
    )


async def cancel_custom_qty_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer("Cancelled")

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    context.user_data.pop("awaiting_custom_qty", None)
    context.user_data.pop("selected_category", None)
    context.user_data.pop("selected_order", None)
    context.user_data.pop("selected_pack", None)
    await query.edit_message_text(
        "❌ Custom quantity cancelled. Use /genlinks to start again."
    )


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle admin custom quantity input when awaiting_custom_qty is active."""
    user = update.effective_user
    if not update.message or not update.message.text or not user:
        return
    if not is_admin(user):
        return
    if not context.user_data.get("awaiting_custom_qty"):
        return

    text_val = update.message.text.strip()
    if not text_val.isdigit():
        await update.message.reply_text(
            f"⚠️ Please enter a valid number between 1 and {MAX_CUSTOM_QTY}, or use /genlinks again."
        )
        return

    qty = int(text_val)
    if qty < 1 or qty > MAX_CUSTOM_QTY:
        await update.message.reply_text(
            f"⚠️ Quantity must be between 1 and {MAX_CUSTOM_QTY}."
        )
        return

    category = context.user_data.pop("selected_category", None)
    order_name = context.user_data.pop("selected_order", None)
    pack_val = context.user_data.pop("selected_pack", None)
    context.user_data.pop("awaiting_custom_qty", None)

    if not category or not order_name or not pack_val:
        await update.message.reply_text("❌ Session expired. Please use /genlinks again.")
        return

    await _create_and_send_links(
        update.message.reply_text, context, category, order_name, pack_val, qty
    )


# ============================================================
# /AVAILABLE (PLATFORM -> DURATION/PACK -> LINKS + BULK DELETE)
# ============================================================


async def available_codes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized.")
        return

    context.user_data.pop("awaiting_custom_qty", None)
    await send_platform_picker(update.message, is_callback=False)


async def send_platform_picker(
    target, is_callback: bool = False, notice: str | None = None
):
    with get_db_connection() as conn:
        total_unused = int(
            conn.fetchval(
                "SELECT COUNT(*) FROM codes WHERE activated = 0", default=0
            )
            or 0
        )
        rows = conn.fetchall_dicts(
            """
            SELECT order_name, COUNT(*) as cnt
            FROM codes
            WHERE activated = 0
            GROUP BY order_name
            """
        )

    counts_map = {str(r["order_name"]): int(r["cnt"]) for r in rows}

    lines = []
    if notice:
        lines.append(f"{notice}\n")

    lines.append("📦 <b>Available Links — Select Platform</b>\n")
    lines.append(f"📊 Total Unused Stock: <b>{total_unused}</b>")
    for p in PLATFORMS:
        lines.append(f"• {html.escape(p)}: <b>{counts_map.get(p, 0)}</b>")

    keyboard = [
        [
            InlineKeyboardButton(
                f"📦 Kinguin ({counts_map.get('Kinguin', 0)})",
                callback_data="avail_plat:Kinguin",
            ),
            InlineKeyboardButton(
                f"📦 BSV ({counts_map.get('BSV', 0)})",
                callback_data="avail_plat:BSV",
            ),
            InlineKeyboardButton(
                f"📦 G2A ({counts_map.get('G2A', 0)})",
                callback_data="avail_plat:G2A",
            ),
        ],
        [
            InlineKeyboardButton(
                f"📋 All Platforms ({total_unused})",
                callback_data="avail_plat:ALL",
            )
        ],
    ]

    text = "\n".join(lines)
    if is_callback:
        await target.edit_message_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
        )
    else:
        await target.reply_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
        )


async def send_duration_picker(target, platform: str, is_callback: bool = True):
    plat_label = _platform_title(platform)

    with get_db_connection() as conn:
        if platform == "ALL":
            plat_total = int(
                conn.fetchval(
                    "SELECT COUNT(*) FROM codes WHERE activated = 0", default=0
                )
                or 0
            )
            rows = conn.fetchall_dicts(
                """
                SELECT COALESCE(item_type, 'premium') as itype,
                       COALESCE(item_value, duration_months) as ival,
                       COUNT(*) as cnt
                FROM codes
                WHERE activated = 0
                GROUP BY COALESCE(item_type, 'premium'), COALESCE(item_value, duration_months)
                """
            )
        else:
            plat_total = int(
                conn.fetchval(
                    "SELECT COUNT(*) FROM codes WHERE activated = 0 AND order_name = ?",
                    (platform,),
                    default=0,
                )
                or 0
            )
            rows = conn.fetchall_dicts(
                """
                SELECT COALESCE(item_type, 'premium') as itype,
                       COALESCE(item_value, duration_months) as ival,
                       COUNT(*) as cnt
                FROM codes
                WHERE activated = 0 AND order_name = ?
                GROUP BY COALESCE(item_type, 'premium'), COALESCE(item_value, duration_months)
                """,
                (platform,),
            )

    item_counts = {}
    for r in rows:
        key = f"{'s' if r['itype'] == 'stars' else 'p'}:{int(r['ival'] or 0)}"
        item_counts[key] = int(r["cnt"])

    lines = [
        f"📦 <b>Platform:</b> {html.escape(plat_label)}",
        f"🟢 <b>Unused Stock:</b> {plat_total}\n",
        "⏳ <b>Select Duration / Pack:</b>",
    ]

    keyboard = []

    prem_row = []
    for m in PREMIUM_DURATIONS:
        k = f"p:{m}"
        c = item_counts.get(k, 0)
        prem_row.append(
            InlineKeyboardButton(
                f"{m}M ({c})", callback_data=f"avail_spec:{platform}:{k}"
            )
        )
    keyboard.append(prem_row)

    star_buttons = []
    for st in STAR_PACKS:
        k = f"s:{st}"
        c = item_counts.get(k, 0)
        star_buttons.append(
            InlineKeyboardButton(
                f"⭐ {st:,} ({c})", callback_data=f"avail_spec:{platform}:{k}"
            )
        )
    for i in range(0, len(star_buttons), 3):
        keyboard.append(star_buttons[i : i + 3])

    keyboard.append(
        [
            InlineKeyboardButton(
                f"📋 All Durations / Packs ({plat_total})",
                callback_data=f"avail_spec:{platform}:all",
            )
        ]
    )
    keyboard.append(
        [
            InlineKeyboardButton(
                "🔙 Change Platform", callback_data="avail_plat_menu"
            )
        ]
    )

    text = "\n".join(lines)
    if is_callback:
        await target.edit_message_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
        )
    else:
        await target.reply_text(
            text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
        )


async def send_available_page(
    target,
    platform: str,
    spec_key: str,
    page: int,
    context: ContextTypes.DEFAULT_TYPE,
    is_callback: bool = False,
    notice: str | None = None,
):
    context.user_data["avail_filter"] = {
        "platform": platform,
        "spec_key": spec_key,
        "page": page,
    }

    PER_PAGE = 10
    offset = page * PER_PAGE
    plat_label = _platform_title(platform)
    _, spec_display = format_spec_label(spec_key)

    where_sql, params = build_spec_filter_sql(platform, spec_key)

    with get_db_connection() as conn:
        total_count = int(
            conn.fetchval(
                f"SELECT COUNT(*) FROM codes WHERE 1=1 {where_sql}", params, default=0
            )
            or 0
        )

        summary_rows = conn.fetchall_dicts(
            f"""
            SELECT order_name, item_type, item_value, duration_months, COUNT(*) as count
            FROM codes WHERE 1=1 {where_sql}
            GROUP BY order_name, item_type, item_value, duration_months
            ORDER BY order_name, item_type, item_value
            """,
            params,
        )

        total_pages = max(1, (total_count + PER_PAGE - 1) // PER_PAGE)
        if page >= total_pages:
            page = total_pages - 1
            offset = page * PER_PAGE
            context.user_data["avail_filter"]["page"] = page

        rows = conn.fetchall_dicts(
            f"SELECT * FROM codes WHERE 1=1 {where_sql} ORDER BY rowid DESC LIMIT ? OFFSET ?",
            params + [PER_PAGE, offset],
        )

    keyboard = []

    if total_count == 0:
        lines = []
        if notice:
            lines.append(f"{notice}\n")
        lines.append(f"📦 <b>Platform:</b> {html.escape(plat_label)}")
        lines.append(f"✨ <b>Filter:</b> {html.escape(spec_display)}\n")
        lines.append("🟢 No unused codes found for this selection.")

        keyboard.append(
            [
                InlineKeyboardButton(
                    "⏳ Change Duration", callback_data=f"avail_plat:{platform}"
                ),
                InlineKeyboardButton(
                    "🔙 Platform", callback_data="avail_plat_menu"
                ),
            ]
        )
        text = "\n".join(lines)
        if is_callback:
            await target.edit_message_text(
                text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
            )
        else:
            await target.reply_text(
                text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML"
            )
        return

    lines = []
    if notice:
        lines.append(f"{notice}\n")

    lines.append(f"📦 <b>Platform:</b> {html.escape(plat_label)}")
    lines.append(f"✨ <b>Filter:</b> {html.escape(spec_display)}\n")
    lines.append("📊 <b>Stock Summary (Unused Codes):</b>")
    for row in summary_rows:
        safe_order = html.escape(str(row["order_name"]))
        short_tag, _ = describe_row_item(row)
        lines.append(
            f"• <b>{safe_order} ({html.escape(short_tag)}):</b> {row['count']} available"
        )

    lines.append(f"\n📦 <b>Matching Unused Stock:</b> {total_count}")
    lines.append("\n-----------------------------------")
    lines.append(f"🟢 <b>Available Codes (Page {page + 1} of {total_pages}):</b>\n")

    shown_codes = []
    for idx, row in enumerate(rows, start=offset + 1):
        safe_order = html.escape(str(row["order_name"]))
        short_tag, _ = describe_row_item(row)
        link = f"https://t.me/{BOT_USERNAME}?start={row['code']}"
        shown_codes.append(str(row["code"]))
        lines.append(
            f"{idx}. 🔑 <code>{row['code']}</code> | {safe_order} ({html.escape(short_tag)})\n"
            f'🔗 <a href="{link}">{link}</a>\n'
        )

    context.user_data["avail_shown_codes"] = shown_codes

    nav_buttons = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(
                "⬅️ Previous",
                callback_data=f"avail_page:{platform}:{spec_key}:{page - 1}",
            )
        )
    if page < total_pages - 1:
        nav_buttons.append(
            InlineKeyboardButton(
                "Next ➡️",
                callback_data=f"avail_page:{platform}:{spec_key}:{page + 1}",
            )
        )
    if nav_buttons:
        keyboard.append(nav_buttons)

    bulk_row = [
        InlineKeyboardButton(
            f"🗑 Delete Shown ({len(shown_codes)})",
            callback_data="ask_bulk:shown",
        )
    ]
    if total_count > len(shown_codes):
        bulk_row.append(
            InlineKeyboardButton(
                f"🔥 Delete Filter ({total_count})",
                callback_data="ask_bulk:filter",
            )
        )
    keyboard.append(bulk_row)

    keyboard.append(
        [
            InlineKeyboardButton(
                "⏳ Change Duration", callback_data=f"avail_plat:{platform}"
            ),
            InlineKeyboardButton(
                "🔙 Platform", callback_data="avail_plat_menu"
            ),
        ]
    )

    reply_markup = InlineKeyboardMarkup(keyboard)
    message_text = "\n".join(lines)

    if is_callback:
        await target.edit_message_text(
            message_text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    else:
        await target.reply_text(
            message_text,
            reply_markup=reply_markup,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )


async def available_platform_menu_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    await send_platform_picker(query, is_callback=True)


async def available_platform_selected_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    platform = query.data.split(":", 1)[1]
    await send_duration_picker(query, platform, is_callback=True)


async def available_spec_selected_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    _, platform, spec_key = query.data.split(":", 2)
    await send_available_page(
        query, platform, spec_key, 0, context, is_callback=True
    )


async def available_page_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    _, platform, spec_key, page_str = query.data.split(":", 3)
    await send_available_page(
        query, platform, spec_key, int(page_str), context, is_callback=True
    )


async def ask_bulk_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    mode = query.data.split(":", 1)[1]
    platform, spec_key, _ = _get_saved_avail_filter(context)
    plat_label = _platform_title(platform)
    _, spec_display = format_spec_label(spec_key)

    if mode == "shown":
        shown_codes = context.user_data.get("avail_shown_codes") or []
        if not shown_codes:
            await query.edit_message_text(
                "❌ No shown codes found in session. Run /available again."
            )
            return
        count = len(shown_codes)
        scope_text = f"Shown Codes on Current Page ({count})"
    else:
        where_sql, params = build_spec_filter_sql(platform, spec_key)
        with get_db_connection() as conn:
            count = int(
                conn.fetchval(
                    f"SELECT COUNT(*) FROM codes WHERE 1=1 {where_sql}",
                    params,
                    default=0,
                )
                or 0
            )
        if count == 0:
            await query.edit_message_text("❌ No matching unused codes to delete.")
            return
        scope_text = f"All Matching Unused Codes ({count})"

    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Yes, Delete Batch", callback_data=f"do_bulk:{mode}"
            ),
            InlineKeyboardButton("❌ Cancel", callback_data="cancel_bulk"),
        ]
    ]

    await query.edit_message_text(
        "⚠️ <b>Confirm Bulk Delete</b>\n\n"
        f"📦 <b>Platform:</b> {html.escape(plat_label)}\n"
        f"✨ <b>Filter:</b> {html.escape(spec_display)}\n"
        f"🗑 <b>Target:</b> {html.escape(scope_text)}\n\n"
        "Only <b>unused</b> codes will be deleted. Activated codes stay safe.",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )


async def do_bulk_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    mode = query.data.split(":", 1)[1]
    platform, spec_key, page = _get_saved_avail_filter(context)

    with get_db_connection() as conn:
        if mode == "shown":
            shown_codes = context.user_data.pop("avail_shown_codes", []) or []
            deleted_count = 0
            for c in shown_codes:
                cur = conn.execute(
                    "DELETE FROM codes WHERE activated = 0 AND code = ?", (c,)
                )
                deleted_count += int(getattr(cur, "rowcount", 0) or 0)
        else:
            where_sql, params = build_spec_filter_sql(platform, spec_key)
            cur = conn.execute(f"DELETE FROM codes WHERE 1=1 {where_sql}", params)
            deleted_count = int(getattr(cur, "rowcount", 0) or 0)
        conn.commit()

    notice = f"🗑 Bulk deleted <b>{deleted_count}</b> unused code(s)."
    await send_available_page(
        query, platform, spec_key, page, context, is_callback=True, notice=notice
    )


async def cancel_bulk_delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer("Cancelled")

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    platform, spec_key, page = _get_saved_avail_filter(context)
    await send_available_page(
        query,
        platform,
        spec_key,
        page,
        context,
        is_callback=True,
        notice="ℹ️ Bulk delete cancelled.",
    )


# ============================================================
# /DELCODE COMMAND (SINGLE OR MULTIPLE CODES)
# ============================================================


async def delcode_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not update.message or not user:
        return
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized to use this command.")
        return

    raw_args = " ".join(context.args or [])
    tokens = [
        t.strip().upper()
        for t in raw_args.replace(",", " ").split()
        if t.strip()
    ]

    if not tokens:
        await update.message.reply_text(
            "🗑 <b>Delete Unused Codes</b>\n\n"
            "Usage:\n"
            "<code>/delcode KNG-XXXXXXXXXX</code>\n"
            "<code>/delcode KNG-CODE1 KNG-CODE2</code>",
            parse_mode="HTML",
        )
        return

    unique_codes = list(dict.fromkeys(tokens))
    deleted = []
    skipped_activated = []
    not_found = []

    with get_db_connection() as conn:
        for c in unique_codes:
            row = conn.fetchone_dict("SELECT * FROM codes WHERE code = ?", (c,))
            if not row:
                not_found.append(c)
            elif row["activated"]:
                skipped_activated.append(c)
            else:
                conn.execute("DELETE FROM codes WHERE code = ? AND activated = 0", (c,))
                deleted.append(c)
        conn.commit()

    lines = ["📋 <b>/delcode Result:</b>\n"]
    if deleted:
        lines.append(
            f"✅ <b>Deleted ({len(deleted)}):</b> "
            + ", ".join(f"<code>{html.escape(x)}</code>" for x in deleted)
        )
    if skipped_activated:
        lines.append(
            f"⚠️ <b>Kept Activated ({len(skipped_activated)}):</b> "
            + ", ".join(f"<code>{html.escape(x)}</code>" for x in skipped_activated)
        )
    if not_found:
        lines.append(
            f"❌ <b>Not Found ({len(not_found)}):</b> "
            + ", ".join(f"<code>{html.escape(x)}</code>" for x in not_found)
        )

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ============================================================
# /ACTIVATED COMMAND & ORDER FULFILLED TRACKING
# ============================================================


async def _send_activated_view(target, mode: str = "all", is_callback: bool = False):
    with get_db_connection() as conn:
        counts = (
            conn.fetchone_dict(
                """
            SELECT
                SUM(CASE WHEN activated = 1 AND COALESCE(fulfilled, 0) = 0 THEN 1 ELSE 0 END) AS pending_cnt,
                SUM(CASE WHEN activated = 1 AND COALESCE(fulfilled, 0) = 1 THEN 1 ELSE 0 END) AS fulfilled_cnt
            FROM codes
            """
            )
            or {}
        )
        pending_cnt = int(counts.get("pending_cnt") or 0)
        fulfilled_cnt = int(counts.get("fulfilled_cnt") or 0)

        if mode == "pending":
            rows = conn.fetchall_dicts(
                """
                SELECT * FROM codes
                WHERE activated = 1 AND COALESCE(fulfilled, 0) = 0
                ORDER BY rowid DESC LIMIT 20
                """
            )
            header_title = "⏳ <b>Pending Activated Orders (Latest 20):</b>\n"
        elif mode == "fulfilled":
            rows = conn.fetchall_dicts(
                """
                SELECT * FROM codes
                WHERE activated = 1 AND COALESCE(fulfilled, 0) = 1
                ORDER BY rowid DESC LIMIT 20
                """
            )
            header_title = "✅ <b>Fulfilled Orders (Latest 20):</b>\n"
        else:
            rows = conn.fetchall_dicts(
                """
                SELECT * FROM codes
                WHERE activated = 1
                ORDER BY rowid DESC LIMIT 20
                """
            )
            header_title = "⚠️ <b>Activated Codes & Orders (Latest 20):</b>\n"

    filter_keyboard = [
        [
            InlineKeyboardButton(
                f"⏳ Pending ({pending_cnt})", callback_data="act_view:pending"
            ),
            InlineKeyboardButton(
                f"✅ Fulfilled ({fulfilled_cnt})", callback_data="act_view:fulfilled"
            ),
            InlineKeyboardButton(
                f"📋 All ({pending_cnt + fulfilled_cnt})", callback_data="act_view:all"
            ),
        ]
    ]

    if not rows:
        empty_text = (
            f"{header_title}\n"
            f"📊 Pending: <b>{pending_cnt}</b> | Fulfilled: <b>{fulfilled_cnt}</b>\n\n"
            "No records found in this view."
        )
        if is_callback:
            await target.edit_message_text(
                empty_text,
                reply_markup=InlineKeyboardMarkup(filter_keyboard),
                parse_mode="HTML",
            )
        else:
            await target.reply_text(
                empty_text,
                reply_markup=InlineKeyboardMarkup(filter_keyboard),
                parse_mode="HTML",
            )
        return

    lines = [
        header_title,
        f"📊 Pending: <b>{pending_cnt}</b> | Fulfilled: <b>{fulfilled_cnt}</b>\n",
    ]
    action_buttons = []

    for row in rows:
        safe_order = html.escape(str(row["order_name"]))
        safe_by = html.escape(str(row["activated_by"]))
        short_tag, _ = describe_row_item(row)
        is_done = int(row.get("fulfilled") or 0) == 1
        status_line = (
            f"📌 Status: <b>✅ Fulfilled</b> ({html.escape(str(row.get('fulfilled_at') or ''))})\n"
            if is_done
            else "📌 Status: <b>⏳ Pending Fulfillment</b>\n"
        )
        expire_line = (
            f"📅 Expires: {row['expires_at']}\n"
            if row.get("expires_at")
            else ""
        )
        lines.append(
            f"🔑 <code>{row['code']}</code> | {safe_order} ({html.escape(short_tag)})\n"
            f"{status_line}"
            f"👤 By: {safe_by} (ID: <code>{row['activated_user_id']}</code>)\n"
            f"🕒 At: {row['activated_at']}\n"
            f"{expire_line}"
        )
        if not is_done and len(action_buttons) < 8:
            action_buttons.append(
                [
                    InlineKeyboardButton(
                        f"✅ Fulfill {row['code']}",
                        callback_data=f"fulfill:{row['code']}:{mode}",
                    )
                ]
            )

    full_keyboard = filter_keyboard + action_buttons
    message_text = "\n".join(lines)

    if len(message_text) <= 4000:
        if is_callback:
            await target.edit_message_text(
                message_text,
                reply_markup=InlineKeyboardMarkup(full_keyboard),
                parse_mode="HTML",
            )
        else:
            await target.reply_text(
                message_text,
                reply_markup=InlineKeyboardMarkup(full_keyboard),
                parse_mode="HTML",
            )
    else:
        current_chunk = []
        current_length = 0
        for line in lines:
            if current_length + len(line) + 1 > 3900:
                await target.reply_text("\n".join(current_chunk), parse_mode="HTML")
                current_chunk = [line]
                current_length = len(line)
            else:
                current_chunk.append(line)
                current_length += len(line) + 1
        if current_chunk:
            await target.reply_text(
                "\n".join(current_chunk),
                reply_markup=InlineKeyboardMarkup(full_keyboard),
                parse_mode="HTML",
            )


async def activated_codes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized.")
        return

    context.user_data.pop("awaiting_custom_qty", None)
    await _send_activated_view(update.message, mode="all", is_callback=False)


async def activated_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    mode = query.data.split(":", 1)[1]
    await _send_activated_view(query, mode=mode, is_callback=True)


async def mark_fulfilled_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    _, code, mode = query.data.split(":", 2)
    fulfilled_time = format_time(datetime.now(IST))

    with get_db_connection() as conn:
        row = conn.fetchone_dict("SELECT * FROM codes WHERE code = ?", (code,))
        if row and row["activated"]:
            conn.execute(
                """
                UPDATE codes
                SET fulfilled = 1,
                    fulfilled_at = COALESCE(fulfilled_at, ?)
                WHERE code = ? AND activated = 1
                """,
                (fulfilled_time, code),
            )
            conn.commit()

    await _send_activated_view(query, mode=mode, is_callback=True)


# ============================================================
# SAFE STARTUP & MAIN
# ============================================================


def validate_startup_config() -> bool:
    if not BOT_TOKEN:
        print("❌ ERROR: BOT_TOKEN environment variable is missing.")
        return False

    if _using_turso():
        if libsql is None:
            print("❌ ERROR: 'libsql' is not installed; cannot connect to Turso.")
            return False
        if not TURSO_DATABASE_URL.startswith(("libsql://", "https://")):
            print(
                "⚠️ WARNING: TURSO_DATABASE_URL format looks unusual; attempting connection anyway."
            )
        print("☁️ Storage mode: Turso Embedded Replica (persistent)")
    else:
        print(f"💾 Storage mode: Local SQLite ({DB_PATH})")

    return True


def main():
    if not validate_startup_config():
        return

    try:
        init_db()
        print("✅ Database initialized successfully.")
    except Exception as e:
        print(f"❌ Database initialization failed: {e}")
        return

    server_thread = threading.Thread(target=run_dummy_server, daemon=True)
    server_thread.start()

    application = Application.builder().token(BOT_TOKEN).build()

    # Commands
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("genlinks", genlinks))
    application.add_handler(CommandHandler("available", available_codes))
    application.add_handler(CommandHandler("activated", activated_codes))
    application.add_handler(CommandHandler("delcode", delcode_command))

    # Stepped Generation Callbacks + Custom Qty Input
    application.add_handler(
        CallbackQueryHandler(category_selected, pattern=r"^category:")
    )
    application.add_handler(CallbackQueryHandler(order_selected, pattern=r"^order:"))
    application.add_handler(CallbackQueryHandler(pack_selected, pattern=r"^pack:"))
    application.add_handler(
        CallbackQueryHandler(quantity_selected, pattern=r"^qty:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_custom_qty_callback, pattern=r"^cancel_custom_qty$")
    )

    # Available Platform -> Duration/Pack -> Links + Bulk Delete Callbacks
    application.add_handler(
        CallbackQueryHandler(
            available_platform_menu_callback, pattern=r"^avail_plat_menu$"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            available_platform_selected_callback, pattern=r"^avail_plat:"
        )
    )
    application.add_handler(
        CallbackQueryHandler(
            available_spec_selected_callback, pattern=r"^avail_spec:"
        )
    )
    application.add_handler(
        CallbackQueryHandler(available_page_callback, pattern=r"^avail_page:")
    )
    application.add_handler(
        CallbackQueryHandler(ask_bulk_delete_callback, pattern=r"^ask_bulk:")
    )
    application.add_handler(
        CallbackQueryHandler(do_bulk_delete_callback, pattern=r"^do_bulk:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_bulk_delete_callback, pattern=r"^cancel_bulk$")
    )

    # Activated Orders & Fulfilled Tracking Callbacks
    application.add_handler(
        CallbackQueryHandler(activated_view_callback, pattern=r"^act_view:")
    )
    application.add_handler(
        CallbackQueryHandler(mark_fulfilled_callback, pattern=r"^fulfill:")
    )

    # Stepped Activation Callbacks
    application.add_handler(
        CallbackQueryHandler(confirm_claim_callback, pattern=r"^confirm_claim:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_claim_callback, pattern=r"^cancel_claim$")
    )

    # Text handler for admin custom quantity
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input)
    )

    print("🤖 @PrimeGC_Topup_Bot is running...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
