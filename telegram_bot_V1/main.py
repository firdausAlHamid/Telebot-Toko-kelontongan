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

from telegram import Update, BotCommand, BotCommandScopeChat, CallbackQuery
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, filters, CallbackQueryHandler
from telegram import InlineKeyboardMarkup, InlineKeyboardButton, MenuButtonWebApp, WebAppInfo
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
import asyncio
import logging
import time
from functools import wraps

from database import SessionLocal, BotUser
from config import BOT_TOKEN
from admin_schedule_handlers import get_admin_schedule_handler
from void_handlers import get_void_conv_handler
from auth import (
    ensure_customer, sync_user_info, is_kasir as auth_is_kasir,
    is_owner as auth_is_owner, validate_and_activate_token,
    register_new_store_owner,
)
from menu_helpers import (
    build_main_menu, show_main_menu, get_miniapp_urls, dashboard_label,
)
from daily_report import daily_report_loop
from dev_handlers import get_dev_handlers
from chat_relay_handlers import (
    cmd_chat_kasir,
    handle_chat_callback,
    handle_chat_relay_message,
    start_customer_chat_mode,
)
from inline_menu_handlers import handle_close_reason_text, handle_inline_menu_callback

logger = logging.getLogger(__name__)


# --- Handler Functions ---


CUSTOMER_COMMANDS = [
    BotCommand("start", "🏠 Menu utama"),
    BotCommand("belanja", "🛍️ Belanja"),
    BotCommand("riwayat", "🧾 Pesanan saya"),
    BotCommand("chat", "💬 Chat dengan kasir"),
    BotCommand("help", "📖 Bantuan"),
]
KASIR_COMMANDS = [
    BotCommand("start", "🏠 Menu utama"),
    BotCommand("stok", "📦 Kelola stok"),
    BotCommand("riwayat", "🧾 Pesanan pelanggan"),
    BotCommand("help", "📖 Bantuan"),
]
OWNER_COMMANDS = [
    BotCommand("start", "🏠 Menu utama"),
    BotCommand("stok", "📦 Kelola stok"),
    BotCommand("riwayat", "🧾 Pesanan pelanggan"),
    BotCommand("laporan", "📈 Laporan penjualan"),
    BotCommand("panel", "👥 Kelola kasir"),
    BotCommand("jadwal", "🗓️ Jadwal libur toko"),
    BotCommand("void", "❌ Batalkan transaksi"),
    BotCommand("help", "📖 Bantuan"),
]


# Muncul di chat yang masih kosong, sebelum pengguna menekan Start (maks. 512 huruf)
BOT_DESCRIPTION = (
    "Belanja di Toko Ciamis langsung dari Telegram 🛒\n\n"
    "🔎 Cek harga dan stok barang\n"
    "📱 Pesan dan bayar pakai QRIS\n"
    "💬 Tanya langsung ke kasir\n\n"
    "📍 Jalan Sukabirus, depan Gate 4 Telkom University\n\n"
    "Tekan Start untuk mulai 👇"
)
# Muncul di profil bot dan saat tautannya dibagikan (maks. 120 huruf)
BOT_SHORT_DESCRIPTION = "Cek stok, pesan, dan bayar belanjaan Toko Ciamis dari Telegram. Ambil di Jalan Sukabirus."


async def sync_bot_profile(bot):
    """Pasang teks perkenalan bot. Hanya dikirim kalau berubah, karena Telegram membatasi perubahannya."""
    try:
        if (await bot.get_my_description()).description != BOT_DESCRIPTION:
            await bot.set_my_description(BOT_DESCRIPTION)
        if (await bot.get_my_short_description()).short_description != BOT_SHORT_DESCRIPTION:
            await bot.set_my_short_description(BOT_SHORT_DESCRIPTION)
    except Exception as e:
        logger.warning("Failed to set bot description (non-fatal): %s", e)


async def refresh_chat_menu_button(bot, chat_id: int, user_id: int):
    """Samakan tombol kiri bawah dan daftar perintah "/" di chat ini dengan peran pengguna.

    Pengaturan global hanya dipasang saat bot menyala, jadi perubahan peran
    (pelanggan jadi kasir, atau sebaliknya) diperbarui di sini.
    """
    staff = auth_is_kasir(user_id)
    commands = OWNER_COMMANDS if auth_is_owner(user_id) else KASIR_COMMANDS if staff else CUSTOMER_COMMANDS
    try:
        await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=chat_id))
    except Exception as e:
        logger.warning("Failed to refresh chat commands (non-fatal): %s", e)
    try:
        from config import API_BASE_URL
        base = API_BASE_URL.rstrip('/')
        if not base.startswith("https://"):
            return
        if auth_is_owner(user_id):
            page, label = "dashboard.html", dashboard_label(True)
        elif staff:
            page, label = "dashboard.html", "💻 Kasir"
        else:
            page, label = "index.html", "🛍️ Belanja"
        await bot.set_chat_menu_button(
            chat_id=chat_id,
            menu_button=MenuButtonWebApp(
                text=label, web_app=WebAppInfo(url=f"{base}/miniapp/{page}?v={int(time.time())}")
            ),
        )
    except Exception as e:
        logger.warning("Failed to refresh chat menu button (non-fatal): %s", e)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handler for /start command.

    Pengguna baru langsung masuk menu belanja. Kasir masuk lewat tautan undangan dari pemilik.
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
        # Tautan pendaftaran toko (POS-OWNER) dan undangan kasir (POS-KASIR). Staf dikecualikan
        # supaya tautan orang lain tidak bisa memindahkan mereka ke toko yang berbeda.
        elif token.upper().startswith(("POS-OWNER-", "POS-KASIR-")):
            if auth_is_kasir(user_id):
                msg = "Akun ini sudah terdaftar sebagai staf toko. Pakai akun Telegram lain untuk toko baru."
            else:
                _, msg = validate_and_activate_token(user_id, token, tg_user.username, tg_user.full_name)
            await update.message.reply_text(msg, parse_mode="Markdown")

    context.user_data.pop("awaiting_close_reason", None)
    await refresh_chat_menu_button(context.bot, update.effective_chat.id, user_id)

    is_new = ensure_customer(user_id, tg_user.username, tg_user.full_name)
    text, reply_markup = build_main_menu(tg_user, is_new=is_new)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=reply_markup)


async def echo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Catch-all for text messages.
    - Routes token input (POS-OWNER-xxxx / POS-KASIR-xxxx) to auth flow
    - Otherwise: prompt to use menus
    """
    text = (update.message.text or "").strip()
    tg_user = update.effective_user

    # ── New Owner store name registration flow ────────────────────────────
    if context.user_data.get("awaiting_new_store_name"):
        if text.lower() in ("/cancel", "batal"):
            context.user_data.pop("awaiting_new_store_name", None)
            await update.message.reply_text("Pendaftaran toko baru dibatalkan. Kirim /start untuk kembali ke menu.")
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

    # ── Alasan tutup toko dari owner ──────────────────────────────────────
    if await handle_close_reason_text(update, context):
        return

    # ── Customer <-> Cashier Chat Relay ───────────────────────────────────
    if await handle_chat_relay_message(update, context):
        return

    # ── Fallback ──────────────────────────────────────────────────────────
    await show_main_menu(update, context)


async def handler_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bantuan sesuai peran."""
    user_id = update.effective_user.id
    if not auth_is_kasir(user_id):
        text = (
            "📖 <b>Cara belanja</b>\n\n"
            "1. Ketuk <b>Belanja</b>, lalu pilih barang.\n"
            "2. Bayar dengan QRIS.\n"
            "3. Tunjukkan <b>kode ambil</b> ke kasir di toko.\n\n"
            "Kode ambil dan pesanan yang belum dibayar ada di <b>Pesanan Saya</b>. "
            "Ada pertanyaan? Pilih <b>Chat Kasir</b>."
        )
    else:
        text = "📖 <b>Bantuan</b>\n\n" + (
            "🏪 <b>Kelola Toko</b>: transaksi, stok, laporan, dan kasir\n"
            if auth_is_owner(user_id) else "💻 <b>Buka Kasir</b>: transaksi di toko\n"
        ) + (
            "🛍️ <b>Pesanan</b>: cocokkan kode, lalu tandai sudah diambil\n"
            "💬 <b>Chat</b>: balas pelanggan dari sini\n"
            "⚠️ <b>Stok Kritis</b>: barang yang hampir habis\n"
        )
        if auth_is_owner(user_id):
            text += (
                "📥 <b>Unduh Excel</b>: laporan penjualan, daftar belanja, atau stok\n"
                "⏰ <b>Laporan Otomatis</b>: rekap penjualan tiap hari\n"
                "🔒 <b>Tutup Toko</b>: pelanggan tidak bisa belanja, alasan wajib diisi\n"
                "👥 <b>Undang Kasir</b>: buat tautan untuk kasir baru\n\n"
                "/jadwal untuk libur di tanggal tertentu\n"
                "/void untuk membatalkan transaksi"
            )
        else:
            text += "🔒 <b>Minta Tutup Toko</b>: dikirim ke pemilik untuk disetujui"
    rows = [[InlineKeyboardButton("🏠 Menu Utama", callback_data="main_menu")]]
    if not auth_is_kasir(user_id):
        rows.append([InlineKeyboardButton("🔑 Saya kasir atau pemilik toko", callback_data="onboard_staff")])
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def handler_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/cancel di luar percakapan khusus: batalkan isian yang sedang ditunggu bot."""
    pending = [context.user_data.pop(k, None) for k in ("awaiting_new_store_name", "awaiting_close_reason")]
    await update.message.reply_text(
        "Dibatalkan. Kirim /start untuk kembali ke menu." if any(pending) else "Tidak ada yang perlu dibatalkan."
    )


async def post_init(application):
    """Register bot commands on startup."""
    await application.bot.set_my_commands(CUSTOMER_COMMANDS)
    await sync_bot_profile(application.bot)

    # Staf yang sudah terdaftar langsung mendapat perintah sesuai perannya
    db = SessionLocal()
    try:
        staff_ids = [
            int(tid) for (tid,) in db.query(BotUser.telegram_id).filter(
                BotUser.role.in_(["owner", "kasir"]), BotUser.is_active.is_(True), BotUser.telegram_id > 0,
            )
        ]
    finally:
        db.close()
    for staff_id in staff_ids:
        await refresh_chat_menu_button(application.bot, staff_id, staff_id)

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
    
    # Laporan harian otomatis ke owner (referensi disimpan agar task tidak dibuang)
    application.bot_data["daily_report_task"] = asyncio.create_task(daily_report_loop(application.bot))


async def post_stop(application):
    """Hentikan pengecekan laporan harian saat bot dimatikan."""
    task = application.bot_data.pop("daily_report_task", None)
    if task:
        task.cancel()


def _staff_only(owner_only: bool = False):
    """Perintah staf: pelanggan diarahkan kembali ke menu utamanya."""
    def deco(func):
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            allowed = auth_is_owner if owner_only else auth_is_kasir
            if not allowed(update.effective_user.id):
                return await show_main_menu(update, context)
            return await func(update, context)
        return wrapper
    return deco


async def cmd_store_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /katalog, /toko, /belanja — pops up Storefront Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "🛍️ *Belanja di Toko Ciamis*\n\nKetuk tombol di bawah untuk memilih barang.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🛍️ Belanja", web_app=WebAppInfo(url=urls["store"]))
        ]])
    )


@_staff_only()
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


@_staff_only()
async def cmd_photo_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /foto, /scan, /ocr — pops up OCR Photo modal."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📷 *Tambah Produk via Foto Catatan (AI OCR)*\n\nFoto catatan barangmu. Nama, harga, stok, dan kategorinya terisi otomatis.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📷 Buka Kamera / Upload Catatan", web_app=WebAppInfo(url=urls["stok_foto"]))
        ]])
    )


@_staff_only()
async def cmd_excel_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /excel, /spreadsheet, /sheet — pops up Spreadsheet modal."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📊 *Kelola Stok via Spreadsheet Excel*\n\nUnduh template kosong, ekspor stok terkini, atau unggah file `.xlsx` / `.csv`.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📊 Buka Menu Spreadsheet Excel", web_app=WebAppInfo(url=urls["stok_excel"]))
        ]])
    )


@_staff_only(owner_only=True)
async def cmd_report_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /laporan — pops up Report Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "📊 *Laporan Penjualan Toko*\n\nBuka laporannya, atau terima file Excel di chat ini.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📈 Buka Laporan", web_app=WebAppInfo(url=urls["laporan"]))],
            [InlineKeyboardButton("📥 Unduh Excel", callback_data="tg_report_xl")],
        ])
    )


async def cmd_riwayat_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/riwayat — pelanggan: pesanan miliknya; staf: daftar pesanan toko."""
    urls = get_miniapp_urls()
    if auth_is_kasir(update.effective_user.id):
        text, label, url = "🧾 <b>Pesanan pelanggan</b>", "📋 Buka Pesanan", urls["pesanan"]
    else:
        text, label, url = "🧾 <b>Pesanan Saya</b>", "🧾 Lihat Pesanan", urls["cust_history"]
    await update.message.reply_text(
        text, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(label, web_app=WebAppInfo(url=url))]]),
    )


@_staff_only(owner_only=True)
async def cmd_panel_miniapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command handler for /panel — pops up Owner Panel Mini App."""
    urls = get_miniapp_urls()
    await update.message.reply_text(
        "👥 *Kelola Kasir*\n\nUndang kasir dan atur akunnya.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("👥 Buka Kelola Kasir", web_app=WebAppInfo(url=urls["kasir"]))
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
        .post_stop(post_stop)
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
    app.add_handler(get_admin_schedule_handler()) # /jadwal
    app.add_handler(get_void_conv_handler())      # /void

    app.add_handler(CommandHandler(["chat", "tanyakasir"], cmd_chat_kasir))
    app.add_handler(CommandHandler(["batalchat", "selesaichat"], handle_chat_relay_message))
    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("help",     handler_help))
    app.add_handler(CommandHandler("cancel",   handler_cancel))

    # Global main menu callback
    app.add_handler(CallbackQueryHandler(show_main_menu, pattern="^main_menu$"))

    # Customer <-> Cashier chat relay callbacks
    app.add_handler(CallbackQueryHandler(handle_chat_callback, pattern="^chat_"))
    # Native Telegram inline quick menu & action callbacks
    app.add_handler(CallbackQueryHandler(handle_inline_menu_callback, pattern="^(tg_quick_|tg_order_set_|tg_restock_|tg_toggle_store|tg_store_|tg_report_|tg_miniweb_menu|tg_gen_kasir_token|onboard_|cust_quick_)"))
    # Tombol dari pesan lama yang fiturnya sudah tidak ada: kembali ke menu utama
    app.add_handler(CallbackQueryHandler(show_main_menu))

    # Photo handler for customer <-> cashier chat relay
    app.add_handler(MessageHandler(filters.PHOTO, handle_chat_relay_message))

    # Text catch-all: handles token activation + chat relay + fallback
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, echo))

    print("Bot is running...")
    app.run_polling()
