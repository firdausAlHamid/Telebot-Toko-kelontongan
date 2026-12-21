"""
api_server.py — FastAPI Backend for POS Bot V2
================================================
Endpoints:
  POST /api/web/register-owner       — Website: register a new owner + tenant, returns token
  POST /api/web/generate-kasir-token — Owner: generate a kasir invitation token
  GET  /api/mini/dashboard           — Mini App: get dashboard data (validated via initData)
  GET  /api/mini/kasir-list          — Mini App: get kasir list for owner
  GET  /api/mini/transactions        — Mini App: get recent transactions
  POST /api/mini/generate-kasir-token — Mini App: owner generates kasir token

Run with:
    uvicorn api_server:app --reload --host 0.0.0.0 --port 8000
"""

import asyncio
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import math
import re
import secrets
from datetime import datetime, timedelta, date
from typing import Optional, List, Dict, Any
from urllib.parse import unquote, parse_qsl

from fastapi import (
    FastAPI, HTTPException, Header, Request, Response,
    UploadFile, File, Form, Depends, status
)
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel
import httpx

from database import (
    SessionLocal, BotUser, Tenant, RegistrationToken, Transaction,
    Product, TransactionItem, StockMovement, Promotion, StoreSchedule,
    QrisTransaction, SeasonalPeriod, Category,
    CustomerChatSession, ChatRelayMessage, StoreStatusRequest,
    ConsignmentPayment, NO_SUPPLIER_NAME,
)
from sqlalchemy import func, desc
from receipt_generator import generate_receipt_image
import qris_service
from sku_service import (
    generate_unique_sku,
    find_similar_products,
    format_similarity_warning,
    ensure_product_skus,
    is_legacy_sku_prefix,
)
from transaction_service import (
    apply_sale_stock,
    restore_sale_stock,
    settle_qris_paid,
    mark_qris_terminal,
    find_insufficient_stock,
    sync_product_details,
    format_stock_error,
    generate_invoice_no,
    VOID_STATUSES,
    QRIS_PAID_STATUSES,
    QRIS_DEAD_STATUSES,
)

# ── Try to import config, fall back to env vars ───────────────────────────────
try:
    from config import API_SECRET_KEY, BOT_TOKEN, OWNER_TELEGRAM_ID
except ImportError:
    import os
    API_SECRET_KEY = os.getenv("API_SECRET_KEY", "")
    BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    OWNER_TELEGRAM_ID = int(os.getenv("OWNER_TELEGRAM_ID", "0"))

logger = logging.getLogger(__name__)

app = FastAPI(
    title="POS Toko Bot API",
    description="Backend API for Telegram POS Bot V2",
    version="2.0.0",
)

# GZip compression shrinks HTML & JSON payloads ~5-8x over ngrok/mobile
app.add_middleware(GZipMiddleware, minimum_size=500)

# CORS — allow requests from the Mini App and website
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # tighten this in production to your domain
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

@app.middleware("http")
async def disable_cache_for_miniapp(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        response.headers["ngrok-skip-browser-warning"] = "true"
    elif path.startswith("/uploads"):
        response.headers["Cache-Control"] = "public, max-age=86400"
        response.headers["ngrok-skip-browser-warning"] = "true"
    elif path.startswith("/miniapp"):
        # Allow conditional ETag revalidation while keeping HTML fresh
        response.headers["Cache-Control"] = "no-cache"
        response.headers["ngrok-skip-browser-warning"] = "true"
    return response

from fastapi.responses import RedirectResponse, StreamingResponse

@app.get("/")
async def root_redirect():
    """Otomatis arahkan pengunjung root ke halaman Mini App."""
    return RedirectResponse(url="/miniapp/index.html")


# ==============================================================================
# Pydantic Schemas
# ==============================================================================

class RegisterOwnerRequest(BaseModel):
    store_name: str
    telegram_username: str   # @username without @, for display only


class GenerateKasirTokenRequest(BaseModel):
    api_secret: str          # Shared secret to protect this endpoint


class OrderItemSchema(BaseModel):
    id: int
    name: str
    price: int
    quantity: int


class CreateOrderRequest(BaseModel):
    tenant_id: int | None = None
    items: list[OrderItemSchema]
    delivery_type: str = "pickup"  # "pickup" or "delivery"
    customer_name: str
    customer_phone: str | None = None
    customer_address: str | None = None
    payment_method: str = "cod"   # "cod", "transfer", "qris"
    notes: str | None = None
    telegram_user: dict | None = None


class CategoryManageRequest(BaseModel):
    tenant_id: int | None = None
    name: str
    icon: str | None = "📦"


class ProductManageRequest(BaseModel):
    item_name: str
    category: str
    subcategory: str | None = None
    price: int
    cost_price: int = 0
    stock: int | None = None       # None = tidak diubah
    min_stock: int | None = None   # None = tidak diubah (pemanggil lama tidak mengirim kolom ini)
    image_url: str | None = None
    tenant_id: int | None = None
    sku: str | None = None
    allow_duplicate: bool = True
    is_consignment: bool = False
    consignment_supplier: str | None = None


class PosCheckoutRequest(BaseModel):
    tenant_id: int | None = None
    items: list[OrderItemSchema] = []
    payment_method: str = "cash"  # "cash" or "qris" or "photo"
    amount_paid: int | None = None
    discount: int = 0
    customer_name: str = "Pelanggan Toko (Langsung)"
    user_id: int | None = 0
    is_itemized: bool = True
    quick_amount: int | None = None


class StockOpnameRequest(BaseModel):
    product_id: int
    physical_stock: int
    notes: str | None = None
    tenant_id: int | None = None


class OrderStatusUpdateRequest(BaseModel):
    status: str  # "diproses", "siap_diambil", "completed", "cancelled"


# ==============================================================================
# Mini App initData Validation (Telegram spec)
# ==============================================================================

def validate_telegram_init_data(init_data: str) -> dict | None:
    """
    Validate the initData string sent by Telegram Mini App.
    Returns the parsed user dict on success, None on failure.

    Spec: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None

        # Build check string — sorted key=value pairs, newline separated
        check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(parsed.items())
        )

        # HMAC-SHA256 with key = HMAC-SHA256("WebAppData", BOT_TOKEN)
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
        ).digest()
        expected_hash = hmac.new(
            secret_key, check_string.encode(), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        # Check expiry (initData is valid for 24 hours)
        auth_date = int(parsed.get("auth_date", 0))
        if datetime.now().timestamp() - auth_date > 86400:
            return None

        user_json = parsed.get("user", "{}")
        return json.loads(user_json)

    except Exception as e:
        logger.error(f"initData validation error: {e}")
        return None


class AuthUser:
    """Represents an authenticated staff/owner or customer user."""
    def __init__(self, telegram_id: int, role: str, tenant_id: int, full_name: str = "", real_role: str | None = None):
        self.telegram_id = telegram_id
        self.role = role
        self.real_role = real_role or role
        self.tenant_id = tenant_id
        self.full_name = full_name

    def to_dict(self):
        return {
            "telegram_id": self.telegram_id,
            "role": self.role,
            "real_role": self.real_role,
            "tenant_id": self.tenant_id,
            "full_name": self.full_name,
        }

    def __getitem__(self, item):
        return getattr(self, item)

    def get(self, item, default=None):
        return getattr(self, item, default)


def _is_local_dev_request(request: Request | None, init_data: str = "") -> bool:
    """Allow X-Dev-Role fallback ONLY on direct local dev/test requests without Telegram initData."""
    raw_init = str(init_data or "")
    if "hash=" in raw_init or "user=" in raw_init:
        return False
    if request is None:
        return True
    if request.headers.get("x-forwarded-for") or request.headers.get("x-forwarded-host"):
        return False
    host = (request.headers.get("host") or "").split(":")[0].lower()
    client_host = (request.client.host if request.client else "") or ""
    local_hosts = ("localhost", "127.0.0.1", "::1", "testserver", "testclient")
    return host in local_hosts and (not client_host or client_host in local_hosts)


def get_user_from_init_data(init_data: str, request: Request = None):
    """Parse initData, validate it, and look up the BotUser. Returns (tg_user_dict, BotUser)."""
    has_tg_payload = bool(init_data and ("hash=" in init_data or "user=" in init_data))
    tg_user = None
    if init_data and "hash=" in init_data:
        try:
            tg_user = validate_telegram_init_data(init_data)
        except Exception:
            pass

    if has_tg_payload and not (tg_user and tg_user.get("id")):
        raise HTTPException(status_code=401, detail="Sesi sudah habis. Tutup Mini App ini, lalu buka lagi dari bot.")

    db = SessionLocal()
    try:
        user = None

        if tg_user and tg_user.get("id"):
            telegram_id = tg_user.get("id")
            user = db.query(BotUser).filter(
                BotUser.telegram_id == telegram_id,
                BotUser.is_active == True,
            ).first()
            if not user and OWNER_TELEGRAM_ID and int(telegram_id) == int(OWNER_TELEGRAM_ID):
                first_t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()
                tid = first_t.id if first_t else 1
                user = BotUser(
                    telegram_id=int(telegram_id),
                    telegram_username=tg_user.get("username"),
                    full_name=tg_user.get("first_name") or "Owner",
                    role="owner",
                    tenant_id=tid,
                    is_active=True,
                )
                db.add(user)
                db.commit()
                db.refresh(user)
            # Strict check: an unregistered Telegram user NEVER falls back to X-Dev-Role
            if not user or user.role not in ("owner", "kasir"):
                raise HTTPException(
                    status_code=401,
                    detail="Akun Telegram Anda belum terdaftar sebagai Kasir atau Pemilik Toko.",
                )

        # Fallback ONLY for direct localhost / automated tests (never over ngrok or Telegram Mini App)
        if not user and _is_local_dev_request(request, init_data):
            dev_role = None
            if request:
                dev_role = request.headers.get("X-Dev-Role") or request.query_params.get("role")
            if not dev_role and init_data:
                if "role=owner" in init_data or "dev_role=owner" in init_data:
                    dev_role = "owner"
                elif "role=kasir" in init_data or "dev_role=kasir" in init_data:
                    dev_role = "kasir"

            if dev_role in ("owner", "kasir"):
                q = db.query(BotUser).filter(BotUser.is_active == True, BotUser.role == dev_role)
                user = q.first()
                if not user:
                    user = db.query(BotUser).filter(BotUser.is_active == True, BotUser.role.in_(["kasir", "owner"])).first()

                if user:
                    tg_user = {
                        "id": user.telegram_id,
                        "first_name": user.full_name or ("Kasir" if user.role == "kasir" else "Owner"),
                        "username": user.telegram_username or user.role
                    }

        if not user or user.role not in ("owner", "kasir"):
            raise HTTPException(status_code=401, detail="User belum terdaftar atau tidak memiliki akses staf.")

        return tg_user, user
    finally:
        db.close()


def get_current_user(request: Request) -> AuthUser:
    """
    FastAPI dependency that extracts and validates caller identity & role:
    1. Cryptographic HMAC-SHA256 signature via Telegram Mini App initData (X-Telegram-Init-Data)
    2. Server admin secret key via X-API-Secret or Authorization: Bearer
    3. Explicit Dev Role header (X-Dev-Role) for local browser testing & automated tests

    Raises HTTPException(401) if no valid credentials provided.
    """
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("init_data", "")
    api_secret = request.headers.get("X-API-Secret")
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer_token = auth_header[7:].strip()
        if API_SECRET_KEY and bearer_token == API_SECRET_KEY:
            api_secret = API_SECRET_KEY

    # 1. API Secret / Admin Key Bypass
    if API_SECRET_KEY and api_secret == API_SECRET_KEY:
        req_tid = request.headers.get("X-Tenant-Id")
        tenant_id = int(req_tid) if (req_tid and req_tid.isdigit()) else 2
        return AuthUser(telegram_id=0, role="owner", tenant_id=tenant_id, full_name="Admin Server")

    db = SessionLocal()
    try:
        # 2. Telegram WebApp cryptographic initData validation
        if init_data and ("hash=" in init_data or "user=" in init_data):
            tg_data = validate_telegram_init_data(init_data)
            if not tg_data:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Sesi sudah habis. Tutup Mini App ini, lalu buka lagi dari bot."
                )
            tg_id = tg_data.get("id")
            user = db.query(BotUser).filter(
                BotUser.telegram_id == tg_id,
                BotUser.is_active == True
            ).first()
            if not user and OWNER_TELEGRAM_ID and int(tg_id) == int(OWNER_TELEGRAM_ID):
                first_t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()
                tid = first_t.id if first_t else 1
                user = BotUser(
                    telegram_id=int(tg_id),
                    telegram_username=tg_data.get("username"),
                    full_name=tg_data.get("first_name") or "Owner",
                    role="owner",
                    tenant_id=tid,
                    is_active=True,
                )
                db.add(user)
                db.commit()
                db.refresh(user)
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User Telegram belum terdaftar atau tidak aktif di sistem."
                )
            real_role = user.role
            preview = (request.headers.get("X-Preview-Role") or "").strip().lower()
            if real_role in ("owner", "kasir") and preview in ("owner", "kasir"):
                eff_role = preview
            else:
                eff_role = real_role
            return AuthUser(
                telegram_id=user.telegram_id,
                role=eff_role,
                tenant_id=user.tenant_id or 2,
                full_name=user.full_name or real_role,
                real_role=real_role,
            )

        # 3. Development / Localhost browser testing ONLY (blocked over ngrok or Telegram sessions)
        if _is_local_dev_request(request, init_data):
            dev_role = request.headers.get("X-Dev-Role")
            if not dev_role and "role" in request.query_params:
                dev_role = request.query_params.get("role")
            if not dev_role and init_data:
                if "role=owner" in init_data or "dev_role=owner" in init_data:
                    dev_role = "owner"
                elif "role=kasir" in init_data or "dev_role=kasir" in init_data:
                    dev_role = "kasir"

            if dev_role in ("owner", "kasir"):
                req_tenant_id = request.headers.get("X-Tenant-Id")
                q = db.query(BotUser).filter(BotUser.is_active == True, BotUser.role == dev_role)
                if req_tenant_id and req_tenant_id.isdigit():
                    q = q.filter(BotUser.tenant_id == int(req_tenant_id))
                user = q.first()
                if not user:
                    user = db.query(BotUser).filter(BotUser.is_active == True, BotUser.role == dev_role).first()
                tenant_id = int(req_tenant_id) if (req_tenant_id and req_tenant_id.isdigit()) else (user.tenant_id if user else 2)
                uid = user.telegram_id if user else (999999 if dev_role == "owner" else 888888)
                name = user.full_name if user else f"Dev {dev_role.capitalize()}"
                preview = (request.headers.get("X-Preview-Role") or "").strip().lower()
                if dev_role in ("owner", "kasir") and preview in ("owner", "kasir"):
                    eff_role = preview
                else:
                    eff_role = dev_role
                return AuthUser(telegram_id=uid, role=eff_role, tenant_id=tenant_id, full_name=name, real_role=dev_role)

        # Direct calls without credentials: reject unauthorized
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autentikasi gagal: Anda belum terdaftar sebagai Kasir atau Pemilik Toko."
        )
    finally:
        db.close()


def require_roles(allowed_roles: list[str]):
    """
    FastAPI dependency factory enforcing RBAC on endpoints.
    Rejects with 403 Forbidden if user's role is not in allowed_roles.
    """
    def _role_checker(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Akses ditolak: Operasi ini membutuhkan peran {allowed_roles}, namun peran Anda adalah '{current_user.role}'."
            )
        return current_user
    return _role_checker


def require_real_owner(current_user: AuthUser = Depends(get_current_user)) -> AuthUser:
    """Strict dependency ensuring the underlying authenticated account is a true owner (even during preview)."""
    if current_user.real_role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Akses ditolak: Fitur ini hanya untuk Pemilik Toko (Owner)."
        )
    return current_user


# ==============================================================================
# WEB APP ENDPOINTS (called by the registration website)
# ==============================================================================

@app.post("/api/web/register-owner")
async def register_owner(req: RegisterOwnerRequest, x_api_secret: str = Header(None)):
    """
    Register a new owner via the web app.
    Creates a Tenant + RegistrationToken.
    The owner then uses this token in the Telegram bot to activate their account.
    """
    if x_api_secret != API_SECRET_KEY:
        raise HTTPException(status_code=403, detail="Invalid API secret.")

    username = req.telegram_username.lstrip("@").strip()
    store_name = req.store_name.strip()

    if not store_name:
        raise HTTPException(status_code=400, detail="store_name is required.")
    if not username:
        raise HTTPException(status_code=400, detail="telegram_username is required.")

    db = SessionLocal()

    # Check if tenant with same name already registered
    existing = db.query(Tenant).filter(Tenant.store_name == store_name).first()
    if existing:
        db.close()
        raise HTTPException(status_code=409, detail=f"Toko '{store_name}' sudah terdaftar.")

    # Create tenant (owner_id will be filled when they activate the token)
    tenant = Tenant(store_name=store_name, owner_id=0, is_active=True)
    db.add(tenant)
    db.flush()  # get tenant.id

    token_str = "POS-OWNER-" + secrets.token_hex(4).upper()
    expires = datetime.now() + timedelta(hours=48)

    new_token = RegistrationToken(
        token=token_str,
        role="owner",
        tenant_id=tenant.id,
        created_by=None,
        expires_at=expires,
    )
    db.add(new_token)
    db.commit()
    tenant_id = tenant.id
    db.close()

    logger.info(f"Owner registration token created: store='{store_name}', token={token_str}")

    return {
        "success": True,
        "token": token_str,
        "store_name": store_name,
        "expires_at": expires.isoformat(),
        "instructions": (
            f"Buka bot Telegram dan kirim pesan: /start\n"
            f"Kemudian masukkan token kamu: {token_str}"
        )
    }


# ==============================================================================
# MINI APP ENDPOINTS (called by the Telegram Mini App, validated via initData)
# ==============================================================================

@app.get("/api/mini/whoami")
async def mini_whoami(request: Request):
    """Identify whether caller is an authenticated staff/owner or an unregistered/guest customer."""
    try:
        user = get_current_user(request)
        is_staff = user.real_role in ("owner", "kasir") or user.role in ("owner", "kasir")
        return {
            "authenticated": is_staff,
            "role": user.role,
            "real_role": user.real_role,
            "tenant_id": user.tenant_id,
            "full_name": user.full_name,
        }
    except HTTPException:
        return {
            "authenticated": False,
            "role": "guest",
            "real_role": "guest",
            "tenant_id": None,
            "full_name": None,
        }


@app.get("/api/mini/dashboard")
async def mini_dashboard(request: Request):
    """
    Dashboard data for the Mini App.
    Owners get full store summary; kasir get their own summary.
    """
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user, bot_user = get_user_from_init_data(init_data, request)

    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar. Aktivasi token dulu di bot.")

    db = SessionLocal()
    tenant_id = bot_user.tenant_id
    override_tid = request.query_params.get("tenant_id") or request.headers.get("X-Tenant-Id")
    if override_tid:
        try:
            tenant_id = int(override_tid)
        except ValueError:
            pass

    # Get today's date range
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    # Base query
    base_q = db.query(Transaction).filter(
        Transaction.status == "completed",
        Transaction.created_at >= today_start,
        Transaction.created_at < today_end,
    )

    if tenant_id:
        base_q = base_q.filter(Transaction.tenant_id == tenant_id)
        if bot_user.role == "kasir" and not override_tid:
            # Kasir can only see their own transactions when not in explicit tenant mode
            base_q = base_q.filter(Transaction.user_id == bot_user.telegram_id)

    txns = base_q.all()
    total_transactions = len(txns)
    total_revenue = sum(t.grand_total or t.total_amount or 0 for t in txns)
    total_discount = sum(t.total_discount or 0 for t in txns)

    # Payment breakdown
    payment_breakdown = {}
    for t in txns:
        method = t.payment_method or "Lainnya"
        if method not in payment_breakdown:
            payment_breakdown[method] = {"count": 0, "amount": 0}
        payment_breakdown[method]["count"] += 1
        payment_breakdown[method]["amount"] += t.grand_total or t.total_amount or 0

    # Monthly revenue
    month_revenue = None
    if tenant_id:
        month_start = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_txns = db.query(Transaction).filter(
            Transaction.status == "completed",
            Transaction.tenant_id == tenant_id,
            Transaction.created_at >= month_start,
        ).all()
        month_revenue = sum(t.grand_total or t.total_amount or 0 for t in month_txns)

    # Store name
    store_name = None
    if tenant_id:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        store_name = tenant.store_name if tenant else None

    # Stock overview (total products, low stock count) - tenant-scoped
    # Kritis / Habis: stok <= max(min_stock, 5), stok == 0, atau runway penjualan kritis (< 3 hari)
    products_list = db.query(Product).filter(Product.tenant_id == tenant_id).all()
    total_products = len(products_list)

    now = datetime.now()
    agg = _aggregate(_sales_rows(db, tenant_id, now - timedelta(days=30)))
    low_stock_items = []
    for p in products_list:
        if p.is_draft:
            continue
        a = agg.get(p.id, {"qty": 0, "revenue": 0, "trx": set()})
        sh = _stock_health(p.stock, a["qty"], p.min_stock)
        cur_stock = int(p.stock or 0)
        threshold = max(int(p.min_stock or 0), 5)
        if cur_stock <= threshold or sh.get("label") in ["Kritis", "Habis"]:
            low_stock_items.append({
                "id": p.id,
                "item_name": p.item_name or "-",
                "sku": p.sku or "",
                "category": p.category or "Lainnya",
                "price": int(p.price or 0),
                "stock": cur_stock,
                "min_stock": int(p.min_stock or 0),
                "status_label": "Habis" if cur_stock <= 0 else "Kritis",
            })

    low_stock_items.sort(key=lambda x: (x["stock"], x["item_name"].lower()))
    low_stock = len(low_stock_items)

    db.close()

    real_role = bot_user.role
    preview_role = (request.headers.get("X-Preview-Role") or "").strip().lower()
    if real_role in ("owner", "kasir") and preview_role in ("owner", "kasir"):
        eff_role = preview_role
    else:
        eff_role = real_role

    return {
        "role": eff_role,
        "real_role": real_role,
        "tenant_id": tenant_id,
        "store_name": store_name,
        "full_name": bot_user.full_name or tg_user.get("first_name", ""),
        "today": {
            "total_transactions": total_transactions,
            "total_revenue": total_revenue,
            "total_discount": total_discount,
            "payment_breakdown": payment_breakdown,
        },
        "month_revenue": month_revenue,
        "stock": {
            "total_products": total_products,
            "low_stock": low_stock,
            "low_stock_items": low_stock_items,
        }
    }


@app.get("/api/mini/stock-summary")
async def mini_stock_summary(request: Request):
    """Return total stock per category."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user, bot_user = get_user_from_init_data(init_data, request)
    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar.")

    db = SessionLocal()
    tenant_id = bot_user.tenant_id
    override_tid = request.query_params.get("tenant_id") or request.headers.get("X-Tenant-Id")
    if override_tid:
        try:
            tenant_id = int(override_tid)
        except ValueError:
            pass

    summary = db.query(Product.category, func.sum(Product.stock), func.count(Product.id)).filter(
        Product.tenant_id == tenant_id
    ).group_by(Product.category).order_by(func.sum(Product.stock).desc()).all()
    db.close()

    return [{"category": s[0] or "Lainnya", "total_stock": int(s[1] or 0), "product_count": int(s[2] or 0)} for s in summary]


@app.get("/api/mini/top-products")
async def mini_top_products(request: Request):
    """Return top 5 best-selling products in the last 7 days."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user, bot_user = get_user_from_init_data(init_data, request)
    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar.")

    db = SessionLocal()
    tenant_id = bot_user.tenant_id
    override_tid = request.query_params.get("tenant_id") or request.headers.get("X-Tenant-Id")
    if override_tid:
        try:
            tenant_id = int(override_tid)
        except ValueError:
            pass

    seven_days_ago = datetime.now() - timedelta(days=7)
    
    q = (
        db.query(TransactionItem.product_name, func.sum(TransactionItem.quantity).label("qty"))
        .join(Transaction, Transaction.id == TransactionItem.transaction_id)
        .filter(Transaction.status == "completed", Transaction.created_at >= seven_days_ago)
    )
    if tenant_id:
        q = q.filter(Transaction.tenant_id == tenant_id)

    top_items = (
        q.group_by(TransactionItem.product_name)
        .order_by(desc("qty"))
        .limit(5)
        .all()
    )
    db.close()

    return [{"product_name": t[0], "quantity": int(t[1])} for t in top_items]


# ==============================================================================
# PRODUCT ANALYTICS (Analisis Produk — gaya dashboard indeks/risiko)
# ==============================================================================

_HARI = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
_BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _sales_rows(db, tenant_id, start, end=None):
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


def _aggregate(rows):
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


def _scores(products, agg, period_days):
    """Composite performance score 0-100 per product + rank (1 = best)."""
    max_qty = max([agg.get(p.id, {}).get("qty", 0) for p in products] + [1])
    max_rev = max([agg.get(p.id, {}).get("revenue", 0) for p in products] + [1])
    max_trx = max([len(agg.get(p.id, {}).get("trx", ())) for p in products] + [1])
    result = {}
    for p in products:
        a = agg.get(p.id)
        if not a:
            result[p.id] = 0.0
            continue
        s = (
            0.35 * a["qty"] / max_qty
            + 0.30 * a["revenue"] / max_rev
            + 0.20 * len(a["trx"]) / max_trx
            + 0.15 * min(len(a["days"]) / period_days, 1)
        ) * 100
        result[p.id] = round(s, 2)
    ordered = sorted(products, key=lambda p: (-result[p.id], p.item_name or ""))
    ranks = {p.id: i + 1 for i, p in enumerate(ordered)}
    return result, ranks


def _perf_class(score):
    if score >= 60:
        return "Laris", "#22c55e"
    if score >= 30:
        return "Sedang", "#f59e0b"
    if score > 0:
        return "Lambat", "#ef4444"
    return "Tidak Terjual", "#64748b"


STOCK_FLOOR_DEFAULT = 5  # batas kritis minimal bila Stok Minimal kosong / di bawah 5


def _product_health(p, qty_30):
    if p.is_draft:  # stok belum dihitung, jangan dianggap habis
        return {"score": 5.0, "label": "Perlu Dilengkapi", "color": "#f59e0b", "days_cover": None,
                "avg_daily": round(qty_30 / 30.0, 2)}
    return _stock_health(p.stock, qty_30, p.min_stock)


def _stock_health(stock, qty_30, min_stock=None):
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


def _analytics_tenant(request: Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    _tg, bot_user = get_user_from_init_data(init_data, request)
    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar.")
    override_tid = request.query_params.get("tenant_id") or request.headers.get("X-Tenant-Id")
    if override_tid:
        try:
            return int(override_tid)
        except ValueError:
            pass
    return bot_user.tenant_id


def _compute_product_analytics(db, tenant_id: int, now: datetime | None = None):
    """Hitung metrik performa & runway stok untuk semua produk di tenant."""
    now = now or datetime.now()
    products = db.query(Product).filter(Product.tenant_id == tenant_id).all()
    agg = _aggregate(_sales_rows(db, tenant_id, now - timedelta(days=30)))
    scores, ranks = _scores(products, agg, 30)
    out = []
    for p in products:
        a = agg.get(p.id, {"qty": 0, "revenue": 0, "trx": set()})
        cls, color = _perf_class(scores[p.id])
        sh = _product_health(p, a["qty"])
        out.append({
            "id": p.id, "name": p.item_name, "category": p.category or "Lainnya",
            "image_url": p.image_url, "stock": p.stock or 0, "price": p.price or 0,
            "qty_30d": a["qty"], "revenue_30d": a["revenue"],
            "score": scores[p.id], "rank": ranks[p.id],
            "class": cls, "class_color": color,
            "stock_label": sh["label"], "stock_color": sh["color"],
            "days_cover": sh.get("days_cover"),
            "avg_daily": round(sh.get("avg_daily", 0), 2)
        })
    out.sort(key=lambda x: x["rank"])
    return len(products), out


FALLBACK_MARGIN_PCT = 18  # dipakai hanya untuk barang yang belum punya Harga Beli


def _transaction_profits(db, txns) -> dict[int, int]:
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

    keep = 1 - FALLBACK_MARGIN_PCT / 100.0
    out = {}
    for t in txns:
        net = t.grand_total if t.grand_total is not None else (t.total_amount or 0)
        its = by_trx.get(t.id, [])
        if not its:
            cost = net * keep
        else:
            cost = 0.0
            for it in its:
                c = int(it.cost_price or 0) or cost_map.get(it.product_id, 0)
                qty = int(it.quantity or 0)
                if c > 0:
                    cost += c * qty
                else:
                    sub = it.subtotal if it.subtotal is not None else int(it.unit_price or 0) * qty
                    cost += sub * keep
        out[t.id] = int(round(net - cost))
    return out


def _compute_period_financial_row(
    db, tenant_id: int, key: str, label: str, start: datetime | None, end: datetime | None
) -> dict:
    """Hitung ringkasan transaksi selesai untuk satu rentang waktu."""
    q = db.query(Transaction).filter(
        Transaction.tenant_id == tenant_id,
        Transaction.status == "completed",
    )
    if start is not None:
        q = q.filter(Transaction.created_at >= start)
    if end is not None:
        q = q.filter(Transaction.created_at <= end)
    txns = q.all()

    trx_count = len(txns)
    gross = sum((t.subtotal if t.subtotal is not None else (t.grand_total or t.total_amount or 0)) for t in txns)
    disc = sum(t.total_discount or 0 for t in txns)
    net = sum((t.grand_total if t.grand_total is not None else (t.total_amount or 0)) for t in txns)
    avg_basket = int(net / trx_count) if trx_count > 0 else 0
    profits = _transaction_profits(db, txns)
    est_profit = sum(profits.values())

    return {
        "key": key,
        "label": label,
        "trx_count": trx_count,
        "gross_revenue": gross,
        "discount": disc,
        "net_revenue": net,
        "avg_basket": avg_basket,
        "est_profit": est_profit,
    }


def _compute_financial_ledger(db, tenant_id: int, now: datetime | None = None, include_month: bool = False):
    """Hitung buku besar multi-periode untuk UI Ledger dan ekspor laporan."""
    now = now or datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    d7 = now - timedelta(days=7)
    d30 = now - timedelta(days=30)

    periods_conf = [
        ("today", "Hari Ini", today_start, now),
        ("yesterday", "Kemarin", yesterday_start, today_start),
        ("last_7d", "7 Hari Terakhir", d7, now),
        ("last_30d", "30 Hari Terakhir", d30, now),
    ]
    if include_month:
        month_start = today_start.replace(day=1)
        periods_conf.append(("month", "Bulan Ini", month_start, now))

    ledger = [
        _compute_period_financial_row(db, tenant_id, key, label, start, end)
        for key, label, start, end in periods_conf
    ]
    return {"ledger": ledger, "margin_pct": FALLBACK_MARGIN_PCT}


def _compute_peak_hours(db, tenant_id: int, days: int = 30, now: datetime | None = None):
    """Analisis distribusi volume transaksi & omzet per jam (00:00 - 23:00)."""
    now = now or datetime.now()
    start_date = now - timedelta(days=days)

    txns = db.query(
        Transaction.created_at, Transaction.grand_total, Transaction.total_amount
    ).filter(
        Transaction.tenant_id == tenant_id,
        Transaction.status == "completed",
        Transaction.created_at >= start_date,
    ).all()

    hourly_counts = {h: 0 for h in range(24)}
    hourly_rev = {h: 0 for h in range(24)}

    for created_at, grand_amt, total_amt in txns:
        if created_at:
            h = created_at.hour
            hourly_counts[h] += 1
            amt = grand_amt if grand_amt is not None else (total_amt or 0)
            hourly_rev[h] += float(amt)

    total_trx = len(txns)
    hours_data = []
    max_cnt = -1
    busiest_hour = 12

    for h in range(24):
        cnt = hourly_counts[h]
        rev = hourly_rev[h]
        if cnt > max_cnt:
            max_cnt = cnt
            busiest_hour = h
        hours_data.append({
            "hour": h,
            "label": f"{h:02d}:00",
            "count": cnt,
            "revenue": int(rev),
        })

    if 5 <= busiest_hour < 11:
        period_name = "Pagi"
    elif 11 <= busiest_hour < 15:
        period_name = "Siang"
    elif 15 <= busiest_hour < 18:
        period_name = "Sore"
    else:
        period_name = "Malam"

    if total_trx > 0:
        insight = f"Toko paling ramai pada waktu {period_name} sekitar pukul {busiest_hour:02d}:00 WIB ({max_cnt} transaksi). Pastikan kasir siap melayani dan stok barang cepat saji terisi penuh sebelum jam tersebut."
    else:
        insight = "Belum cukup transaksi tercatat dalam 30 hari terakhir untuk memetakan pola jam sibuk."

    return {
        "period_days": days,
        "total_transactions": total_trx,
        "busiest_hour": {
            "hour": busiest_hour,
            "label": f"{busiest_hour:02d}:00 - {((busiest_hour + 1) % 24):02d}:00",
            "count": max_cnt if total_trx > 0 else 0,
            "period_name": period_name,
        },
        "insight": insight,
        "hours": hours_data,
    }


def _resolve_report_period(period: str, now: datetime):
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
        raise HTTPException(
            status_code=400,
            detail="Periode laporan tidak valid. Gunakan: today, yesterday, 7d, 30d, month, atau all.",
        )
    return key, *mapping[key]


def _safe_filename_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "toko").strip()).strip("_").lower()
    return slug or "toko"


@app.get("/api/mini/product-analytics")
async def mini_product_analytics_list(request: Request):
    """Ranking semua produk (30 hari terakhir) dengan skor performa & status stok."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        total_products, out = _compute_product_analytics(db, tenant_id)
        return {"total_products": total_products, "items": out}
    finally:
        db.close()


@app.get("/api/mini/financial-ledger")
async def mini_financial_ledger(request: Request):
    """Multi-period financial breakdown for deep audit ledger view."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        return _compute_financial_ledger(db, tenant_id, include_month=True)
    finally:
        db.close()


@app.get("/api/mini/peak-hours")
async def mini_peak_hours(request: Request, days: int = 30):
    """Analyze transaction volume and revenue grouped by hour of the day (00:00 to 23:00)."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        return _compute_peak_hours(db, tenant_id, days=days)
    finally:
        db.close()


def _build_report_xlsx(
    store_name: str,
    period_label: str,
    generated_at: datetime,
    ledger_rows: list[dict],
    sku_items: list[dict],
    trx_rows: list[dict],
    peak_data: dict,
    margin_pct: int,
) -> io.BytesIO:
    """Bangun workbook Excel (.xlsx) multi-sheet untuk laporan lengkap toko."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    accent_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    title_font = Font(bold=True, size=13, color="0F172A")
    bold_font = Font(bold=True, size=10)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    def _style_header(ws, row_idx: int, num_cols: int):
        for col in range(1, num_cols + 1):
            cell = ws.cell(row=row_idx, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border

    def _auto_fit(ws, max_width: int = 45):
        for col in ws.columns:
            col_letter = col[0].column_letter
            longest = 10
            for cell in col:
                val = "" if cell.value is None else str(cell.value)
                longest = max(longest, len(val))
            ws.column_dimensions[col_letter].width = min(longest + 4, max_width)

    # Sheet 1: Ringkasan Keuangan
    ws_fin = wb.active
    ws_fin.title = "Ringkasan Keuangan"
    ws_fin["A1"] = f"Laporan Keuangan & Audit — {store_name}"
    ws_fin["A1"].font = title_font
    ws_fin["A2"] = f"Periode Ekspor: {period_label}"
    ws_fin["A3"] = f"Dicetak Pada: {generated_at.strftime('%d-%m-%Y %H:%M:%S')} WIB"
    ws_fin["A4"] = f"Laba = Omzet Bersih - Harga Beli barang (barang tanpa Harga Beli: perkiraan {margin_pct}%)"

    fin_headers = [
        "Periode", "Jumlah Trx", "Omzet Kotor (Rp)", "Diskon (Rp)",
        "Omzet Bersih (Rp)", "Rata-rata/Trx (Rp)", "Laba (Rp)"
    ]
    start_row = 6
    for idx, h in enumerate(fin_headers, 1):
        ws_fin.cell(row=start_row, column=idx, value=h)
    _style_header(ws_fin, start_row, len(fin_headers))

    for r_idx, row in enumerate(ledger_rows, start_row + 1):
        vals = [
            row["label"], row["trx_count"], row["gross_revenue"], row["discount"],
            row["net_revenue"], row["avg_basket"], row["est_profit"],
        ]
        for c_idx, val in enumerate(vals, 1):
            cell = ws_fin.cell(row=r_idx, column=c_idx, value=val)
            cell.border = thin_border
            if c_idx >= 2:
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
    _auto_fit(ws_fin)

    # Sheet 2: Matriks SKU & Stok
    ws_sku = wb.create_sheet("Matriks SKU & Stok")
    sku_headers = [
        "Peringkat", "Nama Produk", "Kategori", "Harga Jual (Rp)", "Stok Saat Ini",
        "Laku 30 Hari", "Laju/Hari", "Runway (Hari)", "Omzet 30 Hari (Rp)",
        "Status Stok", "Kelas Performa", "Skor"
    ]
    for idx, h in enumerate(sku_headers, 1):
        ws_sku.cell(row=1, column=idx, value=h)
    _style_header(ws_sku, 1, len(sku_headers))

    for r_idx, item in enumerate(sku_items, 2):
        runway = item["days_cover"] if item["days_cover"] is not None else "Stagnan"
        vals = [
            item["rank"], item["name"], item["category"], item["price"],
            item["stock"], item["qty_30d"], item["avg_daily"], runway,
            item["revenue_30d"], item["stock_label"], item["class"], item["score"]
        ]
        for c_idx, val in enumerate(vals, 1):
            cell = ws_sku.cell(row=r_idx, column=c_idx, value=val)
            cell.border = thin_border
            if c_idx in (4, 5, 6, 9):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c_idx == 7:
                cell.number_format = "0.00"
                cell.alignment = Alignment(horizontal="right")
            elif c_idx == 12:
                cell.number_format = "0.0"
                cell.alignment = Alignment(horizontal="right")
    _auto_fit(ws_sku)

    # Sheet 3: Riwayat Transaksi
    ws_trx = wb.create_sheet("Riwayat Transaksi")
    trx_headers = [
        "No. Invoice", "Tanggal & Waktu", "Tipe Transaksi", "Metode Bayar",
        "Status", "Rincian Barang", "Subtotal (Rp)", "Diskon (Rp)",
        "Grand Total (Rp)", "Laba (Rp)"
    ]
    for idx, h in enumerate(trx_headers, 1):
        ws_trx.cell(row=1, column=idx, value=h)
    _style_header(ws_trx, 1, len(trx_headers))

    total_sub = 0
    total_disc = 0
    total_grand = 0
    total_profit = 0
    completed_cnt = 0

    for r_idx, t in enumerate(trx_rows, 2):
        vals = [
            t["invoice_no"], t["created_at"], t["type"], t["payment_method"],
            t["status"], t["items_summary"], t["subtotal"], t["discount"],
            t["grand_total"], t["est_profit"]
        ]
        for c_idx, val in enumerate(vals, 1):
            cell = ws_trx.cell(row=r_idx, column=c_idx, value=val)
            cell.border = thin_border
            if c_idx >= 7:
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
        if t["status"] == "completed":
            completed_cnt += 1
            total_sub += t["subtotal"]
            total_disc += t["discount"]
            total_grand += t["grand_total"]
            total_profit += t["est_profit"]

    sum_row = len(trx_rows) + 2
    sum_vals = [
        f"TOTAL SELESAI ({completed_cnt} trx)", "", "", "", "", "",
        total_sub, total_disc, total_grand, total_profit
    ]
    for c_idx, val in enumerate(sum_vals, 1):
        cell = ws_trx.cell(row=sum_row, column=c_idx, value=val)
        cell.font = bold_font
        cell.fill = accent_fill
        cell.border = thin_border
        if c_idx >= 7:
            cell.number_format = "#,##0"
            cell.alignment = Alignment(horizontal="right")
    _auto_fit(ws_trx, max_width=55)

    # Sheet 4: Analisis Jam Sibuk
    ws_peak = wb.create_sheet("Analisis Jam Sibuk")
    ws_peak["A1"] = "Analisis Jam Sibuk (30 Hari Terakhir)"
    ws_peak["A1"].font = title_font
    ws_peak["A2"] = peak_data.get("insight", "")
    peak_headers = ["Jam", "Jumlah Transaksi", "Omzet (Rp)"]
    for idx, h in enumerate(peak_headers, 1):
        ws_peak.cell(row=4, column=idx, value=h)
    _style_header(ws_peak, 4, len(peak_headers))
    for r_idx, hrow in enumerate(peak_data.get("hours", []), 5):
        ws_peak.cell(row=r_idx, column=1, value=hrow["label"]).border = thin_border
        c2 = ws_peak.cell(row=r_idx, column=2, value=hrow["count"])
        c2.border = thin_border
        c2.number_format = "#,##0"
        c2.alignment = Alignment(horizontal="right")
        c3 = ws_peak.cell(row=r_idx, column=3, value=hrow["revenue"])
        c3.border = thin_border
        c3.number_format = "#,##0"
        c3.alignment = Alignment(horizontal="right")
    _auto_fit(ws_peak)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _build_report_csv(
    store_name: str,
    period_label: str,
    generated_at: datetime,
    ledger_rows: list[dict],
    sku_items: list[dict],
    trx_rows: list[dict],
    margin_pct: int,
) -> io.BytesIO:
    """Bangun file CSV (UTF-8 BOM) berisi ringkasan keuangan, transaksi, dan matriks SKU."""
    text_buf = io.StringIO()
    writer = csv.writer(text_buf)

    writer.writerow(["Laporan Keuangan & Audit Toko", store_name])
    writer.writerow(["Periode Ekspor", period_label])
    writer.writerow(["Dicetak Pada", generated_at.strftime("%d-%m-%Y %H:%M:%S") + " WIB"])
    writer.writerow([])

    writer.writerow(["RINGKASAN KEUANGAN"])
    writer.writerow([
        "Periode", "Jumlah Trx", "Omzet Kotor (Rp)", "Diskon (Rp)",
        "Omzet Bersih (Rp)", "Rata-rata/Trx (Rp)", "Laba (Rp)"
    ])
    for row in ledger_rows:
        writer.writerow([
            row["label"], row["trx_count"], row["gross_revenue"], row["discount"],
            row["net_revenue"], row["avg_basket"], row["est_profit"]
        ])
    writer.writerow([])

    writer.writerow([f"RIWAYAT TRANSAKSI ({period_label})"])
    writer.writerow([
        "No. Invoice", "Tanggal & Waktu", "Tipe Transaksi", "Metode Bayar",
        "Status", "Rincian Barang", "Subtotal (Rp)", "Diskon (Rp)",
        "Grand Total (Rp)", "Laba (Rp)"
    ])
    for t in trx_rows:
        writer.writerow([
            t["invoice_no"], t["created_at"], t["type"], t["payment_method"],
            t["status"], t["items_summary"], t["subtotal"], t["discount"],
            t["grand_total"], t["est_profit"]
        ])
    writer.writerow([])

    writer.writerow(["MATRIKS SKU & STOK (30 HARI)"])
    writer.writerow([
        "Peringkat", "Nama Produk", "Kategori", "Harga Jual (Rp)", "Stok",
        "Laku 30 Hari", "Laju/Hari", "Runway (Hari)", "Omzet 30 Hari (Rp)",
        "Status Stok", "Kelas Performa"
    ])
    for item in sku_items:
        runway = item["days_cover"] if item["days_cover"] is not None else "Stagnan"
        writer.writerow([
            item["rank"], item["name"], item["category"], item["price"],
            item["stock"], item["qty_30d"], item["avg_daily"], runway,
            item["revenue_30d"], item["stock_label"], item["class"]
        ])

    return io.BytesIO(text_buf.getvalue().encode("utf-8-sig"))


def _resolve_target_tenant_id(request: Request, tenant_id: int | None, current_user: AuthUser) -> int:
    if tenant_id is not None:
        return tenant_id
    hdr_tid = request.headers.get("X-Tenant-Id")
    if hdr_tid and hdr_tid.isdigit():
        return int(hdr_tid)
    return current_user.tenant_id or 1


def _prepare_report_payload(db, tid: int, period: str, now: datetime) -> dict[str, Any]:
    """Kumpulkan seluruh data laporan toko untuk periode tertentu."""
    period_key, period_label, start_dt, end_dt = _resolve_report_period(period, now)

    tenant = db.query(Tenant).filter(Tenant.id == tid).first()
    store_name = tenant.store_name if tenant and tenant.store_name else f"Toko #{tid}"
    owner_id = tenant.owner_id if tenant else None

    fin_data = _compute_financial_ledger(db, tid, now=now, include_month=True)
    ledger_rows = fin_data["ledger"]
    margin_pct = fin_data["margin_pct"]
    if period_key == "all":
        ledger_rows.append(
            _compute_period_financial_row(db, tid, "all", "Semua Periode", None, now)
        )

    _, sku_items = _compute_product_analytics(db, tid, now=now)
    peak_data = _compute_peak_hours(db, tid, days=30, now=now)

    trx_q = db.query(Transaction).filter(Transaction.tenant_id == tid)
    if start_dt is not None:
        trx_q = trx_q.filter(Transaction.created_at >= start_dt)
    if end_dt is not None:
        trx_q = trx_q.filter(Transaction.created_at <= end_dt)
    txns = trx_q.order_by(Transaction.created_at.desc(), Transaction.id.desc()).all()

    trx_ids = [t.id for t in txns]
    items_by_trx: dict[int, list[str]] = {}
    if trx_ids:
        trx_items = db.query(TransactionItem).filter(
            TransactionItem.transaction_id.in_(trx_ids)
        ).all()
        for it in trx_items:
            items_by_trx.setdefault(it.transaction_id, []).append(
                f"{it.product_name} x{it.quantity}"
            )

    trx_profits = _transaction_profits(db, [t for t in txns if t.status == "completed"])
    trx_rows = []
    for t in txns:
        net = t.grand_total if t.grand_total is not None else (t.total_amount or 0)
        sub = t.subtotal if t.subtotal is not None else net
        disc = t.total_discount or 0
        is_quick = (t.is_itemized is False)
        summary_items = (
            "- (Penjualan Cepat)"
            if is_quick
            else (", ".join(items_by_trx.get(t.id, [])) or "-")
        )
        trx_rows.append({
            "invoice_no": t.invoice_no or f"INV-{t.id:06d}",
            "created_at": t.created_at.strftime("%Y-%m-%d %H:%M:%S") if t.created_at else "-",
            "type": "Penjualan Cepat" if is_quick else "Reguler",
            "payment_method": t.payment_method or "-",
            "status": t.status or "-",
            "items_summary": summary_items,
            "subtotal": sub,
            "discount": disc,
            "grand_total": net,
            "est_profit": trx_profits.get(t.id, 0) if t.status == "completed" else 0,
        })

    return {
        "period_key": period_key,
        "period_label": period_label,
        "store_name": store_name,
        "owner_id": owner_id,
        "ledger_rows": ledger_rows,
        "sku_items": sku_items,
        "trx_rows": trx_rows,
        "peak_data": peak_data,
        "margin_pct": margin_pct,
    }


@app.get("/api/mini/report/export")
async def mini_report_export(
    request: Request,
    format: str = "xlsx",
    period: str = "30d",
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"])),
):
    """Unduh laporan lengkap toko (Keuangan, Transaksi, Matriks SKU, Jam Sibuk) dalam format Excel (.xlsx) atau CSV (.csv)."""
    fmt = (format or "xlsx").strip().lower()
    if fmt not in ("xlsx", "csv"):
        raise HTTPException(status_code=400, detail="Format ekspor harus 'xlsx' atau 'csv'.")

    now = datetime.now()
    tid = _resolve_target_tenant_id(request, tenant_id, current_user)

    db = SessionLocal()
    try:
        payload = _prepare_report_payload(db, tid, period, now)
    finally:
        db.close()

    slug = _safe_filename_slug(payload["store_name"])
    date_tag = now.strftime("%Y%m%d")
    filename = f"laporan_{slug}_{payload['period_key']}_{date_tag}.{fmt}"

    if fmt == "xlsx":
        buf = _build_report_xlsx(
            store_name=payload["store_name"],
            period_label=payload["period_label"],
            generated_at=now,
            ledger_rows=payload["ledger_rows"],
            sku_items=payload["sku_items"],
            trx_rows=payload["trx_rows"],
            peak_data=payload["peak_data"],
            margin_pct=payload["margin_pct"],
        )
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        buf = _build_report_csv(
            store_name=payload["store_name"],
            period_label=payload["period_label"],
            generated_at=now,
            ledger_rows=payload["ledger_rows"],
            sku_items=payload["sku_items"],
            trx_rows=payload["trx_rows"],
            margin_pct=payload["margin_pct"],
        )
        media_type = "text/csv; charset=utf-8"

    return StreamingResponse(
        buf,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-cache",
        },
    )


async def _send_xlsx_to_chat(target_chat_id: int, buf: io.BytesIO, filename: str, caption: str) -> None:
    """Kirim file .xlsx ke chat lewat bot, karena unduhan sering diblokir di dalam Telegram."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client_http:
            resp = await client_http.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                data={"chat_id": str(target_chat_id), "caption": caption},
                files={
                    "document": (
                        filename,
                        buf.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
        if resp.status_code != 200 or not resp.json().get("ok"):
            raise HTTPException(status_code=502, detail="Bot gagal mengirim file ke Telegram.")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning(f"Gagal mengirim Excel ke Telegram chat={target_chat_id}: {exc}")
        raise HTTPException(status_code=502, detail="Koneksi ke API Telegram gagal.")


@app.post("/api/mini/report/send-telegram")
async def mini_report_send_telegram(
    request: Request,
    period: str = "30d",
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"])),
):
    """Kirim file laporan Excel (.xlsx) langsung ke chat Telegram pengguna melalui bot."""
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="BOT_TOKEN belum dikonfigurasi.")

    now = datetime.now()
    tid = _resolve_target_tenant_id(request, tenant_id, current_user)

    db = SessionLocal()
    try:
        payload = _prepare_report_payload(db, tid, period, now)
    finally:
        db.close()

    target_chat_id = (
        current_user.telegram_id
        if current_user.telegram_id and current_user.telegram_id > 0
        else (payload["owner_id"] or OWNER_TELEGRAM_ID)
    )
    if not target_chat_id or target_chat_id <= 0:
        raise HTTPException(status_code=400, detail="Telegram ID penerima tidak ditemukan.")

    buf = _build_report_xlsx(
        store_name=payload["store_name"],
        period_label=payload["period_label"],
        generated_at=now,
        ledger_rows=payload["ledger_rows"],
        sku_items=payload["sku_items"],
        trx_rows=payload["trx_rows"],
        peak_data=payload["peak_data"],
        margin_pct=payload["margin_pct"],
    )

    slug = _safe_filename_slug(payload["store_name"])
    date_tag = now.strftime("%Y%m%d")
    filename = f"laporan_{slug}_{payload['period_key']}_{date_tag}.xlsx"
    caption = f"📊 Laporan Toko ({payload['period_label']})\n🏪 {payload['store_name']}"

    await _send_xlsx_to_chat(target_chat_id, buf, filename, caption)

    return {"ok": True, "filename": filename, "sent_to_telegram": True}


@app.get("/api/mini/product-analytics/{product_id}")
async def mini_product_analytics_detail(product_id: int, request: Request):
    """Detail analisis 1 produk — KPI, tren, peringkat, pola hari, kesehatan stok, profil radar."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        product = db.query(Product).filter(Product.id == product_id, Product.tenant_id == tenant_id).first()
        if not product:
            raise HTTPException(status_code=404, detail="Produk tidak ditemukan.")

        products = db.query(Product).filter(Product.tenant_id == tenant_id).all()
        now = datetime.now()
        d30, d60 = now - timedelta(days=30), now - timedelta(days=60)

        rows_30 = _sales_rows(db, tenant_id, d30)
        rows_prev = _sales_rows(db, tenant_id, d60, d30)
        agg_30, agg_prev = _aggregate(rows_30), _aggregate(rows_prev)
        scores, ranks = _scores(products, agg_30, 30)
        prev_scores, prev_ranks = _scores(products, agg_prev, 30)

        me = agg_30.get(product_id, {"qty": 0, "revenue": 0, "trx": set(), "days": set()})
        me_prev = agg_prev.get(product_id, {"qty": 0, "revenue": 0, "trx": set(), "days": set()})

        # --- Split metode bayar (seperti split populasi L/P) ---
        cash_qty = qris_qty = 0
        for pid, qty, _s, _u, _t, _c, pm in rows_30:
            if pid != product_id:
                continue
            if pm and "qris" in pm.lower():
                qris_qty += qty or 0
            else:
                cash_qty += qty or 0
        tot_pm = cash_qty + qris_qty

        # --- Tren 6 bulan ---
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        months = []
        y, m = month_start.year, month_start.month
        for _ in range(6):
            months.append((y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        months.reverse()
        first = datetime(months[0][0], months[0][1], 1)
        trend_map = {k: {"qty": 0, "revenue": 0} for k in months}
        for pid, qty, sub, unit, _t, created, _pm in _sales_rows(db, tenant_id, first):
            if pid != product_id or not created:
                continue
            k = (created.year, created.month)
            if k in trend_map:
                trend_map[k]["qty"] += qty or 0
                trend_map[k]["revenue"] += sub if sub is not None else (unit or 0) * (qty or 0)
        trend = [{"label": f"{_BULAN[mm - 1]} {str(yy)[2:]}", **trend_map[(yy, mm)]} for yy, mm in months]

        # --- Pola hari (90 hari): % transaksi per hari yang memuat produk ini ---
        rows_90 = _sales_rows(db, tenant_id, now - timedelta(days=90))
        all_trx = [set() for _ in range(7)]
        hit_trx = [set() for _ in range(7)]
        hour_qty = [0] * 24
        for pid, qty, _s, _u, trx_id, created, _pm in rows_90:
            if not created:
                continue
            wd = created.weekday()
            all_trx[wd].add(trx_id)
            if pid == product_id:
                hit_trx[wd].add(trx_id)
                hour_qty[created.hour] += qty or 0
        weekday = []
        for i in range(7):
            total = len(all_trx[i])
            pct = round(len(hit_trx[i]) / total * 100, 1) if total else 0
            weekday.append({"day": _HARI[i], "pct": pct, "hits": len(hit_trx[i]), "total": total})
        peak_hour = max(range(24), key=lambda h: hour_qty[h]) if any(hour_qty) else None

        # --- Kesehatan stok (gauge) ---
        sh = _product_health(product, me["qty"])

        # --- Profil radar (dinormalisasi terhadap produk terbaik) ---
        max_qty = max([a["qty"] for a in agg_30.values()] + [1])
        max_rev = max([a["revenue"] for a in agg_30.values()] + [1])
        max_trx = max([len(a["trx"]) for a in agg_30.values()] + [1])
        if me_prev["qty"] > 0:
            growth = (me["qty"] - me_prev["qty"]) / me_prev["qty"] * 100
        else:
            growth = 100.0 if me["qty"] > 0 else 0.0
        cover = sh["days_cover"]
        availability = 0 if (product.stock or 0) <= 0 else (100 if cover is None else min(cover / 30 * 100, 100))
        radar = [
            {"axis": "Volume", "value": round(me["qty"] / max_qty * 100, 1)},
            {"axis": "Omzet", "value": round(me["revenue"] / max_rev * 100, 1)},
            {"axis": "Frekuensi", "value": round(len(me["trx"]) / max_trx * 100, 1)},
            {"axis": "Konsistensi", "value": round(min(len(me["days"]) / 30, 1) * 100, 1)},
            {"axis": "Pertumbuhan", "value": round(max(min((growth + 100) / 2, 100), 0), 1)},
            {"axis": "Ketersediaan", "value": round(availability, 1)},
        ]

        # --- Kontribusi kategori ---
        cat_rev = sum(agg_30.get(p.id, {}).get("revenue", 0) for p in products if p.category == product.category)
        store_rev = sum(a["revenue"] for a in agg_30.values())

        # --- Insight / rekomendasi ---
        insights = []
        if sh["label"] in ("Kritis", "Habis"):
            insights.append(("danger", f"Stok {sh['label'].lower()} — segera restock (rata-rata laku {sh['avg_daily']}/hari)."))
        elif sh["label"] == "Menipis":
            insights.append(("warn", f"Stok cukup ±{sh['days_cover']} hari lagi. Siapkan pemesanan ulang."))
        elif sh["label"] == "Berlebih":
            insights.append(("info", f"Stok cukup ±{sh['days_cover']} hari — pertimbangkan promo agar perputaran lebih cepat."))
        elif sh["label"] == "Tidak Bergerak":
            insights.append(("warn", "Tidak ada penjualan 30 hari terakhir. Coba promo/bundling atau pindah posisi display."))
        if growth >= 20 and me["qty"] > 0:
            insights.append(("good", f"Penjualan naik {growth:.0f}% dibanding 30 hari sebelumnya."))
        elif growth <= -20:
            insights.append(("warn", f"Penjualan turun {abs(growth):.0f}% dibanding 30 hari sebelumnya."))
        best_day = max(weekday, key=lambda w: w["pct"]) if weekday else None
        if best_day and best_day["pct"] > 0:
            insights.append(("info", f"Paling sering dibeli hari {best_day['day']} ({best_day['pct']}% transaksi)."))
        if peak_hour is not None:
            insights.append(("info", f"Jam ramai produk ini: {peak_hour:02d}:00–{(peak_hour + 1) % 24:02d}:00."))

        cls, color = _perf_class(scores[product_id])
        return {
            "product": {
                "id": product.id, "name": product.item_name, "category": product.category or "Lainnya",
                "price": product.price or 0, "stock": product.stock or 0, "min_stock": product.min_stock or 0,
                "image_url": product.image_url,
            },
            "updated_at": now.strftime("%d %b %Y %H:%M"),
            "kpi": {
                "qty_30d": me["qty"], "revenue_30d": me["revenue"], "trx_30d": len(me["trx"]),
                "active_days": len(me["days"]),
                "cash_qty": cash_qty, "qris_qty": qris_qty,
                "cash_pct": round(cash_qty / tot_pm * 100, 1) if tot_pm else 0,
                "qris_pct": round(qris_qty / tot_pm * 100, 1) if tot_pm else 0,
            },
            "score": scores[product_id],
            "rank": ranks[product_id],
            "total_products": len(products),
            "class": cls, "class_color": color,
            "prev_rank": prev_ranks[product_id],
            "rank_change": prev_ranks[product_id] - ranks[product_id],
            "growth_pct": round(growth, 1),
            "trend": trend,
            "weekday": weekday,
            "peak_hour": peak_hour,
            "stock_health": sh,
            "radar": radar,
            "category_share_pct": round(me["revenue"] / cat_rev * 100, 1) if cat_rev else 0,
            "store_share_pct": round(me["revenue"] / store_rev * 100, 2) if store_rev else 0,
            "insights": [{"type": t, "text": x} for t, x in insights],
        }
    finally:
        db.close()

# ── Seasonal Academic Cycles & Predictive Restock Analytics ───────────────
class SeasonCreateRequest(BaseModel):
    name: str
    phase_type: str = "active"  # "active", "short_break", "long_break"
    start_date: str
    end_date: str
    target_daily_revenue: float = 8500000.0
    notes: Optional[str] = ""

class SeasonUpdateRequest(BaseModel):
    name: Optional[str] = None
    phase_type: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    target_daily_revenue: Optional[float] = None
    notes: Optional[str] = None
    is_active: Optional[bool] = None


@app.get("/api/mini/seasons")
async def list_seasons(request: Request):
    """List all academic semester and holiday seasons for tenant."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        seasons = (
            db.query(SeasonalPeriod)
            .filter(SeasonalPeriod.tenant_id == tenant_id)
            .order_by(SeasonalPeriod.start_date.asc())
            .all()
        )
        return [
            {
                "id": s.id,
                "name": s.name,
                "phase_type": s.phase_type,
                "start_date": s.start_date.isoformat(),
                "end_date": s.end_date.isoformat(),
                "target_daily_revenue": s.target_daily_revenue or 0,
                "notes": s.notes or "",
                "is_active": s.is_active,
            }
            for s in seasons
        ]
    finally:
        db.close()


@app.post("/api/mini/seasons")
async def create_season(
    req: SeasonCreateRequest,
    request: Request,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Owner creates a new seasonal phase (active semester / holiday break)."""
    tenant_id = _analytics_tenant(request) or current_user.tenant_id
    db = SessionLocal()
    try:
        try:
            s_date = datetime.strptime(req.start_date, "%Y-%m-%d").date()
            e_date = datetime.strptime(req.end_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Format tanggal harus YYYY-MM-DD")

        if s_date > e_date:
            raise HTTPException(status_code=400, detail="Tanggal mulai tidak boleh lebih besar dari tanggal selesai")

        season = SeasonalPeriod(
            tenant_id=tenant_id,
            name=req.name,
            phase_type=req.phase_type,
            start_date=s_date,
            end_date=e_date,
            target_daily_revenue=req.target_daily_revenue,
            notes=req.notes or "",
            is_active=True
        )
        db.add(season)
        db.commit()
        db.refresh(season)
        return {
            "success": True,
            "season": {
                "id": season.id,
                "name": season.name,
                "phase_type": season.phase_type,
                "start_date": season.start_date.isoformat(),
                "end_date": season.end_date.isoformat(),
                "target_daily_revenue": season.target_daily_revenue,
                "notes": season.notes,
                "is_active": season.is_active
            }
        }
    finally:
        db.close()


@app.put("/api/mini/seasons/{season_id}")
async def update_season(
    season_id: int,
    req: SeasonUpdateRequest,
    request: Request,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Owner updates an existing academic season period."""
    tenant_id = _analytics_tenant(request) or current_user.tenant_id
    db = SessionLocal()
    try:
        season = db.query(SeasonalPeriod).filter(
            SeasonalPeriod.id == season_id,
            SeasonalPeriod.tenant_id == tenant_id
        ).first()
        if not season:
            raise HTTPException(status_code=404, detail="Musim/periode tidak ditemukan")

        if req.name is not None:
            season.name = req.name
        if req.phase_type is not None:
            season.phase_type = req.phase_type
        if req.start_date is not None:
            season.start_date = datetime.strptime(req.start_date, "%Y-%m-%d").date()
        if req.end_date is not None:
            season.end_date = datetime.strptime(req.end_date, "%Y-%m-%d").date()
        if season.start_date > season.end_date:
            raise HTTPException(status_code=400, detail="Tanggal mulai tidak boleh lebih besar dari tanggal selesai")
        if req.target_daily_revenue is not None:
            season.target_daily_revenue = req.target_daily_revenue
        if req.notes is not None:
            season.notes = req.notes
        if req.is_active is not None:
            season.is_active = req.is_active

        db.commit()
        db.refresh(season)
        return {
            "success": True,
            "season": {
                "id": season.id,
                "name": season.name,
                "phase_type": season.phase_type,
                "start_date": season.start_date.isoformat(),
                "end_date": season.end_date.isoformat(),
                "target_daily_revenue": season.target_daily_revenue,
                "notes": season.notes,
                "is_active": season.is_active
            }
        }
    finally:
        db.close()


@app.delete("/api/mini/seasons/{season_id}")
async def delete_season(
    season_id: int,
    request: Request,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Owner deletes an academic season period."""
    tenant_id = _analytics_tenant(request) or current_user.tenant_id
    db = SessionLocal()
    try:
        season = db.query(SeasonalPeriod).filter(
            SeasonalPeriod.id == season_id,
            SeasonalPeriod.tenant_id == tenant_id
        ).first()
        if not season:
            raise HTTPException(status_code=404, detail="Musim/periode tidak ditemukan")
        db.delete(season)
        db.commit()
        return {"success": True, "message": "Periode musim berhasil dihapus"}
    finally:
        db.close()


@app.get("/api/mini/seasonal-analytics")
async def get_seasonal_analytics(request: Request):
    """Intelligent seasonal forecast and restock recommendation engine."""
    tenant_id = _analytics_tenant(request)
    db = SessionLocal()
    try:
        now = datetime.now()
        today = now.date()

        # Fetch configured seasons
        periods = (
            db.query(SeasonalPeriod)
            .filter(SeasonalPeriod.tenant_id == tenant_id, SeasonalPeriod.is_active == True)
            .order_by(SeasonalPeriod.start_date.asc())
            .all()
        )

        current_period = None
        next_period = None

        for p in periods:
            if p.start_date <= today <= p.end_date:
                current_period = p
            elif p.start_date > today and next_period is None:
                next_period = p

        # Hanya periode yang benar-benar mencakup hari ini yang dianggap "sedang berjalan".
        # Phase timeline metrics
        if current_period:
            total_days = max(1, (current_period.end_date - current_period.start_date).days + 1)
            elapsed_days = max(1, min(total_days, (today - current_period.start_date).days + 1))
            remaining_days = max(0, (current_period.end_date - today).days)
            total_weeks = max(1, math.ceil(total_days / 7))
            current_week = min(total_weeks, math.ceil(elapsed_days / 7))
            progress_pct = round(min(100.0, (elapsed_days / total_days) * 100), 1)
        else:
            total_days = elapsed_days = remaining_days = current_week = total_weeks = 0
            progress_pct = 0.0

        # Today's actual achievement
        today_rev_res = db.query(func.sum(Transaction.total_amount), func.count(Transaction.id)).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.status == "completed",
            func.date(Transaction.created_at) == today
        ).first()
        today_actual_rev = float(today_rev_res[0] or 0)
        today_trx_count = int(today_rev_res[1] or 0)

        # Days until next phase
        days_until_next = (next_period.start_date - today).days if next_period else None

        # Distinct days & sales by phase for tenant
        active_start = current_period.start_date if current_period and current_period.phase_type == "active" else (today - timedelta(days=60))
        # Rata-rata hanya dari hari yang sudah lewat: omzet hari ini belum lengkap dan menurunkan rata-rata.
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        act_distinct_days = db.query(func.count(func.distinct(func.date(Transaction.created_at)))).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.status == "completed",
            Transaction.created_at >= active_start,
            Transaction.created_at < today_start,
        ).scalar() or 1

        total_act_rev = db.query(func.sum(Transaction.total_amount)).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.status == "completed",
            Transaction.created_at >= active_start,
            Transaction.created_at < today_start,
        ).scalar() or 0
        avg_active_daily = round(float(total_act_rev) / max(1, act_distinct_days))

        # Break sales
        break_periods = [p for p in periods if "break" in p.phase_type]
        if break_periods:
            bp = break_periods[0]
            brk_start, brk_end = bp.start_date, bp.end_date
        else:
            brk_start, brk_end = today - timedelta(days=150), today - timedelta(days=61)

        brk_distinct_days = db.query(func.count(func.distinct(func.date(Transaction.created_at)))).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.status == "completed",
            func.date(Transaction.created_at) >= brk_start,
            func.date(Transaction.created_at) <= brk_end
        ).scalar() or 1

        total_brk_rev = db.query(func.sum(Transaction.total_amount)).filter(
            Transaction.tenant_id == tenant_id,
            Transaction.status == "completed",
            func.date(Transaction.created_at) >= brk_start,
            func.date(Transaction.created_at) <= brk_end
        ).scalar() or 0
        avg_break_daily = round(float(total_brk_rev) / max(1, brk_distinct_days))
        ratio_multiplier = round(avg_active_daily / max(1, avg_break_daily), 1)

        # Patokan omzet harian = rata-rata penjualan nyata toko pada fase yang sedang berjalan
        # (bukan angka target bawaan).
        in_break = bool(current_period and "break" in (current_period.phase_type or ""))
        baseline_rev = avg_break_daily if in_break else avg_active_daily
        today_achievement_pct = round((today_actual_rev / baseline_rev) * 100, 1) if baseline_rev else 0

        # Product level velocity
        q_act = (
            db.query(TransactionItem.product_id, func.sum(TransactionItem.quantity), func.sum(TransactionItem.subtotal))
            .join(Transaction, Transaction.id == TransactionItem.transaction_id)
            .filter(
                Transaction.tenant_id == tenant_id,
                Transaction.status == "completed",
                Transaction.created_at >= active_start,
                Transaction.is_itemized.isnot(False)
            )
            .group_by(TransactionItem.product_id)
            .all()
        )
        act_map = {p[0]: {"qty": int(p[1]), "rev": float(p[2])} for p in q_act}

        q_brk = (
            db.query(TransactionItem.product_id, func.sum(TransactionItem.quantity), func.sum(TransactionItem.subtotal))
            .join(Transaction, Transaction.id == TransactionItem.transaction_id)
            .filter(
                Transaction.tenant_id == tenant_id,
                Transaction.status == "completed",
                func.date(Transaction.created_at) >= brk_start,
                func.date(Transaction.created_at) <= brk_end,
                Transaction.is_itemized.isnot(False)
            )
            .group_by(TransactionItem.product_id)
            .all()
        )
        brk_map = {p[0]: {"qty": int(p[1]), "rev": float(p[2])} for p in q_brk}

        products = db.query(Product).filter(Product.tenant_id == tenant_id, Product.is_draft.isnot(True)).all()

        student_restock = []
        hold_warnings = []
        stable_staples = []
        capital_saved_total = 0

        for p in products:
            a_data = act_map.get(p.id, {"qty": 0, "rev": 0.0})
            b_data = brk_map.get(p.id, {"qty": 0, "rev": 0.0})
            
            v_act = round(a_data["qty"] / max(1, act_distinct_days), 2)
            v_brk = round(b_data["qty"] / max(1, brk_distinct_days), 2)
            
            elasticity = round(v_act / max(v_brk, 0.05), 1)
            stock = p.stock or 0
            days_cover = round(stock / max(v_act, 0.1), 1)
            threshold_days = days_until_next if days_until_next else 45

            is_staple = (
                p.category == "Sembako" or
                any(k in p.item_name.lower() for k in ["beras", "minyak", "gula", "telur", "tepung", "garam", "sunlight", "wipol", "sarden", "roma", "baygon"])
            )

            # 1. Kebutuhan Pokok Warga Lokal (Stabil)
            if is_staple:
                stab_score = round(max(60.0, min(98.0, 100.0 - abs(elasticity - 2.5) * 8)), 1)
                stable_staples.append({
                    "id": p.id,
                    "name": p.item_name,
                    "category": p.category or "Sembako",
                    "stock": stock,
                    "price": p.price,
                    "daily_velocity_active": v_act,
                    "daily_velocity_break": v_brk,
                    "stability_score": stab_score,
                    "days_cover": days_cover,
                    "status": "Stok Stabil (Tahan Musim)",
                    "image_url": p.image_url
                })
            else:
                # 2. Produk Musiman Favorit Mahasiswa (Mie, Kopi, Air, Mandi, Snack)
                needed_14d = math.ceil(v_act * 14)
                suggested_order = max(0, needed_14d - stock)
                
                # Cek apakah stok berlebih menjelang libur
                if stock >= 80 or days_cover >= 6.0:
                    deadstock_risk = "Tinggi" if days_cover > 8.0 or stock >= 120 else "Sedang"
                    savings = round(stock * p.price)
                    capital_saved_total += savings
                    hold_warnings.append({
                        "id": p.id,
                        "name": p.item_name,
                        "category": p.category or "Lainnya",
                        "stock": stock,
                        "price": p.price,
                        "daily_sales": v_act,
                        "days_cover": days_cover,
                        "days_until_holiday": threshold_days,
                        "risk_level": deadstock_risk,
                        "action": f"TAHAN BELI! Stok {stock} pcs cukup untuk {days_cover} hari ke depan.",
                        "capital_tied_up": savings,
                        "image_url": p.image_url
                    })

                priority = "Mendesak" if days_cover < 3.0 else ("Sedang" if days_cover < 6.0 else "Aman")
                student_restock.append({
                    "id": p.id,
                    "name": p.item_name,
                    "category": p.category or "Lainnya",
                    "stock": stock,
                    "price": p.price,
                    "daily_velocity_active": v_act,
                    "daily_velocity_break": v_brk,
                    "elasticity_ratio": elasticity,
                    "days_cover": days_cover,
                    "suggested_order_qty": suggested_order,
                    "priority": priority,
                    "image_url": p.image_url
                })

        student_restock.sort(key=lambda x: (0 if x["priority"] == "Mendesak" else (1 if x["priority"] == "Sedang" else 2), -x["daily_velocity_active"]))
        hold_warnings.sort(key=lambda x: (0 if x["risk_level"] == "Tinggi" else 1, -x["capital_tied_up"]))
        stable_staples.sort(key=lambda x: -x["daily_velocity_active"])

        return {
            "configured": bool(periods),
            "current_period": {
                "id": current_period.id if current_period else 0,
                "name": current_period.name if current_period else "",
                "phase_type": current_period.phase_type if current_period else "none",
                "start_date": current_period.start_date.isoformat() if current_period else None,
                "end_date": current_period.end_date.isoformat() if current_period else None,
                "total_days": total_days,
                "elapsed_days": elapsed_days,
                "remaining_days": remaining_days,
                "current_week": current_week,
                "total_weeks": total_weeks,
                "progress_pct": progress_pct,
                "baseline_daily_revenue": baseline_rev,
                "target_daily_revenue": baseline_rev,  # kompatibilitas: kini = rata-rata nyata, bukan target bawaan
                "today_actual_revenue": today_actual_rev,
                "today_trx_count": today_trx_count,
                "today_achievement_pct": today_achievement_pct,
                "notes": current_period.notes if current_period else ""
            },
            "next_period": {
                "id": next_period.id if next_period else None,
                "name": next_period.name if next_period else "",
                "phase_type": next_period.phase_type if next_period else None,
                "start_date": next_period.start_date.isoformat() if next_period else None,
                "days_until_next": days_until_next
            },
            "macro_comparison": {
                "avg_active_daily_revenue": avg_active_daily,
                "avg_break_daily_revenue": avg_break_daily,
                "ratio_multiplier": ratio_multiplier,
                "student_boost_pct": round(((avg_active_daily - avg_break_daily) / max(1, avg_break_daily)) * 100, 1)
            },
            "student_restock": student_restock[:20],
            "hold_warnings": hold_warnings[:20],
            "stable_staples": stable_staples[:20],
            "counts": {
                "student_items": len(student_restock),
                "hold_warnings": len(hold_warnings),
                "stable_staples": len(stable_staples),
                "capital_saved_total": capital_saved_total
            }
        }
    finally:
        db.close()



@app.get("/api/mini/consignment")
async def mini_consignment(request: Request):
    """Return list of consignment products and their stock."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user, bot_user = get_user_from_init_data(init_data, request)
    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar.")

    db = SessionLocal()
    tenant_id = bot_user.tenant_id
    items = db.query(Product).filter(
        Product.is_consignment == True,
        Product.tenant_id == tenant_id
    ).all()
    db.close()

    return [{
        "id": p.id,
        "name": p.item_name,
        "supplier": p.consignment_supplier or "-",
        "stock": p.stock,
        "price": p.price
    } for p in items]


def _resolve_tenant_id(request: Request, fallback_tid: int | None) -> int | None:
    """Resolve active tenant_id from query param or X-Tenant-Id header, falling back to user's tenant."""
    override_tid = request.query_params.get("tenant_id") or request.headers.get("X-Tenant-Id")
    if override_tid:
        try:
            return int(override_tid)
        except ValueError:
            pass
    return fallback_tid


@app.get("/api/mini/kasir-list")
async def mini_kasir_list(request: Request, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Return cashiers (active/inactive), sales stats, and active invitation tokens for the owner's tenant."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    try:
        kasirs = (
            db.query(BotUser)
            .filter(BotUser.tenant_id == tid, BotUser.role == "kasir")
            .order_by(BotUser.is_active.desc(), BotUser.id.asc())
            .all()
        )

        # Aggregate completed transaction count & revenue per kasir in one query
        trx_rows = (
            db.query(
                Transaction.user_id,
                func.count(Transaction.id),
                func.coalesce(func.sum(func.coalesce(Transaction.grand_total, Transaction.total_amount, 0)), 0),
            )
            .filter(
                Transaction.tenant_id == tid,
                Transaction.status == "completed",
            )
            .group_by(Transaction.user_id)
            .all()
        )
        trx_stats = {
            row[0]: {"trx_count": int(row[1] or 0), "total_revenue": int(row[2] or 0)}
            for row in trx_rows
        }

        now = datetime.now()
        pending_tokens = (
            db.query(RegistrationToken)
            .filter(
                RegistrationToken.tenant_id == tid,
                RegistrationToken.role == "kasir",
                RegistrationToken.is_used == False,
                RegistrationToken.expires_at > now,
            )
            .order_by(RegistrationToken.id.desc())
            .all()
        )

        kasir_items = []
        active_count = 0
        inactive_count = 0
        for k in kasirs:
            is_act = bool(k.is_active)
            if is_act:
                active_count += 1
            else:
                inactive_count += 1
            st = trx_stats.get(k.telegram_id, {"trx_count": 0, "total_revenue": 0})
            kasir_items.append({
                "telegram_id": k.telegram_id,
                "username": k.telegram_username,
                "full_name": k.full_name,
                "is_active": is_act,
                "joined_at": k.token_validated_at.isoformat() if k.token_validated_at else (k.created_at.isoformat() if k.created_at else None),
                "trx_count": st["trx_count"],
                "total_revenue": st["total_revenue"],
            })

        token_items = [
            {
                "id": tok.id,
                "token": tok.token,
                "expires_at": tok.expires_at.isoformat() if tok.expires_at else None,
                "created_at": tok.created_at.isoformat() if tok.created_at else None,
            }
            for tok in pending_tokens
        ]

        return {
            "tenant_id": tid,
            "kasir_list": kasir_items,
            "pending_tokens": token_items,
            "summary": {
                "active_count": active_count,
                "inactive_count": inactive_count,
                "pending_tokens_count": len(token_items),
            },
        }
    finally:
        db.close()


@app.post("/api/mini/generate-kasir-token")
async def mini_generate_kasir_token(request: Request, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Owner generates a new kasir invitation token."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    token_str = "POS-KASIR-" + secrets.token_hex(4).upper()
    expires = datetime.now() + timedelta(hours=48)

    new_token = RegistrationToken(
        token=token_str,
        role="kasir",
        tenant_id=tid,
        created_by=current_user.telegram_id,
        expires_at=expires,
    )
    db.add(new_token)
    db.commit()
    db.close()

    logger.info(f"Kasir token generated via MiniApp by owner={current_user.telegram_id} tenant={tid}: {token_str}")

    return {
        "success": True,
        "token": token_str,
        "expires_at": expires.isoformat(),
        "instructions": f"Bagikan token ini ke kasir kamu: {token_str}\n(Berlaku 48 jam)"
    }


@app.get("/api/mini/transactions")
async def mini_transactions(request: Request, limit: int = 20, offset: int = 0):
    """Recent transactions for the Mini App."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user, bot_user = get_user_from_init_data(init_data, request)

    if not bot_user:
        raise HTTPException(status_code=403, detail="User belum terdaftar.")

    db = SessionLocal()
    q = db.query(Transaction).filter(Transaction.status == "completed")

    if bot_user.role == "owner" and bot_user.tenant_id:
        q = q.filter(Transaction.tenant_id == bot_user.tenant_id)
    else:
        q = q.filter(Transaction.user_id == bot_user.telegram_id)

    total = q.count()
    txns = q.order_by(desc(Transaction.created_at)).offset(offset).limit(limit).all()
    db.close()

    return {
        "total": total,
        "transactions": [
            {
                "id": t.id,
                "invoice_no": t.invoice_no or f"INV-{t.id:06d}",
                "grand_total": t.grand_total or t.total_amount or 0,
                "payment_method": t.payment_method,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in txns
        ]
    }


@app.delete("/api/mini/kasir/{telegram_id}")
async def mini_deactivate_kasir(telegram_id: int, request: Request, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Owner deactivates a kasir from their tenant."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    kasir = db.query(BotUser).filter(
        BotUser.telegram_id == telegram_id,
        BotUser.tenant_id == tid,
        BotUser.role == "kasir",
    ).first()

    if not kasir:
        db.close()
        raise HTTPException(status_code=404, detail="Kasir tidak ditemukan di toko kamu.")

    kasir.is_active = False
    db.commit()
    db.close()

    logger.info(f"Kasir {telegram_id} deactivated by owner={current_user.telegram_id}")
    return {"success": True, "message": "Kasir berhasil dinonaktifkan."}


@app.post("/api/mini/kasir/{telegram_id}/reactivate")
async def mini_reactivate_kasir(telegram_id: int, request: Request, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Owner reactivates a previously deactivated kasir in their tenant."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    kasir = db.query(BotUser).filter(
        BotUser.telegram_id == telegram_id,
        BotUser.tenant_id == tid,
        BotUser.role == "kasir",
    ).first()

    if not kasir:
        db.close()
        raise HTTPException(status_code=404, detail="Kasir tidak ditemukan di toko kamu.")

    kasir.is_active = True
    db.commit()
    db.close()

    logger.info(f"Kasir {telegram_id} reactivated by owner={current_user.telegram_id}")
    return {"success": True, "message": "Kasir berhasil diaktifkan kembali."}


@app.delete("/api/mini/kasir/token/{token_id}")
async def mini_delete_kasir_token(token_id: int, request: Request, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Owner revokes an unused kasir invitation token."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    tok = db.query(RegistrationToken).filter(
        RegistrationToken.id == token_id,
        RegistrationToken.tenant_id == tid,
        RegistrationToken.role == "kasir",
        RegistrationToken.is_used == False,
    ).first()

    if not tok:
        db.close()
        raise HTTPException(status_code=404, detail="Token undangan tidak ditemukan atau sudah dipakai.")

    db.delete(tok)
    db.commit()
    db.close()
    return {"success": True, "message": "Token undangan dibatalkan."}


class OwnerSelfRemoveRequest(BaseModel):
    confirm_text: str


@app.post("/api/mini/owner/recovery-token")
async def mini_owner_recovery_token(request: Request, current_user: AuthUser = Depends(require_real_owner)):
    """Generate a long-lived emergency recovery token (365 days) so an Owner can recover ownership if their phone is lost."""
    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    try:
        token_str = "POS-OWNER-REC-" + secrets.token_hex(4).upper()
        expires = datetime.now() + timedelta(days=365)
        db.add(RegistrationToken(
            token=token_str,
            role="owner",
            tenant_id=tid,
            created_by=current_user.telegram_id,
            expires_at=expires,
        ))
        db.commit()
        return {
            "success": True,
            "recovery_token": token_str,
            "expires_at": expires.isoformat(),
            "message": "Kode pemulihan darurat berhasil dibuat. Simpan di tempat aman di luar HP ini.",
        }
    finally:
        db.close()


@app.post("/api/mini/owner/self-remove")
async def mini_owner_self_remove(
    req: OwnerSelfRemoveRequest,
    request: Request,
    current_user: AuthUser = Depends(require_real_owner),
):
    """
    Allow an Owner to remove their own Owner role (e.g. moving to a new device) after typing 'KONFIRMASI'.
    Automatically issues a one-time transfer token (POS-OWNER-...) so ownership is never orphaned.
    """
    if (req.confirm_text or "").strip() != "KONFIRMASI":
        raise HTTPException(
            status_code=400,
            detail="Konfirmasi ditolak: Anda harus mengetik tepat 'KONFIRMASI' untuk menghapus role Owner.",
        )

    tid = _resolve_tenant_id(request, current_user.tenant_id)
    db = SessionLocal()
    try:
        transfer_token = "POS-OWNER-" + secrets.token_hex(4).upper()
        expires = datetime.now() + timedelta(days=7)
        db.add(RegistrationToken(
            token=transfer_token,
            role="owner",
            tenant_id=tid,
            created_by=current_user.telegram_id,
            expires_at=expires,
        ))

        if current_user.telegram_id and int(current_user.telegram_id) > 0:
            owner_row = db.query(BotUser).filter(
                BotUser.telegram_id == int(current_user.telegram_id),
                BotUser.role == "owner",
            ).first()
            if owner_row:
                owner_row.is_active = False
            t = db.query(Tenant).filter(Tenant.id == tid).first()
            if t and int(t.owner_id or 0) == int(current_user.telegram_id):
                t.owner_id = 0

        db.commit()
        logger.info(f"Owner {current_user.telegram_id} self-removed from tenant={tid}; transfer token={transfer_token}")
        return {
            "success": True,
            "transfer_token": transfer_token,
            "message": "Role Owner Anda berhasil dihapus. Gunakan token pemindahan ini di bot Telegram perangkat baru.",
        }
    finally:
        db.close()


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


# ==============================================================================
# STOREFRONT MINI APP ENDPOINTS (Customer E-Commerce Web App)
# ==============================================================================

def _compute_pickup_code(invoice_no: str, tenant_id: int | None = None) -> str:
    """Delegate pickup code generation to auth.compute_pickup_code for single-source consistency."""
    from auth import compute_pickup_code
    return compute_pickup_code(invoice_no, tenant_id)


def _rp(n) -> str:
    """Format Rupiah gaya Indonesia: 38500 -> 'Rp38.500'."""
    try:
        return "Rp" + f"{int(n or 0):,}".replace(",", ".")
    except (TypeError, ValueError):
        return f"Rp{n}"


async def _send_order_notifications(
    trx_no: str,
    req: CreateOrderRequest,
    grand_total: int,
    store_name: str,
    tenant_owner_id: int | None = None,
    tenant_id: int = 1,
    pickup_code: str | None = None,
    defer_staff: bool = False,
) -> dict | None:
    """
    Send Telegram notifications to customer and store staff/owner with quick chat buttons.
    defer_staff=True (pesanan QRIS): notif kasir TIDAK dikirim sekarang; payload-nya
    dikembalikan agar disimpan dan baru dikirim setelah pembayaran lunas.
    """
    if not BOT_TOKEN:
        return None

    from chat_relay_handlers import get_store_staff_ids
    from menu_helpers import get_miniapp_urls

    urls = get_miniapp_urls()
    p_code = pickup_code or _compute_pickup_code(trx_no, tenant_id)
    inv = html.escape(str(trx_no))
    line = "━━━━━━━━━━━━━━━━"

    items_text = "\n".join(
        f"• {html.escape(str(it.name))} ×{it.quantity} — {_rp(it.price * it.quantity)}"
        for it in req.items
    )
    notes_text = f"\n📝 <i>{html.escape(str(req.notes))}</i>" if req.notes else ""

    # 1. Notify Customer (if telegram user id exists)
    tg_user = req.telegram_user or {}
    customer_tg_id = tg_user.get("id")
    cust_uname = tg_user.get("username")
    if customer_tg_id:
        if defer_staff:
            cust_msg = (
                f"🛒 <b>Pesanan kamu sudah dibuat!</b>\n"
                f"Satu langkah lagi: selesaikan pembayaran QRIS di Mini App.\n\n"
                f"🧾 <code>{inv}</code>\n"
                f"{items_text}{notes_text}\n"
                f"{line}\n"
                f"💰 <b>Total {_rp(grand_total)}</b>\n\n"
                f"⏳ <i>Pesanan diteruskan ke kasir setelah pembayaran lunas.</i>"
            )
        else:
            cust_msg = (
                f"🎉 <b>Pesanan kamu diterima!</b>\n\n"
                f"🧾 <code>{inv}</code>\n"
                f"{items_text}{notes_text}\n"
                f"{line}\n"
                f"💰 <b>Total {_rp(grand_total)}</b>\n\n"
                f"🔐 Kode ambil: <code>{html.escape(str(p_code))}</code>\n"
                f"<i>Tunjukkan kode ini ke kasir saat mengambil pesanan.</i>"
            )

        cust_rows = []
        store_url = str(urls.get("store") or "")
        if defer_staff and store_url.startswith("https://"):
            cust_rows.append([{"text": "💳 Bayar Sekarang", "web_app": {"url": f"{store_url}?view=customer&pay={trx_no}"}}])
        cust_rows.append([{"text": "💬 Chat Kasir", "callback_data": f"chat_start_{tenant_id}"}])
        cust_kb = {"inline_keyboard": cust_rows}

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                    json={
                        "chat_id": customer_tg_id,
                        "text": cust_msg,
                        "parse_mode": "HTML",
                        "reply_markup": cust_kb,
                    }
                )
            except Exception as e:
                logger.error(f"Failed to send customer notification: {e}")

    # 2. Notify Store Staff (Cashiers & Owner). Untuk QRIS pesan ini baru terkirim setelah lunas.
    who = f"👤 <b>{html.escape(str(req.customer_name or 'Pelanggan'))}</b>"
    if cust_uname:
        who += f" · @{html.escape(str(cust_uname))}"
    if req.customer_phone:
        who += f" · {html.escape(str(req.customer_phone))}"
    header = "🛍️ <b>Pesanan Baru</b> · ✅ <b>Lunas QRIS</b>" if defer_staff else "🛍️ <b>Pesanan Baru</b>"

    admin_msg = (
        f"{header}\n"
        f"{line}\n"
        f"{who}\n"
        f"🧾 <code>{inv}</code> · {datetime.now().strftime('%H:%M')}\n\n"
        f"{items_text}{notes_text}\n\n"
        f"💰 <b>Total {_rp(grand_total)}</b>\n"
        f"🔐 Kode ambil: <code>{html.escape(str(p_code))}</code>\n"
        f"{line}\n"
        f"<i>Siapkan barangnya, lalu cocokkan kode saat pelanggan datang.</i>"
    )

    staff_kb_rows = []
    if customer_tg_id:
        row1 = [
            {
                "text": "💬 Chat Pelanggan",
                "callback_data": f"chat_reply_{int(customer_tg_id)}_{tenant_id}",
            }
        ]
        pesanan_url = str(urls.get("pesanan") or "")
        if pesanan_url.startswith("https://"):
            row1.append({"text": "📋 Kelola Pesanan", "web_app": {"url": pesanan_url}})
        staff_kb_rows.append(row1)
    else:
        pesanan_url = str(urls.get("pesanan") or "")
        if pesanan_url.startswith("https://"):
            staff_kb_rows.append([{"text": "📋 Lihat Daftar Pesanan", "web_app": {"url": pesanan_url}}])

    admin_payload_base = {
        "text": admin_msg,
        "parse_mode": "HTML",
    }
    if staff_kb_rows:
        admin_payload_base["reply_markup"] = {"inline_keyboard": staff_kb_rows}

    if defer_staff:
        return {"tenant_id": tenant_id, "tenant_owner_id": tenant_owner_id, "payload": admin_payload_base}
    await _send_staff_order_message(tenant_id, tenant_owner_id, admin_payload_base)
    return None


async def _send_staff_order_message(tenant_id: int, tenant_owner_id: int | None, payload: dict) -> None:
    """Kirim pesan pesanan ke semua kasir + owner toko."""
    if not BOT_TOKEN:
        return
    from chat_relay_handlers import get_store_staff_ids

    db = SessionLocal()
    try:
        recipients = set(get_store_staff_ids(db, tenant_id))
    finally:
        db.close()
    if tenant_owner_id and tenant_owner_id > 0:
        recipients.add(int(tenant_owner_id))
    if OWNER_TELEGRAM_ID and OWNER_TELEGRAM_ID > 0:
        recipients.add(int(OWNER_TELEGRAM_ID))

    async with httpx.AsyncClient(timeout=10.0) as client:
        for chat_id in recipients:
            try:
                await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                    json={"chat_id": chat_id, **payload},
                )
            except Exception as e:
                logger.error(f"Failed to send admin notification to {chat_id}: {e}")


def _current_store_schedule(db, tenant_id: int | None):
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


@app.get("/api/mini/store-info")
async def mini_store_info(tenant_id: int | None = None):
    """Store operational details and status for the customer Mini App."""
    db = SessionLocal()
    tenant = None
    if tenant_id:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id, Tenant.is_active == True).first()
    if not tenant and not tenant_id:
        first_with_prod = db.query(Product.tenant_id).filter(Product.tenant_id != None).first()
        preferred_tid = first_with_prod[0] if first_with_prod else 1
        tenant = db.query(Tenant).filter(Tenant.id == preferred_tid).first()
        if not tenant:
            tenant = db.query(Tenant).filter(Tenant.is_active == True).first()

    tid = tenant.id if tenant else 1
    store_name = tenant.store_name if tenant else "Toko Ciamis"

    # Operational hours & status check from StoreSchedule
    sched = _current_store_schedule(db, tid if tenant else None)

    status = "Buka"
    operating_hours = "07:00 - 22:00"
    reason = "Buka Setiap Hari"
    if sched:
        status = sched.status
        operating_hours = sched.operating_hours or "08:00 - 21:00"
        reason = sched.reason or ""

    total_products = db.query(Product).filter(
        (Product.tenant_id == tid) | (Product.tenant_id == None)
    ).count()

    qris_img = tenant.qris_image_url if tenant else None

    db.close()

    # Never block /api/mini/store-info on external Telegram getMe network call!
    bot_uname = _CACHED_BOT_USERNAME
    if not bot_uname:
        try:
            import asyncio
            asyncio.create_task(_get_bot_username())
        except Exception:
            pass

    return {
        "tenant_id": tid,
        "store_name": store_name,
        "status": status,
        "operating_hours": operating_hours,
        "reason": reason,
        "total_products": total_products,
        "whatsapp": "628123456789",
        "qris_image_url": qris_img,
        "bot_username": bot_uname,
    }


_CACHED_BOT_USERNAME: str | None = None
_BOT_USERNAME_FETCHING = False


async def _get_bot_username() -> str | None:
    """Lazy-fetch and cache the Telegram bot username via getMe in background."""
    global _CACHED_BOT_USERNAME, _BOT_USERNAME_FETCHING
    if _CACHED_BOT_USERNAME or _BOT_USERNAME_FETCHING:
        return _CACHED_BOT_USERNAME
    if not BOT_TOKEN:
        return None
    _BOT_USERNAME_FETCHING = True
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            r = await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")
            data = r.json()
            if data.get("ok") and data.get("result", {}).get("username"):
                _CACHED_BOT_USERNAME = data["result"]["username"]
                return _CACHED_BOT_USERNAME
    except Exception:
        pass
    finally:
        _BOT_USERNAME_FETCHING = False
    return None


@app.on_event("startup")
async def _warm_bot_username_on_startup():
    try:
        import asyncio
        asyncio.create_task(_get_bot_username())
    except Exception:
        pass


class CustomerChatRequest(BaseModel):
    tenant_id: int | None = 2
    message: str
    customer_name: str | None = None
    guest_id: int | None = None


class KasirChatReplyRequest(BaseModel):
    tenant_id: int | None = None
    customer_id: int
    message: str


def _resolve_mini_chat_customer(request: Request, guest_id: int | None = None) -> tuple[int, str | None, str]:
    """Extract validated Telegram customer identity or fallback negative guest_id for browser testing."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    tg_user = None
    if init_data and "hash=" in init_data:
        try:
            tg_user = validate_telegram_init_data(init_data)
        except Exception:
            tg_user = None

    if tg_user and tg_user.get("id"):
        cust_id = int(tg_user["id"])
        cust_uname = tg_user.get("username")
        cust_name = f"{tg_user.get('first_name', '')} {tg_user.get('last_name', '')}".strip() or "Pelanggan Mini App"
        return cust_id, cust_uname, cust_name

    # Browser preview outside Telegram: allow stable negative guest_id
    eff_id = int(guest_id) if (guest_id is not None and int(guest_id) < 0) else 0
    return eff_id, None, "Pelanggan Mini App"


async def _send_tg_message_safe(
    client: httpx.AsyncClient,
    chat_id: int,
    text_html: str,
    text_plain: str,
    reply_markup: dict | None = None,
) -> tuple[bool, int | None, str]:
    """Send Telegram message with HTML parse_mode and automatic plain-text fallback."""
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text_html, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    r = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json=payload)
    res_data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if res_data.get("ok"):
        return True, res_data["result"]["message_id"], ""

    err = res_data.get("description") or r.text or f"HTTP {r.status_code}"
    logger.warning("Telegram HTML send failed for chat_id=%s: %s", chat_id, err)
    plain_payload: dict[str, Any] = {"chat_id": chat_id, "text": text_plain}
    if reply_markup:
        plain_payload["reply_markup"] = reply_markup
    r2 = await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", json=plain_payload)
    res2 = r2.json() if r2.headers.get("content-type", "").startswith("application/json") else {}
    if res2.get("ok"):
        return True, res2["result"]["message_id"], ""
    err2 = res2.get("description") or r2.text or f"HTTP {r2.status_code}"
    logger.warning("Telegram plain send failed for chat_id=%s: %s", chat_id, err2)
    return False, None, err2


def _dedupe_chat_messages(rows: list[ChatRelayMessage]) -> list[dict[str, Any]]:
    """Collapse fan-out duplicate relay rows while preserving read status."""
    out: list[dict[str, Any]] = []
    last_key: tuple[str, int, str] | None = None
    last_ts: datetime | None = None
    for row in rows:
        txt = (row.message_text or "").strip()
        key = (row.sender_role or "customer", int(row.customer_telegram_id or 0), txt)
        ts = row.created_at or datetime.now()
        row_read = bool(getattr(row, "is_read", False))
        if (
            last_key == key
            and last_ts is not None
            and abs((ts - last_ts).total_seconds()) <= 5
        ):
            if row_read and out:
                out[-1]["is_read"] = True
            continue
        last_key = key
        last_ts = ts
        out.append({
            "id": row.id,
            "sender_role": row.sender_role,
            "message_text": txt,
            "customer_id": row.customer_telegram_id,
            "customer_name": row.customer_name or "Pelanggan",
            "customer_username": row.customer_username,
            "is_read": row_read,
            "created_at": ts.isoformat(),
            "time_label": ts.strftime("%H:%M"),
        })
    return out


@app.get("/api/mini/chat-history")
async def mini_get_chat_history(
    request: Request,
    tenant_id: int = 2,
    guest_id: int | None = None,
    mark_read: bool = True,
):
    """Return customer <-> cashier chat history; optionally mark incoming staff replies as read."""
    cust_id, _, _ = _resolve_mini_chat_customer(request, guest_id=guest_id)
    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        store_name = tenant.store_name if tenant else "Toko Kelontong"
        if cust_id == 0:
            return {"success": True, "store_name": store_name, "customer_id": 0, "unread_staff_count": 0, "messages": []}

        if mark_read:
            updated = (
                db.query(ChatRelayMessage)
                .filter(
                    ChatRelayMessage.tenant_id == tenant_id,
                    ChatRelayMessage.customer_telegram_id == cust_id,
                    ChatRelayMessage.sender_role == "staff",
                    ChatRelayMessage.is_read == False,  # noqa: E712
                )
                .update({"is_read": True}, synchronize_session=False)
            )
            if updated:
                db.commit()

        rows = (
            db.query(ChatRelayMessage)
            .filter(
                ChatRelayMessage.tenant_id == tenant_id,
                ChatRelayMessage.customer_telegram_id == cust_id,
            )
            .order_by(ChatRelayMessage.created_at.asc(), ChatRelayMessage.id.asc())
            .limit(120)
            .all()
        )
        msgs = _dedupe_chat_messages(rows)
        unread_staff = sum(1 for m in msgs if m["sender_role"] == "staff" and not m["is_read"])
        return {
            "success": True,
            "store_name": store_name,
            "customer_id": cust_id,
            "unread_staff_count": unread_staff,
            "messages": msgs,
        }
    finally:
        db.close()


@app.post("/api/mini/chat-kasir")
async def mini_send_chat_to_kasir(req: CustomerChatRequest, request: Request):
    """Forward a customer question from the Mini App to active cashiers/owner on Telegram."""
    msg_text = (req.message or "").strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Pesan tidak boleh kosong.")
    if not BOT_TOKEN:
        raise HTTPException(status_code=500, detail="BOT_TOKEN belum dikonfigurasi.")

    cust_id, cust_uname, parsed_name = _resolve_mini_chat_customer(request, guest_id=req.guest_id)
    cust_name = (req.customer_name or "").strip() or parsed_name

    db = SessionLocal()
    try:
        from chat_relay_handlers import get_store_staff_ids
        tid = req.tenant_id or 2
        tenant = db.query(Tenant).filter(Tenant.id == tid).first()
        store_name = tenant.store_name if tenant else "Toko Kelontong"

        real_tg_cust_id = cust_id if cust_id > 0 else 0
        staff_ids = get_store_staff_ids(db, tid, fallback_user_id=real_tg_cust_id)
        if not staff_ids:
            raise HTTPException(status_code=404, detail="Belum ada kasir atau owner aktif di toko ini.")

        uname_label = f"@{cust_uname}" if cust_uname else (f"ID {cust_id}" if cust_id > 0 else "Via Mini App")
        esc_store = html.escape(str(store_name))
        esc_cust = html.escape(str(cust_name))
        esc_uname = html.escape(str(uname_label))
        esc_msg = html.escape(str(msg_text))
        hint_html = (
            "<i>Ketuk Balas Pelanggan atau langsung Reply pesan ini untuk membalas.</i>"
            if real_tg_cust_id
            else "<i>Pelanggan chat dari Mini App. Balas langsung dari tab Chat di Dashboard Kasir.</i>"
        )
        staff_msg_html = (
            f"💬 <b>Pesan Pelanggan — {esc_store}</b>\n"
            f"👤 <b>{esc_cust}</b> ({esc_uname})\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{esc_msg}\n\n"
            f"{hint_html}"
        )
        staff_msg_plain = (
            f"💬 Pesan Pelanggan — {store_name}\n"
            f"👤 {cust_name} ({uname_label})\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{msg_text}"
        )
        reply_markup = (
            {"inline_keyboard": [[{"text": "💬 Balas Pelanggan", "callback_data": f"chat_reply_{real_tg_cust_id}_{tid}"}]]}
            if real_tg_cust_id
            else None
        )

        now_dt = datetime.now()
        first_msg_id: int | None = None
        if cust_id != 0:
            db.query(ChatRelayMessage).filter(
                ChatRelayMessage.tenant_id == tid,
                ChatRelayMessage.customer_telegram_id == cust_id,
                ChatRelayMessage.sender_role == "staff",
                ChatRelayMessage.is_read == False,  # noqa: E712
            ).update({"is_read": True}, synchronize_session=False)

            primary_row = ChatRelayMessage(
                tenant_id=tid,
                customer_telegram_id=cust_id,
                customer_name=cust_name,
                customer_username=cust_uname,
                sender_role="customer",
                staff_telegram_id=staff_ids[0],
                target_chat_id=staff_ids[0],
                telegram_message_id=0,
                message_text=msg_text,
                is_read=False,
                created_at=now_dt,
            )
            db.add(primary_row)
            db.flush()
            first_msg_id = primary_row.id

        if real_tg_cust_id:
            sess = db.query(CustomerChatSession).filter(
                CustomerChatSession.customer_telegram_id == real_tg_cust_id
            ).first()
            if not sess:
                db.add(CustomerChatSession(customer_telegram_id=real_tg_cust_id, tenant_id=tid, is_active=True))
            else:
                sess.tenant_id = tid
                sess.is_active = True
                sess.updated_at = now_dt

        db.commit()

        async def _relay_customer_chat_bg():
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    tasks = [
                        _send_tg_message_safe(client, sid, staff_msg_html, staff_msg_plain, reply_markup=reply_markup)
                        for sid in staff_ids
                    ]
                    if real_tg_cust_id and real_tg_cust_id not in staff_ids:
                        tasks.append(
                            _send_tg_message_safe(
                                client,
                                real_tg_cust_id,
                                (
                                    f"💬 <b>Pesan Anda diteruskan ke Kasir — {esc_store}</b>\n"
                                    f"&quot;{esc_msg}&quot;\n\n"
                                    f"Balasan kasir akan masuk ke chat ini &amp; Mini App."
                                ),
                                f"Pesan Anda diteruskan ke Kasir — {store_name}\n\"{msg_text}\"\nBalasan kasir akan masuk ke chat ini.",
                            )
                        )
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                if cust_id != 0 and first_msg_id:
                    bg_db = SessionLocal()
                    try:
                        p_row = bg_db.query(ChatRelayMessage).filter(ChatRelayMessage.id == first_msg_id).first()
                        for idx, sid in enumerate(staff_ids):
                            res = results[idx] if idx < len(results) else None
                            if isinstance(res, tuple) and res[0] and res[1] is not None:
                                sent_mid = res[1]
                                if idx == 0 and p_row:
                                    p_row.telegram_message_id = sent_mid
                                elif idx > 0:
                                    bg_db.add(ChatRelayMessage(
                                        tenant_id=tid,
                                        customer_telegram_id=cust_id,
                                        customer_name=cust_name,
                                        customer_username=cust_uname,
                                        sender_role="customer",
                                        staff_telegram_id=sid,
                                        target_chat_id=sid,
                                        telegram_message_id=sent_mid,
                                        message_text=msg_text,
                                        is_read=False,
                                        created_at=now_dt,
                                    ))
                        bg_db.commit()
                    finally:
                        bg_db.close()
            except Exception as bg_exc:
                logger.warning(f"Background customer chat relay warning: {bg_exc}")

        asyncio.create_task(_relay_customer_chat_bg())

        return {
            "success": True,
            "sent_count": len(staff_ids),
            "has_telegram_id": real_tg_cust_id > 0,
            "item": {
                "id": first_msg_id or 0,
                "sender_role": "customer",
                "message_text": msg_text,
                "is_read": False,
                "time_label": now_dt.strftime("%H:%M"),
            },
            "message": "Pesan berhasil diteruskan ke kasir!",
        }
    finally:
        db.close()


@app.get("/api/mini/kasir-chats")
async def mini_kasir_chats(
    request: Request,
    tenant_id: int | None = None,
    customer_id: int | None = None,
    mark_read: bool = True,
    current_user: AuthUser = Depends(require_roles(["kasir", "owner"])),
):
    """List customer chat threads with unread counts, or return messages for a customer (marking them read)."""
    tid = tenant_id or current_user.tenant_id or 2
    db = SessionLocal()
    try:
        if customer_id is not None:
            if mark_read:
                updated = (
                    db.query(ChatRelayMessage)
                    .filter(
                        ChatRelayMessage.tenant_id == tid,
                        ChatRelayMessage.customer_telegram_id == customer_id,
                        ChatRelayMessage.sender_role == "customer",
                        ChatRelayMessage.is_read == False,  # noqa: E712
                    )
                    .update({"is_read": True}, synchronize_session=False)
                )
                if updated:
                    db.commit()

            rows = (
                db.query(ChatRelayMessage)
                .filter(
                    ChatRelayMessage.tenant_id == tid,
                    ChatRelayMessage.customer_telegram_id == customer_id,
                )
                .order_by(ChatRelayMessage.created_at.asc(), ChatRelayMessage.id.asc())
                .limit(150)
                .all()
            )
            cust_meta = next((r for r in rows if r.customer_name or r.customer_username), None)
            return {
                "success": True,
                "tenant_id": tid,
                "customer_id": customer_id,
                "customer_name": (cust_meta.customer_name if cust_meta else None) or f"Pelanggan #{abs(customer_id)}",
                "customer_username": cust_meta.customer_username if cust_meta else None,
                "messages": _dedupe_chat_messages(rows),
            }

        all_rows = (
            db.query(ChatRelayMessage)
            .filter(ChatRelayMessage.tenant_id == tid)
            .order_by(ChatRelayMessage.created_at.asc(), ChatRelayMessage.id.asc())
            .limit(600)
            .all()
        )
        deduped = _dedupe_chat_messages(all_rows)
        threads_map: dict[int, dict[str, Any]] = {}
        for m in deduped:
            cid = int(m.get("customer_id") or 0)
            if cid == 0:
                continue
            if cid not in threads_map:
                threads_map[cid] = {
                    "customer_id": cid,
                    "customer_name": m.get("customer_name") or f"Pelanggan #{abs(cid)}",
                    "customer_username": m.get("customer_username"),
                    "last_message": m.get("message_text") or "",
                    "last_sender": m.get("sender_role") or "customer",
                    "last_is_read": bool(m.get("is_read")),
                    "last_at": m.get("created_at") or "",
                    "last_time_label": m.get("time_label") or "",
                    "message_count": 0,
                    "unread_count": 0,
                }
            t = threads_map[cid]
            if m.get("customer_name") and (not t["customer_name"] or t["customer_name"].startswith("Pelanggan #")):
                t["customer_name"] = m["customer_name"]
            if m.get("customer_username") and not t["customer_username"]:
                t["customer_username"] = m["customer_username"]
            t["last_message"] = m.get("message_text") or ""
            t["last_sender"] = m.get("sender_role") or "customer"
            t["last_is_read"] = bool(m.get("is_read"))
            t["last_at"] = m.get("created_at") or ""
            t["last_time_label"] = m.get("time_label") or ""
            t["message_count"] += 1
            if m.get("sender_role") == "customer" and not m.get("is_read"):
                t["unread_count"] += 1

        threads = sorted(threads_map.values(), key=lambda x: x["last_at"], reverse=True)
        unread_threads = sum(1 for t in threads if t["unread_count"] > 0)
        unread_total = sum(t["unread_count"] for t in threads)
        return {
            "success": True,
            "tenant_id": tid,
            "threads": threads,
            "total_threads": len(threads),
            "unread_threads": unread_threads,
            "unread_total": unread_total,
        }
    finally:
        db.close()


@app.post("/api/mini/kasir-chat-reply")
async def mini_kasir_chat_reply(
    req: KasirChatReplyRequest,
    current_user: AuthUser = Depends(require_roles(["kasir", "owner"])),
):
    """Send a cashier reply from Dashboard Chat tab -> saves to DB and pushes to customer Telegram."""
    msg_text = (req.message or "").strip()
    if not msg_text:
        raise HTTPException(status_code=400, detail="Balasan tidak boleh kosong.")
    tid = req.tenant_id or current_user.tenant_id or 2
    cust_id = int(req.customer_id)

    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.id == tid).first()
        store_name = tenant.store_name if tenant else "Toko Kelontong"
        staff_name = current_user.full_name or "Kasir"
        now_dt = datetime.now()

        # Mark customer messages as read since staff is actively replying
        db.query(ChatRelayMessage).filter(
            ChatRelayMessage.tenant_id == tid,
            ChatRelayMessage.customer_telegram_id == cust_id,
            ChatRelayMessage.sender_role == "customer",
            ChatRelayMessage.is_read == False,  # noqa: E712
        ).update({"is_read": True}, synchronize_session=False)

        # Look up existing customer name/username for thread metadata
        prev = (
            db.query(ChatRelayMessage)
            .filter(
                ChatRelayMessage.tenant_id == tid,
                ChatRelayMessage.customer_telegram_id == cust_id,
                ChatRelayMessage.customer_name.isnot(None),
            )
            .order_by(ChatRelayMessage.id.desc())
            .first()
        )

        if cust_id > 0:
            sess = db.query(CustomerChatSession).filter(
                CustomerChatSession.customer_telegram_id == cust_id
            ).first()
            if sess:
                sess.tenant_id = tid
                sess.is_active = True
                sess.updated_at = now_dt

        row = ChatRelayMessage(
            tenant_id=tid,
            customer_telegram_id=cust_id,
            customer_name=prev.customer_name if prev else None,
            customer_username=prev.customer_username if prev else None,
            sender_role="staff",
            staff_telegram_id=current_user.telegram_id,
            target_chat_id=cust_id,
            telegram_message_id=0,
            message_text=msg_text,
            is_read=False,
            created_at=now_dt,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        saved_row_id = row.id

        if cust_id > 0 and BOT_TOKEN:
            esc_store = html.escape(str(store_name))
            esc_staff = html.escape(str(staff_name))
            esc_msg = html.escape(str(msg_text))
            html_body = (
                f"🏪 <b>Balasan Kasir — {esc_store}</b>\n"
                f"👤 <b>{esc_staff}</b>:\n"
                f"{esc_msg}"
            )
            plain_body = f"🏪 Balasan Kasir — {store_name}\n👤 {staff_name}:\n{msg_text}"
            kb_dict = {
                "inline_keyboard": [
                    [{"text": "💬 Balas Kasir", "callback_data": f"chat_start_{tid}"}],
                    [{"text": "❌ Akhiri Chat", "callback_data": "chat_end"}],
                ]
            }

            async def _relay_kasir_reply_bg():
                try:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        ok_send, mid, _ = await _send_tg_message_safe(
                            client, cust_id, html_body, plain_body, reply_markup=kb_dict
                        )
                    if ok_send and mid:
                        bg_db = SessionLocal()
                        try:
                            r_obj = bg_db.query(ChatRelayMessage).filter(ChatRelayMessage.id == saved_row_id).first()
                            if r_obj:
                                r_obj.telegram_message_id = mid
                                bg_db.commit()
                        finally:
                            bg_db.close()
                except Exception as bg_exc:
                    logger.warning(f"Background kasir reply warning: {bg_exc}")

            asyncio.create_task(_relay_kasir_reply_bg())

        return {
            "success": True,
            "telegram_sent": bool(cust_id > 0 and BOT_TOKEN),
            "item": {
                "id": row.id,
                "sender_role": "staff",
                "message_text": msg_text,
                "is_read": False,
                "time_label": now_dt.strftime("%H:%M"),
            },
        }
    finally:
        db.close()


class StoreQrisRequest(BaseModel):
    tenant_id: int | None = 1
    qris_image_url: str | None = None


@app.post("/api/mini/store-qris")
async def mini_set_store_qris(req: StoreQrisRequest, current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))):
    """Menyimpan, mengubah, atau menghapus foto QRIS toko milik tenant (Owner & Kasir)."""
    db = SessionLocal()
    tid = req.tenant_id or current_user.tenant_id or 1
    tenant = db.query(Tenant).filter(Tenant.id == tid).first()
    if not tenant:
        # Fallback first tenant
        tenant = db.query(Tenant).first()
    if not tenant:
        db.close()
        raise HTTPException(status_code=404, detail="Data tenant toko tidak ditemukan.")

    tenant.qris_image_url = req.qris_image_url
    db.commit()
    db.refresh(tenant)
    saved_url = tenant.qris_image_url
    db.close()

    return {
        "success": True,
        "message": "Foto QRIS toko berhasil disimpan!" if saved_url else "Foto QRIS toko berhasil dihapus.",
        "qris_image_url": saved_url
    }


class StoreScheduleRequest(BaseModel):
    tenant_id: int | None = 1
    status: str  # "Buka" or "Tutup"
    operating_hours: str | None = "24 Jam"
    reason: str | None = None
    days_duration: int | None = 1


@app.post("/api/mini/store-schedule")
async def mini_set_store_schedule(req: StoreScheduleRequest, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Atur status buka/tutup dan jam operasional toko (Khusus Owner)."""
    if req.status not in ("Buka", "Tutup"):
        raise HTTPException(status_code=400, detail="Status toko harus 'Buka' atau 'Tutup'.")
    reason_in = (req.reason or "").strip()
    if req.status == "Tutup" and not reason_in:
        raise HTTPException(status_code=400, detail="Alasan tutup wajib diisi.")
    tid = req.tenant_id or current_user.tenant_id or 1
    out = _apply_store_status(tid, req.status, reason_in, req.operating_hours, req.days_duration)
    # Permintaan kasir yang menunggu dengan status yang sama dianggap sudah dijalankan owner.
    await _resolve_pending_store_requests(tid, req.status, current_user.telegram_id, reason_in)
    return {
        "success": True,
        "message": f"Status toko berhasil diubah menjadi: {req.status}",
        "status": req.status,
        "operating_hours": out["operating_hours"],
        "reason": out["reason"],
    }


def _apply_store_status(tid: int, status_: str, reason: str, operating_hours: str | None = None, days_duration: int | None = 1) -> dict:
    """Ganti jadwal aktif tenant dengan status Buka/Tutup baru mulai hari ini."""
    db = SessionLocal()
    today = datetime.now().date()
    end = today + timedelta(days=max(1, days_duration or 1))

    # Nonaktifkan jadwal lama yang aktif untuk tenant ini
    db.query(StoreSchedule).filter(
        StoreSchedule.tenant_id == tid,
        StoreSchedule.is_active == True
    ).update({"is_active": False})

    new_sched = StoreSchedule(
        tenant_id=tid,
        start_date=today,
        end_date=end,
        status=status_,
        operating_hours=operating_hours or ("24 Jam" if status_ == "Buka" else "TUTUP"),
        reason=reason or ("Buka 24 Jam" if status_ == "Buka" else None),
        is_active=True
    )
    db.add(new_sched)
    db.commit()
    db.refresh(new_sched)
    out = {"operating_hours": new_sched.operating_hours, "reason": new_sched.reason}
    db.close()
    return out


# ── Permintaan buka/tutup toko dari kasir ke owner ──

def _store_owner_ids(db, tenant_id: int) -> list[int]:
    ids = {
        int(u.telegram_id)
        for u in db.query(BotUser).filter(
            BotUser.tenant_id == tenant_id, BotUser.role == "owner",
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


def _store_request_dict(r: StoreStatusRequest) -> dict:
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


async def _notify_store_request_decision(r: dict, approved: bool) -> None:
    verb = "tutup" if r["requested_status"] == "Tutup" else "buka"
    if approved:
        text = f"✅ <b>Permintaan {verb} toko disetujui owner.</b>\nToko sekarang <b>{'TUTUP' if verb == 'tutup' else 'BUKA'}</b>."
        if verb == "tutup" and r.get("decision_reason"):
            text += f"\n📝 Alasan: {html.escape(r['decision_reason'])}"
    else:
        text = f"❌ <b>Permintaan {verb} toko ditolak owner.</b>"
    await _tg_send(r["requested_by"], text)


async def _resolve_pending_store_requests(tid: int, status_: str, owner_tg: int, reason: str) -> None:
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
            done.append(_store_request_dict(r))
        db.commit()
    finally:
        db.close()
    for r in done:
        await _notify_store_request_decision(r, True)


class StoreStatusRequestCreate(BaseModel):
    tenant_id: int | None = None
    status: str          # "Buka" / "Tutup"
    note: str | None = None


class StoreStatusDecision(BaseModel):
    approve: bool
    reason: str | None = None


@app.post("/api/mini/store-status-requests")
async def mini_create_store_request(req: StoreStatusRequestCreate, current_user: AuthUser = Depends(require_roles(["kasir"]))):
    """Kasir mengajukan permintaan buka/tutup toko ke owner."""
    if req.status not in ("Buka", "Tutup"):
        raise HTTPException(status_code=400, detail="Status harus 'Buka' atau 'Tutup'.")
    tid = req.tenant_id or current_user.tenant_id or 1
    note = (req.note or "").strip()[:255]
    db = SessionLocal()
    try:
        sched = _current_store_schedule(db, tid)
        now_status = sched.status if sched else "Buka"
        if now_status == req.status:
            raise HTTPException(status_code=400, detail=f"Toko sudah {req.status.lower()}.")
        pending = db.query(StoreStatusRequest).filter(
            StoreStatusRequest.tenant_id == tid, StoreStatusRequest.state == "pending",
        ).first()
        if pending:
            raise HTTPException(status_code=409, detail="Masih ada permintaan yang menunggu keputusan owner.")
        r = StoreStatusRequest(
            tenant_id=tid, requested_by=int(current_user.telegram_id or 0),
            requester_name=(current_user.full_name or "Kasir")[:100],
            requested_status=req.status, note=note or None, state="pending",
        )
        db.add(r)
        db.commit()
        db.refresh(r)
        data = _store_request_dict(r)
        owners = _store_owner_ids(db, tid)
    finally:
        db.close()

    from menu_helpers import get_miniapp_urls
    dash = str(get_miniapp_urls().get("dashboard") or "")
    icon, verb = ("🔒", "TUTUP") if req.status == "Tutup" else ("🔓", "BUKA")
    text = (
        f"{icon} <b>Permintaan {verb} Toko</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"👤 Dari kasir <b>{html.escape(data['requester_name'])}</b>\n"
        + (f"📝 <i>{html.escape(note)}</i>\n" if note else "")
        + f"━━━━━━━━━━━━━━━━\n"
        + ("<i>Buka dashboard untuk menyetujui. Alasan tutup diisi oleh owner.</i>" if req.status == "Tutup"
           else "<i>Buka dashboard untuk menyetujui atau menolak.</i>")
    )
    kb = {"inline_keyboard": [[{"text": "📋 Tinjau Permintaan", "web_app": {"url": f"{dash}?store_req={data['id']}"}}]]} if dash.startswith("https://") else None
    for oid in owners:
        await _tg_send(oid, text, kb)
    return {"success": True, "request": data}


@app.get("/api/mini/store-status-requests")
async def mini_list_store_requests(tenant_id: int | None = None, current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))):
    """Owner: permintaan yang menunggu. Kasir: permintaan miliknya yang masih menunggu."""
    tid = tenant_id or current_user.tenant_id or 1
    db = SessionLocal()
    try:
        q = db.query(StoreStatusRequest).filter(
            StoreStatusRequest.tenant_id == tid, StoreStatusRequest.state == "pending",
        )
        if current_user.role != "owner":
            q = q.filter(StoreStatusRequest.requested_by == int(current_user.telegram_id or 0))
        return {"requests": [_store_request_dict(r) for r in q.order_by(StoreStatusRequest.id.desc()).all()]}
    finally:
        db.close()


@app.post("/api/mini/store-status-requests/{request_id}/decide")
async def mini_decide_store_request(request_id: int, req: StoreStatusDecision, current_user: AuthUser = Depends(require_roles(["owner"]))):
    """Owner menyetujui/menolak permintaan kasir. Menyetujui tutup wajib dengan alasan."""
    reason = (req.reason or "").strip()[:255]
    db = SessionLocal()
    try:
        r = db.query(StoreStatusRequest).filter(StoreStatusRequest.id == request_id).first()
        if not r:
            raise HTTPException(status_code=404, detail="Permintaan tidak ditemukan.")
        if r.state != "pending":
            raise HTTPException(status_code=400, detail="Permintaan ini sudah diputuskan.")
        if req.approve and r.requested_status == "Tutup" and not reason:
            raise HTTPException(status_code=400, detail="Alasan tutup wajib diisi.")
        r.state = "approved" if req.approve else "rejected"
        r.decided_by = int(current_user.telegram_id or 0)
        r.decided_at = datetime.now()
        r.decision_reason = reason or None
        db.commit()
        data = _store_request_dict(r)
        tid = r.tenant_id or 1
    finally:
        db.close()

    if req.approve:
        _apply_store_status(tid, data["requested_status"], reason, days_duration=3)
        await _resolve_pending_store_requests(tid, data["requested_status"], int(current_user.telegram_id or 0), reason)
    await _notify_store_request_decision(data, req.approve)
    return {"success": True, "request": data}


@app.get("/api/mini/catalog")
async def mini_catalog(tenant_id: int | None = None, category: str | None = None, q: str | None = None, include_drafts: bool = False):
    """Catalog products and category list with active promo calculation.

    Barang yang belum dilengkapi hanya dikirim bila include_drafts=1 (dashboard kasir/owner).
    """
    db = SessionLocal()
    if tenant_id is not None:
        tid = tenant_id
    else:
        first_with_prod = db.query(Product.tenant_id).filter(Product.tenant_id != None).first()
        tid = first_with_prod[0] if first_with_prod else None

    # Base filter for tenant
    base_cond = (Product.tenant_id == tid) if tid is not None else (Product.tenant_id == None)
    if not include_drafts:
        base_cond = base_cond & Product.is_draft.isnot(True)

    # Categories (ambil dari tabel Category database + distinct produk)
    db_cats = db.query(Category).filter(
        (Category.tenant_id == tid) if tid is not None else (Category.tenant_id == None)
    ).order_by(Category.id).all()
    categories = [c.name for c in db_cats]

    cat_query = db.query(Product.category).distinct().filter(base_cond)
    for c in cat_query.all():
        if c[0] and c[0] not in categories:
            categories.append(c[0])

    if not categories:
        categories = ["Sembako", "Makanan", "Minuman", "Kebersihan", "Obat & Mandi"]

    # Products with sale counts for top-seller sorting
    prod_query = db.query(Product).filter(base_cond)
    if category and category != "Semua":
        prod_query = prod_query.filter(Product.category == category)
    if q and q.strip():
        search_term = f"%{q.strip()}%"
        prod_query = prod_query.filter(
            (Product.item_name.ilike(search_term))
            | (Product.subcategory.ilike(search_term))
            | (Product.sku.ilike(search_term))
        )

    products = prod_query.order_by(Product.category, Product.item_name).all()
    if any(not (p.sku or "").strip() or is_legacy_sku_prefix(p.sku) for p in products):
        ensure_product_skus(db)
        products = prod_query.order_by(Product.category, Product.item_name).all()

    # Count sales per product for popularity sorting
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    sales_count = db.query(
        TransactionItem.product_id,
        func.sum(TransactionItem.quantity).label("total_qty")
    ).join(
        Transaction, TransactionItem.transaction_id == Transaction.id
    ).filter(
        Transaction.tenant_id == tid,
        Transaction.created_at >= today_start,
        Transaction.status == "completed"
    ).group_by(TransactionItem.product_id).all()

    sales_map = {sc[0]: sc[1] or 0 for sc in sales_count}

    # Active Promotions
    today = datetime.now().date()
    promos = db.query(Promotion).filter(
        Promotion.is_active == True,
        Promotion.start_date <= today,
        Promotion.end_date >= today,
        Promotion.tenant_id == tid
    ).all()
    promo_map = {p.product_id: p for p in promos}

    items = []
    for p in products:
        promo = promo_map.get(p.id)
        discount_amount = 0
        discount_label = ""
        discount_price = p.price
        sales_today = sales_map.get(p.id, 0)

        if promo:
            if promo.discount_type == "percentage":
                discount_amount = int(p.price * promo.discount_value / 100)
                discount_label = f"-{promo.discount_value}%"
            else:
                discount_amount = min(p.price, promo.discount_value)
                discount_label = f"-Rp{promo.discount_value:,}"
            discount_price = max(0, p.price - discount_amount)

        items.append({
            "id": p.id,
            "sku": p.sku,
            "item_name": p.item_name,
            "category": p.category,
            "subcategory": p.subcategory,
            "price": p.price,
            "cost_price": p.cost_price or 0,
            "stock": p.stock,
            "min_stock": int(p.min_stock or 0),
            "is_draft": bool(p.is_draft),
            "image_url": p.image_url,
            "is_consignment": bool(p.is_consignment),
            "consignment_supplier": p.consignment_supplier or "",
            "has_promo": bool(promo),
            "discount_label": discount_label,
            "discount_price": discount_price if promo else p.price,
            "sales_today": sales_today,  # NEW: untuk sorting top sellers
        })

    db.close()
    return {
        "tenant_id": tid,
        "categories": categories,
        "products": items
    }


def _resolve_sale_products(db, items, tenant_id, allow_drafts=False):
    """Load products from DB (not client prices) and strictly reject oversell / out-of-stock."""
    resolved = []
    for it in items:
        q = db.query(Product).filter(Product.id == it.id)
        if tenant_id:
            q = q.filter((Product.tenant_id == tenant_id) | (Product.tenant_id == None))
        prod = q.first()
        if not prod:
            raise HTTPException(status_code=400, detail=f"Produk tidak ditemukan: {it.name or it.id}")
        qty = int(it.quantity or 0)
        if qty <= 0:
            raise HTTPException(status_code=400, detail=f"Jumlah tidak valid untuk {prod.item_name}")
        if prod.is_draft:
            if not allow_drafts:
                raise HTTPException(status_code=400, detail=f"Produk '{prod.item_name}' belum tersedia untuk dipesan.")
            resolved.append((prod, qty))
            continue
        curr_stock = prod.stock or 0
        if curr_stock <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"Stok produk '{prod.item_name}' sudah HABIS (0). Transaksi tidak dapat diproses."
            )
        if curr_stock < qty:
            raise HTTPException(
                status_code=400,
                detail=f"Stok '{prod.item_name}' tidak mencukupi (diminta: {qty}, sisa tersedia: {curr_stock})."
            )
        resolved.append((prod, qty))
    missing = find_insufficient_stock(db, {p.id: qty for p, qty in resolved})
    if missing:
        raise HTTPException(status_code=400, detail=format_stock_error(missing))
    return resolved


@app.post("/api/mini/order")
async def mini_create_order(req: CreateOrderRequest):
    """Receive orders from the Telegram Mini App."""
    if not req.items:
        raise HTTPException(status_code=400, detail="Keranjang belanja kosong.")

    db = SessionLocal()
    tenant_id = req.tenant_id or 1
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    store_name = tenant.store_name if tenant else "Toko Kelontong"
    tenant_owner_id = tenant.owner_id if tenant else None

    sched = _current_store_schedule(db, tenant_id)
    if sched and sched.status == "Tutup":
        closed_reason = (sched.reason or "").strip()
        db.close()
        raise HTTPException(
            status_code=403,
            detail="Toko sedang tutup" + (f" ({closed_reason})" if closed_reason else "") + ". Pesanan belum bisa dibuat.",
        )

    try:
        resolved = _resolve_sale_products(db, req.items, tenant_id)
    except HTTPException:
        db.close()
        raise

    # Calculate totals from database prices
    subtotal = sum(prod.price * qty for prod, qty in resolved)
    grand_total = subtotal

    tg_user = req.telegram_user or {}
    user_id = tg_user.get("id") or 0

    now = datetime.now()
    delivery_str = "Ambil Mandiri"
    payment_str = req.payment_method.upper()
    is_qris = req.payment_method.lower() == "qris"
    initial_status = "pending" if is_qris else "diproses"

    new_trx = Transaction(
        user_id=user_id,
        tenant_id=tenant_id,
        payment_method=f"{payment_str} ({delivery_str})",
        subtotal=subtotal,
        total_discount=0,
        grand_total=grand_total,
        status=initial_status,
        created_at=now
    )
    db.add(new_trx)
    db.commit()
    db.refresh(new_trx)

    trx_no = generate_invoice_no(db, now)
    new_trx.invoice_no = trx_no

    for prod, qty in resolved:
        item_subtotal = prod.price * qty
        db.add(TransactionItem(
            transaction_id=new_trx.id,
            product_id=prod.id,
            product_name=prod.item_name,
            unit_price=prod.price,
            quantity=qty,
            discount_type=None,
            discount_value=0,
            discount_amount=0,
            subtotal=item_subtotal
        ))

    db.commit()

    # Untuk pesanan pelanggan Mini App (Ambil Mandiri), stok baru dipotong setelah kasir konfirmasi diambil
    # (Saat pembayaran QRIS / pembuatan pesanan status menjadi 'pending' / 'diproses', belum 'completed')

    # Integrasi KlikQRIS Sandbox jika metode bayar adalah QRIS
    qris_info = None
    if is_qris:
        order_id = f"Q-{new_trx.id:05d}-{secrets.token_hex(2).upper()}"
        try:
            qris_res = await qris_service.create_qris_transaction(
                order_id=order_id,
                amount=grand_total,
                keterangan=f"Pesanan {trx_no} - {req.customer_name}"
            )
            qris_trx = QrisTransaction(
                order_id=order_id,
                invoice_no=trx_no,
                tenant_id=tenant_id,
                amount=int(qris_res["amount"]),
                amount_uniq=int(qris_res["amount_uniq"]),
                total_amount=int(qris_res["total_amount"]),
                status=qris_res["status"],
                signature=qris_res["signature"],
                qris_url=qris_res["qris_url"],
                qris_image=qris_res["qris_image"],
                expired_at=qris_res["expired_at"],
                keterangan=f"KlikQRIS Sandbox {trx_no}"
            )
            db.add(qris_trx)
            db.commit()

            qris_info = {
                "order_id": order_id,
                "amount": qris_res["amount"],
                "amount_uniq": qris_res["amount_uniq"],
                "total_amount": qris_res["total_amount"],
                "qris_image": qris_res["qris_image"],
                "qris_url": qris_res["qris_url"],
                "expired_at": qris_res["expired_at"],
                "is_sandbox": qris_service.is_sandbox_mode(),
            }
        except Exception as e:
            logger.warning(f"Error initiating KlikQRIS transaction ({e}). Using internal sandbox fallback.")
            mock_sig = secrets.token_hex(16)
            mock_expired = (datetime.now() + timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
            fallback_qr_image = f"https://api.qrserver.com/v1/create-qr-code/?size=300x300&data={order_id}"
            qris_trx = QrisTransaction(
                order_id=order_id,
                invoice_no=trx_no,
                tenant_id=tenant_id,
                amount=grand_total,
                amount_uniq=0,
                total_amount=grand_total,
                status="PENDING",
                signature=mock_sig,
                qris_url=fallback_qr_image,
                qris_image=fallback_qr_image,
                expired_at=mock_expired,
                keterangan=f"KlikQRIS Sandbox Fallback {trx_no}"
            )
            db.add(qris_trx)
            db.commit()

            qris_info = {
                "order_id": order_id,
                "amount": grand_total,
                "amount_uniq": 0,
                "total_amount": grand_total,
                "qris_image": fallback_qr_image,
                "qris_url": fallback_qr_image,
                "expired_at": mock_expired,
                "is_sandbox": False,
            }

    db.close()

    pickup_code = _compute_pickup_code(trx_no, tenant_id)

    # Send notifications in background. Untuk QRIS, notif kasir ditahan sampai lunas.
    try:
        deferred = await _send_order_notifications(
            trx_no=trx_no,
            req=req,
            grand_total=grand_total,
            store_name=store_name,
            tenant_owner_id=tenant_owner_id,
            tenant_id=tenant_id,
            pickup_code=pickup_code,
            defer_staff=bool(is_qris and qris_info),
        )
        if deferred and qris_info:
            ndb = SessionLocal()
            try:
                qt = ndb.query(QrisTransaction).filter(QrisTransaction.order_id == qris_info["order_id"]).first()
                if qt:
                    qt.staff_notify_payload = json.dumps(deferred)
                    ndb.commit()
            finally:
                ndb.close()
    except Exception as e:
        logger.error(f"Error sending order notifications: {e}")

    return {
        "success": True,
        "invoice_no": trx_no,
        "pickup_code": pickup_code,
        "grand_total": grand_total,
        "is_qris": is_qris,
        "qris": qris_info,
        "receipt_url": f"/api/receipt/{trx_no}",
        "message": "Pesanan Anda berhasil dibuat dan siap diproses!"
    }


# ==============================================================================
# DIGITAL THERMAL RECEIPT ENDPOINT
# ==============================================================================

@app.get("/api/receipt/{invoice_no}")
async def get_receipt_image(invoice_no: str):
    """Generate and return thermal receipt image (PNG) for an invoice."""
    db = SessionLocal()
    trx = db.query(Transaction).filter(Transaction.invoice_no == invoice_no).first()
    if not trx:
        db.close()
        raise HTTPException(status_code=404, detail="Invoice tidak ditemukan.")

    items = db.query(TransactionItem).filter(TransactionItem.transaction_id == trx.id).all()
    cart_items = [
        (it.product_id, it.product_name, it.unit_price, it.quantity)
        for it in items
    ]

    tenant = db.query(Tenant).filter(Tenant.id == trx.tenant_id).first()
    store_name = tenant.store_name if tenant else "TOKO KELONTONG"

    # Get active promotion for recommendation section if available
    today = datetime.now().date()
    promo = db.query(Promotion).filter(
        Promotion.is_active == True,
        Promotion.start_date <= today,
        Promotion.end_date >= today
    ).first()

    recommendations = []
    if promo:
        rec_prod = db.query(Product).filter(Product.id == promo.product_id).first()
        if rec_prod:
            disc_text = f"Diskon {promo.discount_value}%" if promo.discount_type == "percentage" else f"Diskon Rp{promo.discount_value:,}"
            recommendations.append({
                "product_name": rec_prod.item_name,
                "discount_text": disc_text,
                "end_date_str": promo.end_date.strftime("%d %B %Y")
            })

    date_str = trx.created_at.strftime("%d %B %Y %H:%M:%S") if trx.created_at else datetime.now().strftime("%d %B %Y %H:%M:%S")

    img_io = generate_receipt_image(
        trx_no=trx.invoice_no or invoice_no,
        date_str=date_str,
        cart_items=cart_items,
        total=trx.subtotal or trx.grand_total or 0,
        payment_method=trx.payment_method or "TUNAI",
        total_discount=trx.total_discount or 0,
        grand_total=trx.grand_total or trx.subtotal or 0,
        recommendations=recommendations,
        telegram_username="tokociamis_bot",
        store_name=store_name
    )
    db.close()

    return Response(content=img_io.getvalue(), media_type="image/png")


# ==============================================================================
# KLIKQRIS SANDBOX API ENDPOINTS & WEBHOOK
# ==============================================================================

@app.post("/api/qris/create")
async def create_qris_manual(req: dict):
    """Endpoint untuk membuat transaksi QRIS Sandbox KlikQRIS manual/dinamis."""
    order_id = req.get("order_id") or f"MANUAL-{secrets.token_hex(4).upper()}"
    amount = int(req.get("amount", 10000))
    keterangan = req.get("keterangan", "Pembayaran Toko")
    invoice_no = req.get("invoice_no")

    res = await qris_service.create_qris_transaction(order_id, amount, keterangan)

    db = SessionLocal()
    qris_trx = QrisTransaction(
        order_id=order_id,
        invoice_no=invoice_no,
        amount=int(res["amount"]),
        amount_uniq=int(res["amount_uniq"]),
        total_amount=int(res["total_amount"]),
        status=res["status"],
        signature=res["signature"],
        qris_url=res["qris_url"],
        qris_image=res["qris_image"],
        expired_at=res["expired_at"],
        keterangan=keterangan
    )
    db.add(qris_trx)
    db.commit()
    db.close()

    res.pop("signature", None)
    res.pop("raw", None)
    return res


async def _release_deferred_staff_notification(order_id: str | None) -> None:
    """Kirim (sekali) notif pesanan ke kasir yang ditahan saat pesanan QRIS dibuat."""
    if not order_id:
        return
    db = SessionLocal()
    try:
        qt = db.query(QrisTransaction).filter(QrisTransaction.order_id == order_id).first()
        raw = qt.staff_notify_payload if qt else None
        if not raw:
            return
        qt.staff_notify_payload = None  # klaim dulu agar tidak terkirim dua kali
        db.commit()
    finally:
        db.close()
    try:
        data = json.loads(raw)
        payload = dict(data.get("payload") or {})
        await _send_staff_order_message(data.get("tenant_id") or 1, data.get("tenant_owner_id"), payload)
    except Exception as e:
        logger.error(f"Failed to release deferred staff notification for {order_id}: {e}")


@app.get("/api/qris/status/{order_id}")
async def check_qris_status_endpoint(order_id: str):
    """Polling status transaksi QRIS ke KlikQRIS Sandbox dan update database."""
    res = await qris_service.get_qris_status(order_id)

    if res.get("success"):
        status = (res.get("status") or "").upper()
        if status in QRIS_PAID_STATUSES or res.get("is_paid"):
            await _notify_qris_paid(settle_qris_paid(order_id, res.get("paid_at")))
        elif status in QRIS_DEAD_STATUSES:
            mark_qris_terminal(order_id, status)

    res.pop("signature", None)
    res.pop("raw", None)
    return res


def _qris_paid_customer_text(result: dict) -> str:
    """Pesan 'pembayaran berhasil' untuk pembeli (dengan kode ambil bila pesanan Mini App)."""
    inv = html.escape(str(result.get("invoice_no") or "-"))
    total = _rp(result.get("grand_total") or 0)
    if not result.get("is_customer_order"):
        return f"✅ <b>Pembayaran QRIS berhasil</b>\n\n🧾 <code>{inv}</code>\n💰 <b>{total}</b> lunas."
    code = html.escape(_compute_pickup_code(result.get("invoice_no") or "", result.get("tenant_id")))
    return (
        f"✅ <b>Pembayaran berhasil!</b>\n"
        f"Pesanan <code>{inv}</code> sudah lunas · <b>{total}</b>\n\n"
        f"🔐 Kode ambil: <code>{code}</code>\n"
        f"<i>Tunjukkan kode ini ke kasir saat mengambil pesanan di toko.</i> 🏪"
    )


async def _notify_qris_paid(result: dict) -> None:
    """Saat pesanan QRIS baru lunas (sekali saja): teruskan notif ke kasir yang ditahan, lalu kabari pembeli."""
    if not (result.get("ok") and not result.get("already") and BOT_TOKEN):
        return
    await _release_deferred_staff_notification(result.get("order_id"))
    if not result.get("user_id"):
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": result["user_id"],
                    "text": _qris_paid_customer_text(result),
                    "parse_mode": "HTML",
                }
            )
    except Exception as e:
        logger.error(f"Failed to notify user about QRIS payment: {e}")


async def _confirm_paid_with_klikqris(order_id: str, attempts: int = 1, delay: float = 1.5) -> dict | None:
    """
    Tanya status transaksi langsung ke API KlikQRIS. Mengembalikan respons status
    bila KlikQRIS menyatakan transaksi SUCCESS/PAID, selain itu None.
    """
    for i in range(max(1, attempts)):
        res = await qris_service.get_qris_status(order_id)
        if res.get("success") and (res.get("is_paid") or (res.get("status") or "").upper() in QRIS_PAID_STATUSES):
            return res
        if i < attempts - 1:
            await asyncio.sleep(delay)
    return None


@app.post("/api/qris/simulate-pay/{order_id}")
async def simulate_qris_payment_endpoint(order_id: str):
    """
    Pelunasan simulasi (khusus mode Sandbox): server menembak simulator KlikQRIS memakai
    signature yang tersimpan di database, lalu memverifikasi ke API status KlikQRIS.
    Pesanan hanya ditandai lunas bila KlikQRIS sendiri menjawab transaksi SUCCESS.
    """
    if not qris_service.is_sandbox_mode():
        raise HTTPException(status_code=403, detail="Simulasi pembayaran hanya tersedia pada mode Sandbox KlikQRIS.")

    db = SessionLocal()
    try:
        qris_trx = db.query(QrisTransaction).filter(QrisTransaction.order_id == order_id).first()
        if not qris_trx:
            raise HTTPException(status_code=404, detail="Transaksi QRIS tidak ditemukan.")
        current_status = (qris_trx.status or "").upper()
        signature = qris_trx.signature
        keterangan = qris_trx.keterangan or ""
    finally:
        db.close()

    if current_status in QRIS_PAID_STATUSES:
        return {"success": True, "already": True, "status": "PAID", "message": "Transaksi ini sudah lunas."}
    if current_status in QRIS_DEAD_STATUSES:
        raise HTTPException(status_code=400, detail=f"Transaksi QRIS sudah {current_status}. Buat pesanan baru.")
    if "Fallback" in keterangan:
        raise HTTPException(
            status_code=400,
            detail="Transaksi ini dibuat saat KlikQRIS tidak dapat dihubungi, sehingga tidak bisa disimulasikan.",
        )

    sim = await qris_service.simulate_sandbox_payment(signature)
    if not sim.get("success"):
        raise HTTPException(status_code=502, detail=f"KlikQRIS menolak simulasi: {sim.get('message')}")

    confirmed = await _confirm_paid_with_klikqris(order_id, attempts=4)
    if not confirmed:
        raise HTTPException(
            status_code=502,
            detail="Simulasi terkirim, tetapi KlikQRIS belum mengonfirmasi status SUCCESS. Coba cek status lagi.",
        )

    result = settle_qris_paid(order_id, confirmed.get("paid_at"))
    await _notify_qris_paid(result)
    return {
        "success": bool(result.get("ok")),
        "already": bool(result.get("already")),
        "status": "PAID",
        "paid_at": confirmed.get("paid_at"),
        "invoice_no": result.get("invoice_no"),
        "message": "KlikQRIS mengonfirmasi pembayaran berhasil (SUCCESS).",
    }


@app.post("/api/qris/webhook")
async def klikqris_webhook(request: Request):
    """
    Webhook penerima notifikasi otomatis dari KlikQRIS Sandbox saat pembayaran dieksekusi.
    Wajib membalas HTTP 200 OK dan bersifat idempotent.
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    qris_service.log_webhook_payload(payload)
    order_id = payload.get("order_id")
    incoming_status = (payload.get("status") or "").upper()
    incoming_sig = payload.get("signature")

    logger.info(f"Received KlikQRIS webhook: order_id={order_id}, status={incoming_status}")

    if not order_id:
        return {"status": True, "message": "Received with empty order_id"}

    db = SessionLocal()
    qris_trx = db.query(QrisTransaction).filter(QrisTransaction.order_id == order_id).first()
    stored_sig = qris_trx.signature if qris_trx else None
    db.close()

    if not qris_trx:
        return {"status": False, "message": "Unknown order_id"}

    if not qris_service.validate_webhook_signature(stored_sig, incoming_sig, payload):
        raise HTTPException(status_code=403, detail="Invalid QRIS signature")

    if (qris_trx.status or "").upper() in QRIS_PAID_STATUSES:
        return {"status": True, "message": "Transaction already paid/processed"}

    if incoming_status in QRIS_DEAD_STATUSES:
        mark_qris_terminal(order_id, incoming_status)
        return {"status": True, "message": f"Marked {incoming_status}"}

    if incoming_status not in QRIS_PAID_STATUSES:
        return {"status": True, "message": f"Ignored status {incoming_status or 'EMPTY'}"}

    # Jangan percaya isi webhook begitu saja: pastikan langsung ke API KlikQRIS
    # bahwa transaksi memang SUCCESS sebelum pesanan ditandai lunas.
    confirmed = await _confirm_paid_with_klikqris(order_id, attempts=2)
    if not confirmed:
        logger.warning(f"Webhook PAID for {order_id} not confirmed by KlikQRIS status API; ignored.")
        return {"status": True, "message": "Payment not confirmed by KlikQRIS; ignored"}

    result = settle_qris_paid(
        order_id,
        confirmed.get("paid_at") or payload.get("payment_date") or payload.get("paid_at"),
    )
    await _notify_qris_paid(result)
    return {"status": True, "message": "Webhook processed successfully"}


# ==============================================================================
# SALES CHART & ANALYTICS ENDPOINTS
# ==============================================================================

@app.get("/api/mini/sales-chart")
async def sales_chart_data(tenant_id: int | None = None, period: str = "today"):
    """
    Get sales data grouped by time periods for chart visualization.
    Periods: today, 24h, 1week, 1month, 6month, 1year
    """
    db = SessionLocal()
    tid = tenant_id or 1
    now = datetime.now()

    # Define time ranges based on period
    ranges = {
        "today": (now.replace(hour=0, minute=0, second=0, microsecond=0), now),
        "24h": (now - timedelta(days=1), now),
        "1week": (now - timedelta(days=7), now),
        "1month": (now - timedelta(days=30), now),
        "6month": (now - timedelta(days=180), now),
        "1year": (now - timedelta(days=365), now),
    }

    start_date, end_date = ranges.get(period, ranges["today"])

    # Query sales per day for the period
    sales_data = db.query(
        func.date(Transaction.created_at).label("date"),
        func.sum(Transaction.grand_total).label("total_sales"),
        func.count(Transaction.id).label("trx_count"),
        func.sum(TransactionItem.quantity).label("total_qty")
    ).join(
        TransactionItem, Transaction.id == TransactionItem.transaction_id
    ).filter(
        Transaction.tenant_id == tid,
        Transaction.status == "completed",
        Transaction.created_at >= start_date,
        Transaction.created_at <= end_date
    ).group_by(func.date(Transaction.created_at)).order_by("date").all()

    # Format chart data
    chart_data = []
    for row in sales_data:
        date_obj = row[0]
        if date_obj:
            date_str = date_obj.strftime("%d %b" if period in ["1week", "1month", "6month", "1year"] else "%H:%M")
        else:
            date_str = "Unknown"

        chart_data.append({
            "date": date_str,
            "sales": int(row[1] or 0),
            "transactions": int(row[2] or 0),
            "quantity": int(row[3] or 0)
        })

    # Calculate summary stats
    total_sales = sum(d["sales"] for d in chart_data)
    total_trx = sum(d["transactions"] for d in chart_data)
    avg_sale = total_sales // total_trx if total_trx > 0 else 0

    db.close()

    return {
        "period": period,
        "chart_data": chart_data,
        "summary": {
            "total_sales": total_sales,
            "total_transactions": total_trx,
            "avg_per_trx": avg_sale,
            "data_points": len(chart_data)
        }
    }


# ==============================================================================
# IN-STORE POS DIRECT CHECKOUT (Khusus Kasir di Toko)
# ==============================================================================

@app.post("/api/pos/checkout")
async def pos_direct_checkout(
    req: PosCheckoutRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Kasir / Owner melakukan transaksi penjualan langsung di toko secara cepat.
    Mendukung transaksi reguler (dengan rincian produk) maupun Penjualan Cepat (Quick Sale tanpa rincian barang)."""
    is_itemized = req.is_itemized if req.is_itemized is not None else True

    if is_itemized and not req.items:
        raise HTTPException(status_code=400, detail="Keranjang belanja kosong.")

    quick_val = req.quick_amount or req.amount_paid or 0
    if not is_itemized and quick_val <= 0:
        raise HTTPException(status_code=400, detail="Nominal penjualan cepat harus lebih besar dari Rp 0.")

    db = SessionLocal()
    tenant_id = req.tenant_id or current_user.tenant_id or 1
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    store_name = tenant.store_name if tenant else "Toko Ciamis"
    now = datetime.now()

    method_lower = req.payment_method.lower()
    is_qris = method_lower == "qris"
    is_photo_qris = method_lower in ["photo", "qris_foto", "qris_toko"]

    # ════════════════════════════════════════════════════════════════
    # FLOW 1: QUICK SALE (Penjualan Cepat Tanpa Rincian Barang)
    # ════════════════════════════════════════════════════════════════
    if not is_itemized:
        subtotal = quick_val
        discount = req.discount or 0
        grand_total = max(0, subtotal - discount)

        if is_qris:
            pay_label = "QRIS Sandbox (Cepat)"
            trx_status = "pending"
        elif is_photo_qris:
            pay_label = "QRIS Toko (Cepat)"
            trx_status = "completed"
        else:
            pay_label = "TUNAI (Penjualan Cepat)"
            trx_status = "completed"

        new_trx = Transaction(
            user_id=req.user_id or 0,
            tenant_id=tenant_id,
            payment_method=pay_label,
            total_amount=grand_total,
            subtotal=subtotal,
            total_discount=discount,
            grand_total=grand_total,
            status=trx_status,
            is_itemized=False,
            created_at=now
        )
        db.add(new_trx)
        db.commit()
        db.refresh(new_trx)

        trx_no = generate_invoice_no(db, now)
        new_trx.invoice_no = trx_no
        db.commit()

        # NOTE: Quick Sale TIDAK mengurangi stok dan TIDAK membuat record TransactionItem.

        qris_data = None
        if is_qris:
            order_id = f"POSQC-{new_trx.id:05d}-{secrets.token_hex(2).upper()}"
            try:
                qris_res = await qris_service.create_qris_transaction(
                    order_id=order_id,
                    amount=grand_total,
                    keterangan=f"Quick Sale {trx_no}"
                )
                qris_trx = QrisTransaction(
                    order_id=order_id,
                    invoice_no=trx_no,
                    tenant_id=tenant_id,
                    amount=int(qris_res["amount"]),
                    amount_uniq=int(qris_res["amount_uniq"]),
                    total_amount=int(qris_res["total_amount"]),
                    status=qris_res["status"],
                    signature=qris_res["signature"],
                    qris_url=qris_res["qris_url"],
                    qris_image=qris_res["qris_image"],
                    expired_at=qris_res["expired_at"],
                    keterangan=f"Quick Sale {trx_no}"
                )
                db.add(qris_trx)
                db.commit()
                qris_data = qris_res
            except Exception as e:
                logger.error(f"POS Quick Sale KlikQRIS error: {e}")
                new_trx.status = "cancelled"
                db.commit()
                db.close()
                raise HTTPException(
                    status_code=502,
                    detail="Gagal membuat QRIS. Transaksi dibatalkan."
                )

        db.close()

        change_amount = max(0, (req.amount_paid or grand_total) - grand_total) if not is_qris else 0

        return {
            "success": True,
            "invoice_no": trx_no,
            "subtotal": subtotal,
            "grand_total": grand_total,
            "amount_paid": req.amount_paid or grand_total,
            "change": change_amount,
            "is_qris": is_qris,
            "is_itemized": False,
            "qris": qris_data,
            "receipt_url": f"/api/receipt/{trx_no}",
            "message": "Penjualan Cepat (Quick Sale) berhasil dicatat!"
        }

    # ════════════════════════════════════════════════════════════════
    # FLOW 2: REGULAR SALE (Dengan Rincian Barang & Pengurangan Stok)
    # ════════════════════════════════════════════════════════════════
    try:
        resolved = _resolve_sale_products(db, req.items, tenant_id, allow_drafts=True)
    except HTTPException:
        db.close()
        raise

    subtotal = sum(prod.price * qty for prod, qty in resolved)
    discount = req.discount or 0
    grand_total = max(0, subtotal - discount)

    if is_qris:
        pay_label = "QRIS Sandbox"
        trx_status = "pending"
    elif is_photo_qris:
        pay_label = "QRIS Toko (Fisik)"
        trx_status = "completed"
    else:
        pay_label = "TUNAI (Kasir Toko)"
        trx_status = "completed"

    new_trx = Transaction(
        user_id=req.user_id or 0,
        tenant_id=tenant_id,
        payment_method=pay_label,
        total_amount=grand_total,
        subtotal=subtotal,
        total_discount=discount,
        grand_total=grand_total,
        status=trx_status,
        is_itemized=True,
        created_at=now
    )
    db.add(new_trx)
    db.commit()
    db.refresh(new_trx)

    trx_no = generate_invoice_no(db, now)
    new_trx.invoice_no = trx_no

    for prod, qty in resolved:
        db.add(TransactionItem(
            transaction_id=new_trx.id,
            product_id=prod.id,
            product_name=prod.item_name,
            unit_price=prod.price,
            quantity=qty,
            discount_type=None,
            discount_value=0,
            discount_amount=0,
            subtotal=prod.price * qty
        ))

    db.commit()

    if not is_qris:
        apply_sale_stock(
            db, new_trx,
            notes="Penjualan Langsung Kasir POS",
            created_by=req.user_id or 0,
        )
        db.commit()

    qris_data = None
    if is_qris:
        order_id = f"POS-{new_trx.id:05d}-{secrets.token_hex(2).upper()}"
        try:
            qris_res = await qris_service.create_qris_transaction(
                order_id=order_id,
                amount=grand_total,
                keterangan=f"Kasir POS {trx_no}"
            )
            qris_trx = QrisTransaction(
                order_id=order_id,
                invoice_no=trx_no,
                tenant_id=tenant_id,
                amount=int(qris_res["amount"]),
                amount_uniq=int(qris_res["amount_uniq"]),
                total_amount=int(qris_res["total_amount"]),
                status=qris_res["status"],
                signature=qris_res["signature"],
                qris_url=qris_res["qris_url"],
                qris_image=qris_res["qris_image"],
                expired_at=qris_res["expired_at"],
                keterangan=f"Kasir POS {trx_no}"
            )
            db.add(qris_trx)
            db.commit()
            qris_data = qris_res
        except Exception as e:
            logger.error(f"POS KlikQRIS error: {e}")
            new_trx.status = "cancelled"
            db.commit()
            db.close()
            raise HTTPException(
                status_code=502,
                detail="Gagal membuat QRIS. Transaksi dibatalkan, stok tidak dipotong."
            )

    db.close()

    change_amount = max(0, (req.amount_paid or grand_total) - grand_total) if not is_qris else 0

    return {
        "success": True,
        "invoice_no": trx_no,
        "subtotal": subtotal,
        "grand_total": grand_total,
        "amount_paid": req.amount_paid or grand_total,
        "change": change_amount,
        "is_qris": is_qris,
        "qris": qris_data,
        "receipt_url": f"/api/receipt/{trx_no}",
        "message": "Transaksi Kasir POS berhasil dicatat!"
    }


@app.post("/api/pos/transactions/{invoice_no}/void")
async def pos_void_transaction(
    invoice_no: str,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Membatalkan/meretur transaksi kasir untuk mengembalikan stok (Khusus Hak Akses Owner)."""
    db = SessionLocal()
    trx = db.query(Transaction).filter(Transaction.invoice_no == invoice_no).first()
    if not trx:
        db.close()
        raise HTTPException(status_code=404, detail="Transaksi tidak ditemukan.")

    if (trx.status or "") in VOID_STATUSES:
        db.close()
        raise HTTPException(status_code=400, detail="Transaksi ini sudah pernah dibatalkan sebelumnya.")

    restore_sale_stock(
        db, trx,
        notes="Pembatalan Transaksi Kasir (Salah Pencet / Retur)",
        created_by=current_user.telegram_id,
    )
    trx.status = "voided"
    trx.voided_at = datetime.now()
    trx.void_reason = f"Dibatalkan oleh owner ({current_user.full_name or current_user.telegram_id})"
    db.commit()
    db.close()
    return {
        "success": True,
        "message": f"Transaksi {invoice_no} berhasil dibatalkan dan semua stok produk telah dikembalikan!"
    }


@app.post("/api/pos/transactions/{invoice_no}/restore")
async def pos_restore_transaction(
    invoice_no: str,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Memulihkan transaksi yang sempat dibatalkan: status kembali lunas dan stok kembali terpotong (Khusus Hak Akses Owner)."""
    db = SessionLocal()
    trx = db.query(Transaction).filter(Transaction.invoice_no == invoice_no).first()
    if not trx:
        db.close()
        raise HTTPException(status_code=404, detail="Transaksi tidak ditemukan.")

    if (trx.status or "") not in VOID_STATUSES:
        db.close()
        raise HTTPException(status_code=400, detail="Transaksi ini sedang aktif (tidak dalam status batal).")

    apply_sale_stock(
        db, trx,
        notes="Pemulihan Transaksi Kasir (Stok Kembali Keambil)",
        created_by=current_user.telegram_id,
    )
    trx.status = "completed"
    trx.voided_at = None
    trx.void_reason = None
    db.commit()
    db.close()
    return {
        "success": True,
        "message": f"Transaksi {invoice_no} berhasil dipulihkan! Stok produk kembali dipotong."
    }


@app.get("/api/pos/transactions/recent")
async def get_recent_pos_transactions(tenant_id: int | None = None, limit: int = 10):
    """Daftar riwayat transaksi kasir terkini untuk kontrol kasir / opsi pembatalan jika salah pencet."""
    db = SessionLocal()
    tid = tenant_id or 2
    trxs = db.query(Transaction).filter(
        Transaction.tenant_id == tid
    ).order_by(desc(Transaction.created_at)).limit(limit).all()

    results = []
    for t in trxs:
        items = db.query(TransactionItem).filter(TransactionItem.transaction_id == t.id).all()
        results.append({
            "id": t.id,
            "invoice_no": t.invoice_no or f"INV-{t.id:06d}",
            "payment_method": t.payment_method,
            "grand_total": t.grand_total or t.subtotal or 0,
            "status": t.status or "completed",
            "created_at": t.created_at.strftime("%d/%m/%Y %H:%M") if t.created_at else "-",
            "items": [{"name": it.product_name, "qty": it.quantity, "price": it.unit_price} for it in items]
        })
    db.close()
    return {"transactions": results}


# ==============================================================================
# ONLINE ORDERS MANAGEMENT (Khusus Kasir & Owner)
# ==============================================================================

def _is_customer_online_order(payment_method: str | None) -> bool:
    pm = (payment_method or "").lower()
    return ("ambil mandiri" in pm) or ("delivery" in pm) or ("online" in pm)


@app.get("/api/pos/orders")
async def get_pos_online_orders(
    tenant_id: int | None = None,
    limit: int = 30,
    source: str = "all",
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"])),
):
    """Daftar pesanan toko (dipisahkan antara pesanan online pelanggan dan transaksi kasir POS)."""
    db = SessionLocal()
    try:
        tid = tenant_id or 2
        one_month_ago = datetime.now() - timedelta(days=30)
        src_filter = (source or "all").strip().lower()

        customer_cond = (
            Transaction.payment_method.ilike("%ambil mandiri%")
            | Transaction.payment_method.ilike("%delivery%")
            | Transaction.payment_method.ilike("%online%")
        )

        orders = []
        if src_filter in ("all", "customer"):
            cust_q = (
                db.query(Transaction)
                .filter(
                    Transaction.tenant_id == tid,
                    Transaction.created_at >= one_month_ago,
                    customer_cond,
                )
                .order_by(desc(Transaction.created_at))
                .limit(limit)
                .all()
            )
            orders.extend(cust_q)

        if src_filter in ("all", "kasir"):
            kasir_q = (
                db.query(Transaction)
                .filter(
                    Transaction.tenant_id == tid,
                    Transaction.created_at >= one_month_ago,
                    ~customer_cond,
                )
                .order_by(desc(Transaction.created_at))
                .limit(limit)
                .all()
            )
            orders.extend(kasir_q)

        orders.sort(key=lambda x: x.created_at or datetime.min, reverse=True)

        # Resolve customer names for orders with telegram user_id
        user_ids = {int(o.user_id) for o in orders if o.user_id and int(o.user_id) > 0}
        name_map = {}
        if user_ids:
            bot_users = db.query(BotUser).filter(BotUser.telegram_id.in_(list(user_ids))).all()
            for bu in bot_users:
                name_map[int(bu.telegram_id)] = bu.full_name or (f"@{bu.username}" if bu.username else None)
            missing_ids = [uid for uid in user_ids if not name_map.get(uid)]
            if missing_ids:
                relays = (
                    db.query(ChatRelayMessage)
                    .filter(
                        ChatRelayMessage.customer_telegram_id.in_(missing_ids),
                        ChatRelayMessage.customer_name.isnot(None),
                    )
                    .order_by(desc(ChatRelayMessage.id))
                    .all()
                )
                for rm in relays:
                    cid = int(rm.customer_telegram_id)
                    if cid not in name_map and rm.customer_name:
                        name_map[cid] = rm.customer_name

        results = []
        for o in orders:
            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            order_source = "customer" if _is_customer_online_order(o.payment_method) else "kasir"
            uid = int(o.user_id) if o.user_id else 0
            inv_no = o.invoice_no or f"INV-{o.id:06d}"
            results.append({
                "id": o.id,
                "invoice_no": inv_no,
                "pickup_code": _compute_pickup_code(inv_no, o.tenant_id) if order_source == "customer" else None,
                "payment_method": o.payment_method,
                "grand_total": o.grand_total or o.subtotal or 0,
                "status": o.status or "completed",
                "order_source": order_source,
                "customer_tg_id": uid if order_source == "customer" and uid > 0 else None,
                "customer_name": name_map.get(uid) if order_source == "customer" and uid > 0 else None,
                "created_at": o.created_at.strftime("%d/%m/%Y %H:%M") if o.created_at else "-",
                "items": [{"name": it.product_name, "qty": it.quantity, "price": it.unit_price} for it in items]
            })

        return {
            "orders": results
        }
    finally:
        db.close()


def _parse_qris_expiry(value) -> datetime | None:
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


def _pending_qris_payment(db, invoice_no: str) -> dict | None:
    """
    Data QR terakhir untuk pesanan yang belum dibayar, agar pelanggan bisa membuka
    lagi layar pembayaran. Mengembalikan {"expired": True} bila QR sudah tidak berlaku.
    """
    qt = (
        db.query(QrisTransaction)
        .filter(QrisTransaction.invoice_no == invoice_no)
        .order_by(desc(QrisTransaction.id))
        .first()
    )
    if not qt:
        return None
    st = (qt.status or "").upper()
    if st in QRIS_PAID_STATUSES:
        return None
    exp = _parse_qris_expiry(qt.expired_at)
    if st in QRIS_DEAD_STATUSES or (exp and exp <= datetime.now()):
        return {"expired": True}
    return {
        "expired": False,
        "order_id": qt.order_id,
        "total_amount": qt.total_amount,
        "qris_image": qt.qris_image,
        "qris_url": qt.qris_url,
        "expired_at": exp.isoformat() if exp else None,
        "is_sandbox": qris_service.is_sandbox_mode() and "Fallback" not in (qt.keterangan or ""),
    }


@app.get("/api/mini/customer/orders")
async def mini_customer_orders(
    request: Request,
    tenant_id: int | None = None,
    invoices: str | None = None,
    limit: int = 30,
):
    """Daftar produk & pesanan pelanggan dikelompokkan berdasarkan status pengambilan (belum diambil vs sudah diambil)."""
    tid = tenant_id or 2
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("init_data", "")
    tg_uid = None
    if init_data:
        try:
            tg_user = validate_telegram_init_data(init_data)
            if tg_user and tg_user.get("id"):
                tg_uid = int(tg_user["id"])
        except Exception:
            tg_uid = None

    inv_list = [x.strip() for x in (invoices or "").split(",") if x.strip()][:30]
    customer_cond = (
        Transaction.payment_method.ilike("%ambil mandiri%")
        | Transaction.payment_method.ilike("%delivery%")
        | Transaction.payment_method.ilike("%online%")
    )

    db = SessionLocal()
    try:
        q = db.query(Transaction).filter(
            Transaction.tenant_id == tid,
            customer_cond,
        )
        if tg_uid and inv_list:
            q = q.filter((Transaction.user_id == tg_uid) | (Transaction.invoice_no.in_(inv_list)))
        elif tg_uid:
            q = q.filter(Transaction.user_id == tg_uid)
        elif inv_list:
            q = q.filter(Transaction.invoice_no.in_(inv_list))
        else:
            return {"menunggu_bayar": [], "belum_diambil": [], "sudah_diambil": [], "dibatalkan": [], "orders": []}

        rows = q.order_by(desc(Transaction.created_at)).limit(limit).all()

        STATUS_LABELS = {
            "pending": "Menunggu Pembayaran",
            "diproses": "Belum Diambil",
            "siap_diambil": "Belum Diambil",
            "completed": "Sudah Diambil",
            "cancelled": "Dibatalkan",
            "void": "Dibatalkan",
            "voided": "Dibatalkan",
        }
        belum_diambil = []
        sudah_diambil = []
        dibatalkan = []
        menunggu_bayar = []
        all_orders = []

        for o in rows:
            st = (o.status or "diproses").lower()
            inv_no = o.invoice_no or f"INV-{o.id:06d}"
            qris_payment = None
            status_label = STATUS_LABELS.get(st, st)
            if st in ("completed",):
                pickup_state = "sudah_diambil"
            elif st in ("cancelled", "void", "voided"):
                pickup_state = "dibatalkan"
            elif st == "pending" and o.payment_method and "QRIS" in o.payment_method.upper():
                qris_payment = _pending_qris_payment(db, inv_no)
                if qris_payment and qris_payment.get("expired"):
                    pickup_state = "dibatalkan"
                    status_label = "Pembayaran Kedaluwarsa"
                    qris_payment = None
                else:
                    pickup_state = "menunggu_bayar"
            else:
                pickup_state = "belum_diambil"

            items = db.query(TransactionItem).filter(TransactionItem.transaction_id == o.id).all()
            entry = {
                "id": o.id,
                "invoice_no": inv_no,
                "pickup_code": _compute_pickup_code(inv_no, o.tenant_id),
                "grand_total": o.grand_total or o.subtotal or 0,
                "status": st,
                "status_label": status_label,
                "pickup_state": pickup_state,
                "qris_payment": qris_payment,
                "created_at": o.created_at.strftime("%d/%m/%Y %H:%M") if o.created_at else "-",
                "items": [{"name": it.product_name, "qty": it.quantity, "price": it.unit_price} for it in items],
            }
            all_orders.append(entry)
            if pickup_state == "sudah_diambil":
                sudah_diambil.append(entry)
            elif pickup_state == "dibatalkan":
                dibatalkan.append(entry)
            elif pickup_state == "menunggu_bayar":
                menunggu_bayar.append(entry)
            else:
                belum_diambil.append(entry)

        return {
            "menunggu_bayar": menunggu_bayar,
            "belum_diambil": belum_diambil,
            "sudah_diambil": sudah_diambil,
            "dibatalkan": dibatalkan,
            "orders": all_orders,
        }
    finally:
        db.close()


@app.post("/api/mini/customer/orders/{invoice_no}/cancel")
async def mini_customer_cancel_order(invoice_no: str, request: Request, tenant_id: int | None = None):
    """
    Pelanggan membatalkan sendiri pesanan QRIS yang BELUM dibayar.
    Pesanan yang sudah lunas tidak bisa dibatalkan dari sini (perlu pengembalian dana lewat kasir).
    """
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("init_data", "")
    tg_uid = None
    if init_data and "hash=" in init_data:
        tg_user = validate_telegram_init_data(init_data)
        if not (tg_user and tg_user.get("id")):
            raise HTTPException(status_code=401, detail="Sesi Telegram tidak valid. Buka ulang Mini App.")
        tg_uid = int(tg_user["id"])

    db = SessionLocal()
    try:
        q = db.query(Transaction).filter(Transaction.invoice_no == invoice_no.strip())
        if tenant_id:
            q = q.filter(Transaction.tenant_id == tenant_id)
        trx = q.first()
        if not trx:
            raise HTTPException(status_code=404, detail="Pesanan tidak ditemukan.")
        if not _is_customer_online_order(trx.payment_method):
            raise HTTPException(status_code=403, detail="Transaksi ini bukan pesanan pelanggan.")

        owner_uid = int(trx.user_id or 0)
        if owner_uid > 0 and owner_uid != tg_uid:
            raise HTTPException(status_code=403, detail="Anda tidak berhak membatalkan pesanan milik pengguna lain.")

        cur_st = (trx.status or "").lower()
        if cur_st in ("cancelled", "void", "voided"):
            return {"success": True, "already": True, "status": "cancelled", "message": "Pesanan ini sudah dibatalkan."}
        if not (cur_st == "pending" and "QRIS" in (trx.payment_method or "").upper()):
            raise HTTPException(
                status_code=400,
                detail="Pesanan yang sudah dibayar tidak bisa dibatalkan di sini. Silakan hubungi kasir lewat Chat.",
            )

        qts = db.query(QrisTransaction).filter(QrisTransaction.invoice_no == trx.invoice_no).all()
        if any((qt.status or "").upper() in QRIS_PAID_STATUSES for qt in qts):
            raise HTTPException(status_code=400, detail="Pembayaran pesanan ini sudah masuk. Hubungi kasir lewat Chat.")

        trx.status = "cancelled"
        trx.voided_at = datetime.now()
        trx.void_reason = "Dibatalkan pelanggan sebelum pembayaran QRIS"
        for qt in qts:
            qt.status = "CANCELLED"
            qt.staff_notify_payload = None
        db.commit()
        return {"success": True, "status": "cancelled", "status_label": "Dibatalkan", "message": "Pesanan berhasil dibatalkan."}
    finally:
        db.close()


@app.post("/api/mini/customer/orders/{invoice_no}/confirm-pickup")
async def mini_customer_confirm_pickup(invoice_no: str, request: Request, tenant_id: int | None = None):
    """Pelanggan mengonfirmasi sendiri bahwa pesanan sudah diambil di toko (memotong stok 1x secara idempoten)."""
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query_params.get("init_data", "")
    tg_uid = None
    if init_data and "hash=" in init_data:
        try:
            tg_user = validate_telegram_init_data(init_data)
            if tg_user and tg_user.get("id"):
                tg_uid = int(tg_user["id"])
        except Exception:
            tg_uid = None

    db = SessionLocal()
    try:
        q = db.query(Transaction).filter(Transaction.invoice_no == invoice_no.strip())
        if tenant_id:
            q = q.filter(Transaction.tenant_id == tenant_id)
        trx = q.first()
        if not trx:
            raise HTTPException(status_code=404, detail="Pesanan tidak ditemukan.")

        if not _is_customer_online_order(trx.payment_method):
            raise HTTPException(status_code=403, detail="Transaksi ini bukan pesanan pelanggan.")

        # Jika dibuka dari Telegram Mini App, pastikan pesanan milik user (atau pesanan lokal tanpa user_id)
        if tg_uid and trx.user_id and int(trx.user_id) > 0 and int(trx.user_id) != tg_uid:
            raise HTTPException(status_code=403, detail="Anda tidak berhak mengonfirmasi pesanan milik pengguna lain.")

        cur_st = (trx.status or "").lower()
        if cur_st in ("cancelled", "void", "voided"):
            raise HTTPException(status_code=400, detail="Pesanan ini sudah dibatalkan.")
        if cur_st == "pending" and "QRIS" in (trx.payment_method or "").upper():
            raise HTTPException(status_code=400, detail="Pesanan ini belum dibayar. Selesaikan pembayaran QRIS terlebih dahulu.")

        if cur_st == "completed":
            return {
                "success": True,
                "already_completed": True,
                "status": "completed",
                "status_label": "Sudah Diambil",
                "message": "Pesanan ini memang sudah berstatus Sudah Diambil.",
            }

        apply_sale_stock(
            db,
            trx,
            notes=f"Konfirmasi Pengambilan oleh Pelanggan ({trx.invoice_no})",
            created_by=tg_uid or 0,
            strict=False,
        )
        trx.status = "completed"
        db.commit()
        return {
            "success": True,
            "already_completed": False,
            "status": "completed",
            "status_label": "Sudah Diambil",
            "message": "Terima kasih! Pesanan dikonfirmasi sudah diambil.",
        }
    finally:
        db.close()


@app.put("/api/pos/orders/{trx_id}/status")
async def update_pos_order_status(
    trx_id: int,
    req: OrderStatusUpdateRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Kasir / Owner memperbarui status pesanan online (misal: 'siap_diambil', 'completed', atau 'cancelled')."""
    db = SessionLocal()
    trx = db.query(Transaction).filter(Transaction.id == trx_id).first()
    if not trx:
        db.close()
        raise HTTPException(status_code=404, detail="Pesanan tidak ditemukan.")

    old_status = (trx.status or "").lower()
    new_status = (req.status or "").lower()

    stock_deducted = False
    if new_status == "cancelled" and old_status != "cancelled":
        # Kembalikan stok hanya jika sebelumnya sudah pernah terpotong
        restored = restore_sale_stock(
            db, trx,
            notes=f"Pembatalan Pesanan Online #{trx.id} oleh {current_user.role}",
            created_by=current_user.telegram_id,
        )
        logger.info(f"Pesanan #{trx_id} dibatalkan oleh {current_user.telegram_id} ({current_user.role}). Stok diretur: {restored}")
    elif new_status == "completed" and old_status != "completed":
        # Pelanggan datang mengambil barang & dikonfirmasi kasir -> potong stok sekarang (idempoten)
        stock_deducted = apply_sale_stock(
            db, trx,
            notes=f"Konfirmasi Pengambilan Pesanan #{trx.id} oleh {current_user.role}",
            created_by=current_user.telegram_id,
            strict=False,
        )
        logger.info(f"Pesanan #{trx_id} dikonfirmasi diambil oleh {current_user.telegram_id}. Stok dipotong: {stock_deducted}")
    elif old_status == "cancelled" and new_status == "completed":
        stock_deducted = apply_sale_stock(
            db, trx,
            notes=f"Reaktivasi & Pengambilan Pesanan #{trx.id} oleh {current_user.role}",
            created_by=current_user.telegram_id,
            strict=False,
        )

    trx.status = new_status
    db.commit()

    # Kirim notifikasi bot Telegram ke pembeli jika status berubah
    status_label = {
        "siap_diambil": "🛍️ *PESANAN ANDA SUDAH SIAP DIAMBIL!*\n\nSilakan datang ke toko untuk mengambil pesanan Anda.",
        "completed": "✅ *PESANAN SUDAH DIAMBIL!*\n\nTerima kasih telah berbelanja di Toko Ciamis.",
        "diproses": "⏳ *PESANAN SEDANG DISIAPKAN* oleh kasir toko.",
        "cancelled": "❌ *PESANAN DIBATALKAN* oleh pihak toko."
    }.get(new_status, f"Status pesanan Anda kini: *{new_status}*")

    if BOT_TOKEN and trx.user_id:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                    json={
                        "chat_id": trx.user_id,
                        "text": f"📢 *UPDATE PESANAN `{trx.invoice_no}`*\n\n{status_label}",
                        "parse_mode": "Markdown"
                    }
                )
        except Exception as e:
            logger.error(f"Failed to notify user about order status: {e}")

    db.close()
    return {"success": True, "message": f"Status pesanan berhasil diubah menjadi '{new_status}'"}



# ==============================================================================
# PRODUCT MANAGEMENT ENDPOINTS (Owner & Kasir)
# ==============================================================================

@app.get("/api/mini/user-role")
async def mini_user_role(request: Request, user_id: int | None = None, role: str | None = None):
    """Detect current user's role: 'owner', 'kasir', or 'customer'."""
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    dev_role = request.headers.get("X-Dev-Role") or role
    if not dev_role and init_data:
        if "role=owner" in init_data or "dev_role=owner" in init_data:
            dev_role = "owner"
        elif "role=kasir" in init_data or "dev_role=kasir" in init_data:
            dev_role = "kasir"

    tg_user = None
    if init_data and "hash=" in init_data:
        try:
            tg_user = validate_telegram_init_data(init_data)
        except Exception:
            pass

    target_id = None
    if tg_user and tg_user.get("id"):
        target_id = tg_user.get("id")
    elif user_id:
        target_id = user_id

    role_val = "customer"
    tenant_id = None
    full_name = "Pelanggan"

    db = SessionLocal()
    if target_id:
        bot_user = db.query(BotUser).filter(
            BotUser.telegram_id == target_id,
            BotUser.is_active == True
        ).first()
        if bot_user:
            role_val = bot_user.role
            tenant_id = bot_user.tenant_id
            full_name = bot_user.full_name or "Kasir/Owner"
    elif dev_role:
        # Browser / standalone testing mode
        bot_user = db.query(BotUser).filter(
            BotUser.role == dev_role,
            BotUser.is_active == True
        ).first()
        if bot_user:
            role_val = bot_user.role
            tenant_id = bot_user.tenant_id
            full_name = bot_user.full_name or ("Kasir" if dev_role == "kasir" else "Owner")
        else:
            role_val = dev_role
            tenant_id = 1
            full_name = "Kasir" if dev_role == "kasir" else "Owner"
    db.close()

    return {
        "role": role_val,
        "tenant_id": tenant_id or 1,
        "full_name": full_name,
        "is_staff": role_val in ["owner", "kasir"]
    }


@app.get("/api/mini/product/next-sku")
async def mini_preview_next_sku(
    name: str = "Produk",
    category: str = "Umum",
    tenant_id: int | None = None,
):
    """Preview the next auto-incremented unique SKU for a new product."""
    db = SessionLocal()
    sku = generate_unique_sku(db, name or "Produk", category, tenant_id)
    db.close()
    return {"sku": sku}


@app.get("/api/mini/product/check-duplicate")
async def mini_check_duplicate_product(
    name: str,
    tenant_id: int | None = None,
    exclude_id: int | None = None,
):
    """Check whether a product name duplicates or closely resembles existing products."""
    db = SessionLocal()
    similar = find_similar_products(db, name, tenant_id=tenant_id, exclude_id=exclude_id)
    db.close()
    return {
        "has_similar": len(similar) > 0,
        "similar_products": similar,
        "warning": format_similarity_warning(similar),
    }


def _clean_min_stock(v) -> int:
    """Stok Minimal: bilangan bulat 0–99999 (0 = pakai batas standar 5)."""
    try:
        return max(0, min(int(v or 0), 99999))
    except (TypeError, ValueError):
        return 0


@app.post("/api/mini/product")
async def mini_create_product(
    req: ProductManageRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Add a new product to store catalog (Owner & Kasir)."""
    db = SessionLocal()
    tid = req.tenant_id or current_user.tenant_id or 2

    clean_name = req.item_name.strip()
    clean_stock = max(0, min(int(req.stock or 0), 99999))
    clean_price = max(0, int(req.price or 0))
    clean_cat = (req.category or "Lainnya").strip()

    # Validasi atau generate SKU unik
    custom_sku = (req.sku or "").strip().upper()
    if custom_sku:
        sku_exists = db.query(Product.id).filter(Product.sku == custom_sku).first()
        if sku_exists:
            db.close()
            raise HTTPException(
                status_code=400,
                detail=f"SKU '{custom_sku}' sudah digunakan oleh produk lain. Gunakan SKU lain atau kosongkan untuk otomatis."
            )
        sku_val = custom_sku
    else:
        sku_val = generate_unique_sku(db, clean_name, clean_cat, tid)

    # Wajib unik: nama produk yang sama persis (ignoring case/whitespace) selalu ditolak
    norm_clean = " ".join(clean_name.lower().split())
    tenant_prods = db.query(Product).filter(Product.tenant_id == tid).all()
    exact_dup = next(
        (p for p in tenant_prods if " ".join((p.item_name or "").lower().split()) == norm_clean),
        None,
    )
    if exact_dup:
        db.close()
        raise HTTPException(
            status_code=400,
            detail=f"Nama produk '{exact_dup.item_name}' sudah ada di toko ini. Nama produk harus unik.",
        )

    # Deteksi kemiripan nama produk
    similar = find_similar_products(db, clean_name, tenant_id=tid)
    warning_msg = format_similarity_warning(similar)
    if similar and not req.allow_duplicate:
        db.close()
        raise HTTPException(
            status_code=409,
            detail={
                "message": warning_msg,
                "similar_products": similar,
            },
        )

    # Pastikan kategori tersimpan di tabel categories database
    if clean_cat:
        cat_exists = db.query(Category).filter(
            Category.tenant_id == tid,
            func.lower(Category.name) == clean_cat.lower()
        ).first()
        if not cat_exists:
            db.add(Category(tenant_id=tid, name=clean_cat, icon="📦"))
            db.commit()

    max_id = db.query(func.max(Product.id)).scalar() or 0
    new_id = max_id + 1

    clean_cost = max(0, int(req.cost_price or 0))
    clean_consign = bool(req.is_consignment)
    clean_supplier = (req.consignment_supplier or "").strip() if clean_consign else None
    if clean_consign and not clean_supplier:
        db.close()
        raise HTTPException(status_code=400, detail="Nama supplier konsinyasi wajib diisi jika produk ditandai konsinyasi.")
    if clean_price <= 0:
        db.close()
        raise HTTPException(status_code=400, detail="Harga jual harus berupa angka positif lebih dari 0.")

    new_prod = Product(
        id=new_id,
        sku=sku_val,
        category=clean_cat,
        subcategory=req.subcategory or clean_cat,
        item_name=clean_name,
        price=clean_price,
        cost_price=clean_cost,
        stock=clean_stock,
        min_stock=_clean_min_stock(req.min_stock) or 0,
        image_url=req.image_url,
        tenant_id=tid,
        is_consignment=clean_consign,
        consignment_supplier=clean_supplier,
    )
    db.add(new_prod)
    if clean_stock > 0:
        db.add(StockMovement(
            product_id=new_id,
            tenant_id=tid,
            movement_type="in",
            quantity=clean_stock,
            created_by=current_user.telegram_id,
        ))
    db.commit()
    db.refresh(new_prod)
    db.close()

    return {
        "success": True,
        "message": f"Produk '{clean_name}' berhasil ditambahkan!",
        "warning": warning_msg,
        "similar_products": similar,
        "product": {
            "id": new_prod.id,
            "sku": new_prod.sku,
            "item_name": new_prod.item_name,
            "category": new_prod.category,
            "price": new_prod.price,
            "cost_price": new_prod.cost_price or 0,
            "stock": new_prod.stock,
            "min_stock": int(new_prod.min_stock or 0),
            "image_url": new_prod.image_url,
            "is_consignment": bool(new_prod.is_consignment),
            "consignment_supplier": new_prod.consignment_supplier or "",
        }
    }


class QuickProductRequest(BaseModel):
    item_name: str
    price: int
    allow_similar: bool = False
    tenant_id: int | None = None


@app.post("/api/mini/product/quick")
async def mini_quick_product(
    req: QuickProductRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Tambah barang saat transaksi: cukup nama dan harga jual, sisanya dilengkapi nanti."""
    tid = req.tenant_id or current_user.tenant_id or 2
    name = " ".join(req.item_name.split())[:255]
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Nama barang wajib diisi.")
    if not 0 < req.price <= 100_000_000:
        raise HTTPException(status_code=400, detail="Harga jual harus lebih dari 0.")

    db = SessionLocal()
    try:
        similar = [
            {**m, "is_exact": " ".join((m["item_name"] or "").lower().split()) == name.lower()}
            for m in find_similar_products(db, name, tenant_id=tid)
        ]
        if any(m["is_exact"] for m in similar) or (similar and not req.allow_similar):
            raise HTTPException(status_code=409, detail={
                "message": "Barang dengan nama mirip sudah ada.",
                "similar_products": similar,
            })
        category = "Lainnya"
        prod = Product(
            sku=generate_unique_sku(db, name, category, tid),
            category=category,
            subcategory=category,
            item_name=name,
            price=req.price,
            cost_price=0,
            stock=0,
            min_stock=0,
            tenant_id=tid,
            is_draft=True,
        )
        db.add(prod)
        db.commit()
        return {"success": True, "product": {
            "id": prod.id, "sku": prod.sku, "item_name": prod.item_name, "category": prod.category,
            "price": prod.price, "cost_price": 0, "stock": 0, "min_stock": 0, "image_url": None,
            "is_draft": True, "is_consignment": False, "consignment_supplier": "",
        }}
    finally:
        db.close()


class FillCostItem(BaseModel):
    product_id: int
    cost_price: int = 0
    stock: int | None = None


class FillCostRequest(BaseModel):
    tenant_id: int | None = None
    items: list[FillCostItem]


@app.post("/api/mini/stock/fill-cost")
async def mini_stock_fill_cost(
    req: FillCostRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Isi Harga Beli banyak barang sekaligus. Stok hanya dipakai untuk barang baru yang stoknya belum diisi."""
    if not req.items:
        raise HTTPException(status_code=400, detail="Belum ada Harga Beli yang diisi.")
    tid = req.tenant_id or current_user.tenant_id or 2
    db = SessionLocal()
    try:
        for it in req.items:
            prod = db.query(Product).filter(
                Product.id == it.product_id,
                (Product.tenant_id == tid) | (Product.tenant_id == None)  # noqa: E711
            ).first()
            if not prod:
                raise HTTPException(status_code=404, detail="Ada barang yang sudah tidak ada di katalog. Muat ulang lalu coba lagi.")
            fill_stock = bool(prod.is_draft) and it.stock is not None
            if not (0 if fill_stock else 1) <= it.cost_price <= 100_000_000:
                raise HTTPException(status_code=400, detail=f"Harga Beli '{prod.item_name}' harus lebih dari 0.")
            if it.cost_price:
                prod.cost_price = it.cost_price
            if fill_stock:
                old_stock = prod.stock or 0
                prod.stock = max(0, min(it.stock, 99999))
                if prod.stock != old_stock:
                    diff = prod.stock - old_stock
                    db.add(StockMovement(
                        product_id=prod.id, tenant_id=tid, movement_type="in" if diff > 0 else "out",
                        quantity=diff, created_by=current_user.telegram_id,
                    ))
            sync_product_details(db, prod, stock_counted=fill_stock)
        db.commit()
        return {"success": True, "message": f"Data {len(req.items)} barang tersimpan.", "updated": len(req.items)}
    finally:
        db.close()


@app.put("/api/mini/product/{product_id}")
async def mini_update_product(
    product_id: int,
    req: ProductManageRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Update an existing product (Owner & Kasir)."""
    db = SessionLocal()
    prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        db.close()
        raise HTTPException(status_code=404, detail="Produk tidak ditemukan.")

    clean_name = req.item_name.strip()
    clean_stock = max(0, min(int(prod.stock or 0) if req.stock is None else int(req.stock), 99999))
    clean_price = max(0, int(req.price or 0))
    clean_cat = (req.category or prod.category or "Lainnya").strip()

    tid = prod.tenant_id or req.tenant_id or current_user.tenant_id or 2

    # Validasi SKU unik saat update
    custom_sku = (req.sku or "").strip().upper()
    if custom_sku:
        sku_conflict = db.query(Product).filter(
            Product.sku == custom_sku,
            Product.id != product_id,
        ).first()
        if sku_conflict:
            db.close()
            raise HTTPException(
                status_code=400,
                detail=f"SKU '{custom_sku}' sudah digunakan oleh produk '{sku_conflict.item_name}'."
            )
        prod.sku = custom_sku
    elif not prod.sku:
        prod.sku = generate_unique_sku(db, clean_name, clean_cat, tid)

    # Wajib unik: nama produk tidak boleh sama persis dengan produk lain di toko ini
    norm_clean = " ".join(clean_name.lower().split())
    other_prods = db.query(Product).filter(Product.tenant_id == tid, Product.id != product_id).all()
    exact_dup = next(
        (p for p in other_prods if " ".join((p.item_name or "").lower().split()) == norm_clean),
        None,
    )
    if exact_dup:
        db.close()
        raise HTTPException(
            status_code=400,
            detail=f"Nama produk '{exact_dup.item_name}' sudah ada di toko ini. Nama produk harus unik.",
        )

    # Deteksi kemiripan / duplikasi nama produk (kecuali dirinya sendiri)
    similar = find_similar_products(db, clean_name, tenant_id=tid, exclude_id=product_id)
    warning_msg = format_similarity_warning(similar)
    if similar and not req.allow_duplicate:
        db.close()
        raise HTTPException(
            status_code=409,
            detail={
                "message": warning_msg,
                "similar_products": similar,
            },
        )

    # Pastikan kategori tersimpan di tabel categories database
    if clean_cat:
        cat_exists = db.query(Category).filter(
            Category.tenant_id == tid,
            func.lower(Category.name) == clean_cat.lower()
        ).first()
        if not cat_exists:
            db.add(Category(tenant_id=tid, name=clean_cat, icon="📦"))

    # Kolom yang tidak dikirim (misal tombol tambah stok) tidak boleh ikut terhapus
    sent = getattr(req, "model_fields_set", None) or req.__fields_set__  # pydantic v2 / v1
    clean_cost = max(0, int(req.cost_price or 0)) if "cost_price" in sent else int(prod.cost_price or 0)
    if "is_consignment" in sent:
        clean_consign = bool(req.is_consignment)
        clean_supplier = (req.consignment_supplier or "").strip() if clean_consign else None
        if clean_consign and not clean_supplier:
            db.close()
            raise HTTPException(status_code=400, detail="Nama supplier konsinyasi wajib diisi jika produk ditandai konsinyasi.")
    else:
        clean_consign = bool(prod.is_consignment)
        clean_supplier = prod.consignment_supplier

    old_stock = prod.stock or 0
    prod.item_name = clean_name
    prod.category = clean_cat
    if req.subcategory:
        prod.subcategory = req.subcategory
    prod.price = clean_price
    prod.cost_price = clean_cost
    prod.is_consignment = clean_consign
    prod.consignment_supplier = clean_supplier
    prod.stock = clean_stock
    if req.min_stock is not None:
        prod.min_stock = _clean_min_stock(req.min_stock)
    if req.image_url == "" or req.image_url is None:
        if req.image_url == "":
            prod.image_url = None
    else:
        prod.image_url = req.image_url
    sync_product_details(db, prod, stock_counted=req.stock is not None)

    diff_stock = clean_stock - old_stock
    if diff_stock != 0:
        db.add(StockMovement(
            product_id=prod.id,
            tenant_id=tid,
            movement_type="in" if diff_stock > 0 else "out",
            quantity=diff_stock,
            created_by=current_user.telegram_id,
        ))

    db.commit()
    db.refresh(prod)
    db.close()

    return {
        "success": True,
        "message": f"Produk '{prod.item_name}' berhasil diperbarui!",
        "warning": warning_msg,
        "similar_products": similar,
        "product": {
            "id": prod.id,
            "sku": prod.sku,
            "item_name": prod.item_name,
            "category": prod.category,
            "price": prod.price,
            "cost_price": prod.cost_price or 0,
            "stock": prod.stock,
            "min_stock": int(prod.min_stock or 0),
            "is_draft": bool(prod.is_draft),
            "image_url": prod.image_url,
            "is_consignment": bool(prod.is_consignment),
            "consignment_supplier": prod.consignment_supplier or "",
        }
    }


@app.delete("/api/mini/product/{product_id}")
async def mini_delete_product(
    product_id: int,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Delete a product from store catalog (Khusus Owner)."""
    db = SessionLocal()
    prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        db.close()
        raise HTTPException(status_code=404, detail="Produk tidak ditemukan.")

    name = prod.item_name
    db.query(StockMovement).filter(StockMovement.product_id == product_id).delete(synchronize_session=False)
    db.delete(prod)
    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Produk '{name}' berhasil dihapus!"
    }


# ==============================================================================
# CATEGORY MANAGEMENT (Persist ke Database MySQL per Tenant)
# ==============================================================================

@app.get("/api/mini/categories")
async def mini_get_categories(tenant_id: int | None = None):
    """Ambil daftar kategori toko per tenant yang tersimpan di database MySQL."""
    db = SessionLocal()
    tid = tenant_id or 2

    cats = db.query(Category).filter(
        (Category.tenant_id == tid) | (Category.tenant_id == None)
    ).order_by(Category.id).all()

    # Jika database belum ada kategori untuk tenant ini, inisialisasi default categories
    if not cats:
        defaults = [
            ("Sembako", "🍚"),
            ("Makanan", "🍟"),
            ("Minuman", "🥤"),
            ("Kebersihan", "🧼"),
            ("Obat & Mandi", "💊")
        ]
        cats = []
        for name, icon in defaults:
            c = Category(tenant_id=tid, name=name, icon=icon)
            db.add(c)
            cats.append(c)
        db.commit()
        for c in cats:
            db.refresh(c)

    # Pastikan kategori dari produk yang ada di DB juga terdaftar di tabel categories
    existing_cat_names = {c.name.strip().lower(): c for c in cats}
    prod_cats = db.query(Product.category).filter(
        (Product.tenant_id == tid) | (Product.tenant_id == None)
    ).distinct().all()

    new_from_prods = False
    for pc in prod_cats:
        c_name = (pc[0] or "").strip()
        if c_name and c_name.lower() not in existing_cat_names:
            new_cat = Category(tenant_id=tid, name=c_name, icon="📦")
            db.add(new_cat)
            cats.append(new_cat)
            existing_cat_names[c_name.lower()] = new_cat
            new_from_prods = True
    if new_from_prods:
        db.commit()

    results = [{"id": c.id, "name": c.name, "icon": c.icon or "📦"} for c in cats]
    db.close()
    return {"categories": results}


@app.post("/api/mini/categories")
async def mini_create_category(
    req: CategoryManageRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Tambah kategori baru ke database (meski belum ada produknya)."""
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama kategori tidak boleh kosong.")

    db = SessionLocal()
    tid = req.tenant_id or current_user.tenant_id or 2

    # Cek duplikat per tenant
    exists = db.query(Category).filter(
        Category.tenant_id == tid,
        func.lower(Category.name) == name.lower()
    ).first()
    if exists:
        db.close()
        raise HTTPException(status_code=400, detail=f"Kategori '{name}' sudah ada di database.")

    new_cat = Category(
        tenant_id=tid,
        name=name,
        icon=req.icon or "📦"
    )
    db.add(new_cat)
    db.commit()
    db.refresh(new_cat)
    db.close()

    return {
        "success": True,
        "message": f"Kategori '{name}' berhasil disimpan ke database!",
        "category": {
            "id": new_cat.id,
            "name": new_cat.name,
            "icon": new_cat.icon
        }
    }


@app.put("/api/mini/categories/{category_id}")
async def mini_update_category(
    category_id: int,
    req: CategoryManageRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Ubah nama/icon kategori di database dan sinkronisasi produk terkait."""
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nama kategori tidak boleh kosong.")

    db = SessionLocal()
    cat = db.query(Category).filter(Category.id == category_id).first()
    if not cat:
        db.close()
        raise HTTPException(status_code=404, detail="Kategori tidak ditemukan.")

    old_name = cat.name
    tid = cat.tenant_id or req.tenant_id or current_user.tenant_id or 2

    # Cek duplikat jika nama berubah
    if old_name.lower() != name.lower():
        exists = db.query(Category).filter(
            Category.tenant_id == tid,
            Category.id != category_id,
            func.lower(Category.name) == name.lower()
        ).first()
        if exists:
            db.close()
            raise HTTPException(status_code=400, detail=f"Kategori '{name}' sudah ada di database.")

    cat.name = name
    if req.icon:
        cat.icon = req.icon

    # Sinkronkan produk yang memakai kategori lama di tenant ini
    db.query(Product).filter(
        Product.tenant_id == tid,
        Product.category == old_name
    ).update({Product.category: name}, synchronize_session=False)

    db.commit()
    db.refresh(cat)
    db.close()

    return {
        "success": True,
        "message": f"Kategori berhasil diperbarui menjadi '{name}'!",
        "category": {
            "id": cat.id,
            "name": cat.name,
            "icon": cat.icon
        }
    }


@app.delete("/api/mini/categories/{category_id}")
async def mini_delete_category(
    category_id: int,
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner"]))
):
    """Hapus kategori dari database (Khusus Owner)."""
    db = SessionLocal()
    cat = db.query(Category).filter(Category.id == category_id).first()
    if not cat:
        db.close()
        raise HTTPException(status_code=404, detail="Kategori tidak ditemukan.")

    cat_name = cat.name
    tid = cat.tenant_id or tenant_id or 2

    # Set kategori produk yang menggunakan kategori ini menjadi 'Lainnya'
    db.query(Product).filter(
        Product.tenant_id == tid,
        Product.category == cat_name
    ).update({Product.category: "Lainnya"}, synchronize_session=False)

    db.delete(cat)
    db.commit()
    db.close()

    return {
        "success": True,
        "message": f"Kategori '{cat_name}' berhasil dihapus dari database."
    }


@app.post("/api/mini/upload-image")
async def mini_upload_image(
    file: UploadFile = File(...),
    product_id: int | None = Form(None),
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """
    Upload an image file directly from local storage/device.
    Saves image to uploads/ folder and optionally updates product's image_url.
    """
    if not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File harus berupa gambar (JPEG, PNG, WEBP, dll).")

    # Generate unique filename
    ext = os.path.splitext(file.filename or "")[1].lower()
    if not ext or ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        ext = ".jpg"

    safe_name = f"prod_{secrets.token_hex(8)}{ext}"
    uploads_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
    os.makedirs(uploads_dir, exist_ok=True)
    target_path = os.path.join(uploads_dir, safe_name)

    # Save contents
    contents = await file.read()
    with open(target_path, "wb") as f:
        f.write(contents)

    image_rel_url = f"/uploads/{safe_name}"

    # If product_id given, immediately update product in DB
    updated_prod = None
    if product_id:
        db = SessionLocal()
        prod = db.query(Product).filter(Product.id == product_id).first()
        if prod:
            prod.image_url = image_rel_url
            # Also sync to same product name across tenants so customer & cashier always see it
            same_name_prods = db.query(Product).filter(Product.item_name == prod.item_name).all()
            for sp in same_name_prods:
                sp.image_url = image_rel_url
            db.commit()
            db.refresh(prod)
            updated_prod = {
                "id": prod.id,
                "item_name": prod.item_name,
                "image_url": prod.image_url
            }
        db.close()

    return {
        "success": True,
        "message": "Gambar berhasil diunggah!",
        "image_url": image_rel_url,
        "product": updated_prod
    }


# ==============================================================================
# STOCK MANAGEMENT: OCR FOTO CATATAN & SPREADSHEET (EXCEL/CSV)
# ==============================================================================
import base64
import io
try:
    import pandas as pd
except ImportError:
    pd = None
from openai import AsyncOpenAI
from config import OPENROUTER_API_KEY, OPENROUTER_CHAT_MODEL

class BatchProductItem(BaseModel):
    name: str
    category: str | None = "Sembako"
    price: int = 0
    cost_price: int = 0
    stock: int = 100
    sku: str | None = None
    target_product_id: int | None = None
    create_new: bool = False
    is_consignment: bool = False
    consignment_supplier: str | None = None

class BatchProductRequest(BaseModel):
    tenant_id: int | None = 1
    items: list[BatchProductItem]


@app.post("/api/mini/stock/ocr-photo")
async def mini_stock_ocr_photo(
    file: UploadFile = File(...),
    tenant_id: int | None = Form(None),
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Membaca catatan stok / bon / tulisan tangan di kertas menggunakan AI Vision."""
    ct = (file.content_type or "").lower()
    fname = (file.filename or "").lower()
    is_img_ext = fname.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".gif"))
    if ct and not ct.startswith("image/") and not (ct == "application/octet-stream" and is_img_ext):
        raise HTTPException(status_code=400, detail="File harus berupa gambar (JPG, PNG, dll).")

    contents = await file.read()
    b64_img = base64.b64encode(contents).decode("utf-8")
    media_type = ct if ct.startswith("image/") else "image/jpeg"
    
    prompt = """
Kamu adalah asisten kasir toko kelontong Indonesia yang sangat teliti.
Tolong baca dan analisa catatan kertas / tulisan tangan / faktur / bon barang masuk ini.
Ekstrak setiap item barang yang ada ke dalam format JSON array murni.

PENTING TENTANG STOK DAN HARGA (HINDARI ANOMALI):
- JANGAN TERTUKAR antara Qty/Kuantitas/Stok barang dengan Harga Satuan atau Total Rupiah.
  Contoh: 'Indomie 10 bks @ 3.500 = 35.000' -> stock: 10, price: 3500 (BUKAN stock: 35000).
- Kuantitas fisik toko kelontong umumnya bernilai 1 s/d 200 pcs. Jika melihat angka di atas 1000 (misal: 3500, 15000), itu adalah HARGA dalam Rupiah, BUKAN stok!
- stock: kuantitas/stok barang fisik dalam angka integer (default 10 jika tidak tertera di catatan).
- price: harga satuan jual dalam rupiah integer bulat.

Untuk setiap produk yang ditemukan, berikan field:
- name: nama produk yang jelas dan rapi (misal: "Beras Rojolele 5kg", "Telur Ayam Negeri 1kg", "Indomie Goreng", "Sabun Lifebuoy")
- category: pilih salah satu kategori yang paling cocok dari: "Sembako", "Makanan", "Minuman", "Kebersihan", "Obat & Mandi", atau "Lainnya"
- cost_price: harga beli / modal / setor ke supplier dalam integer bulat, biasanya ditulis setelah kata 'beli' atau 'modal' (0 jika tidak tertera di catatan)
- price: harga jual dalam angka integer bulat, biasanya ditulis setelah kata 'jual'. Jika hanya ada satu harga tanpa keterangan, anggap itu harga jual (jika tidak tertera, 0 atau perkiraan wajar)
- stock: jumlah stok/kuantitas dalam angka integer (default 10 jika tidak tertera)
- is_consignment: true jika catatan menyebut titipan/konsinyasi, selain itu false
- consignment_supplier: nama supplier/penitip jika ada di catatan (string kosong "" jika tidak ada)

Jawab HANYA dalam format JSON array valid, contoh:
[
  {"name": "Beras Rojolele 5kg", "category": "Sembako", "cost_price": 68000, "price": 75000, "stock": 10, "is_consignment": false, "consignment_supplier": ""},
  {"name": "Risoles Bu Sari", "category": "Makanan", "cost_price": 2000, "price": 3000, "stock": 15, "is_consignment": true, "consignment_supplier": "Bu Sari"}
]
Jangan tambahkan teks pembuka atau markdown lain, hanya JSON array.
"""
    try:
        from ai_client import get_chat_client_and_model
        client, chat_model = get_chat_client_and_model()
        res = await client.chat.completions.create(
            model=chat_model,
            max_tokens=2500,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64_img}"}}
                ]
            }]
        )
        raw_text = (res.choices[0].message.content or "").strip()
        if raw_text.startswith("```json"):
            raw_text = raw_text[7:]
        if raw_text.startswith("```"):
            raw_text = raw_text[3:]
        if raw_text.endswith("```"):
            raw_text = raw_text[:-3]
        raw_text = raw_text.strip()
        if not raw_text:
            raise ValueError("AI tidak mengembalikan teks dari foto. Coba foto ulang lebih jelas.")
        if not raw_text.startswith("[") and "[" in raw_text and "]" in raw_text:
            raw_text = raw_text[raw_text.find("["):raw_text.rfind("]") + 1]
        
        parsed = json.loads(raw_text)
        if not isinstance(parsed, list):
            parsed = [parsed]

        tid = tenant_id or current_user.tenant_id or 1
        db = SessionLocal()
        try:
            enriched = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                item_name = str(item.get("name") or "").strip()
                item_cat = str(item.get("category") or "Sembako").strip()
                similar = find_similar_products(db, item_name, tenant_id=tid, threshold=0.68, limit=3) if item_name else []
                proposed_sku = generate_unique_sku(db, item_name or "Produk", item_cat, tid)

                matched_product = None
                match_status = "new"
                if similar:
                    top = similar[0]
                    prod_obj = db.query(Product).filter(Product.id == top["id"]).first()
                    if prod_obj:
                        matched_product = {
                            "id": prod_obj.id,
                            "sku": prod_obj.sku,
                            "item_name": prod_obj.item_name,
                            "category": prod_obj.category,
                            "price": prod_obj.price,
                            "stock": prod_obj.stock or 0,
                        }
                        match_status = "exact" if top["match_type"] == "exact" else "similar"

                item["match_status"] = match_status
                item["matched_product"] = matched_product
                item["similar_products"] = similar
                item["proposed_sku"] = proposed_sku
                item["target_product_id"] = matched_product["id"] if (matched_product and match_status == "exact") else None
                item["create_new"] = False if (matched_product and match_status == "exact") else True
                item["sku"] = matched_product["sku"] if (matched_product and match_status == "exact") else proposed_sku
                item["cost_price"] = int(item.get("cost_price") or (prod_obj.cost_price if (matched_product and match_status == "exact" and prod_obj) else 0) or 0)
                item["is_consignment"] = bool(item.get("is_consignment") or (prod_obj.is_consignment if (matched_product and match_status == "exact" and prod_obj) else False))
                item["consignment_supplier"] = str(item.get("consignment_supplier") or (prod_obj.consignment_supplier if (matched_product and match_status == "exact" and prod_obj) else "") or "").strip()
                enriched.append(item)
        finally:
            db.close()

        return {
            "success": True,
            "items": enriched,
            "count": len(enriched)
        }
    except Exception as e:
        logger.error(f"Error OCR photo: {e}")
        raise HTTPException(status_code=500, detail=f"Gagal memproses gambar catatan: {str(e)}")


@app.post("/api/mini/stock/save-batch")
async def mini_stock_save_batch(
    req: BatchProductRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Menyimpan banyak produk sekaligus ke database hasil OCR atau input massal."""
    db = SessionLocal()
    tid = req.tenant_id or current_user.tenant_id or 1
    added_count = 0
    updated_count = 0
    created_skus = []
    updated_skus = []
    next_id = (db.query(func.max(Product.id)).scalar() or 0) + 1

    for it in req.items:
        clean_name = it.name.strip()
        if not clean_name:
            continue

        clean_price = max(0, int(it.price or 0))
        clean_cost = max(0, int(it.cost_price or 0))
        clean_stock = max(0, int(it.stock or 0))
        clean_consign = bool(it.is_consignment)
        clean_supplier = (it.consignment_supplier or "").strip() if clean_consign else None
        if clean_consign and not clean_supplier:
            db.close()
            raise HTTPException(status_code=400, detail=f"Nama supplier konsinyasi wajib diisi untuk '{clean_name}'.")

        # Pencegahan anomali stok: jika stok terisi angka ribuan dan harga kosong/0
        if clean_stock >= 1000 and clean_price == 0:
            clean_price = clean_stock
            clean_stock = 10
        elif clean_stock > 5000:
            clean_stock = min(clean_stock, 9999)

        cat_name = (it.category or "Sembako").strip()
        if cat_name:
            cat_exists = db.query(Category).filter(
                Category.tenant_id == tid,
                func.lower(Category.name) == cat_name.lower()
            ).first()
            if not cat_exists:
                db.add(Category(tenant_id=tid, name=cat_name, icon="📦"))

        existing = None
        if not it.create_new:
            if it.target_product_id:
                existing = db.query(Product).filter(
                    Product.id == it.target_product_id,
                    (Product.tenant_id == tid) | (Product.tenant_id == None)
                ).first()
                if existing:
                    import difflib
                    n_in = " ".join(clean_name.lower().split())
                    n_ex = " ".join((existing.item_name or "").lower().split())
                    sim = 1.0 if n_in == n_ex else difflib.SequenceMatcher(None, n_in, n_ex).ratio()
                    is_sub = (len(n_in) >= 4 and len(n_ex) >= 4 and (n_in in n_ex or n_ex in n_in))
                    if sim < 0.45 and not is_sub:
                        db.close()
                        raise HTTPException(
                            status_code=400,
                            detail=f"Exception SKU Belum Sesuai: '{clean_name}' tidak sesuai dengan SKU '{existing.sku or '-'}' milik '{existing.item_name}'."
                        )
            if not existing:
                existing = db.query(Product).filter(
                    (Product.tenant_id == tid) | (Product.tenant_id == None),
                    Product.item_name.ilike(clean_name)
                ).first()
        else:
            dup_exact = db.query(Product).filter(
                (Product.tenant_id == tid) | (Product.tenant_id == None),
                func.lower(Product.item_name) == clean_name.lower()
            ).first()
            if dup_exact:
                db.close()
                raise HTTPException(
                    status_code=400,
                    detail=f"'{dup_exact.item_name}' sudah ada di katalog (SKU {dup_exact.sku or '-'}). Pilih barang itu untuk menambah stoknya."
                )

        if existing:
            if not existing.sku:
                existing.sku = generate_unique_sku(db, existing.item_name or clean_name, existing.category or cat_name, tid)
            if clean_price > 0:
                existing.price = clean_price
            if clean_cost > 0:
                existing.cost_price = clean_cost
            if clean_consign:
                existing.is_consignment = True
                existing.consignment_supplier = clean_supplier
            existing.stock = min(99999, (existing.stock or 0) + clean_stock)
            sync_product_details(db, existing, stock_counted=clean_stock > 0)
            if cat_name:
                existing.category = cat_name
            if clean_stock > 0:
                db.add(StockMovement(
                    product_id=existing.id,
                    tenant_id=tid,
                    movement_type="in",
                    quantity=clean_stock,
                    created_by=current_user.telegram_id,
                ))
            updated_count += 1
            updated_skus.append({"item_name": existing.item_name, "sku": existing.sku, "stock": existing.stock})
        else:
            custom_sku = (it.sku or "").strip().upper()
            if custom_sku:
                sku_taken = db.query(Product.id).filter(Product.sku == custom_sku).first()
                if sku_taken:
                    db.close()
                    raise HTTPException(
                        status_code=400,
                        detail=f"SKU '{custom_sku}' sudah digunakan produk lain. Gunakan SKU unik atau kosongkan untuk otomatis."
                    )
                sku_val = custom_sku
            else:
                sku_val = generate_unique_sku(db, clean_name, cat_name, tid)

            new_p = Product(
                id=next_id,
                sku=sku_val,
                item_name=clean_name,
                category=cat_name,
                price=clean_price,
                cost_price=clean_cost,
                stock=clean_stock,
                tenant_id=tid,
                is_consignment=clean_consign,
                consignment_supplier=clean_supplier,
            )
            db.add(new_p)
            db.flush()
            if clean_stock > 0:
                db.add(StockMovement(
                    product_id=new_p.id,
                    tenant_id=tid,
                    movement_type="in",
                    quantity=clean_stock,
                    created_by=current_user.telegram_id,
                ))
            next_id += 1
            added_count += 1
            created_skus.append({"item_name": new_p.item_name, "sku": new_p.sku, "stock": new_p.stock})

    db.commit()
    db.close()
    return {
        "success": True,
        "message": f"Berhasil menyimpan {added_count} produk baru dan memperbarui {updated_count} produk!",
        "added": added_count,
        "updated": updated_count,
        "created_skus": created_skus,
        "updated_skus": updated_skus,
    }


def _supplier_key(name: str | None) -> str:
    return " ".join((name or NO_SUPPLIER_NAME).split()).lower()


def _consignment_ledger(db, tid: int) -> dict[str, dict]:
    """Hitung penjualan, kewajiban setor, dan setoran tiap penitip.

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
        .filter(ConsignmentPayment.tenant_id == tid)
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


@app.get("/api/mini/consignment-report")
async def mini_consignment_report(
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Ringkasan barang titipan: omzet, kewajiban setor, setoran, dan sisa utang per penitip."""
    tid = tenant_id or current_user.tenant_id or 1
    db = SessionLocal()
    try:
        suppliers = [
            {"supplier_name": b["supplier_name"], **b["summary"]}
            for b in _consignment_ledger(db, tid).values()
        ]
    finally:
        db.close()
    suppliers.sort(key=lambda x: (-x["unpaid"], x["supplier_name"].lower()))

    def total(key):
        return sum(x[key] for x in suppliers)

    return {
        "overall": {
            "total_revenue": total("total_revenue"),
            "total_cost": total("total_supplier_due"),
            "total_profit": total("total_profit"),
            "total_paid": total("total_paid"),
            "total_unpaid": sum(max(0, x["unpaid"]) for x in suppliers),
            "unpaid_suppliers": sum(1 for x in suppliers if x["unpaid"] > 0),
        },
        "suppliers": suppliers,
    }


@app.get("/api/mini/consignment-supplier/{supplier_name:path}")
async def mini_consignment_supplier_detail(
    supplier_name: str,
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Rincian 1 penitip: produk, setoran, serta riwayat barang masuk/terjual."""
    tid = tenant_id or current_user.tenant_id or 1
    db = SessionLocal()
    try:
        b = _consignment_ledger(db, tid).get(_supplier_key(supplier_name))
        if not b:
            raise HTTPException(status_code=404, detail="Penitip tidak ditemukan.")

        logs = []
        for ti, trx, prod in b["sales"][:150]:
            logs.append({
                "sort_ts": trx.created_at.isoformat() if trx.created_at else "",
                "timestamp": trx.created_at.strftime("%d/%m/%Y %H:%M") if trx.created_at else "-",
                "type": "out",
                "activity": "Terjual",
                "sku": (prod.sku if prod else None) or "-",
                "item_name": ti.product_name or (prod.item_name if prod else "-"),
                "quantity": -int(ti.quantity or 0),
                "actor": trx.invoice_no or f"INV-{trx.id}",
            })

        prod_ids = list(b["products"])
        mov_rows = (
            db.query(StockMovement, BotUser)
            .outerjoin(BotUser, StockMovement.created_by == BotUser.telegram_id)
            .filter(
                StockMovement.product_id.in_(prod_ids),
                (StockMovement.tenant_id == tid) | (StockMovement.tenant_id == None),
            )
            .order_by(desc(StockMovement.created_at), desc(StockMovement.id))
            .limit(150)
            .all()
        ) if prod_ids else []
        for mov, usr in mov_rows:
            if (mov.reference or "").startswith(("TRX-", "INV-", "VOID-", "RESTORE-")):
                continue  # penjualan sudah tercatat di atas
            if usr:
                actor = usr.full_name or (f"@{usr.telegram_username}" if usr.telegram_username else str(usr.telegram_id))
            else:
                actor = f"User #{mov.created_by}" if mov.created_by else "Sistem"
            qty = int(mov.quantity or 0)
            r = b["products"][mov.product_id]
            logs.append({
                "sort_ts": mov.created_at.isoformat() if mov.created_at else "",
                "timestamp": mov.created_at.strftime("%d/%m/%Y %H:%M") if mov.created_at else "-",
                "type": "in" if qty >= 0 else "adj",
                "activity": "Barang Masuk" if qty >= 0 else "Stok Dikurangi",
                "sku": r["sku"],
                "item_name": r["item_name"],
                "quantity": qty,
                "actor": actor,
            })
        logs.sort(key=lambda x: x["sort_ts"], reverse=True)

        return {
            "supplier_name": b["supplier_name"],
            "summary": b["summary"],
            "products": sorted(b["products"].values(), key=lambda r: (r["item_name"] or "").lower()),
            "payments": [
                {
                    "id": p.id,
                    "amount": int(p.amount or 0),
                    "note": p.note or "",
                    "timestamp": p.created_at.strftime("%d/%m/%Y %H:%M") if p.created_at else "-",
                    "actor": p.paid_by_name or "-",
                    "voided": p.voided_at is not None,
                    "voided_by": p.voided_by_name or "",
                }
                for p in b["payments"]
            ],
            "logs": logs[:150],
        }
    finally:
        db.close()


class ConsignmentPaymentRequest(BaseModel):
    supplier_name: str
    amount: int
    note: str | None = None
    tenant_id: int | None = None


@app.post("/api/mini/consignment-payment")
async def mini_consignment_payment(
    req: ConsignmentPaymentRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Catat uang yang sudah diserahkan ke penitip (boleh sebagian)."""
    tid = req.tenant_id or current_user.tenant_id or 1
    db = SessionLocal()
    try:
        # Kunci baris toko supaya dua orang tidak mencatat setoran yang sama bersamaan
        db.query(Tenant.id).filter(Tenant.id == tid).with_for_update().first()
        b = _consignment_ledger(db, tid).get(_supplier_key(req.supplier_name))
        if not b:
            raise HTTPException(status_code=404, detail="Penitip tidak ditemukan.")
        unpaid = b["summary"]["unpaid"]
        if req.amount <= 0:
            raise HTTPException(status_code=400, detail="Jumlah setoran harus lebih dari 0.")
        if unpaid <= 0:
            raise HTTPException(status_code=400, detail="Setoran ke penitip ini sudah lunas.")
        if req.amount > unpaid:
            sisa = f"{unpaid:,}".replace(",", ".")
            raise HTTPException(status_code=400, detail=f"Jumlah melebihi yang belum disetor (Rp{sisa}).")
        db.add(ConsignmentPayment(
            tenant_id=tid,
            supplier_name=b["supplier_name"],
            amount=req.amount,
            note=(req.note or "").strip()[:255] or None,
            paid_by=current_user.telegram_id,
            paid_by_name=(current_user.full_name or str(current_user.telegram_id))[:100],
        ))
        db.commit()
        return {"success": True, "unpaid": unpaid - req.amount}
    finally:
        db.close()


@app.post("/api/mini/consignment-payment/{payment_id}/void")
async def mini_consignment_payment_void(
    payment_id: int,
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_real_owner)
):
    """Batalkan catatan setoran yang salah (khusus Owner). Catatannya tetap tersimpan."""
    tid = tenant_id or current_user.tenant_id or 1
    db = SessionLocal()
    try:
        pay = db.query(ConsignmentPayment).filter(
            ConsignmentPayment.id == payment_id, ConsignmentPayment.tenant_id == tid
        ).first()
        if not pay:
            raise HTTPException(status_code=404, detail="Catatan setoran tidak ditemukan.")
        if pay.voided_at is not None:
            raise HTTPException(status_code=400, detail="Setoran ini sudah dibatalkan.")
        pay.voided_at = datetime.now()
        pay.voided_by_name = (current_user.full_name or str(current_user.telegram_id))[:100]
        db.commit()
        return {"success": True}
    finally:
        db.close()


@app.get("/api/mini/stock/logs")
async def mini_stock_logs(
    tenant_id: int | None = None,
    limit: int = 100,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Log barang masuk: siapa user, barang apa, SKU, jumlah, dan jam detail."""
    db = SessionLocal()
    tid = tenant_id or current_user.tenant_id or 1
    rows = (
        db.query(StockMovement, Product, BotUser)
        .join(Product, StockMovement.product_id == Product.id)
        .outerjoin(BotUser, StockMovement.created_by == BotUser.telegram_id)
        .filter(
            (StockMovement.tenant_id == tid) | (StockMovement.tenant_id == None),
            StockMovement.quantity > 0,
        )
        .order_by(desc(StockMovement.created_at), desc(StockMovement.id))
        .limit(max(1, min(limit, 300)))
        .all()
    )

    logs = []
    for mov, prod, usr in rows:
        if usr:
            u_name = usr.full_name or (f"@{usr.telegram_username}" if usr.telegram_username else str(usr.telegram_id))
            u_role = usr.role or "-"
        elif mov.created_by:
            u_name = f"User #{mov.created_by}"
            u_role = "staff"
        else:
            u_name = "Sistem"
            u_role = "-"

        logs.append({
            "id": mov.id,
            "timestamp": mov.created_at.strftime("%d/%m/%Y %H:%M:%S") if mov.created_at else "-",
            "iso_time": mov.created_at.isoformat() if mov.created_at else None,
            "user_name": u_name,
            "user_role": u_role,
            "sku": prod.sku or "-",
            "item_name": prod.item_name,
            "quantity": mov.quantity,
            "is_void": (mov.reference or "").startswith("VOID-"),
        })

    db.close()
    return {"logs": logs, "total": len(logs)}


STOCK_XLSX_NAME = "stok_toko_ciamis.xlsx"


def _build_stock_xlsx(tid: int) -> io.BytesIO:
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
    
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Daftar Stok"
    headers_list = list(data[0].keys())
    ws.append(headers_list)
    for row_dict in data:
        ws.append([row_dict[h] for h in headers_list])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@app.post("/api/mini/stock/export-telegram")
async def mini_stock_export_telegram(
    request: Request,
    tenant_id: int | None = None,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"])),
):
    """Kirim file Excel stok ke chat Telegram pengguna melalui bot."""
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="BOT_TOKEN belum dikonfigurasi.")
    if not current_user.telegram_id or current_user.telegram_id <= 0:
        raise HTTPException(status_code=400, detail="Telegram ID penerima tidak ditemukan.")
    tid = _resolve_target_tenant_id(request, tenant_id, current_user)
    await _send_xlsx_to_chat(current_user.telegram_id, _build_stock_xlsx(tid), STOCK_XLSX_NAME, "📦 Daftar stok toko")
    return {"ok": True, "filename": STOCK_XLSX_NAME}


@app.get("/api/mini/stock/export-excel")
async def mini_stock_export_excel(tenant_id: int | None = 1):
    """Ekspor seluruh stok produk ke spreadsheet Excel (.xlsx) / template."""
    return StreamingResponse(
        _build_stock_xlsx(tenant_id or 2),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{STOCK_XLSX_NAME}"',
            "Cache-Control": "no-cache"
        }
    )


def _infer_smart_category(name: str) -> str:
    lower = name.lower()
    if any(k in lower for k in ["beras", "telur", "gula", "tepung", "minyak", "terigu", "filma", "bimoli", "sembako"]):
        return "Sembako"
    if any(k in lower for k in ["mie", "indomie", "sedaap", "snack", "chitato", "biskuit", "roti", "makanan", "wafer", "permen"]):
        return "Makanan"
    if any(k in lower for k in ["kopi", "teh", "aqua", "minerale", "susu", "ultra", "pucuk", "jus", "minuman", "sirup"]):
        return "Minuman"
    if any(k in lower for k in ["sabun", "rinso", "soklin", "daia", "downy", "wipol", "baygon", "sunlight", "mama lemon", "pembersih", "kebersihan"]):
        return "Kebersihan"
    if any(k in lower for k in ["bodrex", "tolak angin", "obat", "paracetamol", "kayu putih", "pepsodent", "shampoo", "clear", "lifebuoy"]):
        return "Obat & Mandi"
    return "Lainnya"


@app.post("/api/mini/stock/import-excel")
async def mini_stock_import_excel(
    file: UploadFile = File(...),
    mode: str = Form("update"),  # "update" or "replace"
    tenant_id: int = Form(1),
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Import spreadsheet (.xlsx / .csv) dengan opsi Update / Tambah atau Timpa Keseluruhan."""
    contents = await file.read()
    filename = file.filename or ""
    
    try:
        if filename.lower().endswith(".csv"):
            import csv
            text_stream = io.StringIO(contents.decode("utf-8-sig"))
            reader = csv.DictReader(text_stream)
            columns = list(reader.fieldnames or [])
            rows_list = list(reader)
        else:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
            ws = wb.active
            all_rows = list(ws.iter_rows(values_only=True))
            if not all_rows:
                raise ValueError("File spreadsheet kosong.")
            columns = [str(c).strip() if c is not None else f"Col_{i}" for i, c in enumerate(all_rows[0])]
            rows_list = []
            for r_vals in all_rows[1:]:
                if all(v is None or str(v).strip() == "" for v in r_vals):
                    continue
                row_d = {columns[i]: (r_vals[i] if i < len(r_vals) else None) for i in range(len(columns))}
                rows_list.append(row_d)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal membaca file spreadsheet: {str(e)}")
    
    col_map = {}
    for col in columns:
        c_low = str(col).strip().lower()
        if c_low == "sku" or "kode sku" in c_low:
            col_map.setdefault("sku", col)
        elif any(k in c_low for k in ["nama barang", "nama produk", "nama item", "nama", "item", "produk", "product"]):
            col_map.setdefault("name", col)
        elif any(k in c_low for k in ["kategori", "category"]):
            col_map.setdefault("category", col)
        elif any(k in c_low for k in ["harga beli", "modal", "cost", "setor", "beli"]):
            col_map.setdefault("cost_price", col)
        elif "untung (%)" in c_low or "margin (%)" in c_low or "persen" in c_low:
            col_map.setdefault("margin_pct", col)
        elif any(k in c_low for k in ["untung", "laba", "margin"]):
            col_map.setdefault("margin_rp", col)
        elif any(k in c_low for k in ["harga jual", "harga satuan", "harga", "price", "unit price", "jual"]):
            col_map.setdefault("price", col)
        elif any(k in c_low for k in ["stok fisik", "sisa stok", "stok", "stock", "kuantitas", "qty", "banyaknya"]):
            col_map.setdefault("stock", col)
        elif any(k in c_low for k in ["konsinyasi", "titipan", "consign"]):
            col_map.setdefault("is_consignment", col)
        elif any(k in c_low for k in ["supplier", "penitip", "pemasok"]):
            col_map.setdefault("consignment_supplier", col)

    # Fallback stok jika kolom bernama 'jumlah' murni (bukan jumlah harga/rupiah/bayar)
    if "stock" not in col_map:
        for col in columns:
            c_low = str(col).strip().lower()
            if "jumlah" in c_low and not any(k in c_low for k in ["harga", "rp", "total", "bayar", "biaya"]):
                col_map["stock"] = col
                break
            
    if "name" not in col_map:
        raise HTTPException(status_code=400, detail="Kolom 'Nama Produk' tidak ditemukan dalam spreadsheet.")
    
    db = SessionLocal()
    tid = tenant_id or 2
    
    if mode == "replace":
        db.query(Product).filter(Product.tenant_id == tid).delete()
        db.commit()
        
    added = 0
    updated = 0
    next_id = (db.query(func.max(Product.id)).scalar() or 0) + 1

    def _is_empty_cell(val):
        if val is None:
            return True
        s = str(val).strip().lower()
        return s in ("", "nan", "none", "null")

    def _parse_strict_num(row_obj, key, prod_name, is_float=False):
        if key not in col_map or _is_empty_cell(row_obj.get(col_map[key])):
            return None
        cell = row_obj.get(col_map[key])
        raw_val = str(cell).strip()
        if isinstance(cell, str) and not is_float and re.fullmatch(r"\d{1,3}(\.\d{3})+", raw_val):
            raw_val = raw_val.replace(".", "")  # teks "38.500" = 38500, bukan 38,5
        try:
            num = float(raw_val)
            return num if is_float else int(num)
        except Exception:
            db.close()
            raise HTTPException(
                status_code=400,
                detail=f"Barang '{prod_name}': isi kolom {col_map[key]} harus angka, bukan '{raw_val}'."
            )

    for row in rows_list:
        raw_name = str(row.get(col_map["name"]) or "").strip()
        if not raw_name or raw_name.lower() in ["nan", "none", "null"]:
            continue

        cat = None
        cat_given = True
        if "category" in col_map and not _is_empty_cell(row.get(col_map["category"])):
            cat = str(row.get(col_map["category"])).strip()
        if not cat or cat.lower() in ["nan", "none", "null", ""]:
            cat = _infer_smart_category(raw_name)
            cat_given = False

        if cat:
            cat_exists = db.query(Category).filter(
                Category.tenant_id == tid,
                func.lower(Category.name) == cat.lower()
            ).first()
            if not cat_exists:
                db.add(Category(tenant_id=tid, name=cat, icon="📦"))

        cost_price = max(0, _parse_strict_num(row, "cost_price", raw_name) or 0)
        margin_pct = _parse_strict_num(row, "margin_pct", raw_name, is_float=True) or 0.0
        margin_rp = max(0, _parse_strict_num(row, "margin_rp", raw_name) or 0)
        price = max(0, _parse_strict_num(row, "price", raw_name) or 0)
        if price == 0 and cost_price > 0:
            if margin_pct > 0:
                price = round(cost_price * (1 + margin_pct / 100.0))
            elif margin_rp > 0:
                price = cost_price + margin_rp

        raw_stock_val = _parse_strict_num(row, "stock", raw_name)
        stock = max(0, raw_stock_val or 0)
        if stock >= 1000 and price == 0 and raw_stock_val is not None:
            price = stock
            stock = 10
        elif stock > 5000:
            stock = min(stock, 9999)

        is_consign = False
        if "is_consignment" in col_map and not _is_empty_cell(row.get(col_map["is_consignment"])):
            c_txt = str(row.get(col_map["is_consignment"])).strip().lower()
            is_consign = c_txt in ("ya", "yes", "true", "1", "konsinyasi", "titipan")
        consign_sup = None
        if "consignment_supplier" in col_map and not _is_empty_cell(row.get(col_map["consignment_supplier"])):
            s_txt = str(row.get(col_map["consignment_supplier"])).strip()
            if s_txt.lower() not in ("nan", "none", "null", ""):
                consign_sup = s_txt
        if consign_sup and "is_consignment" not in col_map:
            is_consign = True
        if is_consign and not consign_sup:
            db.close()
            raise HTTPException(
                status_code=400,
                detail=f"Barang '{raw_name}': kolom Supplier wajib diisi untuk barang konsinyasi."
            )

        raw_sku = None
        if "sku" in col_map and not _is_empty_cell(row.get(col_map["sku"])):
            s_sku = str(row.get(col_map["sku"])).strip().upper()
            if s_sku and s_sku not in ("NAN", "NONE", "NULL"):
                raw_sku = s_sku

        if mode == "replace":
            sku_val = raw_sku or generate_unique_sku(db, raw_name, cat, tid)
            new_p = Product(
                id=next_id,
                sku=sku_val,
                item_name=raw_name,
                category=cat,
                price=price,
                cost_price=cost_price,
                stock=stock,
                tenant_id=tid,
                is_consignment=is_consign,
                consignment_supplier=consign_sup if is_consign else None,
            )
            db.add(new_p)
            db.flush()
            if stock > 0:
                db.add(StockMovement(product_id=new_p.id, tenant_id=tid, movement_type="in", quantity=stock, created_by=current_user.telegram_id))
            next_id += 1
            added += 1
        else:
            existing = db.query(Product).filter(
                Product.tenant_id == tid,
                Product.item_name.ilike(raw_name)
            ).first()
            if existing:
                old_s = existing.stock or 0
                if not existing.sku:
                    existing.sku = raw_sku or generate_unique_sku(db, raw_name, cat, tid)
                if price > 0:
                    existing.price = price
                if cost_price > 0:
                    existing.cost_price = cost_price
                if is_consign:
                    existing.is_consignment = True
                    existing.consignment_supplier = consign_sup
                # Sel kosong berarti tidak diubah, bukan 0
                if raw_stock_val is None:
                    stock = old_s
                existing.stock = stock
                sync_product_details(db, existing, stock_counted=raw_stock_val is not None)
                if cat_given or not existing.category:
                    existing.category = cat
                if stock > old_s:
                    db.add(StockMovement(product_id=existing.id, tenant_id=tid, movement_type="in", quantity=stock - old_s, created_by=current_user.telegram_id))
                updated += 1
            else:
                sku_val = raw_sku or generate_unique_sku(db, raw_name, cat, tid)
                new_p = Product(
                    id=next_id,
                    sku=sku_val,
                    item_name=raw_name,
                    category=cat,
                    price=price,
                    cost_price=cost_price,
                    stock=stock,
                    tenant_id=tid,
                    is_consignment=is_consign,
                    consignment_supplier=consign_sup if is_consign else None,
                )
                db.add(new_p)
                db.flush()
                if stock > 0:
                    db.add(StockMovement(product_id=new_p.id, tenant_id=tid, movement_type="in", quantity=stock, created_by=current_user.telegram_id))
                next_id += 1
                added += 1
                
    db.commit()
    db.close()
    
    mode_text = "Timpa Keseluruhan" if mode == "replace" else "Update / Tambah"
    return {
        "success": True,
        "mode": mode,
        "message": f"Import Excel berhasil [{mode_text}]! Ditambahkan: {added}, Diperbarui: {updated}",
        "added": added,
        "updated": updated,
        "total_processed": len(rows_list)
    }


# ==============================================================================
# STOCK OPNAME (Penyesuaian Stok Fisik vs Stok Sistem)
# ==============================================================================

@app.post("/api/mini/stock/opname")
async def mini_stock_opname(
    req: StockOpnameRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"]))
):
    """Stock Opname: Rekonsiliasi stok fisik nyata di rak dengan stok sistem.
    Mencatat selisih di tabel stock_movements sebagai tipe 'adjustment' dan mereferensikan OPNAME."""
    db = SessionLocal()
    tenant_id = req.tenant_id or current_user.tenant_id or 1
    product = db.query(Product).filter(
        Product.id == req.product_id,
        Product.tenant_id == tenant_id
    ).first()

    if not product:
        db.close()
        raise HTTPException(status_code=404, detail="Produk tidak ditemukan di toko ini.")

    product_id = product.id
    product_name = product.item_name
    old_stock = int(product.stock or 0)
    new_stock = max(0, int(req.physical_stock))
    diff = new_stock - old_stock

    product.stock = new_stock
    sync_product_details(db, product, stock_counted=True)

    opname_notes = req.notes.strip() if req.notes and req.notes.strip() else f"Stock Opname: fisik={new_stock}, sistem={old_stock}, selisih={diff:+d}"
    movement = StockMovement(
        tenant_id=tenant_id,
        product_id=product_id,
        movement_type="adjustment",
        quantity=diff,
        reference="OPNAME",
        notes=opname_notes,
        created_by=current_user.telegram_id
    )
    db.add(movement)
    db.commit()
    db.close()

    return {
        "success": True,
        "product_id": product_id,
        "product_name": product_name,
        "old_stock": old_stock,
        "new_stock": new_stock,
        "diff": diff,
        "message": f"Stok {product_name} berhasil disesuaikan ({old_stock} -> {new_stock}, selisih {diff:+d})."
    }


class QuickRestockRequest(BaseModel):
    tenant_id: int | None = 2
    product_id: int
    add_qty: int = 5


@app.post("/api/mini/stock/quick-add")
async def mini_quick_add_stock(
    req: QuickRestockRequest,
    current_user: AuthUser = Depends(require_roles(["owner", "kasir"])),
):
    """Add stock directly from the critical/low-stock panel."""
    add_qty = int(req.add_qty or 0)
    if add_qty <= 0 or add_qty > 9999:
        raise HTTPException(status_code=400, detail="Jumlah tambah stok harus antara 1 dan 9999.")

    tid = req.tenant_id or current_user.tenant_id or 2
    db = SessionLocal()
    try:
        product = db.query(Product).filter(
            Product.id == req.product_id,
            Product.tenant_id == tid,
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail="Produk tidak ditemukan di toko ini.")

        old_stock = int(product.stock or 0)
        new_stock = min(old_stock + add_qty, 99999)
        product.stock = new_stock
        sync_product_details(db, product, stock_counted=True)
        db.add(StockMovement(
            tenant_id=tid,
            product_id=product.id,
            movement_type="in",
            quantity=add_qty,
            reference="QUICK_RESTOCK",
            notes=f"Restok cepat +{add_qty} ({old_stock} -> {new_stock})",
            created_by=current_user.telegram_id,
        ))
        db.commit()
        return {
            "success": True,
            "product_id": product.id,
            "item_name": product.item_name,
            "old_stock": old_stock,
            "new_stock": new_stock,
            "message": f"Stok {product.item_name} bertambah +{add_qty} (sekarang {new_stock}).",
        }
    finally:
        db.close()


# ==============================================================================
# STATIC FILE SERVING (Mini App, Website & Uploads)
# ==============================================================================
import os
_base_dir = os.path.dirname(os.path.abspath(__file__))

_uploads_dir = os.path.join(_base_dir, "uploads")
os.makedirs(_uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=_uploads_dir), name="uploads")

_miniapp_dir = os.path.join(_base_dir, "miniapp")
if os.path.isdir(_miniapp_dir):
    app.mount("/miniapp", StaticFiles(directory=_miniapp_dir, html=True), name="miniapp")

_website_dir = os.path.join(_base_dir, "website")
if os.path.isdir(_website_dir):
    app.mount("/website", StaticFiles(directory=_website_dir, html=True), name="website")
