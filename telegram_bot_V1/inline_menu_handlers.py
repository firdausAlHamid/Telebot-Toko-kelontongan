"""
inline_menu_handlers.py — Native Telegram Inline Actions for Quick Store & Customer Flows
========================================================================================
Provides fast in-chat inline dashboards (summary, incoming customer orders, critical stock
restock, unread customer chats, and customer order/store info) alongside focused Mini Apps.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from urllib.parse import quote

from sqlalchemy import desc
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from auth import (
    claim_initial_owner,
    compute_pickup_code,
    generate_kasir_token,
    has_real_owner,
    is_kasir,
    is_owner,
)
from database import (
    ChatRelayMessage,
    Product,
    SessionLocal,
    StockMovement,
    StoreStatusRequest,
    Tenant,
    Transaction,
    TransactionItem,
)
import daily_report
from menu_helpers import (
    build_main_menu_keyboard,
    get_miniapp_urls,
    resolve_tid,
    show_main_menu,
)
from reports import build_report_file
from store_service import (
    StoreStatusError,
    apply_store_status,
    create_store_request,
    critical_products,
    current_store_schedule,
    customer_order_filter,
    is_unpaid_qris,
    orders_to_pick_up,
    qris_expired,
    resolve_pending_store_requests,
    store_hours,
)
from transaction_service import apply_sale_stock, sync_product_details

logger = logging.getLogger(__name__)


def _store_name(db, tid: int) -> str:
    t = db.query(Tenant).filter(Tenant.id == tid).first()
    return t.store_name if t and t.store_name else "Toko Ciamis"


def _webapp_btn(label: str, url: str, fallback_cb: str | None = None) -> InlineKeyboardButton | None:
    if str(url or "").startswith("https://"):
        return InlineKeyboardButton(label, web_app=WebAppInfo(url=url))
    if fallback_cb:
        return InlineKeyboardButton(label, callback_data=fallback_cb)
    return None


def _rp(n) -> str:
    return "Rp" + f"{int(n or 0):,}".replace(",", ".")


def _back_row(label: str | None = None, url: str | None = None) -> list:
    """Baris terakhir tiap halaman: buka aplikasi di menu terkait + kembali."""
    app_btn = _webapp_btn(label, url) if label else None
    back = InlineKeyboardButton("⬅️ Kembali", callback_data="main_menu")
    return [app_btn, back] if app_btn else [back]


async def _edit(query, text: str, rows: list) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    except BadRequest as exc:  # tombol yang sama ditekan dua kali
        if "not modified" not in str(exc).lower():
            raise


async def _show_tg_quick_orders(query, user_id: int):
    tid = resolve_tid(user_id)
    db = SessionLocal()
    try:
        q = orders_to_pick_up(db, tid)
        total = q.count()
        cards, kb_rows = [], []
        for o in q.order_by(Transaction.created_at).limit(5).all():
            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            item_str = ", ".join(f"{it.product_name} x{it.quantity}" for it in items[:3])
            if len(items) > 3:
                item_str += f" (+{len(items) - 3} lainnya)"
            inv = o.invoice_no or f"INV-{o.id:06d}"
            code = compute_pickup_code(inv, o.tenant_id)
            who = f"👤 {html.escape(o.customer_name)}\n" if o.customer_name else ""
            note = f"\n📝 {html.escape(o.notes)}" if o.notes else ""
            cards.append(
                f"<b>{html.escape(item_str or '-')}</b>\n{who}"
                f"{_rp(o.grand_total)} · Kode <code>{code}</code>{note}\n"
                f"<i>{html.escape(inv)}</i>"
            )
            row = [InlineKeyboardButton(f"✅ Sudah Diambil {code}", callback_data=f"tg_order_set_{o.id}_completed")]
            if o.user_id and int(o.user_id) > 0:
                row.append(InlineKeyboardButton("💬 Chat", callback_data=f"chat_reply_{int(o.user_id)}_{tid}"))
            kb_rows.append(row)
    finally:
        db.close()

    if cards:
        text = f"🛍️ <b>Pesanan belum diambil ({total})</b>\nCocokkan kode dengan milik pelanggan.\n\n" + "\n\n".join(cards)
        if total > len(cards):
            text += f"\n\n<i>{total - len(cards)} pesanan lain ada di aplikasi.</i>"
    else:
        text = "🛍️ <b>Pesanan</b>\n\nTidak ada pesanan yang menunggu diambil."
    kb_rows.append(_back_row("📋 Semua Pesanan", get_miniapp_urls()["pesanan"]))
    await _edit(query, text, kb_rows)


async def _show_tg_quick_lowstock(query, user_id: int):
    tid = resolve_tid(user_id)
    db = SessionLocal()
    try:
        critical = critical_products(db, tid)
        rows = [(p.id, p.item_name or "Barang", int(p.stock or 0)) for p in critical[:6]]
    finally:
        db.close()

    kb_rows = [
        [InlineKeyboardButton(f"➕5 {name[:28]}", callback_data=f"tg_restock_{pid}_5")]
        for pid, name, _ in rows
    ]
    if rows:
        text = f"⚠️ <b>Stok kritis ({len(critical)})</b>\nBarang sudah datang? Ketuk untuk menambah 5.\n\n" + "\n".join(
            f"• {html.escape(name)} — <b>{'habis' if stock <= 0 else f'sisa {stock}'}</b>" for _, name, stock in rows
        )
        if len(critical) > len(rows):
            text += f"\n\n<i>{len(critical) - len(rows)} barang lain ada di aplikasi.</i>"
    else:
        text = "✅ <b>Stok aman</b>\n\nTidak ada barang yang kritis atau habis."
    kb_rows.append(_back_row("📦 Kelola Stok", get_miniapp_urls()["stok"]))
    await _edit(query, text, kb_rows)


async def _show_tg_quick_chats(query, user_id: int):
    tid = resolve_tid(user_id)
    urls = get_miniapp_urls()
    db = SessionLocal()
    try:
        msgs = (
            db.query(ChatRelayMessage)
            .filter(ChatRelayMessage.tenant_id == tid)
            .order_by(desc(ChatRelayMessage.id))
            .limit(300)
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
                prev = threads[cid].get("seen")  # satu pesan tersimpan sekali per staf, hitung sekali saja
                if not (prev and prev[0] == m.message_text and abs((prev[1] - m.created_at).total_seconds()) <= 5):
                    threads[cid]["unread"] += 1
                threads[cid]["seen"] = (m.message_text, m.created_at)
        thread_list = list(threads.values())[:5]
    finally:
        db.close()

    kb_rows = []
    if thread_list:
        lines = []
        for t in thread_list:
            badge = f" · 🔴 {t['unread']} baru" if t["unread"] > 0 else ""
            lines.append(
                f"<b>{html.escape(t['name'])}</b>{badge}\n"
                f"<i>{html.escape((t['last_text'] or '[foto]')[:60])}</i>"
            )
            kb_rows.append([
                InlineKeyboardButton(f"✍️ Balas {t['name'][:18]}", callback_data=f"chat_reply_{t['customer_id']}_{tid}")
            ])
        text = "💬 <b>Chat terbaru</b>\n\n" + "\n\n".join(lines)
    else:
        text = "💬 <b>Chat</b>\n\nBelum ada pesan dari pelanggan."

    kb_rows.append(_back_row("💬 Semua Chat", urls["chat"]))
    await _edit(query, text, kb_rows)


async def _show_cust_quick_info(query, user_id: int):
    tid = resolve_tid(user_id)
    db = SessionLocal()
    try:
        sname = _store_name(db, tid)
        sched = current_store_schedule(db, tid)
        status = sched.status if sched and sched.status else "Buka"
        hours = store_hours(sched)
        reason = (sched.reason or "") if sched else ""
    finally:
        db.close()

    lines = [f"🏪 <b>{html.escape(sname)}</b>", ""]
    if status == "Buka":
        lines.append("🟢 Toko sedang <b>buka</b>")
        lines.append(f"🕒 {html.escape(hours)}")
    else:
        lines.append("🔴 Toko sedang <b>tutup</b>, belum bisa belanja")
        if reason:
            lines.append(f"📝 {html.escape(reason)}")
    lines += ["📦 Pesanan diambil sendiri di toko", "💳 Pembayaran lewat QRIS"]

    rows = [[InlineKeyboardButton("💬 Chat Kasir", callback_data="chat_start")]]
    shop = _webapp_btn("🛍️ Belanja", get_miniapp_urls()["store"])
    if shop:
        rows[0].insert(0, shop)
    rows.append(_back_row())
    await _edit(query, "\n".join(lines), rows)


CLOSE_REASON_PRESETS = ("Istirahat sebentar", "Tutup lebih awal", "Libur")
CLOSE_REASON_TTL = 10 * 60  # detik; setelah ini teks biasa tidak lagi dianggap alasan tutup


async def _show_store_status(query, user_id: int):
    """Halaman buka/tutup: owner langsung mengubah, kasir mengajukan izin ke owner."""
    tid = resolve_tid(user_id)
    db = SessionLocal()
    try:
        sched = current_store_schedule(db, tid)
        status = sched.status if sched and sched.status else "Buka"
        reason = (sched.reason or "") if sched else ""
        pending = (
            db.query(StoreStatusRequest)
            .filter(StoreStatusRequest.tenant_id == tid, StoreStatusRequest.state == "pending")
            .order_by(desc(StoreStatusRequest.id))
            .first()
        )
        pend = (pending.id, pending.requested_status.lower(), pending.requester_name or "Kasir") if pending else None
    finally:
        db.close()

    is_open = status == "Buka"
    text = f"🏪 Toko sedang <b>{'🟢 BUKA' if is_open else '🔴 TUTUP'}</b>"
    if not is_open and reason:
        text += f"\n📝 {html.escape(reason)}"
    rows = []
    if is_owner(user_id):
        if pend:
            text += f"\n\n⏳ {html.escape(pend[2])} meminta toko <b>{pend[1]}</b>."
            btn = _webapp_btn("📋 Tinjau Permintaan", f"{get_miniapp_urls()['dashboard']}?store_req={pend[0]}&data=asli")
            if btn:
                rows.append([btn])
        rows.append([
            InlineKeyboardButton("🔒 Tutup Toko", callback_data="tg_store_close") if is_open
            else InlineKeyboardButton("🔓 Buka Toko", callback_data="tg_store_open")
        ])
    elif pend:
        text += f"\n\n⏳ Permintaan <b>{pend[1]}</b> toko sedang menunggu keputusan pemilik."
    else:
        text += "\n\nPerubahan perlu disetujui pemilik."
        rows.append([
            InlineKeyboardButton("🔒 Minta Tutup Toko", callback_data="tg_store_req_Tutup") if is_open
            else InlineKeyboardButton("🔓 Minta Buka Toko", callback_data="tg_store_req_Buka")
        ])
    rows.append(_back_row())
    await _edit(query, text, rows)


async def _change_store(user_id: int, status: str, reason: str) -> None:
    tid = resolve_tid(user_id)
    apply_store_status(tid, status, reason[:255])
    await resolve_pending_store_requests(tid, status, user_id, reason[:255])


async def _handle_store_callback(query, context, user_id: int, data: str) -> None:
    owner = is_owner(user_id)
    if data.startswith("tg_store_req_"):
        try:
            await create_store_request(
                resolve_tid(user_id), user_id, query.from_user.full_name, data[len("tg_store_req_"):],
            )
            await query.answer("Permintaan dikirim ke pemilik")
        except StoreStatusError as exc:
            await query.answer(str(exc), show_alert=True)
        await _show_store_status(query, user_id)
        return

    if data in ("tg_store_open", "tg_store_close") or data.startswith("tg_store_reason_"):
        if not owner:
            await query.answer("Hanya pemilik yang bisa membuka atau menutup toko.", show_alert=True)
            return
        if data == "tg_store_open":
            await query.answer("Toko dibuka")
            await _change_store(user_id, "Buka", "Buka")
            await _show_store_status(query, user_id)
            return
        if data == "tg_store_close":
            await query.answer()
            context.user_data.pop("chat_reply_target", None)
            context.user_data["awaiting_close_reason"] = time.time()
            rows = [
                [InlineKeyboardButton(r, callback_data=f"tg_store_reason_{i}")]
                for i, r in enumerate(CLOSE_REASON_PRESETS)
            ]
            rows.append([InlineKeyboardButton("⬅️ Batal", callback_data="tg_toggle_store")])
            await _edit(
                query,
                "🔒 <b>Kenapa toko tutup?</b>\n\nPilih alasan, atau ketik sendiri di chat ini. "
                "Alasannya akan dilihat pelanggan.",
                rows,
            )
            return
        idx = data.rsplit("_", 1)[-1]
        if idx.isdigit() and int(idx) < len(CLOSE_REASON_PRESETS):
            await query.answer("Toko ditutup")
            await _change_store(user_id, "Tutup", CLOSE_REASON_PRESETS[int(idx)])
        await _show_store_status(query, user_id)
        return

    # Tombol dari pesan lama (tg_store_set_*) hanya membuka halaman ini, tidak langsung mengubah status
    await query.answer()
    await _show_store_status(query, user_id)


async def handle_close_reason_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Teks owner setelah menekan Tutup Toko = alasan tutup. True bila pesannya dipakai."""
    asked_at = context.user_data.get("awaiting_close_reason")
    if not asked_at:
        return False
    msg, user_id = update.effective_message, update.effective_user.id
    if (
        time.time() - asked_at > CLOSE_REASON_TTL
        or context.user_data.get("chat_reply_target")  # sedang membalas pelanggan
        or not is_owner(user_id)
    ):
        context.user_data.pop("awaiting_close_reason", None)
        return False
    if msg.reply_to_message:  # membalas pesan lain, bukan mengisi alasan
        return False
    reason = (msg.text or "").strip()
    if not reason:
        return False
    context.user_data.pop("awaiting_close_reason", None)
    await _change_store(user_id, "Tutup", reason)
    await msg.reply_text(
        f"🔴 <b>Toko sudah ditutup.</b>\n📝 {html.escape(reason[:255])}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔓 Buka Toko", callback_data="tg_store_open")],
            _back_row(),
        ]),
    )
    return True


async def _show_report_settings(query, tid: int, new_message: bool = False):
    cfg = daily_report.get_settings(tid)
    on, hour = cfg["enabled"], cfg["hour"]
    covers = "penjualan kemarin, sehari penuh" if hour in daily_report.MORNING_HOURS else "penjualan hari ini sampai jam itu"
    text = (
        "⏰ <b>Laporan Otomatis</b>\n\n"
        + (f"🟢 <b>Aktif</b>, dikirim tiap hari jam <b>{hour:02d}.00 WIB</b>\n" if on
           else f"⚪ <b>Mati</b>. Kalau diaktifkan, dikirim jam <b>{hour:02d}.00 WIB</b>\n")
        + f"Isinya {covers}.\n\nKetuk bagian di bawah untuk menampilkan atau menyembunyikannya."
    )
    rows = [
        [InlineKeyboardButton("🔕 Matikan" if on else "🔔 Aktifkan", callback_data=f"tg_report_{'off' if on else 'on'}")],
        [InlineKeyboardButton(f"🕘 Ganti Jam ({hour:02d}.00)", callback_data="tg_report_time")],
    ]
    rows += [
        [InlineKeyboardButton(f"{'✅' if cfg[key] else '⬜'} {label}", callback_data=f"tg_report_t_{key}")]
        for key, label in daily_report.SECTIONS
    ]
    rows.append([
        InlineKeyboardButton("👁️ Lihat Contoh", callback_data="tg_report_preview"),
        InlineKeyboardButton("⬅️ Kembali", callback_data="main_menu"),
    ])
    if new_message:
        await query.message.reply_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))
    else:
        await _edit(query, text, rows)


EXCEL_PERIODS = (
    ("today", "Hari Ini"), ("yesterday", "Kemarin"),
    ("7d", "7 Hari Terakhir"), ("30d", "30 Hari Terakhir"),
    ("month", "Bulan Ini"), ("all", "Semua Periode"),
)
_excel_in_progress: set[int] = set()


async def _show_excel_kinds(query):
    await _edit(
        query,
        "📥 <b>Unduh Excel</b>\n\n"
        "• <b>Laporan Penjualan</b>: omzet, laba, barang laku, dan titipan\n"
        "• <b>Daftar Belanja</b>: barang yang perlu dibeli dan perkiraan biayanya\n"
        "• <b>Daftar Stok</b>: semua barang beserta harga dan stoknya\n\n"
        "Filenya dikirim ke chat ini.",
        [
            [InlineKeyboardButton("📊 Laporan Penjualan", callback_data="tg_report_xl_penjualan")],
            [
                InlineKeyboardButton("🛒 Daftar Belanja", callback_data="tg_report_xl_belanja"),
                InlineKeyboardButton("📦 Daftar Stok", callback_data="tg_report_xl_stok"),
            ],
            _back_row(),
        ],
    )


async def _show_excel_periods(query):
    btns = [InlineKeyboardButton(label, callback_data=f"tg_report_xl_{key}") for key, label in EXCEL_PERIODS]
    await _edit(
        query,
        "📊 <b>Laporan Penjualan</b>\n\nMau periode yang mana?",
        [btns[i:i + 2] for i in range(0, len(btns), 2)]
        + [[InlineKeyboardButton("⬅️ Kembali", callback_data="tg_report_xl")]],
    )


async def _send_excel_report(query, bot, user_id: int, tid: int, choice: str) -> None:
    """`choice`: periode laporan penjualan, atau "belanja" / "stok"."""
    if choice in dict(EXCEL_PERIODS):
        args = (tid, choice)
    elif choice in ("belanja", "stok"):
        args = (tid, "30d", choice)
    else:
        await query.answer()
        return
    if user_id in _excel_in_progress:
        await query.answer("File sebelumnya masih dibuat, tunggu sebentar.")
        return
    _excel_in_progress.add(user_id)
    try:
        await query.answer("File sedang dibuat...")
        buf, filename, caption = await asyncio.to_thread(build_report_file, *args)
        await bot.send_document(chat_id=user_id, document=buf, filename=filename, caption=caption)
    except Exception:
        logger.exception("File Excel toko %s gagal dikirim", tid)
        await query.message.reply_text("File gagal dikirim. Coba lagi sebentar lagi.")
    finally:
        _excel_in_progress.discard(user_id)


async def _handle_report_callback(query, bot, user_id: int, data: str) -> None:
    if not is_owner(user_id):
        await query.answer("Hanya pemilik yang bisa membuka laporan.", show_alert=True)
        return
    tid = resolve_tid(user_id)
    action = data[len("tg_report_"):]
    toast = None
    if action == "xl":
        await query.answer()
        await _show_excel_kinds(query)
        return
    if action == "xl_penjualan":
        await query.answer()
        await _show_excel_periods(query)
        return
    if action.startswith("xl_"):
        await _send_excel_report(query, bot, user_id, tid, action[3:])
        return
    if action == "time":
        await query.answer()
        now_hour = daily_report.get_settings(tid)["hour"]

        def hour_rows(hours):
            btns = [
                InlineKeyboardButton(f"{'✅ ' if h == now_hour else ''}{h:02d}.00", callback_data=f"tg_report_h_{h}")
                for h in hours
            ]
            return [btns[i:i + 4] for i in range(0, len(btns), 4)]

        await _edit(
            query,
            "🕘 <b>Mau dikirim jam berapa? (WIB)</b>\n\n"
            "• <b>Pagi</b>: rekap kemarin, sehari penuh\n"
            "• <b>Sore/malam</b>: penjualan hari ini sampai jam itu",
            hour_rows(daily_report.MORNING_HOURS) + hour_rows(daily_report.EVENING_HOURS)
            + [[InlineKeyboardButton("⬅️ Kembali", callback_data="tg_report_open")]],
        )
        return
    if action == "preview":
        await query.answer()
        await query.message.reply_text(
            daily_report.build_report(tid, daily_report.get_settings(tid)),
            parse_mode="HTML", reply_markup=daily_report.report_keyboard(),
        )
        return
    if action in ("on", "off"):
        daily_report.set_enabled(tid, action == "on")
        toast = "Laporan otomatis aktif" if action == "on" else "Laporan otomatis dimatikan"
    elif action.startswith("h_") and action[2:].isdigit():
        daily_report.set_hour(tid, int(action[2:]))
        toast = f"Jam diganti ke {int(action[2:]):02d}.00"
    elif action.startswith("t_"):
        daily_report.toggle_section(tid, action[2:])
    await query.answer(toast)
    await _show_report_settings(query, tid, new_message=action == "new")


async def _show_cust_quick_orders(query, user_id: int):
    urls = get_miniapp_urls()
    waiting, ready, done, kb_rows = [], [], [], []
    db = SessionLocal()
    try:
        orders = (
            db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                customer_order_filter(),
                Transaction.status.notin_(["cancelled", "void", "voided"]),
            )
            .order_by(desc(Transaction.created_at))
            .limit(15)
            .all()
        )
        for o in orders:
            inv = o.invoice_no or f"INV-{o.id:06d}"
            unpaid = is_unpaid_qris(o)
            if unpaid and qris_expired(db, inv):
                continue
            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            item_str = ", ".join(f"{it.product_name} x{it.quantity}" for it in items[:3]) or "-"
            if len(items) > 3:
                item_str += f" (+{len(items) - 3} lainnya)"
            block = f"• {html.escape(item_str)} · {_rp(o.grand_total)}"
            if unpaid:
                if len(waiting) < 3:
                    waiting.append(block)
                    pay = _webapp_btn(f"💳 Bayar {_rp(o.grand_total)}", f"{urls['store']}?view=customer&pay={inv}")
                    if pay:
                        kb_rows.append([pay])
            elif (o.status or "").lower() == "completed":
                if len(done) < 3:
                    done.append(block)
            elif len(ready) < 5:
                ready.append(f"{block}\n  Kode ambil <code>{compute_pickup_code(inv, o.tenant_id)}</code>")
    finally:
        db.close()

    sections = [
        f"<b>{title}</b>\n" + "\n".join(rows)
        for title, rows in (("⏳ Menunggu dibayar", waiting), ("📦 Belum diambil", ready), ("✅ Sudah diambil", done))
        if rows
    ]
    text = "🧾 <b>Pesanan Saya</b>\n\n" + ("\n\n".join(sections) or "Belum ada pesanan. Yuk, mulai belanja!")
    if sections:
        kb_rows.append(_back_row("🧾 Lihat Semua", urls["cust_history"]))
    else:
        kb_rows.append(_back_row("🛍️ Belanja", urls["store"]))
    await _edit(query, text, kb_rows)


async def handle_inline_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route native Telegram inline menu callbacks."""
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    user_id = update.effective_user.id

    # Berpindah menu = batal mengisi alasan tutup
    context.user_data.pop("awaiting_close_reason", None)

    if data.startswith("tg_") and not is_kasir(user_id):
        await query.answer("Menu ini khusus kasir atau pemilik toko.", show_alert=True)
        return

    if data in ("tg_quick_summary", "tg_miniweb_menu"):  # tombol dari pesan lama
        await show_main_menu(update, context)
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

    if data == "tg_gen_kasir_token":
        if not is_owner(user_id):
            await query.answer("Hanya pemilik toko yang bisa mengundang kasir.", show_alert=True)
            return
        await query.answer()
        ok, token = generate_kasir_token(user_id)
        rows = [[InlineKeyboardButton("🔄 Buat Undangan Lain", callback_data="tg_gen_kasir_token")]]
        if ok:
            link = f"https://t.me/{context.bot.username}?start={token}"
            invite = "Kamu diundang jadi kasir. Buka tautan ini di Telegram, lalu tekan Start:"
            text = (
                "👥 <b>Undang Kasir</b>\n\n"
                f"{html.escape(link)}\n\n"
                "Kirim tautan ini ke calon kasir. Setelah menekan Start, akunnya langsung aktif.\n"
                f"Kode undangan: <code>{html.escape(token)}</code>\n\n"
                "<i>Berlaku 48 jam dan hanya untuk satu orang.</i>"
            )
            rows.insert(0, [InlineKeyboardButton(
                "📤 Kirim ke Kasir", url=f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(invite)}",
            )])
        else:
            text = f"❌ {html.escape(token)}"
        rows.append(_back_row("👥 Kelola Kasir", get_miniapp_urls()["kasir"]))
        await _edit(query, text, rows)
        return

    # onboard_customer/onboard_menu/onboard_kasir/onboard_owner: tombol dari pesan lama
    if data in ("onboard_customer", "onboard_menu"):
        context.user_data.pop("awaiting_new_store_name", None)
        await show_main_menu(update, context)
        return

    if data in ("onboard_staff", "onboard_kasir", "onboard_owner"):
        await query.answer()
        context.user_data.pop("awaiting_new_store_name", None)
        rows = []
        if not has_real_owner():
            rows.append([InlineKeyboardButton("👑 Jadi pemilik toko ini", callback_data="onboard_claim_owner")])
        rows.append([InlineKeyboardButton("🏪 Daftarkan toko baru", callback_data="onboard_new_store")])
        rows.append(_back_row())
        await _edit(query, (
            "🔑 <b>Kasir atau pemilik toko</b>\n\n"
            "<b>Kasir</b>: buka tautan undangan dari pemilik toko, atau kirim kode undangannya di chat ini.\n\n"
            "<b>Pemilik</b>: daftarkan tokomu, atau kirim kode yang kamu dapat dari halaman pendaftaran."
        ), rows)
        return

    if data == "onboard_claim_owner":
        await query.answer()
        tg_u = update.effective_user
        ok, msg = claim_initial_owner(user_id, tg_u.username, tg_u.full_name)
        kb = build_main_menu_keyboard(user_id) if ok else InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Kembali", callback_data="onboard_staff")]])
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=kb)
        return

    if data == "onboard_new_store":
        await query.answer()
        context.user_data["awaiting_new_store_name"] = True
        await _edit(query, (
            "🏪 <b>Daftarkan toko baru</b>\n\n"
            "Ketik nama tokomu di chat ini, misalnya <i>Toko Berkah</i>."
        ), [[InlineKeyboardButton("⬅️ Batal", callback_data="onboard_staff")]])
        return

    if data == "tg_toggle_store" or data.startswith("tg_store_"):
        await _handle_store_callback(query, context, user_id, data)
        return

    if data.startswith("tg_report_"):
        await _handle_report_callback(query, context.bot, user_id, data)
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
        parts = data[len("tg_order_set_"):].split("_", 1)
        if len(parts) != 2 or not parts[0].isdigit() or parts[1] != "completed":
            await query.answer()
            return
        notify_uid, inv = None, ""
        db = SessionLocal()
        try:
            trx = (
                db.query(Transaction)
                .filter(Transaction.id == int(parts[0]), Transaction.tenant_id == resolve_tid(user_id))
                .with_for_update()
                .first()
            )
            st = (trx.status or "").lower() if trx else ""
            if not trx:
                reply = "Pesanan tidak ditemukan."
            elif st == "completed":
                reply = "Pesanan ini sudah diambil."
            elif st in ("cancelled", "void", "voided"):
                reply = "Pesanan ini sudah dibatalkan."
            elif is_unpaid_qris(trx):
                reply = "Pesanan ini belum dibayar."
            else:
                apply_sale_stock(
                    db, trx, notes=f"Konfirmasi Diambil #{trx.id} via Bot", created_by=user_id, strict=False,
                )
                trx.status = "completed"
                inv = trx.invoice_no or f"INV-{trx.id:06d}"
                notify_uid = trx.user_id
                db.commit()
                reply = ""
        finally:
            db.close()

        if reply:
            await query.answer(reply, show_alert=True)
        else:
            await query.answer("Pesanan sudah diambil")
            if notify_uid and int(notify_uid) > 0:
                try:
                    await context.bot.send_message(
                        chat_id=int(notify_uid),
                        text=f"✅ <b>Pesanan sudah diambil</b>\n<i>{html.escape(inv)}</i>\n\nTerima kasih sudah berbelanja!",
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning(f"Failed notifying customer {notify_uid}: {exc}")
        await _show_tg_quick_orders(query, user_id)
        return

    if data.startswith("tg_restock_"):
        # tg_restock_<product_id>_<qty>
        parts = data.split("_")
        if len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
            pid = int(parts[2])
            qty = int(parts[3])
            db = SessionLocal()
            prod_name = ""
            new_stock = 0
            try:
                prod = (
                    db.query(Product)
                    .filter(Product.id == pid, Product.tenant_id == resolve_tid(user_id))
                    .first()
                )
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
