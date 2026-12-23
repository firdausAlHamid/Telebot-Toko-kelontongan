"""Pesanan online: stok ditahan, kode ambil terlindungi, nama dan catatan sampai ke kasir, chat, buka/tutup toko."""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient

import api_server
from api_server import app
from database import (
    BotUser, ChatRelayMessage, Product, QrisTransaction, SessionLocal, StockMovement,
    StoreSchedule, Tenant, Transaction, TransactionItem,
)
from store_service import apply_store_status, current_store_schedule
from transaction_service import UNPAID_REASON, mark_qris_terminal, settle_qris_paid

client = TestClient(app)
TID, BUYER, OTHER = 991, 880011, 880022
KASIR = {"X-Dev-Role": "kasir", "X-Tenant-Id": str(TID)}
OWNER = {"X-Dev-Role": "owner", "X-Tenant-Id": str(TID)}


def signed(user_id):
    """Data masuk Telegram yang tanda tangannya sah untuk token bot saat ini."""
    data = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id, "first_name": "Tes"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    key = hmac.new(b"WebAppData", api_server.BOT_TOKEN.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data": urlencode(data)}


async def fake_qris(order_id, amount, keterangan=""):
    return {
        "amount": amount, "amount_uniq": 0, "total_amount": amount, "status": "PENDING", "signature": "s",
        "qris_url": "x", "qris_image": "x",
        "expired_at": (datetime.now() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S"),
    }


class TestOnlineOrders(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(api_server.qris_service, "create_qris_transaction", fake_qris),
            patch.object(api_server, "_send_order_notifications", AsyncMock(return_value=None)),
            patch.object(api_server, "_notify_qris_paid", AsyncMock()),
        ]
        for p in self.patches:
            p.start()
        self.db = SessionLocal()
        self._clean()
        self.db.add(Tenant(id=TID, store_name="Toko Uji Pesanan", owner_id=1))
        self.db.flush()
        self.prod = Product(item_name="Kopi Uji", category="Minuman", price=5000, stock=2, tenant_id=TID)
        self.db.add_all([
            self.prod,
            BotUser(telegram_id=880001, role="owner", tenant_id=TID, is_active=True, full_name="Pemilik Uji"),
            BotUser(telegram_id=880002, role="kasir", tenant_id=TID, is_active=True, full_name="Kasir Uji"),
        ])
        self.db.commit()
        self.pid = self.prod.id
        self.db.rollback()

    def tearDown(self):
        self.db.rollback()
        for p in self.patches:
            p.stop()
        self._clean()
        self.db.close()

    def _clean(self):
        ids = [i for (i,) in self.db.query(Transaction.id).filter(Transaction.tenant_id == TID)]
        self.db.query(TransactionItem).filter(TransactionItem.transaction_id.in_(ids)).delete(synchronize_session=False)
        for m in (QrisTransaction, StockMovement, ChatRelayMessage, StoreSchedule, Transaction, Product, BotUser):
            self.db.query(m).filter(m.tenant_id == TID).delete(synchronize_session=False)
        self.db.query(Tenant).filter(Tenant.id == TID).delete(synchronize_session=False)
        self.db.commit()

    def order(self, qty=2, buyer=BUYER, **extra):
        return client.post("/api/mini/order", headers=signed(buyer) if buyer else {}, json={
            "tenant_id": TID, "items": [{"id": self.pid, "name": "x", "price": 1, "quantity": qty}],
            "customer_name": "Dewi", "payment_method": "qris", **extra,
        })

    def stock(self):
        self.db.rollback()  # baca data terbaru (MySQL menyimpan salinan per transaksi)
        return self.db.get(Product, self.pid).stock

    def trx(self, inv):
        self.db.rollback()
        return self.db.query(Transaction).filter(Transaction.invoice_no == inv).one()

    def qris(self, inv):
        self.db.rollback()
        return self.db.query(QrisTransaction).filter(QrisTransaction.invoice_no == inv).one()

    def qris_id(self, inv):
        return self.qris(inv).order_id

    def test_stock_is_held_until_pickup(self):
        first = self.order()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.stock(), 0)
        self.assertEqual(self.order(1, OTHER).status_code, 400)
        sale = client.post("/api/pos/checkout", headers=KASIR, json={
            "tenant_id": TID, "items": [{"id": self.pid, "name": "x", "price": 1, "quantity": 1}]})
        self.assertEqual(sale.status_code, 400)

        inv = first.json()["invoice_no"]
        self.assertTrue(settle_qris_paid(self.qris_id(inv))["ok"])
        done = client.put(f"/api/pos/orders/{self.trx(inv).id}/status", headers=KASIR, json={"status": "completed"})
        self.assertEqual(done.status_code, 200)
        self.assertEqual(self.stock(), 0)  # tidak terpotong dua kali

    def test_failed_order_leaves_nothing_behind(self):
        self.assertEqual(self.order(3).status_code, 400)
        self.assertEqual(self.stock(), 2)
        self.assertEqual(self.db.query(Transaction).filter(Transaction.tenant_id == TID).count(), 0)

    def test_cancel_and_expiry_release_stock(self):
        inv = self.order().json()["invoice_no"]
        self.assertEqual(client.post(f"/api/mini/customer/orders/{inv}/cancel", headers=signed(OTHER)).status_code, 403)
        self.assertEqual(client.post(f"/api/mini/customer/orders/{inv}/cancel", headers=signed(BUYER)).status_code, 200)
        self.assertEqual(self.stock(), 2)

        inv = self.order().json()["invoice_no"]
        qt = self.qris(inv)
        with patch.object(api_server, "_confirm_paid_with_klikqris", AsyncMock(return_value=None)):
            asyncio.run(api_server._release_unpaid_orders())
            self.assertEqual(self.trx(inv).status, "pending")  # belum lewat batas bayar
            qt.expired_at = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            self.db.commit()
            asyncio.run(api_server._release_unpaid_orders())
        self.assertEqual((self.trx(inv).status, self.trx(inv).void_reason, self.stock()), ("cancelled", UNPAID_REASON, 2))
        mine = client.get(f"/api/mini/customer/orders?tenant_id={TID}", headers=signed(BUYER)).json()["orders"]
        self.assertIn("Pembayaran Kedaluwarsa", [o["status_label"] for o in mine])

    def test_expired_but_paid_order_is_kept(self):
        inv = self.order().json()["invoice_no"]
        qt = self.qris(inv)
        qt.expired_at = "2020-01-01 00:00:00"
        self.db.commit()
        with patch.object(api_server, "_confirm_paid_with_klikqris", AsyncMock(return_value={"paid_at": None})):
            asyncio.run(api_server._release_unpaid_orders())
        self.assertEqual((self.trx(inv).status, self.stock()), ("diproses", 0))

    def test_payment_after_cancel_reactivates_order(self):
        inv = self.order().json()["invoice_no"]
        oid = self.qris_id(inv)
        mark_qris_terminal(oid, "EXPIRED")
        self.assertEqual(self.stock(), 2)
        settle_qris_paid(oid)
        self.assertEqual((self.trx(inv).status, self.stock()), ("diproses", 0))
        settle_qris_paid(oid)
        self.assertEqual(self.stock(), 0)

    def test_pickup_code_needs_proof_of_ownership(self):
        inv = self.order(1).json()["invoice_no"]
        url = f"/api/mini/customer/orders?tenant_id={TID}&invoices="
        self.assertEqual(client.get(url + inv).json()["orders"], [])
        self.assertEqual(client.get(url + inv, headers=signed(OTHER)).json()["orders"], [])
        self.assertEqual(client.get(url + inv + "~salah").json()["orders"], [])
        self.assertEqual(len(client.get(url, headers=signed(BUYER)).json()["orders"]), 1)
        self.assertIn(client.post(f"/api/mini/customer/orders/{inv}/confirm-pickup").status_code, (404, 405))

        guest = self.order(1, None).json()
        found = client.get(f"{url}{guest['invoice_no']}~{guest['order_key']}").json()["orders"]
        self.assertEqual(found[0]["pickup_code"], guest["pickup_code"])
        cancel = f"/api/mini/customer/orders/{guest['invoice_no']}/cancel"
        self.assertEqual(client.post(cancel).status_code, 403)
        self.assertEqual(client.post(f"{cancel}?key={guest['order_key']}").status_code, 200)

    def test_public_order_uses_signed_identity(self):
        with patch.object(api_server, "_is_local_dev_request", return_value=False):
            res = self.order(1, None, telegram_user={"id": BUYER})
            self.assertEqual(self.trx(res.json()["invoice_no"]).user_id, 0)
            self.assertEqual(self.order(1, OTHER, telegram_user={"id": BUYER}).status_code, 200)
            self.assertEqual(self.order(1, BUYER, payment_method="cod").status_code, 400)

    def test_name_and_note_reach_the_cashier(self):
        self.order(1, notes="Bungkus kado")
        row = client.get(f"/api/pos/orders?tenant_id={TID}&source=customer", headers=KASIR).json()["orders"][0]
        self.assertEqual((row["customer_name"], row["notes"]), ("Dewi", "Bungkus kado"))

    def test_new_chats_show_after_many_messages(self):
        start = datetime.now() - timedelta(days=9)
        for i in range(400):
            for staff in (1, 2):
                self.db.add(ChatRelayMessage(
                    tenant_id=TID, customer_telegram_id=5000 + i % 20, customer_name=f"P{i % 20}", sender_role="customer",
                    target_chat_id=staff, telegram_message_id=1, message_text=f"lama {i}", is_read=True,
                    created_at=start + timedelta(minutes=i)))
        for staff in (1, 2):
            self.db.add(ChatRelayMessage(
                tenant_id=TID, customer_telegram_id=7777, customer_name="Baru", sender_role="customer", target_chat_id=staff,
                telegram_message_id=1, message_text="halo", is_read=False, created_at=datetime.now()))
        self.db.commit()
        data = client.get(f"/api/mini/kasir-chats?tenant_id={TID}", headers=KASIR).json()
        self.assertEqual((data["threads"][0]["customer_name"], data["total_threads"], data["unread_total"]), ("Baru", 21, 1))
        room = client.get(f"/api/mini/kasir-chats?tenant_id={TID}&customer_id=5000&mark_read=false", headers=KASIR).json()
        self.assertEqual(room["messages"][-1]["message_text"], "lama 380")

    def test_store_stays_closed_and_keeps_planned_holidays(self):
        today = date.today()
        self.db.add(StoreSchedule(tenant_id=TID, start_date=today + timedelta(days=20), end_date=today + timedelta(days=25),
                                  status="Tutup", reason="Libur Lebaran", is_active=True))
        self.db.commit()
        apply_store_status(TID, "Tutup", "Pulang kampung")
        self.db.rollback()
        row = current_store_schedule(self.db, TID)
        self.assertEqual(row.reason, "Pulang kampung")
        self.assertGreater(row.end_date, today + timedelta(days=3650))
        self.assertEqual(self.order(1).status_code, 403)
        apply_store_status(TID, "Buka", "")
        self.db.rollback()
        self.assertIsNone(current_store_schedule(self.db, TID))
        active = self.db.query(StoreSchedule).filter_by(tenant_id=TID, is_active=True).all()
        self.assertEqual([s.reason for s in active], ["Libur Lebaran"])

    def test_reports_are_for_the_owner(self):
        for path in ("financial-ledger", "consignment-report", "report/export"):
            self.assertEqual(client.get(f"/api/mini/{path}?tenant_id={TID}", headers=KASIR).status_code, 403, path)
            self.assertEqual(client.get(f"/api/mini/{path}?tenant_id={TID}", headers=OWNER).status_code, 200, path)

    def _sale(self, inv, method="TUNAI", days_ago=0):
        self.db.rollback()
        t = Transaction(invoice_no=inv, tenant_id=TID, user_id=880002, payment_method=method, subtotal=5000,
                        grand_total=5000, status="completed", created_at=datetime.now() - timedelta(days=days_ago))
        self.db.add(t)
        self.db.flush()
        self.db.add(TransactionItem(transaction_id=t.id, product_id=self.pid, product_name="Kopi <Uji>",
                                    unit_price=5000, quantity=1, subtotal=5000))
        self.db.flush()
        api_server.apply_sale_stock(self.db, t)
        self.db.commit()

    def test_kasir_voids_todays_sale_and_owner_is_told(self):
        import store_service

        self._sale("TRX-UJI-BATAL")
        self.assertEqual(self.stock(), 1)
        url = "/api/pos/transactions/TRX-UJI-BATAL/void"
        with patch.object(store_service, "_tg_send", AsyncMock()) as send:
            self.assertEqual(client.post(url, headers=KASIR).status_code, 200)
            told = {c.args[0] for c in send.await_args_list}
            self.assertIn(880001, told)
            self.assertNotIn(880002, told)
            self.assertIn("Kopi &lt;Uji&gt; x1", send.await_args_list[0].args[1])
            send.reset_mock()
            self.assertEqual(client.post(url, headers=KASIR).status_code, 400)
            send.assert_not_awaited()
        self.assertEqual((self.trx("TRX-UJI-BATAL").status, self.stock()), ("voided", 2))
        self.assertIn("kasir", self.trx("TRX-UJI-BATAL").void_reason)
        self.assertEqual(client.post(url.replace("void", "restore"), headers=KASIR).status_code, 403)

    def test_kasir_cannot_void_old_or_online_sale(self):
        self._sale("TRX-UJI-LAMA", days_ago=1)
        self._sale("TRX-UJI-ONLINE", method="QRIS (Ambil Mandiri)")
        rows = client.get(f"/api/pos/transactions/recent?tenant_id={TID}", headers=KASIR).json()["transactions"]
        self.assertEqual([r["kasir_can_void"] for r in rows], [False, False])
        for inv in ("TRX-UJI-LAMA", "TRX-UJI-ONLINE"):
            url = f"/api/pos/transactions/{inv}/void"
            self.assertEqual(client.post(url, headers=KASIR).status_code, 403)
            self.assertEqual(self.trx(inv).status, "completed")
            with patch("store_service._tg_send", AsyncMock()) as send:
                self.assertEqual(client.post(url, headers=OWNER).status_code, 200)
                send.assert_not_awaited()
        self.assertEqual(self.stock(), 2)

if __name__ == "__main__":
    unittest.main()
