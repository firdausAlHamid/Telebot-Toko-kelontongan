from telegram import (
    InlineKeyboardMarkup, InlineKeyboardButton, Update, WebAppInfo,
    ReplyKeyboardMarkup, KeyboardButton
)
from telegram.ext import ContextTypes, ConversationHandler
from auth import is_registered, get_store_name, can, is_kasir, is_owner

try:
    from config import API_BASE_URL
except ImportError:
    API_BASE_URL = "http://localhost:8001"


def get_miniapp_urls():
    try:
        import config
        base = config.API_BASE_URL.rstrip('/')
    except Exception:
        base = "http://localhost:8001"
    return {
        "store": f"{base}/miniapp/index.html",
        "store_customer": f"{base}/miniapp/index.html?mode=customer",
        "cust_history": f"{base}/miniapp/pesanan_saya.html",
        "cust_chat": f"{base}/miniapp/index.html?view=chat&focused=1",
        "dashboard": f"{base}/miniapp/dashboard.html",
        "stok": f"{base}/miniapp/dashboard.html?tab=stok",
        "stok_foto": f"{base}/miniapp/dashboard.html?tab=stok&action=ocr",
        "stok_excel": f"{base}/miniapp/dashboard.html?tab=stok&action=excel",
        "laporan": f"{base}/miniapp/dashboard.html?tab=ringkasan",
        "pesanan": f"{base}/miniapp/dashboard.html?tab=pesanan",
        "chat": f"{base}/miniapp/dashboard.html?tab=chat",
        "jadwal": f"{base}/miniapp/dashboard.html?tab=ringkasan&sub=siklus",
        "transaksi": f"{base}/miniapp/dashboard.html?tab=pesanan",
        "kasir": f"{base}/miniapp/dashboard.html?tab=kasir",
        "pos": f"{base}/miniapp/dashboard.html",
    }


def build_persistent_reply_keyboard(user_id: int | None = None):
    """Build persistent keyboard with web_app button at bottom of chat."""
    urls = get_miniapp_urls()
    if user_id and (is_kasir(user_id) or is_owner(user_id)):
        return ReplyKeyboardMarkup(
            [[KeyboardButton("💻 Buka Kasir (POS)", web_app=WebAppInfo(url=urls["dashboard"]))]],
            resize_keyboard=True,
            is_persistent=True
        )
    return ReplyKeyboardMarkup(
        [[KeyboardButton("🛍️ Buka Toko", web_app=WebAppInfo(url=urls["store"]))]],
        resize_keyboard=True,
        is_persistent=True
    )


def build_onboarding_keyboard():
    """Initial role selection keyboard for brand-new / unregistered Telegram users."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍️ Saya Pembeli (Belanja)", callback_data="onboard_customer")],
        [InlineKeyboardButton("🧑‍💼 Saya Kasir (Masukkan Token)", callback_data="onboard_kasir")],
        [InlineKeyboardButton("👑 Saya Pemilik Toko (Daftar Owner)", callback_data="onboard_owner")],
    ])


def build_customer_menu_keyboard():
    """Build hybrid Telegram menu for customers (purchased/unpicked tracker + chat + store Mini App)."""
    urls = get_miniapp_urls()
    kb = [
        [InlineKeyboardButton("🛍️ Buka Toko (Belanja)", web_app=WebAppInfo(url=urls["store"]))],
        [
            InlineKeyboardButton("📦 Barang Belum Diambil", callback_data="cust_quick_orders"),
            InlineKeyboardButton("💬 Chat Kasir", callback_data="chat_start"),
        ],
        [
            InlineKeyboardButton("🏪 Info & Jam Buka", callback_data="cust_quick_info"),
            InlineKeyboardButton("🧾 Daftar Barang Dibeli", web_app=WebAppInfo(url=urls["cust_history"])),
        ],
    ]
    return InlineKeyboardMarkup(kb)


def build_main_menu_keyboard(user_id: int):
    """Build streamlined hybrid menu: full app, essential inline chat actions, and a shortcut picker."""
    urls = get_miniapp_urls()
    if not (is_kasir(user_id) or is_owner(user_id)):
        return build_customer_menu_keyboard()

    kb = [
        [InlineKeyboardButton("💻 Buka Aplikasi Utuh (Kasir POS)", web_app=WebAppInfo(url=urls["dashboard"]))],
        [
            InlineKeyboardButton("📊 Omzet Hari Ini", callback_data="tg_quick_summary"),
            InlineKeyboardButton("🛍️ Pesanan & Ambil", callback_data="tg_quick_orders"),
        ],
        [
            InlineKeyboardButton("⚠️ Stok Kritis (+5)", callback_data="tg_quick_lowstock"),
            InlineKeyboardButton("🏪 Buka / Tutup Toko", callback_data="tg_toggle_store"),
        ],
        [
            InlineKeyboardButton("💬 Chat Pelanggan", callback_data="tg_quick_chats"),
            InlineKeyboardButton("🧩 Buka Menu Tertentu", callback_data="tg_miniweb_menu"),
        ],
    ]
    return InlineKeyboardMarkup(kb)


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the main menu (used as a callback handler and by ConversationHandlers)."""
    query = update.callback_query
    user_id = update.effective_user.id
    tg_user = update.effective_user

    if query:
        await query.answer()

    if not is_registered(user_id):
        onboarding_text = (
            f"👋 Halo, *{tg_user.first_name}*!\n\n"
            f"Selamat datang di *Bot Toko Kelontong* 🏪\n"
            f"Sebelum mulai, pilih peran Anda terlebih dahulu:"
        )
        kb = build_onboarding_keyboard()
        if query:
            await query.edit_message_text(onboarding_text, parse_mode="Markdown", reply_markup=kb)
        else:
            await update.message.reply_text(onboarding_text, parse_mode="Markdown", reply_markup=kb)
        return ConversationHandler.END

    store_name = get_store_name(user_id) or "Toko Kelontong"
    text = (
        f"👋 Halo, *{tg_user.first_name}*!\n"
        f"🏪 Toko: *{store_name}*\n\n"
        f"Pilih *menu cepat langsung di chat* atau buka aplikasinya lewat tombol di bawah ini:"
    )

    if not (is_kasir(user_id) or is_owner(user_id)):
        reply_markup = build_customer_menu_keyboard()
    else:
        reply_markup = build_main_menu_keyboard(user_id=user_id)

    if query:
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    
    return ConversationHandler.END
