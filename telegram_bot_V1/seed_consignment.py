"""
Idempotent seeder for consignment suppliers, products, stock movements, and sample transactions.
"""
from datetime import datetime, timedelta
from database import SessionLocal, Product, StockMovement, Transaction, TransactionItem
from sku_service import generate_unique_sku


SEED_SUPPLIERS = [
    {
        "supplier": "Bu Sari",
        "products": [
            {
                "item_name": "Kue Lapis Legit Bu Sari",
                "category": "Kue & Snack",
                "subcategory": "Kue Basah",
                "cost_price": 4000,
                "price": 5500,
                "stock": 25,
                "qty_sold": 12,
                "initial_in": 37,
            },
            {
                "item_name": "Risoles Mayo Bu Sari",
                "category": "Kue & Snack",
                "subcategory": "Gorengan",
                "cost_price": 2500,
                "price": 3500,
                "stock": 18,
                "qty_sold": 15,
                "initial_in": 33,
            },
            {
                "item_name": "Lemper Ayam Bu Sari",
                "category": "Kue & Snack",
                "subcategory": "Kue Basah",
                "cost_price": 2000,
                "price": 3000,
                "stock": 20,
                "qty_sold": 10,
                "initial_in": 30,
            },
        ],
    },
    {
        "supplier": "Pak Budi",
        "products": [
            {
                "item_name": "Nasi Uduk Bungkus Pak Budi",
                "category": "Makanan Berat",
                "subcategory": "Sarapan",
                "cost_price": 7000,
                "price": 9000,
                "stock": 10,
                "qty_sold": 20,
                "initial_in": 30,
            },
            {
                "item_name": "Pecel Madiun Pak Budi",
                "category": "Makanan Berat",
                "subcategory": "Sarapan",
                "cost_price": 8000,
                "price": 11000,
                "stock": 8,
                "qty_sold": 14,
                "initial_in": 22,
            },
        ],
    },
    {
        "supplier": "UMKM Keripik Ciamis",
        "products": [
            {
                "item_name": "Keripik Singkong Balado 150g",
                "category": "Kue & Snack",
                "subcategory": "Keripik",
                "cost_price": 6500,
                "price": 9000,
                "stock": 30,
                "qty_sold": 18,
                "initial_in": 48,
            },
            {
                "item_name": "Basreng Pedas Daun Jeruk",
                "category": "Kue & Snack",
                "subcategory": "Keripik",
                "cost_price": 7500,
                "price": 10000,
                "stock": 22,
                "qty_sold": 9,
                "initial_in": 31,
            },
        ],
    },
]


def seed_for_tenant(db, tenant_id: int) -> dict:
    now = datetime.now()
    created_products = 0
    created_movements = 0
    created_transactions = 0

    for sup_idx, sup in enumerate(SEED_SUPPLIERS):
        supplier_name = sup["supplier"]
        sold_items_for_tx = []

        for p_idx, p_data in enumerate(sup["products"]):
            existing = (
                db.query(Product)
                .filter(
                    Product.tenant_id == tenant_id,
                    Product.item_name == p_data["item_name"],
                    Product.consignment_supplier == supplier_name,
                )
                .first()
            )
            if existing:
                # Ensure fields stay consistent if previously seeded
                existing.is_consignment = True
                existing.cost_price = p_data["cost_price"]
                existing.price = p_data["price"]
                prod = existing
            else:
                sku = generate_unique_sku(
                    db, p_data["item_name"], category=p_data["category"], tenant_id=tenant_id
                )
                prod = Product(
                    tenant_id=tenant_id,
                    sku=sku,
                    category=p_data["category"],
                    subcategory=p_data["subcategory"],
                    item_name=p_data["item_name"],
                    cost_price=p_data["cost_price"],
                    price=p_data["price"],
                    stock=p_data["stock"],
                    is_consignment=True,
                    consignment_supplier=supplier_name,
                )
                db.add(prod)
                db.flush()
                created_products += 1

                # Initial stock-in movement
                mv_in = StockMovement(
                    product_id=prod.id,
                    tenant_id=tenant_id,
                    movement_type="in",
                    quantity=p_data["initial_in"],
                    created_by=f"Seeder ({supplier_name})",
                    created_at=now - timedelta(days=3 - sup_idx, hours=p_idx + 1),
                )
                db.add(mv_in)
                created_movements += 1

                sold_items_for_tx.append((prod, p_data["qty_sold"]))

        if sold_items_for_tx:
            inv_no = f"INV-SEED-T{tenant_id}-{sup_idx + 1}"
            existing_tx = (
                db.query(Transaction)
                .filter(Transaction.tenant_id == tenant_id, Transaction.invoice_no == inv_no)
                .first()
            )
            if not existing_tx:
                total_amt = sum(prod.price * qty for prod, qty in sold_items_for_tx)
                tx = Transaction(
                    invoice_no=inv_no,
                    user_id=1,
                    tenant_id=tenant_id,
                    payment_method="Tunai",
                    is_itemized=True,
                    total_amount=total_amt,
                    subtotal=total_amt,
                    total_discount=0,
                    grand_total=total_amt,
                    status="completed",
                    created_at=now - timedelta(days=1, hours=sup_idx + 2),
                )
                db.add(tx)
                db.flush()
                for prod, qty in sold_items_for_tx:
                    ti = TransactionItem(
                        transaction_id=tx.id,
                        product_id=prod.id,
                        product_name=prod.item_name,
                        unit_price=prod.price,
                        quantity=qty,
                        subtotal=prod.price * qty,
                    )
                    db.add(ti)
                created_transactions += 1

    db.commit()
    return {
        "tenant_id": tenant_id,
        "created_products": created_products,
        "created_movements": created_movements,
        "created_transactions": created_transactions,
    }


def main():
    db = SessionLocal()
    try:
        # Seed hanya pada tenant Simulasi (tenant_id = 6); Toko Asli (tenant_id = 1) dibiarkan bersih.
        for tid in (6,):
            res = seed_for_tenant(db, tid)
            print(f"[SEED] Tenant {tid}: {res}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
