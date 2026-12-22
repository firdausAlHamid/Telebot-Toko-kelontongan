"""
simulation_service.py — Kejadian contoh untuk mode Simulasi (pesanan, chat, penjualan, stok menipis, momen).

Hanya berlaku di toko Simulasi. Semua data contoh ditandai: nota & pergerakan stok berawalan "SIM-",
chat memakai ID pelanggan khusus, momen memakai jenis "simulation". Reset hanya menghapus data bertanda itu dan mengembalikan stoknya,
jadi pesanan pelanggan sungguhan dan transaksi latihan yang dibuat sendiri tidak tersentuh.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from sqlalchemy import func, or_

from database import ChatRelayMessage, Product, SeasonalPeriod, StockMovement, Transaction, TransactionItem
from store_mode import SIM_TENANT_ID
from transaction_service import apply_sale_stock

SIM_PREFIX = "SIM-"
SIM_CUSTOMERS = {   # ID negatif di luar rentang ID tamu Mini App (-100000 s/d -999999)
    -8000001: "Rani (Simulasi)",
    -8000002: "Dimas (Simulasi)",
    -8000003: "Sari (Simulasi)",
}
QUESTIONS = (
    "Halo kak, {item} masih ada?",
    "Kak, {item} harganya berapa ya?",
    "Permisi kak, kalau mau ambil {item} malam ini masih buka?",
)
ANSWERS = ("Oke kak, makasih ya!", "Siap kak, nanti saya ke toko.", "Baik kak, saya pesan lewat aplikasi ya.")
SALES_PER_RUN = 10
LOW_STOCK_LEFT = 2
SIM_MOMENT = "simulation"   # SeasonalPeriod.phase_type untuk momen contoh
EXAM_NAME, NORMAL_NAME = "Pekan ujian (contoh)", "Pekan biasa (contoh)"
EXAM_WORDS = ("kopi", "mie", "pop mie", "aqua", "le minerale", "teh", "chitato", "silverqueen", "biskuit", "roti", "tolak angin")


class SimulationError(Exception):
    pass


def is_sim_customer(customer_id: int) -> bool:
    return int(customer_id or 0) in SIM_CUSTOMERS


def _sim_refs():
    ref = StockMovement.reference
    return or_(*(ref.like(f"{p}{SIM_PREFIX}%") for p in ("", "VOID-", "RESTORE-")))


def _products(db, min_stock: int) -> list:
    rows = db.query(Product).filter(
        Product.tenant_id == SIM_TENANT_ID, Product.is_draft.isnot(True),
        Product.price > 0, Product.stock >= min_stock,
    ).all()
    if not rows:
        raise SimulationError("Belum ada barang dengan stok cukup di toko Simulasi. Tambah stok dulu.")
    return rows


def _next_code(db, col, prefix: str) -> str:
    base = f"{prefix}{datetime.now():%y%m%d}-"
    used = [int(v[len(base):]) for (v,) in db.query(col).filter(col.like(f"{base}%")) if v[len(base):].isdigit()]
    return f"{base}{max(used, default=1000) + 1}"


def _sale(db, products: list, status: str, method: str, at: datetime, code: str = "") -> Transaction:
    picks = [(p, random.randint(1, 3)) for p in random.sample(products, min(len(products), random.randint(1, 3)))]
    total = sum(int(p.price) * q for p, q in picks)
    trx = Transaction(
        invoice_no=code or _next_code(db, Transaction.invoice_no, SIM_PREFIX), user_id=0, tenant_id=SIM_TENANT_ID,
        payment_method=method, is_itemized=True, total_amount=total, subtotal=total,
        grand_total=total, status=status, created_at=at,
    )
    db.add(trx)
    db.flush()
    for p, q in picks:
        db.add(TransactionItem(
            transaction_id=trx.id, product_id=p.id, product_name=p.item_name,
            unit_price=int(p.price), quantity=q, subtotal=int(p.price) * q,
        ))
    db.flush()
    return trx


def simulate_order(db, user_id: int) -> dict:
    trx = _sale(db, _products(db, 3), "diproses", "QRIS (Ambil Mandiri)", datetime.now())
    apply_sale_stock(db, trx, notes="Pesanan simulasi", created_by=user_id, strict=False)
    db.commit()
    return {"message": "Pesanan baru masuk. Coba tandai sudah diambil.", "tab": "pesanan", "invoice_no": trx.invoice_no}


def simulate_sales(db, user_id: int) -> dict:
    products = _products(db, 10)
    now = datetime.now()
    start = max(now.replace(hour=0, minute=0, second=0, microsecond=0), now - timedelta(hours=8))
    span = (now - start).total_seconds()
    for at in sorted(start + timedelta(seconds=random.uniform(0, span)) for _ in range(SALES_PER_RUN)):
        method = random.choice(("Tunai", "Tunai", "QRIS Toko"))
        trx = _sale(db, products, "completed", method, at)
        apply_sale_stock(db, trx, notes="Penjualan simulasi", created_by=user_id, strict=False)
    db.commit()
    return {"message": f"{SALES_PER_RUN} penjualan contoh ditambahkan ke laporan hari ini.", "tab": "ringkasan"}


def simulate_low_stock(db, user_id: int) -> dict:
    p = random.choice(_products(db, 6))
    qty = int(p.stock) - LOW_STOCK_LEFT
    p.stock = LOW_STOCK_LEFT
    db.add(StockMovement(
        product_id=p.id, tenant_id=SIM_TENANT_ID, movement_type="out", quantity=-qty,
        reference=_next_code(db, StockMovement.reference, f"{SIM_PREFIX}STOK-"),
        notes="Stok menipis (simulasi)", created_by=user_id,
    ))
    db.commit()
    return {"message": f"Stok {p.item_name} tinggal {LOW_STOCK_LEFT}. Coba tambah stoknya.", "tab": "stok"}


def simulate_chat(db, user_id: int) -> dict:
    cid, name = random.choice(list(SIM_CUSTOMERS.items()))
    item = random.choice(_products(db, 1)).item_name
    add_chat(db, cid, random.choice(QUESTIONS).format(item=item))
    db.commit()
    return {"message": f"{name} mengirim chat. Coba dibalas.", "tab": "chat"}


def add_chat(db, customer_id: int, text: str, delay: int = 0) -> None:
    db.add(ChatRelayMessage(
        tenant_id=SIM_TENANT_ID, customer_telegram_id=customer_id, customer_name=SIM_CUSTOMERS[customer_id],
        sender_role="customer", target_chat_id=0, telegram_message_id=0, message_text=text,
        is_read=False, created_at=datetime.now() + timedelta(seconds=delay),
    ))


def answer_staff(db, tenant_id: int, customer_id: int) -> None:
    """Pelanggan contoh menjawab setelah kasir membalas, sekali per pertanyaan."""
    if tenant_id != SIM_TENANT_ID or not is_sim_customer(customer_id):
        return
    last = (
        db.query(ChatRelayMessage)
        .filter(
            ChatRelayMessage.tenant_id == tenant_id, ChatRelayMessage.customer_telegram_id == customer_id,
            ChatRelayMessage.sender_role == "customer",
        )
        .order_by(ChatRelayMessage.id.desc()).first()
    )
    if last and last.message_text not in ANSWERS:
        add_chat(db, customer_id, random.choice(ANSWERS), delay=1)
        db.commit()


def simulate_moment(db, user_id: int) -> dict:
    """Dua pekan penjualan yang sudah lewat beserta dua momennya, supaya perbandingannya langsung bisa dilihat.

    Stok tidak dikurangi: penjualannya terjadi di masa lalu, dan stok sekarang adalah sisa setelahnya.
    """
    result = {"tab": "ringkasan", "sub": "siklus"}
    exam = _sim_moments(db).filter(SeasonalPeriod.name == EXAM_NAME).first()
    if exam:
        return {**result, "moment_id": exam.id, "message": "Contoh momennya sudah ada."}

    products = _products(db, 1)
    # Barang yang jauh lebih mahal (beras karungan, galon) dilewati: satu nota saja bisa membalik hasil contohnya
    typical = sorted(int(p.price) for p in products)[len(products) // 2]
    products = [p for p in products if int(p.price) <= typical * 3]
    snacks = [p for p in products if any(w in (p.item_name or "").lower() for w in EXAM_WORDS)] or products[:5]
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    base, number = _next_code(db, Transaction.invoice_no, SIM_PREFIX).rsplit("-", 1)
    number = int(number)
    for days_ago in range(14, 0, -1):
        in_exam = days_ago <= 7
        for _ in range(random.randint(11, 14) if in_exam else random.randint(4, 5)):
            pool = snacks if in_exam and random.random() < 0.8 else products
            at = today - timedelta(days=days_ago) + timedelta(minutes=random.randint(8 * 60, 22 * 60))
            _sale(db, pool, "completed", random.choice(("Tunai", "Tunai", "QRIS Toko")), at, code=f"{base}-{number}")
            number += 1

    day = today.date()
    _sim_moments(db).delete(synchronize_session=False)
    exam = SeasonalPeriod(name=EXAM_NAME, start_date=day - timedelta(days=7), end_date=day - timedelta(days=1))
    normal = SeasonalPeriod(name=NORMAL_NAME, start_date=day - timedelta(days=14), end_date=day - timedelta(days=8))
    for m in (exam, normal):
        m.tenant_id, m.phase_type, m.target_daily_revenue, m.is_active = SIM_TENANT_ID, SIM_MOMENT, 0, True
        db.add(m)
    db.commit()
    return {**result, "moment_id": exam.id, "message": "Pekan ujian dan pekan biasa siap dibandingkan."}


ACTIONS = {
    "order": simulate_order, "sales": simulate_sales, "low_stock": simulate_low_stock, "chat": simulate_chat,
    "moment": simulate_moment,
}


def _sim_trx(db):
    return db.query(Transaction).filter(
        Transaction.tenant_id == SIM_TENANT_ID, Transaction.invoice_no.like(f"{SIM_PREFIX}%"),
    )


def _sim_chats(db):
    return db.query(ChatRelayMessage).filter(
        ChatRelayMessage.tenant_id == SIM_TENANT_ID, ChatRelayMessage.customer_telegram_id.in_(list(SIM_CUSTOMERS)),
    )


def _sim_moments(db):
    return db.query(SeasonalPeriod).filter(
        SeasonalPeriod.tenant_id == SIM_TENANT_ID, SeasonalPeriod.phase_type == SIM_MOMENT,
    )


def count_simulated(db) -> int:
    stock = db.query(StockMovement).filter(
        StockMovement.tenant_id == SIM_TENANT_ID, StockMovement.reference.like(f"{SIM_PREFIX}STOK-%"),
    ).count()
    return _sim_trx(db).count() + _sim_chats(db).count() + _sim_moments(db).count() + stock


def reset_simulation(db) -> int:
    """Hapus semua data contoh dan kembalikan stok sebesar yang pernah diambil simulasi."""
    total = count_simulated(db)
    moves = db.query(StockMovement).filter(StockMovement.tenant_id == SIM_TENANT_ID, _sim_refs())
    net = (
        moves.with_entities(StockMovement.product_id, func.sum(StockMovement.quantity))
        .group_by(StockMovement.product_id).all()
    )
    for pid, qty in net:
        if qty:
            db.query(Product).filter(Product.id == pid, Product.tenant_id == SIM_TENANT_ID).update(
                {Product.stock: func.coalesce(Product.stock, 0) - int(qty)}, synchronize_session=False
            )
    moves.delete(synchronize_session=False)
    ids = [i for (i,) in _sim_trx(db).with_entities(Transaction.id)]
    if ids:
        db.query(TransactionItem).filter(TransactionItem.transaction_id.in_(ids)).delete(synchronize_session=False)
        db.query(Transaction).filter(Transaction.id.in_(ids)).delete(synchronize_session=False)
    _sim_chats(db).delete(synchronize_session=False)
    _sim_moments(db).delete(synchronize_session=False)
    db.commit()
    return total
