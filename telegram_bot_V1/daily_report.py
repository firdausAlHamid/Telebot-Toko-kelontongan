"""
daily_report.py — Laporan harian otomatis ke owner lewat bot Telegram.

Pengaturan (nyala/mati, jam, isi) disimpan per toko. Jam selalu WIB, apa pun zona waktu servernya.
Jam pagi mengirim rekap kemarin penuh; jam malam mengirim penjualan hari ini sampai jam itu.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from database import DailyReportSetting, SessionLocal, Tenant, Transaction, TransactionItem
from menu_helpers import get_miniapp_urls
from store_mode import REAL_TENANT_ID, SIM_TENANT_ID, real_store_id
from store_service import critical_products, orders_to_pick_up, store_owner_ids
from transaction_service import is_online_order

logger = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))
MORNING_HOURS = (5, 6, 7, 8, 9)
EVENING_HOURS = (17, 18, 19, 20, 21, 22, 23)
GRACE_HOURS = 2       # bot sempat mati/restart: masih dikirim bila telatnya di bawah ini
CHECK_EVERY = 30      # detik
SECTIONS = (
    ("show_payment", "Di toko & online"),
    ("show_top", "Barang terlaris"),
    ("show_stock", "Stok kritis"),
    ("show_orders", "Pesanan belum diambil"),
)


def _rp(n) -> str:
    return "Rp" + f"{int(n or 0):,}".replace(",", ".")


def _now() -> datetime:
    return datetime.now(WIB)


# ── Pengaturan ──

def _move_from_simulation(db) -> None:
    """Pengaturan yang dibuat saat bot masih memakai toko Simulasi ikut pindah ke Toko Asli."""
    if real_store_id(SIM_TENANT_ID) != REAL_TENANT_ID:
        return
    old = db.query(DailyReportSetting).filter(DailyReportSetting.tenant_id == SIM_TENANT_ID).first()
    if not old:
        return
    if db.query(DailyReportSetting.id).filter(DailyReportSetting.tenant_id == REAL_TENANT_ID).first():
        old.enabled = False
    else:
        old.tenant_id = REAL_TENANT_ID
    db.commit()


def _row(db, tid: int) -> DailyReportSetting:
    _move_from_simulation(db)
    s = db.query(DailyReportSetting).filter(DailyReportSetting.tenant_id == tid).first()
    if not s:
        s = DailyReportSetting(tenant_id=tid)
        db.add(s)
        db.flush()
    return s


def _as_dict(s: DailyReportSetting) -> dict:
    return {"enabled": bool(s.enabled), "hour": int(s.hour), "last_sent": s.last_sent,
            **{k: bool(getattr(s, k)) for k, _ in SECTIONS}}


def get_settings(tid: int) -> dict:
    db = SessionLocal()
    try:
        out = _as_dict(_row(db, tid))
        db.commit()
        return out
    finally:
        db.close()


def _skip_if_passed(s: DailyReportSetting) -> None:
    """Jam yang sudah lewat hari ini baru berlaku besok, supaya laporan tidak langsung terkirim."""
    now = _now()
    s.last_sent = now.date() if now.hour >= s.hour else None


def set_enabled(tid: int, on: bool) -> None:
    db = SessionLocal()
    try:
        s = _row(db, tid)
        if on and not s.enabled and s.last_sent != _now().date():
            _skip_if_passed(s)
        s.enabled = on
        db.commit()
    finally:
        db.close()


def set_hour(tid: int, hour: int) -> None:
    if hour not in MORNING_HOURS + EVENING_HOURS:
        return
    db = SessionLocal()
    try:
        s = _row(db, tid)
        if s.hour != hour:
            s.hour = hour
            _skip_if_passed(s)
        db.commit()
    finally:
        db.close()


def toggle_section(tid: int, key: str) -> None:
    if key not in dict(SECTIONS):
        return
    db = SessionLocal()
    try:
        s = _row(db, tid)
        setattr(s, key, not getattr(s, key))
        db.commit()
    finally:
        db.close()


# ── Isi laporan ──

def build_report(tid: int, cfg: dict) -> str:
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = cfg["hour"] in MORNING_HOURS
    day = today - timedelta(days=1) if yesterday else today
    # created_at disimpan dalam jam lokal server
    start, end = (d.astimezone().replace(tzinfo=None) for d in (day, day + timedelta(days=1)))
    sales = (
        Transaction.tenant_id == tid, Transaction.status == "completed",
        Transaction.created_at >= start, Transaction.created_at < end,
    )
    db = SessionLocal()
    try:
        t = db.query(Tenant).filter(Tenant.id == tid).first()
        total, count, online = 0, 0, 0
        for method, n, amount in (
            db.query(Transaction.payment_method, func.count(Transaction.id), func.sum(Transaction.grand_total))
            .filter(*sales).group_by(Transaction.payment_method)
        ):
            total += int(amount or 0)
            count += n
            if is_online_order(method):
                online += int(amount or 0)
        lines = [
            f"📊 <b>{html.escape((t.store_name if t else None) or 'Toko')}</b>",
            f"{'Kemarin' if yesterday else 'Hari ini'}, {day:%d/%m/%Y}",
            "",
            f"💰 <b>{_rp(total)}</b> dari {count} transaksi" if count else "💰 Belum ada penjualan",
        ]
        if cfg["show_payment"] and count:
            lines.append(f"🏪 Di toko {_rp(total - online)} · Online {_rp(online)}")
        if cfg["show_top"] and count:
            qty = func.sum(TransactionItem.quantity)
            top = (
                db.query(TransactionItem.product_name, qty)
                .join(Transaction, Transaction.id == TransactionItem.transaction_id)
                .filter(*sales, Transaction.is_itemized.isnot(False))
                .group_by(TransactionItem.product_name).order_by(qty.desc(), TransactionItem.product_name).limit(3).all()
            )
            if top:
                lines += ["", "🏆 <b>Paling laris</b>"] + [f"• {html.escape(n or '-')} ({int(q or 0)})" for n, q in top]
        notes = []
        if cfg["show_stock"]:
            n = len(critical_products(db, tid))
            notes.append(f"⚠️ {n} barang habis atau hampir habis" if n else "✅ Stok aman")
        if cfg["show_orders"]:
            n = orders_to_pick_up(db, tid).count()
            notes.append(f"🛍️ {n} pesanan belum diambil" if n else "✅ Semua pesanan sudah diambil")
        return "\n".join(lines + ([""] + notes if notes else []))
    finally:
        db.close()


def report_keyboard() -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton("⚙️ Atur", callback_data="tg_report_new")]
    url = str(get_miniapp_urls()["laporan"])
    if url.startswith("https://"):
        row.insert(0, InlineKeyboardButton("📈 Buka Laporan", web_app=WebAppInfo(url=url)))
    return InlineKeyboardMarkup([row])


# ── Pengiriman otomatis ──

def _claim_due() -> list[tuple[int, dict, list[int]]]:
    """Ambil toko yang waktunya dikirimi laporan. Tanggal ditandai dulu agar tidak terkirim dua kali."""
    now = _now()
    due = []
    db = SessionLocal()
    try:
        _move_from_simulation(db)
        rows = db.query(DailyReportSetting).filter(
            DailyReportSetting.enabled.is_(True),
            DailyReportSetting.hour <= now.hour,
            DailyReportSetting.hour > now.hour - GRACE_HOURS,
            or_(DailyReportSetting.last_sent.is_(None), DailyReportSetting.last_sent < now.date()),
        ).all()
        for s in rows:
            cfg, sid, tid = _as_dict(s), s.id, s.tenant_id
            claimed = (
                db.query(DailyReportSetting)
                .filter(
                    DailyReportSetting.id == sid,
                    or_(DailyReportSetting.last_sent.is_(None), DailyReportSetting.last_sent < now.date()),
                )
                .update({"last_sent": now.date()}, synchronize_session=False)
            )
            db.commit()
            if claimed:
                due.append((tid, cfg, store_owner_ids(db, tid)))
    finally:
        db.close()
    return due


def _release(tid: int, last_sent) -> None:
    db = SessionLocal()
    try:
        _row(db, tid).last_sent = last_sent
        db.commit()
    finally:
        db.close()


async def send_due_reports(bot) -> int:
    sent = 0
    for tid, cfg, owners in _claim_due():
        ok = 0
        try:
            text = build_report(tid, cfg)
            for oid in owners:
                try:
                    await bot.send_message(chat_id=oid, text=text, parse_mode="HTML", reply_markup=report_keyboard())
                    ok += 1
                except Exception as exc:
                    logger.warning("Laporan harian gagal dikirim ke %s: %s", oid, exc)
        except Exception:
            logger.exception("Laporan harian toko %s gagal dibuat", tid)
        if not ok:
            _release(tid, cfg["last_sent"])  # dicoba lagi selama masih dalam batas telat
        sent += ok
    return sent


async def daily_report_loop(bot) -> None:
    while True:
        try:
            await send_due_reports(bot)
        except Exception:
            logger.exception("Pengecekan laporan harian gagal")
        await asyncio.sleep(CHECK_EVERY)
