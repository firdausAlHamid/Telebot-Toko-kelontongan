import html

from telegram import (
    InlineKeyboardMarkup, InlineKeyboardButton, Update, WebAppInfo,
    ReplyKeyboardMarkup, KeyboardButton
)
from telegram.error import BadRequest
from telegram.ext import ContextTypes, ConversationHandler
from auth import is_registered, get_store_name, get_tenant_id, is_kasir, is_owner
from database import SessionLocal, Tenant
from store_mode import real_store_id
from store_service import store_snapshot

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
        "stok": f"{base}/miniapp/dashboard.html?tab=stok&data=asli",
        "stok_foto": f"{base}/miniapp/dashboard.html?tab=stok&action=ocr&data=asli",
        "stok_excel": f"{base}/miniapp/dashboard.html?tab=stok&action=excel&data=asli",
        "laporan": f"{base}/miniapp/dashboard.html?tab=ringkasan&data=asli",
        "pesanan": f"{base}/miniapp/dashboard.html?tab=pesanan&data=asli",
        "chat": f"{base}/miniapp/dashboard.html?tab=chat&data=asli",
        "jadwal": f"{base}/miniapp/dashboard.html?tab=ringkasan&sub=siklus&data=asli",
        "transaksi": f"{base}/miniapp/dashboard.html?tab=pesanan&data=asli",
        "kasir": f"{base}/miniapp/dashboard.html?tab=kasir&data=asli",
        "pos": f"{base}/miniapp/dashboard.html",
    }


def resolve_tid(user_id: int) -> int:
    tid = get_tenant_id(user_id)
    if tid:
        return int(tid)
    db = SessionLocal()
    try:
        t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()  # noqa: E712
        return int(real_store_id(t.id)) if t else 2
    finally:
        db.close()


def dashboard_label(owner: bool) -> str:
    """Nama tombol pembuka dashboard. Owner juga mengurus laporan dan kasir dari sana."""
    return "🏪 Kelola Toko" if owner else "💻 Buka Kasir"


def build_persistent_reply_keyboard(user_id: int | None = None):
    """Build persistent keyboard with web_app button at bottom of chat."""
    urls = get_miniapp_urls()
    if user_id and (is_kasir(user_id) or is_owner(user_id)):
        return ReplyKeyboardMarkup(
            [[KeyboardButton(dashboard_label(is_owner(user_id)), web_app=WebAppInfo(url=urls["dashboard"]))]],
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
    """Menu pelanggan: belanja, pesanan, chat, dan info toko."""
    urls = get_miniapp_urls()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍️ Belanja", web_app=WebAppInfo(url=urls["store"]))],
        [InlineKeyboardButton("📦 Pesanan Saya", callback_data="cust_quick_orders")],
        [
            InlineKeyboardButton("💬 Chat Kasir", callback_data="chat_start"),
            InlineKeyboardButton("🏪 Info Toko", callback_data="cust_quick_info"),
        ],
    ])


def _with_count(label: str, n: int) -> str:
    return f"{label} ({n})" if n else label


def build_main_menu_keyboard(user_id: int, snap: dict | None = None):
    """Menu utama sesuai peran. Angka di tombol = yang masih perlu diurus."""
    if not is_kasir(user_id):
        return build_customer_menu_keyboard()
    urls = get_miniapp_urls()
    owner = is_owner(user_id)
    snap = snap or store_snapshot(resolve_tid(user_id))
    store_label = "🔒 Tutup Toko" if snap["status"] == "Buka" else "🔓 Buka Toko"
    if not owner:
        store_label = store_label.replace(" ", " Minta ", 1)
    kb = [
        [InlineKeyboardButton(dashboard_label(owner), web_app=WebAppInfo(url=urls["dashboard"]))],
        [
            InlineKeyboardButton(_with_count("🛍️ Pesanan", snap["orders"]), callback_data="tg_quick_orders"),
            InlineKeyboardButton(_with_count("💬 Chat", snap["chats"]), callback_data="tg_quick_chats"),
        ],
        [
            InlineKeyboardButton(_with_count("⚠️ Stok Kritis", snap["critical"]), callback_data="tg_quick_lowstock"),
            InlineKeyboardButton(store_label, callback_data="tg_toggle_store"),
        ],
    ]
    if owner:
        kb.append([
            InlineKeyboardButton("📈 Laporan", web_app=WebAppInfo(url=urls["laporan"])),
            InlineKeyboardButton("👥 Undang Kasir", callback_data="tg_gen_kasir_token"),
        ])
        kb.append([InlineKeyboardButton("⏰ Laporan Otomatis", callback_data="tg_report_open")])
    return InlineKeyboardMarkup(kb)


def build_main_menu(tg_user) -> tuple[str, InlineKeyboardMarkup]:
    """Teks (HTML) dan tombol menu utama untuk pengguna yang sudah terdaftar."""
    user_id = tg_user.id
    hello = f"👋 Halo, <b>{html.escape(tg_user.first_name or 'Kak')}</b>!"
    store = html.escape(get_store_name(user_id) or "Toko Ciamis")
    if not is_kasir(user_id):
        return (
            f"{hello}\nSelamat datang di <b>{store}</b>.\n\nMau belanja atau cek pesanan?",
            build_customer_menu_keyboard(),
        )
    snap = store_snapshot(resolve_tid(user_id))
    closed = snap["status"] != "Buka"
    status = "🔴 Tutup" if closed else "🟢 Buka"
    if closed and snap["reason"]:
        status += f" · <i>{html.escape(snap['reason'])}</i>"
    revenue = f"{snap['revenue']:,}".replace(",", ".")
    text = (
        f"{hello}\n"
        f"🏪 <b>{store}</b> · {status}\n"
        f"💰 Hari ini <b>Rp{revenue}</b> dari {snap['sales']} transaksi"
    )
    return text, build_main_menu_keyboard(user_id, snap)


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the main menu (used as a callback handler and by ConversationHandlers)."""
    query = update.callback_query
    user_id = update.effective_user.id
    tg_user = update.effective_user

    context.user_data.pop("awaiting_close_reason", None)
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

    text, reply_markup = build_main_menu(tg_user)
    if query:
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=reply_markup)
        except BadRequest as exc:  # menu yang sama ditekan dua kali
            if "not modified" not in str(exc).lower():
                raise
    else:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=reply_markup)

    return ConversationHandler.END
