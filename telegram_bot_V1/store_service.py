"""
store_service.py — Aturan toko yang dipakai bersama oleh Mini App (api_server) dan bot Telegram.

Buka/tutup toko, permintaan kasir ke owner, pesanan pelanggan, dan stok kritis cukup diubah di sini
supaya aplikasi dan bot selalu memakai aturan yang sama.
"""

from __future__ import annotations

import html
import logging
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import desc, func, or_

from database import (
    SessionLocal, BotUser, ChatRelayMessage, Product, QrisTransaction, StoreSchedule,
    StoreStatusRequest, Tenant, Transaction, TransactionItem,
)
from store_mode import data_mode, store_team
from transaction_service import QRIS_DEAD_STATUSES

try:
    from config import BOT_TOKEN, OWNER_TELEGRAM_ID
except ImportError:
    import os
    BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    OWNER_TELEGRAM_ID = int(os.getenv("OWNER_TELEGRAM_ID", "0"))

logger = logging.getLogger(__name__)

STOCK_FLOOR_DEFAULT = 5
DEFAULT_HOURS = "24 Jam"
UNTIL_REOPENED = date(2099, 12, 31)  # tanggal selesai untuk "tutup sampai dibuka lagi"
ACTIVE_ORDER_STATUSES = ("pending", "diproses", "siap_diambil")


class StoreStatusError(Exception):
    """Permintaan buka/tutup yang tidak sesuai aturan."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def current_store_schedule(db, tenant_id: int | None):
    """Jadwal toko yang berlaku hari ini (yang terbaru menang), atau None = buka seperti biasa."""
    today = datetime.now().date()
    q = db.query(StoreSchedule).filter(
        StoreSchedule.is_active == True,
        StoreSchedule.start_date <= today,
        StoreSchedule.end_date >= today,
    )
    if tenant_id is not None:
        q = q.filter(StoreSchedule.tenant_id == tenant_id)
    return q.order_by(StoreSchedule.id.desc()).first()


def store_hours(sched) -> str:
    """Jam buka untuk ditampilkan. Toko buka 24 jam, kecuali owner mengisi jam khusus di jadwal."""
    hours = ((sched.operating_hours if sched else "") or "").strip()
    if sched and sched.status == "Tutup":
        return hours or "TUTUP"
    return DEFAULT_HOURS if hours.lower() in ("", "buka") else hours


def parse_qris_expiry(value) -> datetime | None:
    """Parse KlikQRIS expired_at (beberapa format) menjadi datetime lokal naif."""
    if not value:
        return None
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def apply_store_status(tid: int, status_: str, reason: str) -> dict:
    """Buka atau tutup toko sekarang juga.

    Tutup berlaku sampai toko dibuka lagi. Membuka toko mengakhiri tutup yang berlaku hari ini,
    sedangkan libur yang sudah dijadwalkan untuk hari lain tidak ikut berubah.
    """
    db = SessionLocal()
    try:
        today = datetime.now().date()
        db.query(StoreSchedule).filter(
            StoreSchedule.tenant_id == tid,
            StoreSchedule.is_active == True,
            StoreSchedule.status == "Tutup",
            StoreSchedule.start_date <= today,
            StoreSchedule.end_date >= today,
        ).update({"is_active": False}, synchronize_session=False)
        if status_ == "Tutup":
            db.add(StoreSchedule(
                tenant_id=tid, start_date=today, end_date=UNTIL_REOPENED, status="Tutup",
                operating_hours="TUTUP", reason=(reason or "")[:255] or None, is_active=True,
            ))
        db.commit()
        sched = current_store_schedule(db, tid)
        return {"operating_hours": store_hours(sched), "reason": (sched.reason if sched else None) or ""}
    finally:
        db.close()


def store_owner_ids(db, tenant_id: int) -> list[int]:
    ids = {
        int(u.telegram_id)
        for u in db.query(BotUser).filter(
            BotUser.tenant_id.in_(store_team(tenant_id)), BotUser.role == "owner",
            BotUser.is_active == True, BotUser.telegram_id > 0,
        ).all()
    }
    t = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if t and t.owner_id and int(t.owner_id) > 0:
        ids.add(int(t.owner_id))
    if not ids and OWNER_TELEGRAM_ID and int(OWNER_TELEGRAM_ID) > 0:
        ids.add(int(OWNER_TELEGRAM_ID))
    return sorted(ids)


async def _tg_send(chat_id: int, text: str, reply_markup: dict | None = None) -> None:
    if not BOT_TOKEN or not chat_id:
        return
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json=payload)
    except Exception as e:
        logger.error(f"Failed to send Telegram message to {chat_id}: {e}")


def store_request_dict(r: StoreStatusRequest) -> dict:
    return {
        "id": r.id,
        "requested_status": r.requested_status,
        "requester_name": r.requester_name or "Kasir",
        "requested_by": r.requested_by,
        "note": r.note or "",
        "state": r.state,
        "decision_reason": r.decision_reason or "",
        "created_at": r.created_at.strftime("%d/%m/%Y %H:%M") if r.created_at else "",
    }


async def notify_kasir_void(owner_ids: list[int], v: dict) -> None:
    """Kabari pemilik saat kasir membatalkan transaksi."""
    items = "\n".join(f"• {html.escape(name or '-')} x{qty}" for name, qty in v["items"][:10])
    if len(v["items"]) > 10:
        items += f"\n• dan {len(v['items']) - 10} barang lain"
    total = f"{v['total']:,}".replace(",", ".")
    text = (
        "↩️ <b>Transaksi dibatalkan kasir</b>\n\n"
        f"<b>{html.escape(v['who'])}</b> membatalkan transaksi jam {v['sold_at']:%H.%M} senilai <b>Rp{total}</b>.\n"
        + (f"{items}\n" if items else "")
        + f"\nStoknya sudah kembali.\n<code>{html.escape(v['invoice_no'])}</code>"
    )
    for oid in owner_ids:
        await _tg_send(oid, text)


async def notify_store_request_decision(r: dict, approved: bool) -> None:
    verb = "tutup" if r["requested_status"] == "Tutup" else "buka"
    if approved:
        text = f"✅ <b>Permintaan {verb} toko disetujui pemilik.</b>\nToko sekarang <b>{'TUTUP' if verb == 'tutup' else 'BUKA'}</b>."
        if verb == "tutup" and r.get("decision_reason"):
            text += f"\n📝 Alasan: {html.escape(r['decision_reason'])}"
    else:
        text = f"❌ <b>Permintaan {verb} toko ditolak pemilik.</b>"
    await _tg_send(r["requested_by"], text)


async def resolve_pending_store_requests(tid: int, status_: str, owner_tg: int, reason: str) -> None:
    db = SessionLocal()
    try:
        pend = db.query(StoreStatusRequest).filter(
            StoreStatusRequest.tenant_id == tid,
            StoreStatusRequest.state == "pending",
            StoreStatusRequest.requested_status == status_,
        ).all()
        done = []
        for r in pend:
            r.state = "approved"
            r.decided_by = owner_tg
            r.decided_at = datetime.now()
            r.decision_reason = reason or None
            done.append(store_request_dict(r))
        db.commit()
    finally:
        db.close()
    for r in done:
        await notify_store_request_decision(r, True)


async def create_store_request(tid: int, user_id: int, full_name: str | None, status_: str, note: str = "") -> dict:
    """Ajukan permintaan buka/tutup toko dari kasir, lalu beri tahu owner."""
    if status_ not in ("Buka", "Tutup"):
        raise StoreStatusError(400, "Status harus 'Buka' atau 'Tutup'.")
    note = (note or "").strip()[:255]
    db = SessionLocal()
    try:
        sched = current_store_schedule(db, tid)
        now_status = sched.status if sched else "Buka"
        if now_status == status_:
            raise StoreStatusError(400, f"Toko sudah {status_.lower()}.")
        pending = db.query(StoreStatusRequest).filter(
            StoreStatusRequest.tenant_id == tid, StoreStatusRequest.state == "pending",
        ).first()
        if pending:
            raise StoreStatusError(409, "Masih ada permintaan yang menunggu keputusan pemilik.")
        r = StoreStatusRequest(
            tenant_id=tid, requested_by=int(user_id or 0),
            requester_name=(full_name or "Kasir")[:100],
            requested_status=status_, note=note or None, state="pending",
        )
        db.add(r)
        db.commit()
        db.refresh(r)
        data = store_request_dict(r)
        owners = store_owner_ids(db, tid)
    finally:
        db.close()

    from menu_helpers import get_miniapp_urls
    dash = str(get_miniapp_urls().get("dashboard") or "")
    icon, verb = ("🔒", "TUTUP") if status_ == "Tutup" else ("🔓", "BUKA")
    text = (
        f"{icon} <b>Permintaan {verb} Toko</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"👤 Dari kasir <b>{html.escape(data['requester_name'])}</b>\n"
        + (f"📝 <i>{html.escape(note)}</i>\n" if note else "")
        + f"━━━━━━━━━━━━━━━━\n"
        + ("<i>Buka aplikasi untuk menyetujui dan mengisi alasan tutup.</i>" if status_ == "Tutup"
           else "<i>Buka aplikasi untuk menyetujui atau menolak.</i>")
    )
    kb = {"inline_keyboard": [[{"text": "📋 Tinjau Permintaan", "web_app": {"url": f"{dash}?store_req={data['id']}&data={data_mode(tid)}"}}]]} if dash.startswith("https://") else None
    for oid in owners:
        await _tg_send(oid, text, kb)
    return data


# ── Pesanan pelanggan ──

def customer_order_filter():
    pm = Transaction.payment_method
    return or_(pm.ilike("%ambil mandiri%"), pm.ilike("%delivery%"), pm.ilike("%online%"))


def is_unpaid_qris(trx) -> bool:
    """Pesanan QRIS yang uangnya belum masuk: belum boleh diserahkan ke pelanggan."""
    return (trx.status or "").lower() == "pending" and "QRIS" in (trx.payment_method or "").upper()


def qris_expired(db, invoice_no: str) -> bool:
    qt = (
        db.query(QrisTransaction)
        .filter(QrisTransaction.invoice_no == invoice_no)
        .order_by(desc(QrisTransaction.id))
        .first()
    )
    if not qt:
        return False
    exp = parse_qris_expiry(qt.expired_at)
    return (qt.status or "").upper() in QRIS_DEAD_STATUSES or bool(exp and exp <= datetime.now())


def orders_to_pick_up(db, tid: int):
    """Query pesanan pelanggan yang sudah boleh diserahkan (QRIS belum lunas tidak ikut)."""
    unpaid = (Transaction.status == "pending") & Transaction.payment_method.ilike("%qris%")
    return db.query(Transaction).filter(
        Transaction.tenant_id == tid,
        customer_order_filter(),
        Transaction.status.in_(ACTIVE_ORDER_STATUSES),
        ~unpaid,
    )


# ── Stok & ringkasan ──

def critical_products(db, tid: int) -> list:
    """Barang Habis/Kritis: stok <= max(stok minimal, 5) atau cukup kurang dari 3 hari.

    Sama dengan _stock_health di api_server. Barang yang stoknya belum diisi tidak dihitung.
    """
    sold = dict(
        db.query(TransactionItem.product_id, func.sum(TransactionItem.quantity))
        .join(Transaction, Transaction.id == TransactionItem.transaction_id)
        .filter(
            Transaction.tenant_id == tid,
            Transaction.status == "completed",
            Transaction.is_itemized.isnot(False),
            Transaction.created_at >= datetime.now() - timedelta(days=30),
        )
        .group_by(TransactionItem.product_id)
        .all()
    )
    out = []
    for p in (
        db.query(Product)
        .filter(Product.tenant_id == tid, Product.is_draft.isnot(True))
        .order_by(Product.stock.asc(), Product.item_name.asc())
    ):
        stock, daily = int(p.stock or 0), float(sold.get(p.id) or 0) / 30.0
        if stock <= max(int(p.min_stock or 0), STOCK_FLOOR_DEFAULT) or (daily > 0 and stock / daily < 3):
            out.append(p)
    return out


def store_snapshot(tid: int) -> dict:
    """Angka singkat untuk menu utama kasir/owner di bot."""
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    db = SessionLocal()
    try:
        sched = current_store_schedule(db, tid)
        count, revenue = (
            db.query(func.count(Transaction.id), func.coalesce(func.sum(Transaction.grand_total), 0))
            .filter(Transaction.tenant_id == tid, Transaction.status == "completed", Transaction.created_at >= today)
            .one()
        )
        return {
            "status": sched.status if sched and sched.status else "Buka",
            "reason": (sched.reason or "") if sched else "",
            "revenue": int(revenue or 0),
            "sales": int(count or 0),
            "orders": orders_to_pick_up(db, tid).count(),
            "critical": len(critical_products(db, tid)),
            "chats": (
                db.query(ChatRelayMessage.customer_telegram_id)
                .filter(
                    ChatRelayMessage.tenant_id == tid,
                    ChatRelayMessage.sender_role == "customer",
                    ChatRelayMessage.is_read.is_(False),
                )
                .distinct()
                .count()
            ),
        }
    finally:
        db.close()
