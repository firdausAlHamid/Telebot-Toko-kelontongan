"""
inline_menu_handlers.py — Native Telegram Inline Actions for Quick Store & Customer Flows
========================================================================================
Provides fast in-chat inline dashboards (summary, incoming customer orders, critical stock
restock, unread customer chats, and customer order/store info) alongside focused Mini Apps.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime

from sqlalchemy import desc
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.ext import ContextTypes

from auth import (
    claim_initial_owner,
    compute_pickup_code,
    generate_kasir_token,
    get_tenant_id,
    has_real_owner,
    is_kasir,
    is_owner,
    register_customer,
)
from database import (
    BotUser,
    ChatRelayMessage,
    Product,
    SessionLocal,
    StockMovement,
    StoreSchedule,
    Tenant,
    Transaction,
    TransactionItem,
)
from menu_helpers import (
    build_customer_menu_keyboard,
    build_main_menu_keyboard,
    build_onboarding_keyboard,
    get_miniapp_urls,
)
from transaction_service import apply_sale_stock, sync_product_details

logger = logging.getLogger(__name__)


def _resolve_tid(user_id: int) -> int:
    tid = get_tenant_id(user_id)
    if tid:
        return int(tid)
    db = SessionLocal()
    try:
        t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()  # noqa: E712
        return int(t.id) if t else 2
    finally:
        db.close()


def _store_name(db, tid: int) -> str:
    t = db.query(Tenant).filter(Tenant.id == tid).first()
    return t.store_name if t and t.store_name else "Toko Ciamis"


def _customer_order_filter():
    return (
        Transaction.payment_method.ilike("%ambil mandiri%")
        | Transaction.payment_method.ilike("%delivery%")
        | Transaction.payment_method.ilike("%online%")
    )


def _webapp_btn(label: str, url: str, fallback_cb: str | None = None) -> InlineKeyboardButton | None:
    if str(url or "").startswith("https://"):
        return InlineKeyboardButton(label, web_app=WebAppInfo(url=url))
    if fallback_cb:
        return InlineKeyboardButton(label, callback_data=fallback_cb)
    return None


async def _show_tg_quick_summary(query, user_id: int):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    tid = _resolve_tid(user_id)
    urls = get_miniapp_urls()
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        today_trxs = (
            db.query(Transaction)
            .filter(
                Transaction.tenant_id == tid,
                Transaction.created_at >= today_start,
                Transaction.status.notin_(["void", "voided", "cancelled"]),
            )
            .all()
        )
        today_rev = sum(int(t.grand_total or t.subtotal or 0) for t in today_trxs)
        today_count = len(today_trxs)

        pending_orders = (
            db.query(Transaction)
            .filter(
                Transaction.tenant_id == tid,
                _customer_order_filter(),
                Transaction.status.in_(["pending", "diproses", "siap_diambil"]),
            )
            .count()
        )

        prods = db.query(Product).filter(Product.tenant_id == tid).all()
        low_stock_count = sum(
            1 for p in prods if int(p.stock or 0) <= max(int(p.min_stock or 0), 5)
        )
        out_stock_count = sum(1 for p in prods if int(p.stock or 0) <= 0)

        unread_chats = (
            db.query(ChatRelayMessage.customer_telegram_id)
            .filter(
                ChatRelayMessage.tenant_id == tid,
                ChatRelayMessage.sender_role == "customer",
                ChatRelayMessage.is_read == False,  # noqa: E712
            )
            .distinct()
            .count()
        )
    finally:
        db.close()

    text = (
        f"📊 <b>Ringkasan Toko — {html.escape(sname)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 Omzet Hari Ini: <b>Rp{today_rev:,}</b> ({today_count} transaksi)\n"
        f"🛍️ Pesanan Pelanggan Aktif: <b>{pending_orders}</b>\n"
        f"⚠️ Stok Kritis / Habis: <b>{low_stock_count}</b> barang ({out_stock_count} habis)\n"
        f"💬 Chat Pelanggan Belum Dibaca: <b>{unread_chats}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Pilih tindakan cepat di bawah atau buka Mini App khusus.</i>"
    )

    kb_rows = [
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="tg_quick_summary"),
            InlineKeyboardButton("🛍️ Pesanan Masuk", callback_data="tg_quick_orders"),
        ],
        [
            InlineKeyboardButton("⚠️ Cek Stok Kritis", callback_data="tg_quick_lowstock"),
            InlineKeyboardButton("💬 Chat Pelanggan", callback_data="tg_quick_chats"),
        ],
    ]
    nav_row = []
    lap_btn = _webapp_btn("📈 Laporan", urls["laporan"])
    full_btn = _webapp_btn("💻 Aplikasi Utuh", urls["dashboard"])
    if lap_btn:
        nav_row.append(lap_btn)
    if full_btn:
        nav_row.append(full_btn)
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")])

    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def _show_tg_quick_orders(query, user_id: int):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    tid = _resolve_tid(user_id)
    urls = get_miniapp_urls()
    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        orders = (
            db.query(Transaction)
            .filter(
                Transaction.tenant_id == tid,
                _customer_order_filter(),
                Transaction.status.in_(["pending", "diproses", "siap_diambil"]),
            )
            .order_by(desc(Transaction.created_at))
            .limit(5)
            .all()
        )
        order_cards = []
        kb_rows = []
        for o in orders:
            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            item_str = ", ".join(f"{it.product_name} x{it.quantity}" for it in items[:3])
            if len(items) > 3:
                item_str += f" (+{len(items) - 3} lainnya)"
            inv = o.invoice_no or f"INV-{o.id:06d}"
            p_code = compute_pickup_code(inv, o.tenant_id)
            st = (o.status or "diproses").lower()
            st_lbl = {
                "pending": "Belum Diambil",
                "diproses": "Belum Diambil",
                "siap_diambil": "Belum Diambil",
            }.get(st, st)
            order_cards.append(
                f"• <b>{html.escape(inv)}</b> [{html.escape(st_lbl)}] — <b>Rp{int(o.grand_total or 0):,}</b>\n"
                f"  🔐 Kode Bukti: <code>{p_code}</code>\n"
                f"  <i>{html.escape(item_str or '-')}</i>"
            )

            act_row = []
            if st in ("pending", "diproses", "siap_diambil"):
                act_row.append(InlineKeyboardButton(f"🤝 Konfirmasi Diambil ({inv[-4:]})", callback_data=f"tg_order_set_{o.id}_completed"))
            if o.user_id and int(o.user_id) > 0:
                act_row.append(InlineKeyboardButton("💬 Chat", callback_data=f"chat_reply_{int(o.user_id)}_{tid}"))
            if act_row:
                kb_rows.append(act_row)
    finally:
        db.close()

    if order_cards:
        text = (
            f"🛍️ <b>Pesanan Pelanggan Aktif — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n\n".join(order_cards)
        )
    else:
        text = (
            f"🛍️ <b>Pesanan Pelanggan Aktif — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Tidak ada pesanan pelanggan yang menunggu disiapkan saat ini."
        )

    kb_rows.append([InlineKeyboardButton("🔄 Refresh Pesanan", callback_data="tg_quick_orders")])
    web_row = []
    p_btn = _webapp_btn("📋 Buka Daftar Pesanan", urls["pesanan"])
    full_btn = _webapp_btn("💻 Aplikasi Utuh", urls["dashboard"])
    if p_btn:
        web_row.append(p_btn)
    if full_btn:
        web_row.append(full_btn)
    if web_row:
        kb_rows.append(web_row)
    kb_rows.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")])

    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def _show_tg_quick_lowstock(query, user_id: int):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    tid = _resolve_tid(user_id)
    urls = get_miniapp_urls()
    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        prods = db.query(Product).filter(Product.tenant_id == tid).order_by(Product.stock.asc(), Product.item_name.asc()).all()
        critical = [p for p in prods if int(p.stock or 0) <= max(int(p.min_stock or 0), 5)]
    finally:
        db.close()

    kb_rows = []
    if critical:
        lines = []
        for p in critical[:6]:
            st = int(p.stock or 0)
            tag = "HABIS (0)" if st <= 0 else f"Sisa {st}"
            lines.append(f"• <b>{html.escape(p.item_name or '-')}</b> — {tag}")
            short_name = (p.item_name or "Produk")[:18]
            kb_rows.append([
                InlineKeyboardButton(f"➕ Tambah +5 ({short_name})", callback_data=f"tg_restock_{p.id}_5")
            ])
        extra = f"\n<i>(+{len(critical) - 6} barang kritis lainnya di Kelola Stok)</i>" if len(critical) > 6 else ""
        text = (
            f"⚠️ <b>Stok Kritis & Habis — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(lines)
            + extra
        )
    else:
        text = (
            f"✅ <b>Stok Aman — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Semua produk berada di atas batas aman (>5 pcs)."
        )

    kb_rows.append([InlineKeyboardButton("🔄 Cek Ulang", callback_data="tg_quick_lowstock")])
    web_row = []
    s_btn = _webapp_btn("📦 Buka Kelola Stok", urls["stok"])
    full_btn = _webapp_btn("💻 Aplikasi Utuh", urls["dashboard"])
    if s_btn:
        web_row.append(s_btn)
    if full_btn:
        web_row.append(full_btn)
    if web_row:
        kb_rows.append(web_row)
    kb_rows.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")])

    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def _show_tg_quick_chats(query, user_id: int):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    tid = _resolve_tid(user_id)
    urls = get_miniapp_urls()
    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        msgs = (
            db.query(ChatRelayMessage)
            .filter(ChatRelayMessage.tenant_id == tid)
            .order_by(desc(ChatRelayMessage.id))
            .limit(80)
            .all()
        )
        threads: dict[int, dict] = {}
        for m in msgs:
            cid = int(m.customer_telegram_id)
            if cid not in threads:
                threads[cid] = {
                    "customer_id": cid,
                    "name": m.customer_name or (f"@{m.customer_username}" if m.customer_username else f"Pelanggan #{cid}"),
                    "last_text": m.message_text or "",
                    "unread": 0,
                }
            if not threads[cid]["name"].strip() and m.customer_name:
                threads[cid]["name"] = m.customer_name
            if m.sender_role == "customer" and not m.is_read:
                threads[cid]["unread"] += 1
        thread_list = list(threads.values())[:5]
    finally:
        db.close()

    kb_rows = []
    if thread_list:
        lines = []
        for t in thread_list:
            badge = f" 🔴({t['unread']} baru)" if t["unread"] > 0 else ""
            lines.append(
                f"• <b>{html.escape(t['name'])}</b>{badge}\n"
                f"  <i>{html.escape((t['last_text'] or '-')[:60])}</i>"
            )
            kb_rows.append([
                InlineKeyboardButton(f"💬 Balas {t['name'][:18]}", callback_data=f"chat_reply_{t['customer_id']}_{tid}")
            ])
        text = (
            f"💬 <b>Chat Pelanggan Terbaru — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            + "\n\n".join(lines)
        )
    else:
        text = (
            f"💬 <b>Chat Pelanggan — {html.escape(sname)}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Belum ada pesan dari pelanggan."
        )

    web_row = []
    c_btn = _webapp_btn("💬 Buka Inbox Chat", urls["chat"])
    full_btn = _webapp_btn("💻 Aplikasi Utuh", urls["dashboard"])
    if c_btn:
        web_row.append(c_btn)
    if full_btn:
        web_row.append(full_btn)
    if web_row:
        kb_rows.append(web_row)
    kb_rows.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")])

    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def _show_cust_quick_info(query, user_id: int):
    tid = _resolve_tid(user_id)
    urls = get_miniapp_urls()
    today = datetime.now().date()

    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        sched = (
            db.query(StoreSchedule)
            .filter(
                StoreSchedule.tenant_id == tid,
                StoreSchedule.is_active == True,  # noqa: E712
                StoreSchedule.start_date <= today,
                StoreSchedule.end_date >= today,
            )
            .order_by(desc(StoreSchedule.id))
            .first()
        )
    finally:
        db.close()

    status_str = sched.status if sched and sched.status else "Buka"
    hours_str = sched.operating_hours if sched and sched.operating_hours else "08:00 - 21:00 WIB"
    reason_str = f"\n📝 Keterangan: <i>{html.escape(sched.reason)}</i>" if sched and sched.reason else ""

    text = (
        f"🏪 <b>Informasi Toko — {html.escape(sname)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 Status Saat Ini: <b>{html.escape(status_str)}</b>\n"
        f"🕒 Jam Operasional: <b>{html.escape(hours_str)}</b>"
        f"{reason_str}\n\n"
        f"📦 Pengambilan: <b>Ambil Mandiri di Toko (Pickup)</b>\n"
        f"💳 Pembayaran: <b>QRIS</b>"
    )
    kb_rows = []
    s_btn = _webapp_btn("🛍️ Buka Toko", urls["store"])
    if s_btn:
        kb_rows.append([s_btn])
    kb_rows.append([
        InlineKeyboardButton("💬 Chat Kasir", callback_data="chat_start"),
        InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu"),
    ])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def _show_tg_miniweb_menu(query, user_id: int):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    urls = get_miniapp_urls()
    kb_rows = []
    pairs = [
        ("📋 Pesanan Saja", urls["pesanan"], "📦 Stok Saja", urls["stok"]),
        ("📷 Foto Catatan", urls["stok_foto"], "📊 Excel Stok", urls["stok_excel"]),
        ("📈 Laporan Saja", urls["laporan"], "📅 Jadwal Toko", urls["jadwal"]),
        ("💬 Chat Saja", urls["chat"], "💻 Aplikasi Utuh", urls["dashboard"]),
    ]
    for l1, u1, l2, u2 in pairs:
        row = []
        b1 = _webapp_btn(l1, u1)
        b2 = _webapp_btn(l2, u2)
        if b1:
            row.append(b1)
        if b2:
            row.append(b2)
        if row:
            kb_rows.append(row)
    if is_owner(user_id):
        kb_rows.append([InlineKeyboardButton("🔑 Buat Token Kasir", callback_data="tg_gen_kasir_token")])
    kb_rows.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")])

    await query.edit_message_text(
        "🧩 <b>Mini-Web Khusus Fitur (Loading Cepat)</b>\n"
        "Setiap tombol hanya membuka satu fitur khusus agar ringan dan cepat dibuka:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )


async def _show_tg_toggle_store(query, user_id: int, new_status: str | None = None):
    if not (is_kasir(user_id) or is_owner(user_id)):
        await query.edit_message_text("⛔ Menu ini khusus untuk Kasir atau Owner toko.")
        return

    tid = _resolve_tid(user_id)
    today = datetime.now().date()
    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        sched = (
            db.query(StoreSchedule)
            .filter(
                StoreSchedule.tenant_id == tid,
                StoreSchedule.is_active == True,  # noqa: E712
                StoreSchedule.start_date <= today,
                StoreSchedule.end_date >= today,
            )
            .order_by(desc(StoreSchedule.id))
            .first()
        )
        if new_status in ("Buka", "Tutup"):
            if sched:
                sched.status = new_status
                sched.reason = "Diubah cepat via Bot Telegram"
            else:
                db.add(StoreSchedule(
                    tenant_id=tid,
                    start_date=today,
                    end_date=today,
                    status=new_status,
                    operating_hours="08:00 - 21:00",
                    reason="Diubah cepat via Bot Telegram",
                    is_active=True,
                ))
            db.commit()
            cur_status = new_status
        else:
            cur_status = sched.status if sched and sched.status else "Buka"
    finally:
        db.close()

    dot = "🟢" if cur_status == "Buka" else "🔴"
    text = (
        f"🏪 <b>Status Operasional — {html.escape(sname)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Status saat ini: {dot} <b>{html.escape(cur_status)}</b>\n\n"
        f"Ketuk tombol di bawah untuk langsung mengubah status buka/tutup toko bagi pelanggan:"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟢 Set Toko BUKA", callback_data="tg_store_set_Buka"),
            InlineKeyboardButton("🔴 Set Toko TUTUP", callback_data="tg_store_set_Tutup"),
        ],
        [InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")],
    ])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)


async def _show_cust_quick_orders(query, user_id: int):
    urls = get_miniapp_urls()
    db = SessionLocal()
    try:
        orders = (
            db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                _customer_order_filter(),
            )
            .order_by(desc(Transaction.created_at))
            .limit(10)
            .all()
        )
        belum_lines = []
        sudah_lines = []
        for o in orders:
            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            item_str = ", ".join(f"{it.product_name} x{it.quantity}" for it in items) or "-"
            inv = o.invoice_no or f"INV-{o.id:06d}"
            p_code = compute_pickup_code(inv, o.tenant_id)
            st = (o.status or "diproses").lower()
            st_lbl = {
                "pending": "Belum Diambil",
                "diproses": "Belum Diambil",
                "siap_diambil": "Belum Diambil",
                "completed": "Sudah Diambil",
                "cancelled": "Dibatalkan",
            }.get(st, st)
            code_line = f" | 🔐 Kode: <code>{p_code}</code>" if st != "completed" else ""
            block = f"• <b>{html.escape(item_str)}</b>\n  {html.escape(inv)} — <i>{html.escape(st_lbl)}</i>{code_line} (Rp{int(o.grand_total or 0):,})"
            if st == "completed":
                sudah_lines.append(block)
            elif st not in ("cancelled", "void", "voided"):
                belum_lines.append(block)
    finally:
        db.close()

    sections = []
    if belum_lines:
        sections.append("⏳ <b>BELUM DIAMBIL KE TOKO:</b>\n" + "\n".join(belum_lines[:5]))
    if sudah_lines:
        sections.append("✅ <b>SUDAH DIAMBIL:</b>\n" + "\n".join(sudah_lines[:3]))

    if sections:
        text = "📦 <b>Daftar Barang yang Anda Beli</b>\n━━━━━━━━━━━━━━━━━━━━\n" + "\n\n".join(sections)
    else:
        text = "📦 <b>Daftar Barang yang Anda Beli</b>\n━━━━━━━━━━━━━━━━━━━━\nAnda belum memiliki pesanan online."

    kb_rows = []
    hist_btn = _webapp_btn("🧾 Lihat Semua (Mini-Web)", urls["cust_history"])
    store_btn = _webapp_btn("🛍️ Belanja", urls["store"])
    if hist_btn or store_btn:
        kb_rows.append([b for b in (hist_btn, store_btn) if b])
    kb_rows.append([
        InlineKeyboardButton("💬 Chat Kasir", callback_data="chat_start"),
        InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu"),
    ])
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb_rows))


async def handle_inline_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route native Telegram inline menu callbacks."""
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    user_id = update.effective_user.id

    if data == "tg_quick_summary":
        await query.answer()
        await _show_tg_quick_summary(query, user_id)
        return

    if data == "tg_quick_orders":
        await query.answer()
        await _show_tg_quick_orders(query, user_id)
        return

    if data == "tg_quick_lowstock":
        await query.answer()
        await _show_tg_quick_lowstock(query, user_id)
        return

    if data == "tg_quick_chats":
        await query.answer()
        await _show_tg_quick_chats(query, user_id)
        return

    if data == "tg_miniweb_menu":
        await query.answer()
        await _show_tg_miniweb_menu(query, user_id)
        return

    if data == "tg_gen_kasir_token":
        if not is_owner(user_id):
            await query.answer("Hanya Pemilik Toko (Owner) yang dapat membuat token kasir.", show_alert=True)
            return
        await query.answer()
        ok, msg = generate_kasir_token(user_id)
        await query.edit_message_text(
            msg,
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Buat Token Lain", callback_data="tg_gen_kasir_token")],
                [InlineKeyboardButton("⬅️ Menu Utama", callback_data="main_menu")],
            ]),
        )
        return

    if data == "onboard_menu":
        await query.answer()
        context.user_data.pop("awaiting_new_store_name", None)
        await query.edit_message_text(
            f"👋 Halo, *{html.escape(update.effective_user.first_name or 'Pengguna')}*!\n\n"
            f"Pilih peran Anda terlebih dahulu:",
            parse_mode="Markdown",
            reply_markup=build_onboarding_keyboard(),
        )
        return

    if data == "onboard_customer":
        await query.answer()
        context.user_data.pop("awaiting_new_store_name", None)
        tg_u = update.effective_user
        register_customer(user_id, tg_u.username, tg_u.full_name)
        await query.edit_message_text(
            f"🛍️ *Masuk sebagai Pembeli*\n\nSilakan belanja atau cek barang pembelian Anda di menu berikut:",
            parse_mode="Markdown",
            reply_markup=build_customer_menu_keyboard(),
        )
        return

    if data == "onboard_kasir":
        await query.answer()
        context.user_data.pop("awaiting_new_store_name", None)
        await query.edit_message_text(
            "🔑 *Aktivasi Akses Kasir / Staf*\n\n"
            "Minta kode token (`POS-KASIR-XXXX` atau `POS-OWNER-XXXX`) dari Pemilik Toko (Owner), "
            "lalu kirim/paste kode token tersebut langsung di chat ini.\n\n"
            "⚠️ _Sebelum token valid dimasukkan, Anda tidak dapat membuka menu Kasir._",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali Pilih Peran", callback_data="onboard_menu")]]),
        )
        return

    if data == "onboard_owner":
        await query.answer()
        context.user_data.pop("awaiting_new_store_name", None)
        rows = []
        if not has_real_owner():
            rows.append([InlineKeyboardButton("👑 Aktifkan sebagai Owner Toko Ini", callback_data="onboard_claim_owner")])
        rows.append([InlineKeyboardButton("🏪 Buat Toko Baru (Daftar Owner Baru)", callback_data="onboard_new_store")])
        rows.append([InlineKeyboardButton("🔑 Saya Punya Token POS-OWNER", callback_data="onboard_kasir")])
        rows.append([InlineKeyboardButton("⬅️ Kembali Pilih Peran", callback_data="onboard_menu")])

        note = (
            "Sistem belum memiliki Owner terdaftar — Anda dapat langsung mengaktifkan akun Anda sebagai Owner toko ini atau membuat toko baru."
            if not has_real_owner()
            else "Toko utama sudah memiliki Owner. Anda dapat membuat toko baru milik Anda sendiri atau memasukkan token `POS-OWNER-XXXX`."
        )
        await query.edit_message_text(
            f"👑 *Pendaftaran Pemilik Toko (Owner)*\n\n{note}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if data == "onboard_claim_owner":
        await query.answer()
        tg_u = update.effective_user
        ok, msg = claim_initial_owner(user_id, tg_u.username, tg_u.full_name)
        kb = build_main_menu_keyboard(user_id) if ok else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali", callback_data="onboard_owner")]])
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=kb)
        return

    if data == "onboard_new_store":
        await query.answer()
        context.user_data["awaiting_new_store_name"] = True
        await query.edit_message_text(
            "🏪 *Buat Toko Baru (Daftar sebagai Owner)*\n\n"
            "Ketik nama toko Anda sekarang di chat ini (contoh: `Toko Berkah`).\n"
            "Kirim /cancel jika ingin membatalkan.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Batal", callback_data="onboard_menu")]]),
        )
        return

    if data == "tg_toggle_store":
        await query.answer()
        await _show_tg_toggle_store(query, user_id)
        return

    if data.startswith("tg_store_set_"):
        new_st = data[len("tg_store_set_"):]
        await query.answer(f"Status toko diubah ke {new_st}")
        await _show_tg_toggle_store(query, user_id, new_status=new_st)
        return

    if data == "cust_quick_info":
        await query.answer()
        await _show_cust_quick_info(query, user_id)
        return

    if data == "cust_quick_orders":
        await query.answer()
        await _show_cust_quick_orders(query, user_id)
        return

    if data.startswith("tg_order_set_"):
        if not (is_kasir(user_id) or is_owner(user_id)):
            await query.answer("Khusus kasir/owner", show_alert=True)
            return
        rest = data[len("tg_order_set_"):]
        parts = rest.split("_", 1)
        if len(parts) == 2 and parts[0].isdigit():
            trx_id = int(parts[0])
            new_status = parts[1]
            db = SessionLocal()
            notify_uid = None
            inv = ""
            try:
                trx = db.query(Transaction).filter(Transaction.id == trx_id).first()
                if trx:
                    if new_status == "completed" and (trx.status or "").lower() != "completed":
                        apply_sale_stock(
                            db,
                            trx,
                            notes=f"Konfirmasi Diambil #{trx.id} via Bot",
                            created_by=user_id,
                            strict=False,
                        )
                    trx.status = new_status
                    db.commit()
                    notify_uid = trx.user_id
                    inv = trx.invoice_no or f"INV-{trx.id:06d}"
            finally:
                db.close()

            if notify_uid and int(notify_uid) > 0:
                status_text = (
                    "🛍️ <b>PESANAN ANDA SIAP DIAMBIL!</b>\nSilakan datang ke toko."
                    if new_status == "siap_diambil"
                    else "✅ <b>PESANAN SUDAH DIAMBIL!</b> Terima kasih sudah berbelanja."
                )
                try:
                    await context.bot.send_message(
                        chat_id=int(notify_uid),
                        text=f"📢 <b>Update Pesanan {html.escape(inv)}</b>\n\n{status_text}",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning(f"Failed notifying customer {notify_uid}: {exc}")

            await query.answer(
                "Dikonfirmasi diambil & stok dipotong!" if new_status == "completed" else f"Status {inv} diubah!"
            )
            await _show_tg_quick_orders(query, user_id)
            return

    if data.startswith("tg_restock_"):
        if not (is_kasir(user_id) or is_owner(user_id)):
            await query.answer("Khusus kasir/owner", show_alert=True)
            return
        # tg_restock_<product_id>_<qty>
        parts = data.split("_")
        if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            pid = int(parts[2])
            qty = int(parts[3])
            db = SessionLocal()
            prod_name = ""
            new_stock = 0
            try:
                prod = db.query(Product).filter(Product.id == pid).first()
                if prod:
                    prod.stock = int(prod.stock or 0) + qty
                    sync_product_details(db, prod, stock_counted=True)
                    new_stock = prod.stock
                    prod_name = prod.item_name or "Produk"
                    db.add(StockMovement(
                        product_id=prod.id,
                        tenant_id=prod.tenant_id,
                        movement_type="in",
                        quantity=qty,
                        reference="Telegram Inline",
                        notes=f"Restock cepat +{qty} via Bot Telegram",
                        created_by=user_id,
                    ))
                    db.commit()
            finally:
                db.close()

            if prod_name:
                await query.answer(f"+{qty} {prod_name} (Stok: {new_stock})")
            else:
                await query.answer("Produk tidak ditemukan")
            await _show_tg_quick_lowstock(query, user_id)
            return

    await query.answer()
