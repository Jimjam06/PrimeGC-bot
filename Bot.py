import html
import os
import secrets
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
)

# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
BOT_USERNAME = "PrimeGC_Topup_Bot"
SUPPORT_USERNAME = "@PrimeGC_6"

# Admin handles without '@'
ADMIN_USERNAMES = {
    "primegc_6",
}

# Fallback numeric Telegram ID
ADMIN_CHAT_ID = 1123404836

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = "codes.db"

STAR_PACKS = [50, 100, 250, 500, 1000, 2500, 5000, 10000]
PREMIUM_DURATIONS = [3, 6, 12]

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
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), SimpleHandler)
    server.serve_forever()


# ============================================================
# DATABASE UTILITIES
# ============================================================


def get_db_connection():
    """Create a thread-safe connection per operation."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db_connection() as conn:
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
            expires_at TEXT
        )
        """)
        cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(codes)").fetchall()
        }
        if "item_type" not in cols:
            conn.execute("ALTER TABLE codes ADD COLUMN item_type TEXT DEFAULT 'premium'")
        if "item_value" not in cols:
            conn.execute("ALTER TABLE codes ADD COLUMN item_value INTEGER")

        conn.execute(
            """
            UPDATE codes
            SET item_type = 'premium',
                item_value = duration_months
            WHERE item_type IS NULL OR item_value IS NULL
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
            row = conn.execute(
                "SELECT 1 FROM codes WHERE code = ?", (code,)
            ).fetchone()
            if not row:
                return code


def format_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S IST")


def describe_row_item(row) -> tuple[str, str]:
    """Return (short_tag, full_label) for a database row."""
    item_type = row["item_type"] if "item_type" in row.keys() and row["item_type"] else "premium"
    raw_val = row["item_value"] if "item_value" in row.keys() and row["item_value"] else row["duration_months"]
    val = int(raw_val or 0)

    if item_type == "stars":
        formatted_stars = f"{val:,} Stars"
        return formatted_stars, f"Telegram Stars ({formatted_stars})"
    return f"{val}M", f"Telegram Premium ({val} Months)"


# ============================================================
# /START HANDLER
# ============================================================


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ADMIN_CHAT_ID
    user = update.effective_user
    if not update.message or not user:
        return

    if is_admin(user) and not ADMIN_CHAT_ID:
        ADMIN_CHAT_ID = update.effective_chat.id

    # Case 1: Plain /start without parameters
    if not context.args:
        if is_admin(user):
            with get_db_connection() as conn:
                total_codes = conn.execute("SELECT COUNT(*) FROM codes").fetchone()[0]
                activated_codes = conn.execute(
                    "SELECT COUNT(*) FROM codes WHERE activated = 1"
                ).fetchone()[0]

            available_codes_count = total_codes - activated_codes

            await update.message.reply_text(
                "👋 <b>Admin Dashboard</b>\n\n"
                "📊 <b>Link Report:</b>\n"
                f"• Total Links: {total_codes}\n"
                f"• Activated: {activated_codes}\n"
                f"• Available: {available_codes_count}\n\n"
                "<b>Commands:</b>\n"
                "• /genlinks - Generate links (Premium / Stars)\n"
                "• /available - View & manage unused codes\n"
                "• /activated - View activated codes & user details",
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
        row = conn.execute(
            "SELECT * FROM codes WHERE code = ?", (code,)
        ).fetchone()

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
            if row["expires_at"]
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
        row = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
        if not row:
            await query.edit_message_text("❌ This code does not exist.")
            return

        if row["activated"]:
            await query.edit_message_text("⚠️ This code has already been claimed.")
            return

        item_type = row["item_type"] if "item_type" in row.keys() and row["item_type"] else "premium"
        if item_type == "stars":
            expires_time = None
        else:
            months = int(row["item_value"] or row["duration_months"] or 0)
            expires_dt = activated_dt + relativedelta(months=months)
            expires_time = format_time(expires_dt)

        cursor = conn.execute(
            """
            UPDATE codes
            SET activated = 1,
                activated_by = ?,
                activated_user_id = ?,
                activated_at = ?,
                expires_at = ?
            WHERE code = ? AND activated = 0
            """,
            (username, user.id, activated_time, expires_time, code),
        )
        conn.commit()

        if cursor.rowcount == 0:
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
        safe_order = html.escape(row["order_name"])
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
# /GENLINKS & STEPPED CALLBACKS
# ============================================================


async def genlinks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ADMIN_CHAT_ID
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized to use this command.")
        return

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
        ]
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

    qty = int(query.data.split(":", 1)[1])
    category = context.user_data.pop("selected_category", None)
    order_name = context.user_data.pop("selected_order", None)
    pack_val = context.user_data.pop("selected_pack", None)

    if not category or not order_name or not pack_val:
        await query.edit_message_text("❌ Session expired. Please use /genlinks again.")
        return

    # Keep duration_months non-null for backward schema compatibility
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
            INSERT INTO codes (code, order_name, duration_months, item_type, item_value)
            VALUES (?, ?, ?, ?, ?)
            """,
            codes_to_insert,
        )
        conn.commit()

    links_text = "\n".join(generated_links)

    await query.edit_message_text(links_text, disable_web_page_preview=True)

# ============================================================
# /AVAILABLE (PAGINATED + GROUPED SUMMARY + DELETE BUTTONS)
# ============================================================


async def available_codes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized.")
        return

    await send_available_page(update.message, 0, context, is_callback=False)


async def send_available_page(
    target,
    page: int,
    context: ContextTypes.DEFAULT_TYPE,
    is_callback: bool = False,
    notice: str | None = None,
):
    PER_PAGE = 8
    offset = page * PER_PAGE

    with get_db_connection() as conn:
        total_count = conn.execute(
            "SELECT COUNT(*) FROM codes WHERE activated = 0"
        ).fetchone()[0]

        summary_rows = conn.execute("""
            SELECT order_name, item_type, item_value, duration_months, COUNT(*) as count
            FROM codes WHERE activated = 0
            GROUP BY order_name, item_type, item_value, duration_months
            ORDER BY order_name, item_type, item_value
        """).fetchall()

        total_pages = max(1, (total_count + PER_PAGE - 1) // PER_PAGE)
        if page >= total_pages:
            page = total_pages - 1
            offset = page * PER_PAGE

        rows = conn.execute(
            "SELECT * FROM codes WHERE activated = 0 ORDER BY rowid DESC LIMIT ? OFFSET ?",
            (PER_PAGE, offset),
        ).fetchall()

    if total_count == 0:
        text = f"{notice}\n\n" if notice else ""
        text += "🟢 No available codes found in stock."
        if is_callback:
            await target.edit_message_text(text)
        else:
            await target.reply_text(text)
        return

    lines = []
    if notice:
        lines.append(f"{notice}\n")

    lines.append("📊 <b>Stock Summary (Unused Codes):</b>")
    for row in summary_rows:
        safe_order = html.escape(str(row["order_name"]))
        short_tag, _ = describe_row_item(row)
        lines.append(
            f"• <b>{safe_order} ({html.escape(short_tag)}):</b> {row['count']} available"
        )

    lines.append(f"\n📦 <b>Total Unused Stock:</b> {total_count}")
    lines.append("\n-----------------------------------")
    lines.append(f"🟢 <b>Available Codes (Page {page + 1} of {total_pages}):</b>\n")

    keyboard = []
    for idx, row in enumerate(rows, start=offset + 1):
        safe_order = html.escape(str(row["order_name"]))
        short_tag, _ = describe_row_item(row)
        link = f"https://t.me/{BOT_USERNAME}?start={row['code']}"
        lines.append(
            f"{idx}. 🔑 <code>{row['code']}</code> | {safe_order} ({html.escape(short_tag)})\n"
            f'🔗 <a href="{link}">{link}</a>\n'
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"🗑 Delete {row['code']}",
                    callback_data=f"ask_del:{row['code']}:{page}",
                )
            ]
        )

    nav_buttons = []
    if page > 0:
        nav_buttons.append(
            InlineKeyboardButton(
                "⬅️ Previous", callback_data=f"avail_page:{page - 1}"
            )
        )
    if page < total_pages - 1:
        nav_buttons.append(
            InlineKeyboardButton("Next ➡️", callback_data=f"avail_page:{page + 1}")
        )

    if nav_buttons:
        keyboard.append(nav_buttons)

    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None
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


async def available_page_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    page = int(query.data.split(":", 1)[1])
    await send_available_page(query, page, context, is_callback=True)


async def ask_delete_code_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    _, code, page_str = query.data.split(":", 2)
    page = int(page_str)

    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()

    if not row:
        await send_available_page(
            query, page, context, is_callback=True, notice=f"⚠️ Code <code>{html.escape(code)}</code> not found."
        )
        return

    if row["activated"]:
        await send_available_page(
            query,
            page,
            context,
            is_callback=True,
            notice=f"⚠️ Code <code>{html.escape(code)}</code> is already activated and kept for records.",
        )
        return

    safe_order = html.escape(str(row["order_name"]))
    _, full_label = describe_row_item(row)
    safe_label = html.escape(full_label)

    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Yes, Delete", callback_data=f"do_del:{code}:{page}"
            ),
            InlineKeyboardButton(
                "❌ Cancel", callback_data=f"cancel_del:{page}"
            ),
        ]
    ]

    await query.edit_message_text(
        "⚠️ <b>Confirm Delete</b>\n\n"
        "Are you sure you want to permanently delete this unused code?\n\n"
        f"🔑 <b>Code:</b> <code>{html.escape(code)}</code>\n"
        f"📦 <b>Order:</b> {safe_order}\n"
        f"✨ <b>Package:</b> {safe_label}",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )


async def do_delete_code_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    _, code, page_str = query.data.split(":", 2)
    page = int(page_str)

    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM codes WHERE code = ?", (code,)).fetchone()
        if not row:
            notice = f"⚠️ Code <code>{html.escape(code)}</code> was already removed."
        elif row["activated"]:
            notice = f"⚠️ Code <code>{html.escape(code)}</code> is already activated; kept in history."
        else:
            conn.execute("DELETE FROM codes WHERE code = ? AND activated = 0", (code,))
            conn.commit()
            notice = f"🗑 Deleted unused code <code>{html.escape(code)}</code>."

    await send_available_page(query, page, context, is_callback=True, notice=notice)


async def cancel_delete_code_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer("Cancelled")

    if not is_admin(query.from_user):
        await query.edit_message_text("❌ You are not authorized.")
        return

    page = int(query.data.split(":", 1)[1])
    await send_available_page(
        query, page, context, is_callback=True, notice="ℹ️ Delete cancelled."
    )


# ============================================================
# /ACTIVATED COMMAND
# ============================================================


async def activated_codes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user):
        await update.message.reply_text("❌ You are not authorized.")
        return

    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM codes WHERE activated = 1 ORDER BY rowid DESC LIMIT 50"
        ).fetchall()

    if not rows:
        await update.message.reply_text("⚠️ No activated codes found.")
        return

    lines = ["⚠️ <b>Activated Codes & User Details (Latest 50):</b>\n"]
    for row in rows:
        safe_order = html.escape(str(row["order_name"]))
        safe_by = html.escape(str(row["activated_by"]))
        short_tag, _ = describe_row_item(row)
        expire_line = (
            f"📅 Expires: {row['expires_at']}\n"
            if row["expires_at"]
            else ""
        )
        lines.append(
            f"🔑 <code>{row['code']}</code> | {safe_order} ({html.escape(short_tag)})\n"
            f"👤 By: {safe_by} (ID: <code>{row['activated_user_id']}</code>)\n"
            f"🕒 At: {row['activated_at']}\n"
            f"{expire_line}"
        )

    current_chunk = []
    current_length = 0
    for line in lines:
        if current_length + len(line) + 1 > 4000:
            await update.message.reply_text("\n".join(current_chunk), parse_mode="HTML")
            current_chunk = [line]
            current_length = len(line)
        else:
            current_chunk.append(line)
            current_length += len(line) + 1

    if current_chunk:
        await update.message.reply_text("\n".join(current_chunk), parse_mode="HTML")


# ============================================================
# MAIN
# ============================================================


def main():
    init_db()

    server_thread = threading.Thread(target=run_dummy_server, daemon=True)
    server_thread.start()

    application = Application.builder().token(BOT_TOKEN).build()

    # Commands
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("genlinks", genlinks))
    application.add_handler(CommandHandler("available", available_codes))
    application.add_handler(CommandHandler("activated", activated_codes))

    # Stepped Generation Callbacks
    application.add_handler(
        CallbackQueryHandler(category_selected, pattern=r"^category:")
    )
    application.add_handler(CallbackQueryHandler(order_selected, pattern=r"^order:"))
    application.add_handler(CallbackQueryHandler(pack_selected, pattern=r"^pack:"))
    application.add_handler(
        CallbackQueryHandler(quantity_selected, pattern=r"^qty:")
    )

    # Pagination & Delete Callbacks for Available Codes
    application.add_handler(
        CallbackQueryHandler(available_page_callback, pattern=r"^avail_page:")
    )
    application.add_handler(
        CallbackQueryHandler(ask_delete_code_callback, pattern=r"^ask_del:")
    )
    application.add_handler(
        CallbackQueryHandler(do_delete_code_callback, pattern=r"^do_del:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_delete_code_callback, pattern=r"^cancel_del:")
    )

    # Stepped Activation Callbacks
    application.add_handler(
        CallbackQueryHandler(confirm_claim_callback, pattern=r"^confirm_claim:")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_claim_callback, pattern=r"^cancel_claim$")
    )

    print("🤖 Bot is running...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
