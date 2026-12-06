import os
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api_server import app, AuthUser, get_current_user
from database import SessionLocal, Product, Tenant, StockMovement
from receipt_generator import generate_receipt_image
from sku_service import generate_unique_sku, find_similar_products, ensure_product_skus


client = TestClient(app)
BASE_DIR = Path(__file__).resolve().parent.parent


def _override_owner():
    return AuthUser(telegram_id=9276505257, role="owner", tenant_id=1, full_name="Owner Test")


def _override_kasir():
    return AuthUser(telegram_id=888888888, role="kasir", tenant_id=1, full_name="Kasir Test")


def test_unique_sku_and_duplicate_warning():
    """1. Every product gets a unique SKU and duplicate/similar names trigger warning/409."""
    app.dependency_overrides[get_current_user] = _override_owner
    db = SessionLocal()
    created_ids = []
    try:
        # First product
        res1 = client.post(
            "/api/mini/product",
            json={
                "item_name": "Produk Uji Unik Zx9182 500ml",
                "category": "Minuman",
                "price": 15000,
                "stock": 10,
                "tenant_id": 1,
                "allow_duplicate": False,
            },
        )
        assert res1.status_code == 200, res1.text
        d1 = res1.json()
        assert d1["product"]["sku"]
        created_ids.append(d1["product"]["id"])

        # Similar product with allow_duplicate=False -> 409 warning
        res2 = client.post(
            "/api/mini/product",
            json={
                "item_name": "Produk Uji Unik Zx9182",
                "category": "Minuman",
                "price": 15500,
                "stock": 5,
                "tenant_id": 1,
                "allow_duplicate": False,
            },
        )
        assert res2.status_code == 409, res2.text
        assert res2.json()["detail"]["similar_products"]

        # Similar product with allow_duplicate=True -> 200 with unique SKU + warning
        res3 = client.post(
            "/api/mini/product",
            json={
                "item_name": "Produk Uji Unik Zx9182",
                "category": "Minuman",
                "price": 15500,
                "stock": 5,
                "tenant_id": 1,
                "allow_duplicate": True,
            },
        )
        assert res3.status_code == 200, res3.text
        d3 = res3.json()
        assert d3["product"]["sku"]
        assert d3["product"]["sku"] != d1["product"]["sku"]
        assert d3["warning"]
        created_ids.append(d3["product"]["id"])

        # Duplicate custom SKU -> 400
        res4 = client.post(
            "/api/mini/product",
            json={
                "item_name": "Item Berbeda Total Qw4421",
                "category": "Minuman",
                "price": 5000,
                "stock": 1,
                "tenant_id": 1,
                "sku": d1["product"]["sku"],
            },
        )
        assert res4.status_code == 400

        # Check-duplicate endpoint
        chk = client.get("/api/mini/product/check-duplicate", params={"name": "Produk Uji Unik Zx9182", "tenant_id": 1})
        assert chk.status_code == 200
        assert chk.json()["has_similar"] is True

        # Next-SKU auto-increment preview endpoint
        nxt = client.get("/api/mini/product/next-sku", params={"name": "Produk Uji Unik Zx9182", "category": "Minuman", "tenant_id": 1})
        assert nxt.status_code == 200
        assert nxt.json()["sku"].startswith("MIN-PRO-")

        # Read: search by SKU in catalog
        cat_res = client.get("/api/mini/catalog", params={"tenant_id": 1, "q": d1["product"]["sku"]})
        assert cat_res.status_code == 200
        assert any(p["id"] == d1["product"]["id"] for p in cat_res.json()["products"])

        # Update (PUT): conflict SKU -> 400
        upd_conflict = client.put(
            f"/api/mini/product/{d3['product']['id']}",
            json={
                "item_name": "Produk Uji Unik Zx9182 Updated",
                "category": "Minuman",
                "price": 16000,
                "stock": 8,
                "sku": d1["product"]["sku"],
                "allow_duplicate": True,
            },
        )
        assert upd_conflict.status_code == 400

        # Update (PUT): valid SKU update -> 200
        upd_ok = client.put(
            f"/api/mini/product/{d3['product']['id']}",
            json={
                "item_name": "Produk Uji Unik Zx9182 Edited",
                "category": "Minuman",
                "price": 16000,
                "stock": 8,
                "sku": "SKU-TEST-CUSTOM-9981",
                "allow_duplicate": True,
            },
        )
        assert upd_ok.status_code == 200
        assert upd_ok.json()["product"]["sku"] == "SKU-TEST-CUSTOM-9981"

        # Delete (DELETE): Owner deletes product
        del_res = client.delete(f"/api/mini/product/{d3['product']['id']}")
        assert del_res.status_code == 200
        created_ids.remove(d3["product"]["id"])
    finally:
        app.dependency_overrides.clear()
        if created_ids:
            db.query(StockMovement).filter(StockMovement.product_id.in_(created_ids)).delete(synchronize_session=False)
            db.query(Product).filter(Product.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_receipt_uses_telegram_not_whatsapp():
    """2. Receipt QR code is Telegram (no WhatsApp QR)."""
    src = (BASE_DIR / "receipt_generator.py").read_text(encoding="utf-8")
    assert "Hubungi Kami via Telegram" in src
    assert "https://t.me/" in src
    assert "wa.me" not in src
    assert "Hubungi Kami via WhatsApp" not in src

    img_io = generate_receipt_image(
        trx_no="INV-TEST-001",
        date_str="26 November 2026 22:00:00",
        cart_items=[(1, "Beras 5kg", 65000, 1)],
        total=65000,
        payment_method="TUNAI",
        telegram_username="tokociamis_bot",
    )
    data = img_io.getvalue()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")


def test_dynamic_light_dark_mode_css():
    """5. Light/dark mode CSS handles inputs, selects, textareas, and options dynamically."""
    html = (BASE_DIR / "miniapp" / "dashboard.html").read_text(encoding="utf-8")
    assert "body.light-mode .custom-input" in html
    assert "body.light-mode select option" in html
    assert "color-scheme: light;" in html
    assert 'id="m-prod-cat" class="custom-input" style="background:#1c2738;"' not in html
    assert 'id="sku-directory-tbody"' in html
    assert 'id="m-prod-sku-ref-select"' in html
    assert 'id="m-prod-name-warning"' in html
    assert 'id="m-prod-sku-error"' in html
    assert 'id="edit-prod-sku"' in html


def test_owner_can_generate_kasir_token():
    """6. Owner can generate kasir token; kasir cannot."""
    app.dependency_overrides[get_current_user] = _override_owner
    try:
        res_owner = client.post("/api/mini/generate-kasir-token")
        assert res_owner.status_code == 200, res_owner.text
        data = res_owner.json()
        assert data["success"] is True
        assert data["token"].startswith("POS-KASIR-")
    finally:
        app.dependency_overrides.clear()

    app.dependency_overrides[get_current_user] = _override_kasir
    try:
        res_kasir = client.post("/api/mini/generate-kasir-token")
        assert res_kasir.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_qris_photo_sync():
    """7. Store QRIS photo updates immediately and clears when deleted; frontend disables cache."""
    db = SessionLocal()
    tenant = db.query(Tenant).filter(Tenant.id == 1).first()
    orig_qris = tenant.qris_image_url if tenant else None
    db.close()

    app.dependency_overrides[get_current_user] = _override_owner
    try:
        res_set = client.post(
            "/api/mini/store-qris",
            json={"tenant_id": 1, "qris_image_url": "/uploads/test_qris_v2.png"},
        )
        assert res_set.status_code == 200
        assert res_set.json()["qris_image_url"] == "/uploads/test_qris_v2.png"

        info = client.get("/api/mini/store-info", params={"tenant_id": 1})
        assert info.status_code == 200
        assert info.json()["qris_image_url"] == "/uploads/test_qris_v2.png"

        # Restore
        client.post(
            "/api/mini/store-qris",
            json={"tenant_id": 1, "qris_image_url": orig_qris},
        )
    finally:
        app.dependency_overrides.clear()

    dash_html = (BASE_DIR / "miniapp" / "dashboard.html").read_text(encoding="utf-8")
    idx_html = (BASE_DIR / "miniapp" / "index.html").read_text(encoding="utf-8")
    assert "cache: 'no-store'" in dash_html
    assert "cache: 'no-store'" in idx_html
    assert "(currentDataMode === 'asli') ? 1 : 6" in dash_html
    assert "(currentDataMode === 'asli') ? 1 : 6" in idx_html
    assert "quickAddStock(" in dash_html


def test_ocr_save_batch_sku_matching():
    """OCR save-batch updates existing SKU stock when matched and assigns unique SKU for new products."""
    app.dependency_overrides[get_current_user] = _override_owner
    db = SessionLocal()
    created_ids = []
    try:
        # 1. Create an existing product
        r1 = client.post(
            "/api/mini/product",
            json={
                "item_name": "Produk OCR Uji Exist 771",
                "category": "Sembako",
                "price": 12000,
                "stock": 5,
                "tenant_id": 1,
                "allow_duplicate": True,
            },
        )
        assert r1.status_code == 200
        exist_prod = r1.json()["product"]
        created_ids.append(exist_prod["id"])

        # 2. Save batch with 1 existing target_product_id + 1 brand new product
        batch = client.post(
            "/api/mini/stock/save-batch",
            json={
                "tenant_id": 1,
                "items": [
                    {
                        "name": "Produk OCR Uji Exist 771",
                        "category": "Sembako",
                        "price": 12000,
                        "stock": 10,
                        "target_product_id": exist_prod["id"],
                        "create_new": False,
                    },
                    {
                        "name": "Produk OCR Uji Baru 882",
                        "category": "Minuman",
                        "price": 5000,
                        "stock": 20,
                        "create_new": True,
                    },
                ],
            },
        )
        assert batch.status_code == 200, batch.text
        bdata = batch.json()
        assert bdata["updated"] == 1
        assert bdata["added"] == 1
        assert bdata["updated_skus"][0]["sku"] == exist_prod["sku"]
        assert bdata["updated_skus"][0]["stock"] == 15
        assert "MIN-PRO-" in bdata["created_skus"][0]["sku"]

        new_p = db.query(Product).filter(Product.sku == bdata["created_skus"][0]["sku"]).first()
        assert new_p is not None
        created_ids.append(new_p.id)

        # 3. Verify save-batch REJECTS mismatched SKU (name != target product) with 400
        bad_mismatch = client.post(
            "/api/mini/stock/save-batch",
            json={
                "tenant_id": 1,
                "items": [
                    {
                        "name": "Sabun Mandi Lifebuoy 100g",
                        "category": "Kebersihan",
                        "price": 5000,
                        "stock": 5,
                        "target_product_id": exist_prod["id"],
                        "create_new": False,
                    }
                ],
            },
        )
        assert bad_mismatch.status_code == 400, bad_mismatch.text

        # 4. Verify save-batch REJECTS create_new=True when exact product name already exists
        bad_dup = client.post(
            "/api/mini/stock/save-batch",
            json={
                "tenant_id": 1,
                "items": [
                    {
                        "name": "Produk OCR Uji Exist 771",
                        "category": "Sembako",
                        "price": 12000,
                        "stock": 5,
                        "create_new": True,
                    }
                ],
            },
        )
        assert bad_dup.status_code == 400, bad_dup.text

        # 5. Verify StockMovement logs endpoint records user, item, SKU, qty, timestamp
        logs_res = client.get("/api/mini/stock/logs", params={"tenant_id": 1})
        assert logs_res.status_code == 200, logs_res.text
        logs = logs_res.json()["logs"]
        assert any(l["sku"] == exist_prod["sku"] and l["quantity"] == 10 and l["user_name"] for l in logs)
        assert any(l["sku"] == new_p.sku and l["quantity"] == 20 and l["timestamp"] for l in logs)
    finally:
        app.dependency_overrides.clear()
        if created_ids:
            db.query(StockMovement).filter(StockMovement.product_id.in_(created_ids)).delete(synchronize_session=False)
            db.query(Product).filter(Product.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_consignment_and_cost_margin_report():
    """Consignment supplier validation, cost_price/price saving, and consignment profit report."""
    app.dependency_overrides[get_current_user] = _override_owner
    db = SessionLocal()
    created_ids = []
    try:
        # 1. Missing supplier when is_consignment=True -> 400
        bad = client.post(
            "/api/mini/product",
            json={
                "item_name": "Kue Titipan Tanpa Supplier",
                "category": "Makanan",
                "price": 5000,
                "cost_price": 4000,
                "stock": 10,
                "tenant_id": 1,
                "is_consignment": True,
                "consignment_supplier": "",
                "allow_duplicate": True,
            },
        )
        assert bad.status_code == 400

        # 2. Two products from same supplier "Bu Sari Test"
        for nm, cost, sell in [("Risoles Bu Sari Test", 2000, 3000), ("Lumpia Bu Sari Test", 2500, 3500)]:
            r = client.post(
                "/api/mini/product",
                json={
                    "item_name": nm,
                    "category": "Makanan",
                    "price": sell,
                    "cost_price": cost,
                    "stock": 20,
                    "tenant_id": 1,
                    "is_consignment": True,
                    "consignment_supplier": "Bu Sari Test",
                    "allow_duplicate": True,
                },
            )
            assert r.status_code == 200, r.text
            p = r.json()["product"]
            assert p["cost_price"] == cost
            assert p["is_consignment"] is True
            assert p["consignment_supplier"] == "Bu Sari Test"
            created_ids.append(p["id"])

        # 3. Consignment report groups both products under "Bu Sari Test"
        rep = client.get("/api/mini/consignment-report", params={"tenant_id": 1})
        assert rep.status_code == 200, rep.text
        rdata = rep.json()
        assert "overall" in rdata
        bu_sari = next((s for s in rdata["suppliers"] if s["supplier_name"] == "Bu Sari Test"), None)
        assert bu_sari is not None
        assert bu_sari["product_count"] == 2
        assert bu_sari["total_stock"] == 40
    finally:
        app.dependency_overrides.clear()
        if created_ids:
            db.query(StockMovement).filter(StockMovement.product_id.in_(created_ids)).delete(synchronize_session=False)
            db.query(Product).filter(Product.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_excel_export_import_consignment_and_validation():
    """Excel export/import supports Harga Beli, Untung (% / Rp), Harga Jual, Konsinyasi, Supplier & strict numeric checks."""
    import io
    import openpyxl

    app.dependency_overrides[get_current_user] = _override_owner
    db = SessionLocal()
    created_ids = []
    try:
        # 1. Export Excel includes new columns
        exp = client.get("/api/mini/stock/export-excel", params={"tenant_id": 1})
        assert exp.status_code == 200, exp.text
        wb_exp = openpyxl.load_workbook(io.BytesIO(exp.content))
        ws_exp = wb_exp.active
        headers_row = [cell.value for cell in ws_exp[1]]
        for col in ["SKU", "Nama Produk", "Harga Beli", "Untung (Rp)", "Untung (%)", "Harga Jual", "Stok", "Konsinyasi", "Supplier"]:
            assert col in headers_row, f"Missing column {col} in {headers_row}"

        # 2. Import valid Excel with Harga Beli + Untung (%) auto-calculating Harga Jual
        wb_ok = openpyxl.Workbook()
        ws_ok = wb_ok.active
        ws_ok.append(["SKU", "Nama Produk", "Kategori", "Harga Beli", "Untung (%)", "Harga Jual", "Stok", "Konsinyasi", "Supplier"])
        ws_ok.append(["", "Kue Excel Uji 901", "Kue & Snack", 4000, 25, 0, 15, "Ya", "Supplier Excel Test"])
        buf_ok = io.BytesIO()
        wb_ok.save(buf_ok)
        buf_ok.seek(0)

        imp_ok = client.post(
            "/api/mini/stock/import-excel?tenant_id=1&mode=update",
            files={"file": ("test_ok.xlsx", buf_ok.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert imp_ok.status_code == 200, imp_ok.text
        prod = db.query(Product).filter(Product.tenant_id == 1, Product.item_name == "Kue Excel Uji 901").first()
        assert prod is not None
        created_ids.append(prod.id)
        assert prod.cost_price == 4000
        assert prod.price == 5000  # 4000 * 1.25
        assert prod.stock == 15
        assert prod.is_consignment is True
        assert prod.consignment_supplier == "Supplier Excel Test"

        # 3. Reject letters in numeric column
        wb_bad_num = openpyxl.Workbook()
        ws_bad_num = wb_bad_num.active
        ws_bad_num.append(["Nama Produk", "Kategori", "Harga Beli", "Harga Jual", "Stok"])
        ws_bad_num.append(["Produk Huruf", "Sembako", "empatribu", 5000, 10])
        buf_bad = io.BytesIO()
        wb_bad_num.save(buf_bad)
        buf_bad.seek(0)

        imp_bad = client.post(
            "/api/mini/stock/import-excel?tenant_id=1&mode=update",
            files={"file": ("test_bad.xlsx", buf_bad.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert imp_bad.status_code == 400, imp_bad.text

        # 4. Reject consignment without supplier
        wb_bad_sup = openpyxl.Workbook()
        ws_bad_sup = wb_bad_sup.active
        ws_bad_sup.append(["Nama Produk", "Kategori", "Harga Beli", "Harga Jual", "Stok", "Konsinyasi", "Supplier"])
        ws_bad_sup.append(["Produk Tanpa Sup", "Makanan", 3000, 4000, 5, "Ya", ""])
        buf_sup = io.BytesIO()
        wb_bad_sup.save(buf_sup)
        buf_sup.seek(0)

        imp_sup = client.post(
            "/api/mini/stock/import-excel?tenant_id=1&mode=update",
            files={"file": ("test_sup.xlsx", buf_sup.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert imp_sup.status_code == 400, imp_sup.text
    finally:
        app.dependency_overrides.clear()
        if created_ids:
            db.query(StockMovement).filter(StockMovement.product_id.in_(created_ids)).delete(synchronize_session=False)
            db.query(Product).filter(Product.id.in_(created_ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_consignment_supplier_detail_and_logs():
    """Supplier detail endpoint returns summary, products, and combined in/out logs (Simulasi tenant 6)."""
    app.dependency_overrides[get_current_user] = _override_owner
    try:
        res = client.get("/api/mini/consignment-supplier/Bu%20Sari", params={"tenant_id": 6})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["supplier_name"] == "Bu Sari"
        assert data["summary"]["product_count"] >= 3
        assert len(data["products"]) >= 3
        log_types = {l["type"] for l in data["logs"]}
        assert "in" in log_types
        assert "out" in log_types
    finally:
        app.dependency_overrides.clear()
