# === Force IPv4 DNS resolution (fixes intermittent IPv6 failures) ===
import socket
_original_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Force IPv4 for api.telegram.org to avoid IPv6 DNS/TLS issues."""
    if host and 'telegram' in str(host).lower():
        family = socket.AF_INET
    return _original_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo
# ====================================================================

from telegram import Update, BotCommand, CallbackQuery
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, filters, CallbackQueryHandler
from telegram import ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, MenuButtonWebApp, WebAppInfo
import telegram.error

# === Monkey-patch CallbackQuery.answer to prevent crashes on slow network ===
_original_answer = CallbackQuery.answer
async def _safe_answer(self, *args, **kwargs):
    try:
        return await _original_answer(self, *args, **kwargs)
    except telegram.error.BadRequest as e:
        if "Query is too old" in str(e) or "query id is invalid" in str(e):
            pass # Ignore expired queries
        else:
            raise
    except telegram.error.TimedOut:
        pass # Ignore timeouts
    except Exception:
        pass # Silently proceed
CallbackQuery.answer = _safe_answer

# === Monkey-patch Message.edit_text to prevent double-click crashes ===
from telegram import Message
_original_edit_text = Message.edit_text
async def _safe_edit_text(self, *args, **kwargs):
    try:
        return await _original_edit_text(self, *args, **kwargs)
    except telegram.error.BadRequest as e:
        if "Message is not modified" in str(e):
            return self # Silently ignore
        raise
Message.edit_text = _safe_edit_text
# ============================================================================
from sqlalchemy import func
from database import SessionLocal, CartItem, Product, Transaction, TransactionItem, StockMovement, Category
from receipt_generator import generate_receipt_image
from config import BOT_TOKEN, WHATSAPP_NUMBER, OWNER_TELEGRAM_ID
from promotion_service import get_active_promos_for_products, calculate_cart_with_discounts, get_recommendations
import qris_service
from transaction_service import (
    apply_sale_stock,
    find_insufficient_stock,
    format_stock_error,
    generate_invoice_no,
    save_line_items,
    settle_qris_paid,
    mark_qris_terminal,
)
from admin_handlers import get_admin_conv_handler
from admin_schedule_handlers import get_admin_schedule_handler
from admin_report_handlers import (
    get_report_conv_handler, get_void_conv_handler,
    riwayat_command, handle_trx_detail_callback
)
from schedule_service import get_today_schedule_status, get_upcoming_schedules_receipt
from voice_ai_handler import handle_voice, handle_voice_callback, handle_voice_text_correction
from owner_handlers import get_owner_handler
from stock_handlers import get_stock_handler
from product_handlers import get_product_handler
from auth import (
    sync_user_info, is_registered, is_kasir as auth_is_kasir,
    is_owner as auth_is_owner, validate_and_activate_token, get_tenant_id, get_store_name,
    register_new_store_owner,
)
from menu_helpers import (
    build_main_menu_keyboard, show_main_menu,
    build_persistent_reply_keyboard, build_customer_menu_keyboard, build_onboarding_keyboard,
    get_miniapp_urls,
)
from dev_handlers import get_dev_handlers
from chat_relay_handlers import (
    cmd_chat_kasir,
    handle_chat_callback,
    handle_chat_relay_message,
    start_customer_chat_mode,
)
from inline_menu_handlers import handle_inline_menu_callback
import math
import datetime
import os
import random
import secrets
import time
import json
import logging

logger = logging.getLogger(__name__)


# --- Keyboard Layouts (Global Constants) ---

START_KEYBOARD = [
    [KeyboardButton("🚀 Mulai")]
]

# Denomination list for cash payment
CASH_DENOMINATIONS = [500, 1000, 2000, 5000, 10000, 20000, 50000, 100000]

# Labels for denominations
DENOM_LABELS = {
    500: "500",
    1000: "1rb",
    2000: "2rb",
    5000: "5rb",
    10000: "10rb",
    20000: "20rb",
    50000: "50rb",
    100000: "100rb",
}


# =============================================================================
# --- Product Cache (avoid re-querying DB on every button click) ---
# Per-tenant cache to support multi-tenant isolation
# =============================================================================

_product_cache = {}       # {tenant_id: {product_id: {"id", "item_name", "price", "category", ...}}}
_category_cache = {}      # {tenant_id: [list of category names]}
_cache_timestamp = {}     # {tenant_id: timestamp}
CACHE_TTL = 60            # seconds — refresh every 60s


def _refresh_cache_if_needed(tenant_id=None):
    """Refresh product/category cache if stale."""
    global _product_cache, _category_cache, _cache_timestamp
    
    now = time.time()
    if _cache_timestamp.get(tenant_id, 0) and now - _cache_timestamp[tenant_id] < CACHE_TTL and _product_cache.get(tenant_id):
        return
    
    db = SessionLocal()
    products = db.query(Product).filter(Product.tenant_id == tenant_id).all()
    _product_cache[tenant_id] = {
        p.id: {"id": p.id, "item_name": p.item_name, "price": p.price, "category": p.category, "stock": p.stock or 0}
        for p in products
    }
    # Ambil kategori dari tabel Category (agar kategori baru tanpa produk tetap muncul)
    # digabung dengan kategori unik yang ada di produk
    cat_names = []
    db_cats = db.query(Category.name).filter(Category.tenant_id == tenant_id).order_by(Category.id).all()
    for c in db_cats:
        if c[0] and c[0] not in cat_names:
            cat_names.append(c[0])
    prod_cats = db.query(Product.category).distinct().filter(Product.tenant_id == tenant_id).all()
    for c in prod_cats:
        if c[0] and c[0] not in cat_names:
            cat_names.append(c[0])
    _category_cache[tenant_id] = cat_names
    db.close()
    _cache_timestamp[tenant_id] = now


def invalidate_product_cache(tenant_id=None):
    """Call this after admin adds/edits/removes products to force refresh."""
    global _cache_timestamp
    if tenant_id is None:
        # Invalidate all tenant caches
        _cache_timestamp.clear()
    else:
        _cache_timestamp[tenant_id] = 0


def get_cached_products_by_category(category, tenant_id=None, offset=0, limit=5):
    """Get products from cache filtered by category with pagination."""
    _refresh_cache_if_needed(tenant_id)
    products = _product_cache.get(tenant_id, {})

    # Special handling for "Semua" category - sort by sales today (top sellers first)
    if category == "Semua":
        db = SessionLocal()
        today_start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        sales_count = db.query(
            TransactionItem.product_id,
            func.sum(TransactionItem.quantity).label("total_qty")
        ).join(
            Transaction, TransactionItem.transaction_id == Transaction.id
        ).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.created_at >= today_start,
            Transaction.status == "completed"
        ).group_by(TransactionItem.product_id).all()

        sales_map = {sc[0]: sc[1] or 0 for sc in sales_count}
        db.close()

        # Sort all products by sales today (descending), then by name
        all_products = list(products.values())
        all_products.sort(key=lambda p: (-sales_map.get(p["id"], 0), p["item_name"]))
    else:
        all_products = [p for p in products.values() if p["category"] == category]

    return all_products[offset:offset + limit], len(all_products)


def get_cached_categories(tenant_id=None):
    """Get distinct categories from cache, prepend 'Semua' at the top."""
    _refresh_cache_if_needed(tenant_id)
    categories = _category_cache.get(tenant_id, [])
    # Add "Semua" as first category if not already there
    if "Semua" not in categories:
        return ["Semua"] + categories
    return categories


def get_full_category_name(prefix, tenant_id=None):
    """Get full category name from prefix using cache."""
    _refresh_cache_if_needed(tenant_id)
    categories = _category_cache.get(tenant_id, [])
    # Handle "Semua" special case
    if prefix == "Semua" or prefix.lower() == "semua":
        return "Semua"
    for cat in categories:
        if cat.startswith(prefix):
            return cat
    return prefix


def get_top_seller_badge(product_id, tenant_id=None):
    """Get badge emoji for top sellers (🥇🥈🥉 untuk top 3, 🔥 untuk sales > 10)."""
    db = SessionLocal()
    today_start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    # Get all sales today sorted by quantity
    sales = db.query(
        TransactionItem.product_id,
        func.sum(TransactionItem.quantity).label("total_qty")
    ).join(
        Transaction, TransactionItem.transaction_id == Transaction.id
    ).filter(
        Transaction.tenant_id == tenant_id,
        Transaction.created_at >= today_start,
        Transaction.status == "completed"
    ).group_by(TransactionItem.product_id).order_by(func.sum(TransactionItem.quantity).desc()).all()

    db.close()

    # Find ranking of this product
    for idx, (pid, qty) in enumerate(sales):
        if pid == product_id:
            if idx == 0:
                return "🥇"
            elif idx == 1:
                return "🥈"
            elif idx == 2:
                return "🥉"
            elif qty and qty >= 10:
                return "🔥"
            break

    return ""


# =============================================================================
# --- In-Memory Cart (avoid DB round-trip on every +/- click) ---
# =============================================================================

def get_memory_cart(context):
    """Get cart from user memory. Returns dict {product_id: qty}."""
    return context.user_data.get("mem_cart", {})


def set_memory_cart(context, cart):
    """Save cart to user memory."""
    context.user_data["mem_cart"] = cart


def add_to_memory_cart(context, product_id):
    """Add one item to the in-memory cart."""
    cart = get_memory_cart(context)
    cart[product_id] = cart.get(product_id, 0) + 1
    set_memory_cart(context, cart)


def remove_from_memory_cart(context, product_id):
    """Remove one item from the in-memory cart."""
    cart = get_memory_cart(context)
    if product_id in cart:
        cart[product_id] -= 1
        if cart[product_id] <= 0:
            del cart[product_id]
    set_memory_cart(context, cart)


def memory_cart_to_summary(context, tenant_id=None):
    """Convert in-memory cart to the same format as get_cart_summary().
    Returns list of tuples: (product_id, item_name, price, qty)
    """
    _refresh_cache_if_needed(tenant_id)
    products = _product_cache.get(tenant_id, {})
    cart = get_memory_cart(context)
    items = []
    for product_id, qty in cart.items():
        product = products.get(product_id)
        if product and qty > 0:
            items.append((product["id"], product["item_name"], product["price"], qty))
    return items


def sync_memory_cart_to_db(user_id, context, tenant_id=None):
    """Write in-memory cart to database scoped to tenant."""
    if tenant_id is None:
        tenant_id = get_tenant_id(user_id)
    cart = get_memory_cart(context)
    db = SessionLocal()
    # Clear old cart items for this user and tenant
    q = db.query(CartItem).filter(CartItem.user_id == user_id)
    if tenant_id is not None:
        q = q.filter(CartItem.tenant_id == tenant_id)
    q.delete(synchronize_session=False)
    # Insert new with tenant_id
    for product_id, qty in cart.items():
        if qty > 0:
            for _ in range(qty):
                db.add(CartItem(user_id=user_id, tenant_id=tenant_id, product_id=product_id))
    db.commit()
    db.close()


def load_db_cart_to_memory(user_id, context, tenant_id=None):
    """Load cart from DB into memory scoped to tenant."""
    if tenant_id is None:
        tenant_id = get_tenant_id(user_id)
    db = SessionLocal()
    q = db.query(
        CartItem.product_id,
        func.count(CartItem.id).label("qty")
    ).filter(
        CartItem.user_id == user_id
    )
    if tenant_id is not None:
        q = q.filter(CartItem.tenant_id == tenant_id)
    items = q.group_by(CartItem.product_id).all()
    db.close()

    cart = {}
    for product_id, qty in items:
        cart[product_id] = qty
    set_memory_cart(context, cart)
    # Mark as loaded so we don't reload unnecessarily
    context.user_data["cart_loaded"] = True


def ensure_cart_loaded(user_id, context, tenant_id=None):
    """Make sure the in-memory cart is loaded from DB (first time only)."""
    if not context.user_data.get("cart_loaded"):
        load_db_cart_to_memory(user_id, context, tenant_id)


# =============================================================================
# --- Helper Functions ---
# =============================================================================

def get_cart_summary(user_id, tenant_id=None):
    """Get cart items joined with products for a user scoped to tenant."""
    if tenant_id is None:
        tenant_id = get_tenant_id(user_id)
    db = SessionLocal()
    q = db.query(
        Product.id,
        Product.item_name,
        Product.price,
        func.count(CartItem.id).label("qty")
    ).join(
        Product, CartItem.product_id == Product.id
    ).filter(
        CartItem.user_id == user_id,
    )
    if tenant_id is not None:
        q = q.filter(CartItem.tenant_id == tenant_id, Product.tenant_id == tenant_id)
    items = q.group_by(Product.id).all()
    db.close()
    return items


def build_cart_text_from_memory(context, prepend_text="", tenant_id=None):
    """Build cart summary text using in-memory cart (fast, no DB hit)."""
    cart_items = memory_cart_to_summary(context, tenant_id)

    text = prepend_text + "\n"

    if cart_items:
        text += "━━━━━━━━━━━━━━━━━━━━\n"
        text += "🛒 *Keranjang kamu:*\n\n"
        calc = calculate_cart_with_discounts(cart_items)
        for item in calc["items"]:
            text += f"▪️ {item['item_name']} x{item['qty']} — Rp{item['subtotal']:,}\n"
            if item['discount_amount'] > 0:
                text += f"   🏷️ Diskon — -Rp{item['discount_amount']:,}\n"
        text += f"\n💰 *Subtotal: Rp{calc['subtotal']:,}*\n"
        if calc["total_discount"] > 0:
            text += f"🏷️ *Total Diskon: -Rp{calc['total_discount']:,}*\n"
            text += f"💵 *Grand Total: Rp{calc['grand_total']:,}*\n"
        text += "━━━━━━━━━━━━━━━━━━━━"
    else:
        text += "_Keranjang masih kosong_"

    return text


def build_cart_text(user_id, tenant_id=None, prepend_text=""):
    """Build the cart summary text (legacy DB version)."""
    cart_items = get_cart_summary(user_id, tenant_id)

    text = prepend_text + "\n"

    if cart_items:
        text += "━━━━━━━━━━━━━━━━━━━━\n"
        text += "🛒 *Keranjang kamu:*\n\n"
        calc = calculate_cart_with_discounts(cart_items)
        for item in calc["items"]:
            text += f"▪️ {item['item_name']} x{item['qty']} — Rp{item['subtotal']:,}\n"
            if item['discount_amount'] > 0:
                text += f"   🏷️ Diskon — -Rp{item['discount_amount']:,}\n"
        text += f"\n💰 *Subtotal: Rp{calc['subtotal']:,}*\n"
        if calc["total_discount"] > 0:
            text += f"🏷️ *Total Diskon: -Rp{calc['total_discount']:,}*\n"
            text += f"💵 *Grand Total: Rp{calc['grand_total']:,}*\n"
        text += "━━━━━━━━━━━━━━━━━━━━"
    else:
        text += "_Keranjang masih kosong_"

    return text


def get_cash_total(cash_data):
    """Calculate total cash from denomination counts."""
    total = 0
    for denom in CASH_DENOMINATIONS:
        total += denom * cash_data.get(str(denom), 0)
    return total


def build_change_breakdown(change_amount):
    """Break down the change amount into bill denominations (greedy, largest first)."""
    if change_amount <= 0:
        return []
    breakdown = []
    remaining = change_amount
    for denom in reversed(CASH_DENOMINATIONS):
        if remaining >= denom:
            count = remaining // denom
            breakdown.append((denom, count))
            remaining -= denom * count
    # Handle Rp1000 coins if any remainder
    if remaining >= 1000:
        breakdown.append((1000, remaining // 1000))
        remaining -= 1000 * (remaining // 1000)
    if remaining >= 500:
        breakdown.append((500, remaining // 500))
        remaining -= 500 * (remaining // 500)
    if remaining >= 100:
        breakdown.append((100, remaining // 100))
        remaining -= 100 * (remaining // 100)
    return breakdown


def build_cash_keyboard(cash_data):
    """Build the inline keyboard for cash denomination selector."""
    keyboard = []
    for denom in CASH_DENOMINATIONS:
        count = cash_data.get(str(denom), 0)
        label = DENOM_LABELS[denom]
        keyboard.append([
            InlineKeyboardButton("➖", callback_data=f"csub_{denom}"),
            InlineKeyboardButton(f" {label} x {count} lbr", callback_data="noop"),
            InlineKeyboardButton("➕", callback_data=f"cadd_{denom}"),
        ])
    keyboard.append([
        InlineKeyboardButton("🔄 Reset", callback_data="cash_reset"),
    ])
    keyboard.append([
        InlineKeyboardButton("✅ Konfirmasi Bayar", callback_data="cash_confirm"),
    ])
    keyboard.append([
        InlineKeyboardButton("🔙 Kembali", callback_data="cash_cancel"),
    ])
    return InlineKeyboardMarkup(keyboard)


def build_cash_text(grand_total, cash_data):
    """Build the text display for cash payment with denominations and change."""
    cash_total = get_cash_total(cash_data)
    change = cash_total - grand_total

    text = "💵 *PEMBAYARAN TUNAI*\n"
    text += "━━━━━━━━━━━━━━━━━━━━\n"
    text += f"🏷️ Total Belanja: *Rp{grand_total:,}*\n"
    text += f"💰 Uang Diterima: *Rp{cash_total:,}*\n"
    text += "━━━━━━━━━━━━━━━━━━━━\n\n"

    if cash_total == 0:
        text += "⬇️ _Pilih nominal uang yang diberikan pembeli:_\n"
    elif change < 0:
        text += f"⚠️ *Kurang: Rp{abs(change):,}*\n"
        text += "_Tambah uang lagi hingga cukup._\n"
    elif change == 0:
        text += "✅ *Uang Pas!* Tidak ada kembalian.\n"
    else:
        text += f"✅ *Kembalian: Rp{change:,}*\n\n"
        breakdown = build_change_breakdown(change)
        if breakdown:
            text += "📋 *Rincian Kembalian:*\n"
            for denom, count in breakdown:
                if denom >= 1000:
                    denom_label = f"Rp{denom:,}"
                else:
                    denom_label = f"Rp{denom}"
                text += f"   💵 {denom_label} × {count} lembar\n"

    text += "\n━━━━━━━━━━━━━━━━━━━━\n"
    text += "_Tekan ➕/➖ untuk atur jumlah lembar uang_"
    return text


def build_categories_keyboard(tenant_id=None, is_customer=False):
    """Build the inline keyboard for categories (uses cache)."""
    categories = get_cached_categories(tenant_id)

    keyboard = []
    # Display 2 categories per row
    row = []
    for cat in categories:
        cb_prefix = "ccat_" if is_customer else "cat_"
        cb_data = f"{cb_prefix}{cat[:20]}"
        row.append(InlineKeyboardButton(cat, callback_data=cb_data))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    if not is_customer:
        keyboard.append([InlineKeyboardButton("✅ Selesai Memilih", callback_data="done_ordering")])
    else:
        keyboard.append([InlineKeyboardButton("🔙 Kembali", callback_data="back_to_main")])
        
    return InlineKeyboardMarkup(keyboard)


def build_products_keyboard(category_prefix, page=1, tenant_id=None, is_customer=False):
    """Build the inline keyboard for products in a category with pagination (uses cache)."""
    category = get_full_category_name(category_prefix, tenant_id)

    per_page = 5
    offset = (page - 1) * per_page
    products, total_products = get_cached_products_by_category(category, tenant_id, offset, per_page)
    total_pages = math.ceil(total_products / per_page)

    product_ids = [p["id"] for p in products]
    promos = get_active_promos_for_products(product_ids)

    keyboard = []

    # Product Rows with badges
    for p in products:
        promo = promos.get(p["id"])
        badge = get_top_seller_badge(p["id"], tenant_id)
        badge_str = f" {badge}" if badge else ""

        if promo:
            if promo["discount_type"] == "percentage":
                label = f"🏷️ Rp{p['price']:,} (-{promo['discount_value']}%) | {p['item_name']}{badge_str}"
            else:
                label = f"🏷️ Rp{p['price']:,} (-Rp{promo['discount_value']:,}) | {p['item_name']}{badge_str}"
        else:
            label = f"Rp{p['price']:,} | {p['item_name']}{badge_str}"

        if is_customer:
            keyboard.append([InlineKeyboardButton(label, callback_data=f"cprod_{p['id']}")])
        else:
            keyboard.append([InlineKeyboardButton(label, callback_data=f"noop")])
            keyboard.append([
                InlineKeyboardButton("➖", callback_data=f"rem_{p['id']}_{category_prefix}_{page}"),
                InlineKeyboardButton("➕ Tambah", callback_data=f"add_{p['id']}_{category_prefix}_{page}")
            ])

    # Pagination Row
    nav_row = []
    cb_page = "cpage_" if is_customer else "page_"
    if page > 1:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"{cb_page}{category_prefix}_{page-1}"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"{cb_page}{category_prefix}_{page+1}"))
    if nav_row:
        keyboard.append(nav_row)

    # Back to Categories Row
    cb_back = "cback_to_cat" if is_customer else "back_to_cat"
    keyboard.append([InlineKeyboardButton("🔙 Kembali ke Kategori", callback_data=cb_back)])

    if not is_customer:
        keyboard.append([InlineKeyboardButton("✅ Selesai Memilih", callback_data="done_ordering")])

    return InlineKeyboardMarkup(keyboard), category


# --- Handler Functions ---


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handler for /start command.

    Flow:
    - If NOT registered: show onboarding + ask for token
    - If registered (kasir): show POS menu
    - If registered (owner): show owner welcome + /panel hint
    """
    tg_user = update.effective_user
    user_id = tg_user.id

    # Keep username/full_name up-to-date for registered users
    sync_user_info(user_id, tg_user.username, tg_user.full_name)

    # Handle deep link (e.g. /start toko_1 or /start chat_2)
    if context.args and len(context.args) > 0:
        token = context.args[0]
        if token.startswith("chat"):
            chat_tid = None
            if "_" in token:
                try:
                    chat_tid = int(token.split("_", 1)[1])
                except ValueError:
                    chat_tid = None
            await start_customer_chat_mode(update, context, tenant_id=chat_tid, edit_message=False)
            return
        if token.startswith("toko_"):
            success, msg = validate_and_activate_token(
                user_id, token, tg_user.username, tg_user.full_name
            )
            if success:
                await update.message.reply_text(msg)
            else:
                await update.message.reply_text(msg)

    try:
        from config import API_BASE_URL
        miniapp_url = f"{API_BASE_URL.rstrip('/')}/miniapp/index.html"
    except Exception:
        miniapp_url = "http://localhost:8001/miniapp/index.html"

    persistent_kb = build_persistent_reply_keyboard(user_id=user_id)

    if not is_registered(user_id):
        # Brand-new / unregistered device: prompt role choice (Pembeli / Kasir Token / Owner)
        text = (
            f"👋 Halo, *{tg_user.first_name}*!\n\n"
            f"Selamat datang di *Toko Kelontong* 🏪\n"
            f"Sebelum melanjutkan, pilih peran Anda terlebih dahulu:\n\n"
            f"• 🛍️ *Saya Pembeli*: Belanja & cek pesanan Anda\n"
            f"• 🧑‍💼 *Saya Kasir*: Aktivasi memakai token dari Owner\n"
            f"• 👑 *Saya Pemilik Toko*: Daftar / aktifkan akses Owner"
        )
        await update.message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=build_onboarding_keyboard()
        )
        return

    if not (auth_is_kasir(user_id) or auth_is_owner(user_id)):
        text = (
            f"👋 Halo, *{tg_user.first_name}*!\n\n"
            f"Silakan belanja lewat etalase toko atau cek barang pembelian dan chat kasir langsung di sini:\n\n"
            f"🔑 _Jika Anda Staf/Kasir baru, kirim token `POS-KASIR-XXXX` dari Owner di chat ini._"
        )
        await update.message.reply_text(
            text,
            parse_mode="Markdown",
            reply_markup=build_customer_menu_keyboard()
        )
        return

    # Registered staff
    from auth import get_store_name
    store_name = get_store_name(user_id) or "Toko Kamu"
    
    # Send persistent reply keyboard so the bottom button appears
    await update.message.reply_text(
        f"👋 Halo, *{tg_user.first_name}*!\n"
        f"🏪 Toko: *{store_name}*\n\n"
        f"Pilih *menu cepat langsung di chat* (omzet, pesanan masuk, stok kritis, chat pelanggan), "
        f"buka *Mini-Web khusus fitur*, atau jalankan *Kasir (POS) Utuh*:",
        parse_mode="Markdown",
        reply_markup=build_main_menu_keyboard(user_id=user_id)
    )


async def handler_mulai_inline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for the '🛒 Mulai Transaksi' inline button — redirects to Mini App popup."""
    query = update.callback_query
    if query:
        await query.answer()

    urls = get_miniapp_urls()
    text = "🛍️ *Etalase Toko Kelontong*\n\nKetuk tombol di bawah untuk membuka etalase belanja Mini App:"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🛍️ Buka Toko (Mini App)", web_app=WebAppInfo(url=urls["store"]))
    ]])
    if query:
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=keyboard)
    else:
        await update.message.reply_text(text, parse_mode="Markdown", reply_markup=keyboard)


async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for inline keyboard button clicks."""
    query = update.callback_query
    user_id = update.effective_user.id
    data = query.data

    # Ensure cart is loaded into memory
    ensure_cart_loaded(user_id, context)

    if data == "noop":
        await query.answer()
        return

    # --- Customer Catalog Handlers ---
    if data == "customer_katalog":
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        reply_markup = build_categories_keyboard(tenant_id=tenant_id, is_customer=True)
        await query.edit_message_text(
            "🛒 *Katalog Produk*\\n\\nPilih kategori produk di bawah ini untuk melihat daftar barang:",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    if data.startswith("ccat_"):
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        category_prefix = data.split("_")[1]
        reply_markup, full_cat_name = build_products_keyboard(category_prefix, page=1, tenant_id=tenant_id, is_customer=True)
        await query.edit_message_text(
            f"🛒 *Kategori: {full_cat_name}*",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    if data.startswith("cpage_"):
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        parts = data.split("_")
        category_prefix = parts[1]
        page = int(parts[2])
        reply_markup, full_cat_name = build_products_keyboard(category_prefix, page=page, tenant_id=tenant_id, is_customer=True)
        await query.edit_message_text(
            f"🛒 *Kategori: {full_cat_name}* (Page {page})",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    if data == "cback_to_cat":
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        reply_markup = build_categories_keyboard(tenant_id=tenant_id, is_customer=True)
        await query.edit_message_text(
            "🛒 *Katalog Produk*\\n\\nPilih kategori produk di bawah ini untuk melihat daftar barang:",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    if data.startswith("cprod_"):
        await query.answer()
        return

    if data == "back_to_main":
        await show_main_menu(update, context)
        return

    # --- End Customer Catalog Handlers ---

    # Handle "done ordering" — go directly to payment options
    if data == "done_ordering":
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        cart_items = memory_cart_to_summary(context, tenant_id)
        if not cart_items:
            await query.edit_message_text("Keranjang kamu masih kosong. Silakan tambah produk dulu.")
            return

        # Sync to DB in background
        sync_memory_cart_to_db(user_id, context)

        calc = calculate_cart_with_discounts(cart_items)
        order_text = "🧾 *Ringkasan Transaksi:*\n\n"
        for item in calc["items"]:
            order_text += f"▪️ {item['item_name']} x{item['qty']} — Rp{item['subtotal']:,}\n"
            if item['discount_amount'] > 0:
                order_text += f"   🏷️ Diskon — -Rp{item['discount_amount']:,}\n"
        order_text += f"\n💰 *Subtotal: Rp{calc['subtotal']:,}*\n"
        if calc["total_discount"] > 0:
            order_text += f"🏷️ *Total Diskon: -Rp{calc['total_discount']:,}*\n"
            order_text += f"💵 *Grand Total: Rp{calc['grand_total']:,}*"
        order_text += "\n\nPilih metode pembayaran:"

        keyboard = [
            [InlineKeyboardButton("💵 Tunai (Cash)", callback_data="pay_cash")],
            [InlineKeyboardButton("📱 QRIS", callback_data="pay_qris")],
            [InlineKeyboardButton("🔙 Kembali ke Katalog", callback_data="back_to_catalog")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(order_text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle "back to categories"
    if data in ("back_to_cat", "back_to_catalog"):
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        text = build_cart_text_from_memory(
            context, "🏪 *Katalog Produk*\n\nSilakan pilih kategori:", tenant_id)
        reply_markup = build_categories_keyboard(tenant_id)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle category click (cat_<category_prefix>)
    if data.startswith("cat_"):
        await query.answer()
        cat_prefix = data[4:]
        tenant_id = get_tenant_id(user_id)
        reply_markup, full_cat_name = build_products_keyboard(
            cat_prefix, page=1, tenant_id=tenant_id)
        text = build_cart_text_from_memory(
            context, f"📦 *Kategori: {full_cat_name}*\n\nPilih produk:", tenant_id)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash payment — show denomination selector
    if data == "pay_cash":
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        cart_items = memory_cart_to_summary(context, tenant_id)
        if not cart_items:
            await query.edit_message_text("Keranjang kamu masih kosong.")
            return

        calc = calculate_cart_with_discounts(cart_items)
        # Initialize cash data in user context
        cash_data = {str(d): 0 for d in CASH_DENOMINATIONS}
        context.user_data["cash_data"] = cash_data
        context.user_data["cash_grand_total"] = calc["grand_total"]

        text = build_cash_text(calc["grand_total"], cash_data)
        reply_markup = build_cash_keyboard(cash_data)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash denomination add (cadd_<denom>) — PURE MEMORY, no DB
    if data.startswith("cadd_"):
        denom = data[5:]
        cash_data = context.user_data.get("cash_data", {})
        cash_data[denom] = cash_data.get(denom, 0) + 1
        context.user_data["cash_data"] = cash_data
        grand_total = context.user_data.get("cash_grand_total", 0)

        # Answer with quick feedback
        await query.answer(f"➕ {DENOM_LABELS.get(int(denom), denom)}")

        text = build_cash_text(grand_total, cash_data)
        reply_markup = build_cash_keyboard(cash_data)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash denomination subtract (csub_<denom>) — PURE MEMORY, no DB
    if data.startswith("csub_"):
        denom = data[5:]
        cash_data = context.user_data.get("cash_data", {})
        if cash_data.get(denom, 0) > 0:
            cash_data[denom] -= 1
            await query.answer(f"➖ {DENOM_LABELS.get(int(denom), denom)}")
        else:
            await query.answer("Sudah 0")
            return
        context.user_data["cash_data"] = cash_data
        grand_total = context.user_data.get("cash_grand_total", 0)

        text = build_cash_text(grand_total, cash_data)
        reply_markup = build_cash_keyboard(cash_data)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash reset
    if data == "cash_reset":
        await query.answer("🔄 Reset")
        cash_data = {str(d): 0 for d in CASH_DENOMINATIONS}
        context.user_data["cash_data"] = cash_data
        grand_total = context.user_data.get("cash_grand_total", 0)

        text = build_cash_text(grand_total, cash_data)
        reply_markup = build_cash_keyboard(cash_data)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash cancel — back to payment method selection
    if data == "cash_cancel":
        await query.answer()
        context.user_data.pop("cash_data", None)
        context.user_data.pop("cash_grand_total", None)

        tenant_id = get_tenant_id(user_id)
        cart_items = memory_cart_to_summary(context, tenant_id)
        if not cart_items:
            await query.edit_message_text("Keranjang kamu masih kosong.")
            return

        calc = calculate_cart_with_discounts(cart_items)
        order_text = "🧾 *Ringkasan Transaksi:*\n\n"
        for item in calc["items"]:
            order_text += f"▪️ {item['item_name']} x{item['qty']} — Rp{item['subtotal']:,}\n"
            if item['discount_amount'] > 0:
                order_text += f"   🏷️ Diskon — -Rp{item['discount_amount']:,}\n"
        order_text += f"\n💰 *Subtotal: Rp{calc['subtotal']:,}*\n"
        if calc["total_discount"] > 0:
            order_text += f"🏷️ *Total Diskon: -Rp{calc['total_discount']:,}*\n"
            order_text += f"💵 *Grand Total: Rp{calc['grand_total']:,}*"
        order_text += "\n\nPilih metode pembayaran:"

        keyboard = [
            [InlineKeyboardButton("💵 Tunai (Cash)", callback_data="pay_cash")],
            [InlineKeyboardButton("📱 QRIS", callback_data="pay_qris")],
            [InlineKeyboardButton("🔙 Kembali ke Katalog", callback_data="back_to_catalog")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(order_text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle cash confirm — process cash transaction
    if data == "cash_confirm":
        cash_data = context.user_data.get("cash_data", {})
        grand_total = context.user_data.get("cash_grand_total", 0)
        cash_total = get_cash_total(cash_data)

        if cash_total < grand_total:
            await query.answer("⚠️ Uang belum cukup! Tambah lagi.", show_alert=True)
            return

        await query.answer("✅ Memproses...")

        # Sync cart to DB first
        sync_memory_cart_to_db(user_id, context)

        tenant_id = get_tenant_id(user_id)
        cart_items = get_cart_summary(user_id, tenant_id)
        if not cart_items:
            await query.edit_message_text("Keranjang kamu masih kosong.")
            return

        now = datetime.datetime.now()
        date_str = now.strftime("%d %B %Y %H:%M:%S")
        calc = calculate_cart_with_discounts(cart_items)
        payment_method = "Tunai (Cash)"
        change = cash_total - grand_total

        db = SessionLocal()
        # Cek ketersediaan stok sebelum transaksi diproses
        missing = find_insufficient_stock(db, {item["product_id"]: item["qty"] for item in calc["items"]})
        if missing:
            db.close()
            err_msg = format_stock_error(missing)
            await query.answer("❌ Stok tidak mencukupi!", show_alert=True)
            await query.edit_message_text(f"⚠️ *Transaksi Gagal!*\n\n{err_msg}\n\nSilakan kurangi jumlah barang di keranjang.")
            return

        new_trx = Transaction(
            user_id=user_id,
            tenant_id=tenant_id,
            payment_method=payment_method,
            total_amount=calc["grand_total"],   # legacy compat
            subtotal=calc["subtotal"],
            total_discount=calc["total_discount"],
            grand_total=calc["grand_total"],
            cash_received=cash_total,
            cash_change=change if change > 0 else 0,
            status="completed",
            created_at=now
        )
        db.add(new_trx)
        db.commit()
        db.refresh(new_trx)
        trx_id = new_trx.id
        trx_no = generate_invoice_no(db, now)

        # Save invoice_no back to the transaction
        new_trx.invoice_no = trx_no

        # Save transaction items (line-item snapshots) and deduct stock via atomic apply_sale_stock
        tenant_id = get_tenant_id(user_id)
        for item in calc["items"]:
            trx_item = TransactionItem(
                transaction_id=new_trx.id,
                product_id=item["product_id"],
                product_name=item["item_name"],
                unit_price=item["price"],
                quantity=item["qty"],
                discount_type=item["discount_type"],
                discount_value=item["discount_value"] or 0,
                discount_amount=item["discount_amount"],
                subtotal=item["final_subtotal"]
            )
            db.add(trx_item)
        db.commit()

        # Deduct stock atomically
        apply_sale_stock(db, new_trx, notes="Sale (Cash)", created_by=user_id)
        db.commit()
        invalidate_product_cache(tenant_id)

        cart_del = db.query(CartItem).filter(CartItem.user_id == user_id)
        if tenant_id is not None:
            cart_del = cart_del.filter(CartItem.tenant_id == tenant_id)
        cart_del.delete(synchronize_session=False)
        db.commit()
        db.close()

        # Clear in-memory cart too
        set_memory_cart(context, {})

        # Build change info for the success message
        change = cash_total - grand_total
        change_text = ""
        if change > 0:
            change_text = f"\n💰 Kembalian: *Rp{change:,}*"
            breakdown = build_change_breakdown(change)
            if breakdown:
                change_text += "\n📋 Rincian:"
                for denom, count in breakdown:
                    change_text += f" Rp{denom:,}×{count}"

        keyboard = [
            [InlineKeyboardButton("📄 Buat Struk", callback_data=f"receipt_{trx_id}")],
            [InlineKeyboardButton("🔙 Menu Utama", callback_data="back_to_catalog")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await query.edit_message_text(
            f"✅ Pembayaran tunai berhasil!\n"
            f"🧾 Invoice: {trx_no}\n"
            f"💵 Dibayar: Rp{cash_total:,}"
            f"{change_text}\n\n"
            f"Klik 'Buat Struk' jika pelanggan meminta struk.",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )

        # Cleanup user data
        context.user_data.pop("cash_data", None)
        context.user_data.pop("cash_grand_total", None)
        return

    # Handle QRIS payment — process immediately
    if data == "pay_qris":
        await query.answer("✅ Memproses...")

        # Sync cart to DB first
        sync_memory_cart_to_db(user_id, context)

        tenant_id = get_tenant_id(user_id)
        cart_items = get_cart_summary(user_id, tenant_id)
        if not cart_items:
            await query.edit_message_text("Keranjang kamu masih kosong.")
            return

        now = datetime.datetime.now()
        date_str = now.strftime("%d %B %Y %H:%M:%S")

        calc = calculate_cart_with_discounts(cart_items)
        payment_method = "QRIS"

        db = SessionLocal()
        missing = find_insufficient_stock(db, {item["product_id"]: item["qty"] for item in calc["items"]})
        if missing:
            db.close()
            err_msg = format_stock_error(missing)
            await query.answer("❌ Stok tidak mencukupi!", show_alert=True)
            await query.edit_message_text(f"⚠️ *Transaksi Gagal!*\n\n{err_msg}\n\nSilakan kurangi jumlah barang di keranjang.")
            return

        # Save transaction with full breakdown
        new_trx = Transaction(
            user_id=user_id,
            tenant_id=tenant_id,
            payment_method=payment_method,
            total_amount=calc["grand_total"],   # legacy compat
            subtotal=calc["subtotal"],
            total_discount=calc["total_discount"],
            grand_total=calc["grand_total"],
            status="completed",
            created_at=now
        )
        db.add(new_trx)
        db.commit()
        db.refresh(new_trx)

        # Generate sequential transaction number (e.g. INV-000001)
        trx_id = new_trx.id
        trx_no = f"INV-{trx_id:06d}"
        new_trx.invoice_no = trx_no

        # Save transaction items (line-item snapshots) and deduct stock
        tenant_id = get_tenant_id(user_id)
        for item in calc["items"]:
            trx_item = TransactionItem(
                transaction_id=new_trx.id,
                product_id=item["product_id"],
                product_name=item["item_name"],
                unit_price=item["price"],
                quantity=item["qty"],
                discount_type=item["discount_type"],
                discount_value=item["discount_value"] or 0,
                discount_amount=item["discount_amount"],
                subtotal=item["final_subtotal"]
            )
            db.add(trx_item)
        db.commit()

        # Deduct stock atomically
        apply_sale_stock(db, new_trx, notes="Sale (QRIS)", created_by=user_id)
        db.commit()
        invalidate_product_cache(tenant_id)

        # Clear cart (DB + memory)
        cart_del = db.query(CartItem).filter(CartItem.user_id == user_id)
        if tenant_id is not None:
            cart_del = cart_del.filter(CartItem.tenant_id == tenant_id)
        cart_del.delete(synchronize_session=False)
        db.commit()
        db.close()
        set_memory_cart(context, {})

        keyboard = [
            [InlineKeyboardButton("📄 Buat Struk", callback_data=f"receipt_{trx_id}")],
            [InlineKeyboardButton("🔙 Menu Utama", callback_data="back_to_catalog")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await query.edit_message_text(
            f"✅ Pembayaran QRIS berhasil diproses.\n"
            f"🧾 Invoice: {trx_no}\n"
            f"💰 Grand Total: Rp{calc['grand_total']:,}\n\n"
            f"Klik 'Buat Struk' jika pelanggan meminta struk.",
            reply_markup=reply_markup,
            parse_mode="Markdown"
        )
        return

    # Handle pagination (page_<category_prefix>_<page>)
    if data.startswith("page_"):
        await query.answer()
        tenant_id = get_tenant_id(user_id)
        parts = data.split("_")
        cat_prefix = parts[1]
        page = int(parts[2])
        reply_markup, full_cat_name = build_products_keyboard(
            cat_prefix, page=page, tenant_id=tenant_id)
        text = build_cart_text_from_memory(
            context, f"📦 *Kategori: {full_cat_name}*\n\nPilih produk:", tenant_id)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle add item (add_<product_id>_<category_prefix>_<page>) — IN-MEMORY, no DB hit!
    if data.startswith("add_"):
        tenant_id = get_tenant_id(user_id)
        parts = data.split("_")
        product_id = int(parts[1])
        cat_prefix = parts[2]
        page = int(parts[3])

        # Validasi stok produk: tolak jika habis atau melebihi sisa stok
        _refresh_cache_if_needed(tenant_id)
        products = _product_cache.get(tenant_id, {})
        prod_data = products.get(product_id, {})
        curr_stock = prod_data.get("stock", 0)
        curr_in_cart = get_memory_cart(context).get(product_id, 0)

        if curr_stock <= 0:
            await query.answer("❌ Stok produk HABIS (0 pcs)!", show_alert=True)
            return

        if curr_in_cart + 1 > curr_stock:
            await query.answer(f"❌ Stok tidak mencukupi! Sisa stok hanya {curr_stock} pcs.", show_alert=True)
            return

        # Update in-memory cart (instant!)
        add_to_memory_cart(context, product_id)

        # Quick feedback via callback answer
        product_name = prod_data.get("item_name", "")
        await query.answer(f"➕ {product_name}")

        reply_markup, full_cat_name = build_products_keyboard(
            cat_prefix, page=page, tenant_id=tenant_id)
        text = build_cart_text_from_memory(
            context, f"📦 *Kategori: {full_cat_name}*\n\nPilih produk:", tenant_id)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle remove item (rem_<product_id>_<category_prefix>_<page>) — IN-MEMORY, no DB hit!
    if data.startswith("rem_"):
        tenant_id = get_tenant_id(user_id)
        parts = data.split("_")
        product_id = int(parts[1])
        cat_prefix = parts[2]
        page = int(parts[3])

        # Update in-memory cart (instant!)
        remove_from_memory_cart(context, product_id)

        _refresh_cache_if_needed(tenant_id)
        products = _product_cache.get(tenant_id, {})
        product_name = products.get(product_id, {}).get("item_name", "")
        await query.answer(f"➖ {product_name}")

        reply_markup, full_cat_name = build_products_keyboard(
            cat_prefix, page=page, tenant_id=tenant_id)
        text = build_cart_text_from_memory(
            context, f"📦 *Kategori: {full_cat_name}*\n\nPilih produk:", tenant_id)
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode="Markdown")
        return

    # Handle receipt generation
    if data.startswith("receipt_"):
        trx_id = int(data.split("_")[1])
        await query.answer("🧾 Membuat struk...")
        
        db = SessionLocal()
        trx = db.query(Transaction).filter(Transaction.id == trx_id).first()
        if not trx:
            await query.edit_message_text("❌ Transaksi tidak ditemukan.")
            db.close()
            return
            
        items = db.query(TransactionItem).filter(TransactionItem.transaction_id == trx_id).all()
        cart_items = [(i.product_id, i.product_name, i.unit_price, i.quantity) for i in items]
        
        calc = calculate_cart_with_discounts(cart_items)
        tenant_id = get_tenant_id(update.effective_user.id)
        recommendations = get_recommendations(calc["purchased_categories"], tenant_id=tenant_id)
        date_str = trx.created_at.strftime("%d %B %Y %H:%M:%S")
        store_schedule = get_upcoming_schedules_receipt(tenant_id=tenant_id)
        store_name = get_store_name(trx.user_id) or "TOKO KELONTONG"
        
        receipt_io = generate_receipt_image(
            trx_no=trx.invoice_no,
            date_str=date_str,
            cart_items=cart_items,
            total=trx.subtotal,
            payment_method=trx.payment_method,
            discount_details=calc["discount_details"],
            total_discount=trx.total_discount,
            grand_total=trx.grand_total,
            recommendations=recommendations,
            telegram_username=context.bot.username or "tokociamis_bot",
            store_schedule=store_schedule,
            store_name=store_name,
            join_link=f"https://t.me/{context.bot.username}?start=toko_{tenant_id}"
        )
        db.close()
        
        await query.edit_message_text("✅ Struk berhasil dikirim.")
        await context.bot.send_photo(
            chat_id=user_id,
            photo=receipt_io,
            caption="🧾 *STRUK TRANSAKSI*\nSilakan klik Share dan cetak via RawBT.",
            parse_mode="Markdown"
        )
        return

    # Fallback — unknown callback
    await query.answer()





async def echo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Catch-all for text messages.
    - Routes token input (POS-OWNER-xxxx / POS-KASIR-xxxx) to auth flow
    - Routes voice correction mode
    - Otherwise: prompt to use menus
    """
    text = (update.message.text or "").strip()
    tg_user = update.effective_user

    # ── New Owner store name registration flow ────────────────────────────
    if context.user_data.get("awaiting_new_store_name"):
        if text.lower() in ("/cancel", "batal"):
            context.user_data.pop("awaiting_new_store_name", None)
            await update.message.reply_text("Pendaftaran toko baru dibatalkan. Kirim /start untuk memilih peran.")
            return
        if not text.upper().startswith("POS-"):
            ok, msg, _ = register_new_store_owner(
                telegram_id=tg_user.id,
                username=tg_user.username,
                full_name=tg_user.full_name,
                store_name=text,
            )
            if ok:
                context.user_data.pop("awaiting_new_store_name", None)
                await update.message.reply_text(msg, parse_mode="Markdown")
                await start(update, context)
            else:
                await update.message.reply_text(msg, parse_mode="Markdown")
            return

    # ── Token activation flow ─────────────────────────────────────────────
    if text.upper().startswith("POS-"):
        await update.message.reply_text("⏳ Memvalidasi token...")
        success, msg = validate_and_activate_token(
            telegram_id=tg_user.id,
            token_str=text,
            username=tg_user.username,
            full_name=tg_user.full_name,
        )
        if success:
            await update.message.reply_text(msg, parse_mode="Markdown")
            # Re-send /start to show the proper menu
            await start(update, context)
        else:
            await update.message.reply_text(msg, parse_mode="Markdown")
        return

    # ── Voice correction mode ─────────────────────────────────────────────
    if context.user_data.get("voice_correction_mode"):
        handled = await handle_voice_text_correction(update, context)
        if handled:
            return

    # ── Customer <-> Cashier Chat Relay ───────────────────────────────────
    if await handle_chat_relay_message(update, context):
        return

    # ── Fallback ──────────────────────────────────────────────────────────
    if not is_registered(tg_user.id):
        await update.message.reply_text(
            "Kamu belum terdaftar. Kirim /start untuk instruksi pendaftaran, "
            "atau langsung paste token kamu di sini."
        )
    else:
        await update.message.reply_text("Silakan gunakan tombol menu di bawah.")


async def handler_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for /help command."""
    text = (
        "📖 *Panduan Penggunaan Bot Toko Kelontong*\n\n"
        "🛒 *Untuk Pelanggan:*\n"
        "▪️ Tekan 🚀 Mulai untuk mulai belanja\n"
        "▪️ Pilih kategori → pilih produk → ✅ Selesai Memilih\n"
        "▪️ Pilih metode bayar (Tunai/QRIS) → terima struk\n"
        "▪️ /riwayat — Lihat riwayat transaksi kamu\n\n"
        "🔧 *Untuk Admin:*\n"
        "▪️ /laporan — Laporan penjualan (harian/mingguan/bulanan)\n"
        "▪️ /void — Void/batalkan transaksi hari ini\n"
        "▪️ /jadwal — Kelola jadwal operasional toko\n"
        "▪️ 🎤 *Voice Note* — Kirim perintah suara untuk:\n"
        "   • Ubah harga produk\n"
        "   • Tambah/hapus produk\n"
        "   • Buat/hapus promosi\n"
        "   • Atur jadwal toko\n"
        "   • Lihat daftar produk/promo\n\n"
        "💡 *Contoh perintah suara:*\n"
        '   _"Ubah harga Indomie Goreng jadi 4000"_\n'
        '   _"Tambah produk Sabun Cair harga 15000 kategori Perawatan Tubuh"_\n'
        '   _"Buat promo diskon 10% untuk Chitato mulai 1 Juli sampai 31 Juli"_\n'
        '   _"Tampilkan semua produk Sembako"_\n\n'
        "▪️ /cancel — Batalkan operasi yang sedang berjalan"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def post_init(application):
    """Register bot commands on startup."""
    commands = [
        BotCommand("start",   "🚀 Mulai / cek status akun"),
        BotCommand("chat",    "💬 Chat dengan kasir toko"),
        BotCommand("help",    "📖 Panduan penggunaan"),
        BotCommand("panel",   "🏤 Panel owner (pemilik toko)"),
        BotCommand("riwayat", "📜 Riwayat transaksi"),
        BotCommand("laporan", "📊 Laporan penjualan (owner)"),
        BotCommand("void",    "❌ Void transaksi (owner)"),
        BotCommand("jadwal",  "🗓️ Kelola jadwal toko (owner)"),
        BotCommand("cancel",  "❌ Batalkan operasi"),
    ]
    await application.bot.set_my_commands(commands)
    
    # Set the bottom-left Menu button to open the Mini App Storefront
    try:
        from config import API_BASE_URL
        miniapp_url = f"{API_BASE_URL.rstrip('/')}/miniapp/index.html?v={int(time.time())}"
        if miniapp_url.startswith("https://"):
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🛍️ Belanja", web_app=WebAppInfo(url=miniapp_url))
            )
            logger.info("Menu button set to Mini App Storefront: %s", miniapp_url)
        else:
            logger.warning("Skipping Mini App menu button — API_BASE_URL is not HTTPS: %s", API_BASE_URL)
    except Exception as e:
        logger.warning("Failed to set menu button (non-fatal): %s", e)
    
    # Pre-load product cache at startup
    _refresh_cache_if_needed(None)


async def handle_web_app_data(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler for data sent back from Telegram Mini App via sendData()."""
    if not update.effective_message or not update.effective_message.web_app_data:
        return
    data_str = update.effective_message.web_app_data.data
    logger.info("Received web_app_data: %s", data_str)
    try:
        data = json.loads(data_str)
    except Exception as e:
        logger.error("Failed to parse web_app_data: %s", e)
        return

    invoice_no = data.get("invoice_no")
    grand_total = data.get("grand_total", 0)
    items = data.get("items", [])
    delivery_label = "🏪 Ambil Mandiri di Toko (Pickup)"
    payment_method = data.get("payment_method", "cod").upper()

    user_id = update.effective_user.id
    store_name = get_store_name(user_id) or "Toko Kelontong"

    lines = []
    for it in items:
        lines.append(f"▪️ {it.get('name', 'Barang')} x{it.get('quantity', 1)} — Rp{it.get('price', 0) * it.get('quantity', 1):,}")
    items_summary = "\n".join(lines) if lines else "- (Data pesanan terlampir)"

    try:
        from config import API_BASE_URL
        miniapp_url = f"{API_BASE_URL.rstrip('/')}/miniapp/index.html"
    except Exception:
        miniapp_url = "http://localhost:8001/miniapp/index.html"

    msg = (
        f"🎉 *PESANAN DITERIMA VIA MINI APP!*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🧾 Invoice: *{invoice_no or 'Diproses'}*\n"
        f"🏪 Toko: *{store_name}*\n"
        f"📦 Pengiriman: *{delivery_label}*\n"
        f"💳 Pembayaran: *{payment_method}*\n\n"
        f"📋 *Rincian Pesanan:*\n{items_summary}\n\n"
        f"💰 *Total Bayar: Rp{grand_total:,}*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Pesanan Anda sedang dipersiapkan oleh toko kami. Terima kasih telah berbelanja! 🛍️"
    )

    keyboard = [
        [InlineKeyboardButton("🛍️ Belanja Lagi (Mini App)", web_app=WebAppInfo(url=miniapp_url))],
    ]
    await update.effective_message.reply_text(
        msg,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def cmd_store_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /katalog, /toko, /belanja — pops up Storefront Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "🛍️ *Etalase Toko Kelontong*\n\nKetuk tombol di bawah untuk membuka etalase belanja:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🛍️ Buka Toko (Katalog Belanja)", web_app=WebAppInfo(url=urls["store"]))
        ]])
    )


async def cmd_stock_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /stock, /stok, /produk — pops up Stock Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📦 *Katalog & Stok Barang*\n\nKetuk tombol di bawah untuk kelola stok produk:\n• 📦 *Buka Stok*: Lihat & edit stok saat ini\n• 📷 *Tambah via Foto*: Input produk dari foto catatan kertas\n• 📊 *Spreadsheet*: Unduh/upload stok via Excel",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 Buka Stok & Produk", web_app=WebAppInfo(url=urls["stok"]))],
            [
                InlineKeyboardButton("📷 Tambah via Foto", web_app=WebAppInfo(url=urls["stok_foto"])),
                InlineKeyboardButton("📊 Spreadsheet Excel", web_app=WebAppInfo(url=urls["stok_excel"]))
            ]
        ])
    )


async def cmd_photo_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /foto, /scan, /ocr — pops up OCR Photo modal."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📷 *Tambah Produk via Foto Catatan (AI OCR)*\n\nFoto catatan kertas harga/produk Anda, sistem akan mengekstrak nama, harga, stok, dan kategori secara otomatis:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📷 Buka Kamera / Upload Catatan", web_app=WebAppInfo(url=urls["stok_foto"]))
        ]])
    )


async def cmd_excel_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /excel, /spreadsheet, /sheet — pops up Spreadsheet modal."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📊 *Kelola Stok via Spreadsheet Excel*\n\nUnduh template kosong, ekspor stok terkini, atau unggah file `.xlsx` / `.csv` Anda:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📊 Buka Menu Spreadsheet Excel", web_app=WebAppInfo(url=urls["stok_excel"]))
        ]])
    )


async def cmd_report_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /laporan — pops up Report Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📊 *Laporan Penjualan Toko*\n\nKetuk tombol di bawah untuk membuka laporan:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📊 Buka Laporan Penjualan", web_app=WebAppInfo(url=urls["laporan"]))
        ]])
    )


async def cmd_riwayat_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /riwayat — pops up Transactions Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "🧾 *Riwayat Transaksi*\n\nKetuk tombol di bawah untuk melihat riwayat:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🧾 Buka Riwayat Transaksi", web_app=WebAppInfo(url=urls["transaksi"]))
        ]])
    )


async def cmd_panel_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /panel — pops up Owner Panel Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "⚙️ *Panel Owner & Manajemen Toko*\n\nKetuk tombol di bawah untuk membuka panel:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⚙️ Buka Panel Owner & Kasir", web_app=WebAppInfo(url=urls["kasir"]))
        ]])
    )


# --- Main Entry Point ---

if __name__ == "__main__":
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .get_updates_read_timeout(40.0)
        .post_init(post_init)
        .concurrent_updates(True)    # ⚡ Process multiple callbacks in parallel!
        .build()
    )

    # Mini App Command Direct Routes (Pop up web app directly)
    app.add_handler(CommandHandler(["toko", "katalog", "belanja"], cmd_store_miniapp))
    app.add_handler(CommandHandler(["stock", "stok", "produk"],   cmd_stock_miniapp))
    app.add_handler(CommandHandler(["foto", "scan", "ocr"],       cmd_photo_miniapp))
    app.add_handler(CommandHandler(["excel", "spreadsheet", "sheet"], cmd_excel_miniapp))
    app.add_handler(CommandHandler(["laporan"],                   cmd_report_miniapp))
    app.add_handler(CommandHandler(["riwayat"],                   cmd_riwayat_miniapp))
    app.add_handler(CommandHandler(["panel"],                     cmd_panel_miniapp))

    # Order matters: more specific first
    for h in get_dev_handlers():                   # /devrole (testing, dev only)
        app.add_handler(h)
    app.add_handler(get_stock_handler())          # /stock menu (stk_menu)
    app.add_handler(get_product_handler())        # /produk menu
    app.add_handler(get_owner_handler())          # /panel
    app.add_handler(get_admin_conv_handler())     # /promo
    app.add_handler(get_admin_schedule_handler()) # /jadwal
    app.add_handler(get_report_conv_handler())    # /laporan
    app.add_handler(get_void_conv_handler())      # /void

    app.add_handler(CommandHandler(["chat", "tanyakasir"], cmd_chat_kasir))
    app.add_handler(CommandHandler(["batalchat", "selesaichat"], handle_chat_relay_message))
    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("help",     handler_help))

    # Main menu inline routes (bridges to the commands)
    app.add_handler(CallbackQueryHandler(handler_mulai_inline, pattern="^main_transaksi$"))
    
    # Global main menu callback
    app.add_handler(CallbackQueryHandler(show_main_menu, pattern="^main_menu$"))

    # Customer <-> Cashier chat relay callbacks
    app.add_handler(CallbackQueryHandler(handle_chat_callback, pattern="^chat_"))
    # Native Telegram inline quick menu & action callbacks
    app.add_handler(CallbackQueryHandler(handle_inline_menu_callback, pattern="^(tg_quick_|tg_order_set_|tg_restock_|tg_toggle_store|tg_store_set_|tg_miniweb_menu|tg_gen_kasir_token|onboard_|cust_quick_)"))
    # Voice confirmation callback handler (must be before generic button_click)
    app.add_handler(CallbackQueryHandler(handle_voice_callback, pattern="^vc_"))
    # Transaction detail callback handler
    app.add_handler(CallbackQueryHandler(handle_trx_detail_callback, pattern="^trx_detail_"))
    app.add_handler(CallbackQueryHandler(button_click))

    # Voice note handler — AI-powered CRUD via voice commands (owner only)
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    # Photo handler for customer <-> cashier chat relay
    app.add_handler(MessageHandler(filters.PHOTO, handle_chat_relay_message))

    # Telegram Mini App web_app_data handler (sendData)
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_web_app_data))

    # Text catch-all: handles token activation + voice correction + fallback
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, echo))

    print("Bot is running...")
    app.run_polling()
