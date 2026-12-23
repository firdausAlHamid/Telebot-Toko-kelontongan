"""
reports.py — Hitungan penjualan, titipan, dan belanja, beserta tiga file Excel-nya.

Dipakai Mini App (api_server) dan menu bot. Sengaja tidak mengimpor api_server,
supaya bot tidak perlu memuat seluruh layanan web hanya untuk membuat laporan.
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import datetime, timedelta

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import desc

from database import (
    NO_SUPPLIER_NAME, ConsignmentPayment, Product, SessionLocal, Tenant, Transaction, TransactionItem,
)
from transaction_service import VOID_STATUSES, sale_source

STOCK_FLOOR_DEFAULT = 5    # batas kritis minimal bila Stok Minimal kosong / di bawah 5
FALLBACK_MARGIN_PCT = 18   # dipakai hanya untuk barang yang belum punya Harga Beli
STOCK_XLSX_NAME = "stok_toko_ciamis.xlsx"

REPORT_KINDS = {"penjualan": "Laporan Penjualan", "belanja": "Daftar Belanja", "stok": "Daftar Stok"}
STATUS_LABELS = {
    "completed": "Selesai", "pending": "Menunggu dibayar", "diproses": "Belum diambil",
    "siap_diambil": "Belum diambil", **{s: "Dibatalkan" for s in VOID_STATUSES},
}


def _between(column, start, end) -> list:
    """Awal ikut dihitung, akhir tidak, supaya transaksi tepat tengah malam tidak masuk dua hari."""
    return ([column >= start] if start is not None else []) + ([column < end] if end is not None else [])


# ── Hitungan ──

def sales_rows(db, tenant_id, start, end=None):
    """Return raw sales rows: (product_id, qty, subtotal, trx_id, created_at, payment_method)."""
    q = (
        db.query(
            TransactionItem.product_id,
            TransactionItem.quantity,
            TransactionItem.subtotal,
            TransactionItem.unit_price,
            Transaction.id,
            Transaction.created_at,
            Transaction.payment_method,
        )
        .join(Transaction, Transaction.id == TransactionItem.transaction_id)
        .filter(Transaction.status == "completed", Transaction.created_at >= start)
        .filter(Transaction.is_itemized.isnot(False))
    )
    if end is not None:
        q = q.filter(Transaction.created_at < end)
    if tenant_id:
        q = q.filter(Transaction.tenant_id == tenant_id)
    return q.all()


def aggregate_sales(rows):
    """Aggregate per product: qty, revenue, trx set, active days set."""
    agg = {}
    for pid, qty, sub, unit, trx_id, created, _pm in rows:
        a = agg.setdefault(pid, {"qty": 0, "revenue": 0, "trx": set(), "days": set()})
        q = qty or 0
        a["qty"] += q
        a["revenue"] += sub if sub is not None else (unit or 0) * q
        a["trx"].add(trx_id)
        if created:
            a["days"].add(created.date())
    return agg


def stock_health(stock, qty_30, min_stock=None):
    """Days-of-cover → gauge score 0-10 + label.

    Stok yang sudah <= max(Stok Minimal, 5) selalu "Kritis" (atau "Habis" bila 0),
    walau penjualannya pelan. Aturan ini sama dengan daftar Stok Kritis di dashboard
    dan menu Stok Rendah di bot, jadi barang bersisa 2 tidak lagi tampil "Berlebih".
    """
    stock = int(stock or 0)
    floor = max(int(min_stock or 0), STOCK_FLOOR_DEFAULT)
    avg_daily = qty_30 / 30.0
    if stock <= 0:
        return {"score": 0.0, "label": "Habis", "color": "#ef4444", "days_cover": 0, "avg_daily": round(avg_daily, 2)}
    if avg_daily <= 0:
        if stock <= floor:
            return {"score": 1.0, "label": "Kritis", "color": "#ef4444", "days_cover": None, "avg_daily": 0}
        return {"score": 5.0, "label": "Tidak Bergerak", "color": "#94a3b8", "days_cover": None, "avg_daily": 0}
    days = stock / avg_daily
    score = round(min(days / 3.0, 10.0), 2)  # 30 hari stok = skor 10
    if stock <= floor:
        score = min(score, 1.0)
    if days < 3 or stock <= floor:
        label, color = "Kritis", "#ef4444"
    elif days < 7:
        label, color = "Menipis", "#f59e0b"
    elif days <= 30:
        label, color = "Aman", "#22c55e"
    else:
        label, color = "Berlebih", "#38bdf8"
    return {"score": score, "label": label, "color": color,
            "days_cover": round(days, 1), "avg_daily": round(avg_daily, 2)}


def restock_items(db, tenant_id: int) -> list[dict]:
    """Barang yang habis atau hampir habis, dengan saran jumlah beli untuk 14 hari."""
    agg = aggregate_sales(sales_rows(db, tenant_id, datetime.now() - timedelta(days=30)))
    out = []
    for p in db.query(Product).filter(Product.tenant_id == tenant_id).all():
        if p.is_draft:
            continue
        sold = agg[p.id]["qty"] if p.id in agg else 0
        stock = int(p.stock or 0)
        threshold = max(int(p.min_stock or 0), STOCK_FLOOR_DEFAULT)
        if stock > threshold and stock_health(p.stock, sold, p.min_stock)["label"] not in ("Kritis", "Habis"):
            continue
        per_day = sold / 30
        out.append({
            "id": p.id,
            # Cukup untuk 14 hari; barang yang belum laku cukup diisi sampai 2x batas minimalnya
            "suggested_qty": max(1, max(math.ceil(per_day * 14), threshold * 2) - stock),
            "days_cover": round(stock / per_day, 1) if per_day > 0 else None,
            "item_name": p.item_name or "-",
            "sku": p.sku or "",
            "category": p.category or "Lainnya",
            "price": int(p.price or 0),
            "cost_price": int(p.cost_price or 0),
            "supplier": ((p.consignment_supplier or "").strip() or NO_SUPPLIER_NAME) if p.is_consignment else "",
            "stock": stock,
            "min_stock": int(p.min_stock or 0),
            "status_label": "Habis" if stock <= 0 else "Kritis",
        })
    out.sort(key=lambda x: (x["stock"], x["item_name"].lower()))
    return out


def _estimated_cost(amount) -> int:
    return round((amount or 0) * (100 - FALLBACK_MARGIN_PCT) / 100)


def _item_revenue(it) -> int:
    return int(it.subtotal if it.subtotal is not None else (it.unit_price or 0) * (it.quantity or 0))


def item_cost(it, cost_map: dict) -> int:
    """Modal satu baris barang: harga beli saat terjual, harga beli sekarang, atau perkiraan."""
    cost = int(it.cost_price or 0) or cost_map.get(it.product_id, 0)
    return cost * int(it.quantity or 0) if cost > 0 else _estimated_cost(_item_revenue(it))


def transaction_profits(db, txns) -> dict[int, int]:
    """Laba per transaksi = omzet bersih - modal barang.

    Modal = Harga Beli produk x jumlah. Barang tanpa Harga Beli (0) dan Penjualan Cepat
    (tanpa rincian barang) memakai perkiraan margin FALLBACK_MARGIN_PCT.
    """
    if not txns:
        return {}
    ids = [t.id for t in txns]
    items = db.query(TransactionItem).filter(TransactionItem.transaction_id.in_(ids)).all()
    pids = {it.product_id for it in items}
    cost_map = {
        pid: int(c or 0)
        for pid, c in db.query(Product.id, Product.cost_price).filter(Product.id.in_(pids)).all()
    } if pids else {}
    by_trx: dict[int, list] = {}
    for it in items:
        by_trx.setdefault(it.transaction_id, []).append(it)

    out = {}
    for t in txns:
        net = t.grand_total if t.grand_total is not None else (t.total_amount or 0)
        its = by_trx.get(t.id, [])
        if not its:
            cost = _estimated_cost(net)
        else:
            cost = sum(item_cost(it, cost_map) for it in its)
        out[t.id] = net - cost
    return out


def supplier_key(name: str | None) -> str:
    return " ".join((name or NO_SUPPLIER_NAME).split()).lower()


def consignment_ledger(db, tid: int, start: datetime | None = None, end: datetime | None = None) -> dict[str, dict]:
    """Hitung penjualan, kewajiban setor, dan setoran tiap penitip, bisa dibatasi rentang waktu.

    Harga setor memakai harga yang dikunci saat barang terjual, sehingga mengubah
    Harga Beli atau penitip produk tidak mengubah utang yang sudah terjadi.
    """
    ledger: dict[str, dict] = {}

    def bucket(name):
        clean = " ".join((name or NO_SUPPLIER_NAME).split())
        return ledger.setdefault(clean.lower(), {
            "supplier_name": clean, "products": {}, "sales": [], "payments": [],
        })

    def product_row(b, pid, prod, fallback_name="-"):
        return b["products"].setdefault(pid, {
            "id": pid,
            "sku": (prod.sku if prod else None) or "-",
            "item_name": prod.item_name if prod else fallback_name,
            "category": (prod.category if prod else None) or "-",
            "cost_price": int(prod.cost_price or 0) if prod else 0,
            "price": int(prod.price or 0) if prod else 0,
            "stock": 0,
            "qty_sold": 0,
            "revenue": 0,
            "supplier_due": 0,
            "profit": 0,
            "missing_cost_qty": 0,
        })

    for p in db.query(Product).filter(
        (Product.tenant_id == tid) | (Product.tenant_id == None),
        Product.is_consignment == True,
    ).order_by(Product.item_name).all():
        product_row(bucket(p.consignment_supplier), p.id, p)["stock"] = int(p.stock or 0)

    rows = (
        db.query(TransactionItem, Transaction, Product)
        .join(Transaction, TransactionItem.transaction_id == Transaction.id)
        .outerjoin(Product, TransactionItem.product_id == Product.id)
        .filter(
            Transaction.tenant_id == tid,
            Transaction.status == "completed",
            TransactionItem.consignment_supplier != None,
            *_between(Transaction.created_at, start, end),
        )
        .order_by(desc(Transaction.created_at))
        .all()
    )
    for ti, trx, prod in rows:
        b = bucket(ti.consignment_supplier)
        r = product_row(b, ti.product_id, prod, ti.product_name or "-")
        qty = int(ti.quantity or 0)
        cost = int(ti.cost_price or 0) or (int(prod.cost_price or 0) if prod else 0)
        r["qty_sold"] += qty
        rev = int(ti.subtotal) if ti.subtotal is not None else int(ti.unit_price or 0) * qty
        r["revenue"] += rev
        if cost > 0:
            r["supplier_due"] += cost * qty
            r["profit"] += rev - cost * qty
        else:
            r["missing_cost_qty"] += qty   # untung & setoran belum bisa dihitung
        b["sales"].append((ti, trx, prod))

    for pay in (
        db.query(ConsignmentPayment)
        .filter(ConsignmentPayment.tenant_id == tid, *_between(ConsignmentPayment.created_at, start, end))
        .order_by(desc(ConsignmentPayment.created_at), desc(ConsignmentPayment.id))
        .all()
    ):
        bucket(pay.supplier_name)["payments"].append(pay)

    for b in ledger.values():
        prods = list(b["products"].values())
        for r in prods:
            r["unit_profit"] = r["price"] - r["cost_price"]
        active = [p for p in b["payments"] if p.voided_at is None]
        due = sum(r["supplier_due"] for r in prods)
        paid = sum(int(p.amount or 0) for p in active)
        revenue = sum(r["revenue"] for r in prods)
        b["summary"] = {
            "product_count": len(prods),
            "total_stock": sum(r["stock"] for r in prods),
            "total_qty_sold": sum(r["qty_sold"] for r in prods),
            "total_revenue": revenue,
            "total_supplier_due": due,
            "total_profit": sum(r["profit"] for r in prods),
            "total_paid": paid,
            "unpaid": due - paid,   # minus = lebih bayar (misal penjualan dibatalkan setelah disetor)
            "missing_cost_qty": sum(r["missing_cost_qty"] for r in prods),
            "last_paid_at": active[0].created_at.strftime("%d/%m/%Y") if active and active[0].created_at else None,
        }
    return ledger


def resolve_period(period: str, now: datetime):
    """Peta parameter period laporan menjadi (label, start_dt, end_dt)."""
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    mapping = {
        "today": ("Hari Ini", today_start, now),
        "yesterday": ("Kemarin", today_start - timedelta(days=1), today_start),
        "7d": ("7 Hari Terakhir", now - timedelta(days=7), now),
        "30d": ("30 Hari Terakhir", now - timedelta(days=30), now),
        "month": ("Bulan Ini", today_start.replace(day=1), now),
        "all": ("Semua Periode", None, now),
    }
    key = (period or "30d").strip().lower()
    if key not in mapping:
        raise ValueError("Periode laporan tidak valid. Gunakan: today, yesterday, 7d, 30d, month, atau all.")
    return key, *mapping[key]


def safe_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "toko").strip()).strip("_").lower()
    return slug or "toko"


# ── Isi Laporan Penjualan ──

def _net(t) -> int:
    return int(t.grand_total if t.grand_total is not None else (t.total_amount or 0))


def _sales_report(db, tid: int, store: str, period: str, now: datetime) -> tuple[str, str, list[dict]]:
    """(kunci periode, nama periode, daftar sheet). Semua sheet memakai rentang waktu yang sama."""
    key, label, start, end = resolve_period(period, now)
    if end == now:
        end = now + timedelta(seconds=1)  # transaksi di detik ini tetap masuk
    trxs = (
        db.query(Transaction)
        .filter(Transaction.tenant_id == tid, *_between(Transaction.created_at, start, end))
        .order_by(Transaction.created_at.desc(), Transaction.id.desc())
        .all()
    )
    done = [t for t in trxs if t.status == "completed"]
    profits = transaction_profits(db, done)
    items: dict[int, list] = {}
    for it in (
        db.query(TransactionItem).join(Transaction, Transaction.id == TransactionItem.transaction_id)
        .filter(Transaction.tenant_id == tid, *_between(Transaction.created_at, start, end)).all()
    ):
        items.setdefault(it.transaction_id, []).append(it)
    products = {p.id: p for p in db.query(Product).filter(
        Product.id.in_({it.product_id for rows in items.values() for it in rows}))} if items else {}

    first = start or min((t.created_at for t in trxs if t.created_at), default=now)
    last = end - timedelta(seconds=1)
    revenue, profit = sum(_net(t) for t in done), sum(profits.values())
    voided = [t for t in trxs if t.status in VOID_STATUSES]
    waiting = [t for t in trxs if t.status != "completed" and t.status not in VOID_STATUSES]

    def group(name, rows):
        return [name, len(rows), sum(_net(t) for t in rows), sum(profits.get(t.id, 0) for t in rows)]

    summary = {
        "title": "Ringkasan",
        "intro": [
            f"Laporan Penjualan {store}",
            f"{label}: {first:%d/%m/%Y} sampai {last:%d/%m/%Y}",
            f"Dibuat {now:%d/%m/%Y %H:%M} WIB",
        ],
        "headers": ["Asal penjualan", "Transaksi", "Omzet (Rp)", "Laba (Rp)"],
        "rows": [
            group("Di toko", [t for t in done if sale_source(t.payment_method) != "Online"]),
            group("Online", [t for t in done if sale_source(t.payment_method) == "Online"]),
        ],
        "total": ["Total", len(done), revenue, profit],
        "after": [
            ["Rata-rata per transaksi", None, round(revenue / len(done)) if done else 0, None],
            ["Belum selesai (tidak dihitung)", len(waiting), sum(_net(t) for t in waiting), None],
            ["Dibatalkan (tidak dihitung)", len(voided), sum(_net(t) for t in voided), None],
        ],
        "notes": [f"Laba = omzet dikurangi Harga Beli. Barang tanpa Harga Beli memakai perkiraan untung {FALLBACK_MARGIN_PCT}%."],
    }

    # Barang terjual
    cost_map = {pid: int(p.cost_price or 0) for pid, p in products.items()}
    sold: dict = {}
    loose_rev = loose_profit = adjust = 0
    for t in done:
        rows = items.get(t.id)
        if not rows:
            loose_rev += _net(t)
            loose_profit += profits[t.id]
            continue
        adjust += _net(t) - sum(_item_revenue(it) for it in rows)
        for it in rows:
            p = products.get(it.product_id)
            s = sold.setdefault(it.product_id, {
                "name": (p.item_name if p else None) or it.product_name or "-",
                "category": (p.category if p else None) or "Lainnya", "qty": 0, "rev": 0, "cost": 0, "guess": False,
            })
            s["qty"] += int(it.quantity or 0)
            s["rev"] += _item_revenue(it)
            s["cost"] += item_cost(it, cost_map)
            s["guess"] |= not (int(it.cost_price or 0) or cost_map.get(it.product_id, 0))
    rows = [
        [s["name"], s["category"], s["qty"], s["rev"], s["rev"] - s["cost"], "Laba perkiraan" if s["guess"] else None]
        for s in sorted(sold.values(), key=lambda s: (-s["qty"], s["name"].lower()))
    ]
    if loose_rev:
        rows.append(["Penjualan tanpa rincian barang", None, None, loose_rev, loose_profit, "Laba perkiraan"])
    if adjust:
        rows.append(["Potongan atau selisih harga", None, None, adjust, adjust, None])
    sold_sheet = {
        "title": "Barang Terjual",
        "headers": ["Barang", "Kategori", "Terjual", "Omzet (Rp)", "Laba (Rp)", "Keterangan"],
        "rows": rows,
        "total": ["Total", None, sum(s["qty"] for s in sold.values()), revenue, profit, None],
    }

    # Transaksi
    trx_sheet = {
        "title": "Transaksi",
        "headers": ["No. Transaksi", "Waktu", "Asal", "Barang", "Status", "Total (Rp)", "Laba (Rp)", "Keterangan"],
        "rows": [[
            t.invoice_no or f"INV-{t.id:06d}", t.created_at, sale_source(t.payment_method),
            ", ".join(f"{it.product_name} x{it.quantity}" for it in items.get(t.id, [])) or "Tanpa rincian barang",
            STATUS_LABELS.get(t.status or "", t.status or "-"), _net(t), profits.get(t.id),
            t.void_reason if t.status in VOID_STATUSES else None,
        ] for t in trxs],
        "total": [f"Total selesai ({len(done)} transaksi)", None, None, None, None, revenue, profit, None],
    }

    # Titipan: penjualan dan setoran di periode ini, sisa utang sampai sekarang
    in_period, so_far = consignment_ledger(db, tid, start, end), consignment_ledger(db, tid)
    per_supplier, per_item, unknown = [], [], 0
    for k in sorted(so_far, key=lambda k: so_far[k]["supplier_name"].lower()):
        b, owed = in_period.get(k), so_far[k]["summary"]["unpaid"]
        s = b["summary"] if b else {}
        if not (s.get("total_qty_sold") or s.get("total_paid") or owed):
            continue
        name = so_far[k]["supplier_name"]
        unknown += s.get("missing_cost_qty", 0)
        per_supplier.append([name, s.get("total_qty_sold", 0), s.get("total_revenue", 0),
                             s.get("total_supplier_due", 0), s.get("total_paid", 0), owed])
        per_item += [
            [name, r["item_name"], r["qty_sold"], r["revenue"], r["supplier_due"] if not r["missing_cost_qty"] else None]
            for r in sorted((b or {"products": {}})["products"].values(), key=lambda r: -r["qty_sold"]) if r["qty_sold"]
        ]
    consign_sheet = {
        "title": "Titipan",
        "headers": ["Penitip", "Barang laku", "Omzet (Rp)", "Harus disetor (Rp)", "Sudah disetor (Rp)", "Sisa sampai sekarang (Rp)"],
        "rows": per_supplier,
        "total": ["Total"] + [sum(r[i] for r in per_supplier) for i in range(1, 6)] if per_supplier else None,
        "notes": ["Sisa sampai sekarang menghitung semua penjualan dan setoran, bukan hanya periode ini."]
        + ([f"{unknown} barang laku belum punya Harga Beli, jadi setorannya belum bisa dihitung."] if unknown else [])
        if per_supplier else ["Tidak ada barang titipan yang laku atau disetor di periode ini."],
        "second": {
            "headers": ["Penitip", "Barang", "Laku", "Omzet (Rp)", "Harus disetor (Rp)"],
            "rows": per_item,
        } if per_item else None,
    }
    return key, label, [summary, sold_sheet, trx_sheet, consign_sheet]


def _shopping_sheet(db, tid: int, store: str, now: datetime) -> dict:
    rows, total, no_cost = [], 0, 0
    for n, it in enumerate(restock_items(db, tid), 1):
        cost, note = it["cost_price"], "Stok habis" if it["stock"] <= 0 else None
        subtotal = cost * it["suggested_qty"] if cost else None
        if it["supplier"]:
            # Barang titipan diisi penitip dan dibayar setelah laku, jadi bukan uang belanja
            subtotal, note = None, f"Titipan, hubungi {it['supplier']}"
        elif not cost:
            no_cost += 1
            note = "Harga Beli belum diisi"
        total += subtotal or 0
        rows.append([n, it["item_name"], it["category"], it["stock"], it["suggested_qty"], cost or None, subtotal, note])
    return {
        "title": "Daftar Belanja",
        "intro": [
            f"Daftar Belanja {store}", f"Dibuat {now:%d/%m/%Y %H:%M} WIB",
            "Jumlah beli adalah saran supaya stok cukup untuk 14 hari.",
        ],
        "headers": ["No", "Barang", "Kategori", "Sisa stok", "Jumlah beli", "Harga beli (Rp)", "Perkiraan biaya (Rp)", "Keterangan"],
        "rows": rows,
        "total": ["", "Total", None, None, None, None, total, None] if rows else None,
        "notes": ["Semua stok masih cukup, belum ada yang perlu dibeli."] if not rows
        else [f"{no_cost} barang belum punya Harga Beli, jadi belum masuk total."] if no_cost else [],
    }


# ── Menulis file ──

_HEAD_FILL = PatternFill("solid", start_color="FF15803D")
_TOTAL_FILL = PatternFill("solid", start_color="FFDCFCE7")
MAX_WIDTH = 60


def _as_text(cell) -> None:
    """Nama yang diawali "=" harus tetap jadi tulisan, bukan rumus yang dijalankan Excel."""
    if isinstance(cell.value, str) and cell.data_type == "f":
        cell.data_type = "s"


def _write_table(ws, row: int, table: dict) -> int:
    """Tulis judul kolom, isi, dan total mulai baris `row`. Mengembalikan baris kosong berikutnya."""
    # Kolom angka rata kanan, termasuk judulnya; nomor urut dan tulisan rata kiri
    numeric = {
        c for c, head in enumerate(table["headers"], 1)
        if head != "No" and any(isinstance(r[c - 1], (int, float)) for r in table["rows"])
    }
    lines = [(table["headers"], "head")] + [(r, "") for r in table["rows"]]
    lines += [(table["total"], "total")] if table.get("total") else []
    lines += [(r, "") for r in table.get("after", [])]
    for values, style in lines:
        for col, value in enumerate(values, 1):
            cell = ws.cell(row=row, column=col, value=value)
            _as_text(cell)
            long = isinstance(value, str) and len(value) > MAX_WIDTH - 5
            cell.alignment = Alignment(horizontal="right", vertical="top") if col in numeric \
                else Alignment(horizontal="left", vertical="top", indent=1, wrap_text=long)
            if long:
                height = 15 * math.ceil(len(value) / (MAX_WIDTH - 10))
                ws.row_dimensions[row].height = max(height, ws.row_dimensions[row].height or 0)
            if style == "head":
                cell.font, cell.fill = Font(bold=True, color="FFFFFFFF"), _HEAD_FILL
                continue
            if isinstance(value, datetime):
                cell.number_format = "dd/mm/yyyy hh:mm"
            elif isinstance(value, (int, float)):
                cell.number_format = "#,##0"
            if style == "total":
                cell.font, cell.fill = Font(bold=True), _TOTAL_FILL
        row += 1
    return row


def _to_xlsx(sheets: list[dict]) -> io.BytesIO:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for s in sheets:
        ws = wb.create_sheet(s["title"])
        ws.sheet_view.showGridLines = False
        row = 1
        for i, line in enumerate(s.get("intro", [])):
            cell = ws.cell(row=row, column=1, value=line)
            _as_text(cell)
            cell.font = Font(bold=True, size=14) if i == 0 else Font(color="FF64748B")
            row += 1
        row += 1 if s.get("intro") else 0
        head = row
        row = _write_table(ws, row, s)
        if not s.get("second") and not s.get("after"):
            ws.freeze_panes = ws.cell(row=head + 1, column=1)
            ws.print_title_rows = f"{head}:{head}"
            if s["rows"]:
                ws.auto_filter.ref = f"A{head}:{get_column_letter(len(s['headers']))}{head + len(s['rows'])}"
        for note in s.get("notes", []):
            ws.cell(row=row + 1, column=1, value=note).font = Font(italic=True, color="FF64748B")
            row += 1
        tables = [s]
        if s.get("second"):
            _write_table(ws, row + 2, s["second"])
            tables.append(s["second"])
        # Lebar kolom mengikuti isi tabel; judul dan catatan boleh melewati kolomnya
        for col in range(1, max(len(t["headers"]) for t in tables) + 1):
            longest = 0
            for t in tables:
                for r in [t["headers"], *t["rows"], *(t.get("after") or []), *([t["total"]] if t.get("total") else [])]:
                    v = r[col - 1] if col <= len(r) else None
                    text = f"{v:%d/%m/%Y %H:%M}" if isinstance(v, datetime) else f"{v:,}" if isinstance(v, int) else str(v or "")
                    longest = max(longest, len(text))
            ws.column_dimensions[get_column_letter(col)].width = min(max(longest + 4, 6), MAX_WIDTH)
        ws.page_setup.orientation = "landscape" if len(s["headers"]) > 5 else "portrait"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _to_csv(sheets: list[dict]) -> io.BytesIO:
    text = io.StringIO()
    writer = csv.writer(text)

    def clean(v):
        if isinstance(v, datetime):
            return f"{v:%Y-%m-%d %H:%M:%S}"
        return "'" + v if isinstance(v, str) and v[:1] in "=+-@" and v else v

    for s in sheets:
        writer.writerows([[line] for line in s.get("intro") or [s["title"]]])
        for t in (s, s.get("second")):
            if t:
                writer.writerow(t["headers"])
                body = [*t["rows"], *([t["total"]] if t.get("total") else []), *(t.get("after") or [])]
                writer.writerows([[clean(v) for v in r] for r in body])
                writer.writerow([])
    return io.BytesIO(text.getvalue().encode("utf-8-sig"))


def build_report_file(tid: int, period: str = "30d", kind: str = "penjualan", fmt: str = "xlsx") -> tuple[io.BytesIO, str, str]:
    """File siap kirim: (isi, nama file, caption). ValueError kalau pilihannya tidak dikenal."""
    if kind not in REPORT_KINDS:
        raise ValueError("Jenis file tidak dikenal. Gunakan: penjualan, belanja, atau stok.")
    if fmt not in ("xlsx", "csv") or (fmt == "csv" and kind != "penjualan"):
        raise ValueError("Format ekspor harus 'xlsx' atau 'csv' (csv hanya untuk laporan penjualan).")
    now = datetime.now()
    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.id == tid).first()
        store = tenant.store_name if tenant and tenant.store_name else f"Toko #{tid}"
        slug = safe_slug(store)
        if kind == "stok":
            return build_stock_xlsx(tid, sample=False), f"stok_{slug}_{now:%Y%m%d}.xlsx", f"📦 Daftar Stok {store}"
        if kind == "belanja":
            sheet = _shopping_sheet(db, tid, store, now)
            caption = f"🛒 Daftar Belanja {store}\n{len(sheet['rows'])} barang perlu dibeli"
            return _to_xlsx([sheet]), f"belanja_{slug}_{now:%Y%m%d}.xlsx", caption
        key, label, sheets = _sales_report(db, tid, store, period, now)
    finally:
        db.close()
    buf = _to_xlsx(sheets) if fmt == "xlsx" else _to_csv(sheets)
    return buf, f"laporan_{slug}_{key}_{now:%Y%m%d}.{fmt}", f"📊 Laporan Penjualan {store}\n{label}"


def build_stock_xlsx(tid: int, sample: bool = True) -> io.BytesIO:
    """Seluruh stok produk dalam format yang bisa diunggah lagi, atau contoh isi bila toko masih kosong."""
    db = SessionLocal()
    products = db.query(Product).filter(
        (Product.tenant_id == tid) | (Product.tenant_id == None)
    ).order_by(Product.category, Product.item_name).all()
    
    data = []
    if products:
        for p in products:
            cost_p = int(p.cost_price or 0)
            sell_p = int(p.price or 0)
            profit_rp = max(0, sell_p - cost_p) if cost_p > 0 else 0
            profit_pct = round((profit_rp / cost_p) * 100, 1) if cost_p > 0 else 0
            data.append({
                "SKU": p.sku or "",
                "Nama Produk": p.item_name,
                "Kategori": p.category or "Umum",
                "Harga Beli": cost_p,
                "Untung (Rp)": profit_rp,
                "Untung (%)": profit_pct,
                "Harga Jual": sell_p,
                "Stok": None if p.is_draft else (p.stock or 0),  # kosong = belum diisi
                "Konsinyasi": "Ya" if p.is_consignment else "Tidak",
                "Supplier": p.consignment_supplier or "",
            })
    else:
        data = [
            {"SKU": "", "Nama Produk": "Beras Rojolele 5kg", "Kategori": "Sembako", "Harga Beli": 68000, "Untung (Rp)": 7000, "Untung (%)": 10.3, "Harga Jual": 75000, "Stok": 20, "Konsinyasi": "Tidak", "Supplier": ""},
            {"SKU": "", "Nama Produk": "Risoles Bu Sari", "Kategori": "Makanan", "Harga Beli": 2000, "Untung (Rp)": 1000, "Untung (%)": 50.0, "Harga Jual": 3000, "Stok": 25, "Konsinyasi": "Ya", "Supplier": "Bu Sari"},
        ]
    db.close()
    
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Daftar Stok"
    headers_list = list(data[0].keys())
    if not products and not sample:
        data = []
    ws.append(headers_list)
    for row_dict in data:
        ws.append([row_dict[h] for h in headers_list])
        for cell in ws[ws.max_row]:
            _as_text(cell)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
