"""
tenant_guard.py — Pembatas data antar toko untuk API.

Setiap layanan staf hanya boleh menyentuh toko milik akun yang meminta. Pemeriksaannya di satu
tempat (sebelum layanan dijalankan), jadi layanan baru otomatis ikut terlindungi.

- Staf Toko Ciamis: boleh Toko Asli dan Simulasi, selain itu ditolak.
- Staf toko lain: tenant_id apa pun yang dikirim diganti dengan toko miliknya sendiri.
- Tanpa login: hanya layanan pelanggan di CUSTOMER_ROUTES yang bisa dibuka.
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from database import BotUser, Category, Product, SessionLocal, StoreStatusRequest, Transaction
from store_mode import REAL_TENANT_ID, SIM_TENANT_ID, store_team

# Layanan pelanggan; layanan lain di /api dianggap khusus staf.
CUSTOMER_ROUTES = [(m, re.compile(p)) for m, p in (
    ("GET", r"/api/mini/(catalog|store-info|chat-history|user-role|whoami|categories)"),
    ("GET", r"/api/(receipt|qris/status)/.+"),
    ("GET", r"/api/mini/customer/.+"),
    ("POST", r"/api/mini/(chat-kasir|order)"),
    ("POST", r"/api/mini/customer/.+"),
    ("POST", r"/api/qris/.+"),
    ("POST", r"/api/web/register-owner"),
)]

# Data yang dipanggil lewat nomornya di alamat: tokonya dicek dari database
PATH_RECORDS = [
    (re.compile(r"/api/pos/transactions/([^/]+)/(?:void|restore)"), Transaction, "invoice_no"),
    (re.compile(r"/api/pos/orders/(\d+)/status"), Transaction, "id"),
    (re.compile(r"/api/mini/product(?:-analytics)?/(\d+)"), Product, "id"),
    (re.compile(r"/api/mini/categories/(\d+)"), Category, "id"),
    (re.compile(r"/api/mini/store-status-requests/(\d+)/decide"), StoreStatusRequest, "id"),
]
PRODUCT_KEYS = ("product_id", "target_product_id")

DENIED = "Akses ditolak: data ini milik toko lain."


class Denied(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


def allowed_tenants(tenant_id: int | None) -> list:
    """Toko yang boleh dibuka staf dari toko ini. Akun lama tanpa toko dianggap staf Toko Ciamis."""
    return store_team(int(tenant_id or SIM_TENANT_ID))


def is_main_store(tenant_id: int | None) -> bool:
    return REAL_TENANT_ID in allowed_tenants(tenant_id)


def own_tenant(user_tenant_id: int | None, requested: int | None) -> int:
    """Untuk layanan unggah berkas: tenant_id dari formulir, dibatasi ke toko milik staf."""
    allowed = allowed_tenants(user_tenant_id)
    if requested in allowed:
        return requested
    if len(allowed) == 1 or requested is None:
        return int(user_tenant_id or SIM_TENANT_ID)
    raise Denied(403, DENIED)


def _clean(value, allowed: list):
    """Pastikan tenant_id yang dikirim memang angka toko yang boleh dibuka."""
    if value is not None and str(value) != "" and str(value) not in {str(t) for t in allowed}:
        raise Denied(403, DENIED)


def _product_ids(node) -> set:
    found = set()
    if isinstance(node, dict):
        for key, val in node.items():
            if key in PRODUCT_KEYS and val is not None:
                try:
                    found.add(int(float(val)))
                except (TypeError, ValueError):
                    pass  # ditolak oleh validasi layanannya sendiri
            else:
                found |= _product_ids(val)
    elif isinstance(node, list):
        for val in node:
            found |= _product_ids(val)
    return found


def _staff_tenant(telegram_id: int, super_owner_id: int) -> int | None:
    """Toko milik staf aktif, atau None kalau bukan staf."""
    db = SessionLocal()
    try:
        user = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()
        if user is None and super_owner_id and telegram_id == int(super_owner_id):
            return SIM_TENANT_ID
        if user is None or not user.is_active or user.role not in ("owner", "kasir"):
            return None
        return int(user.tenant_id or SIM_TENANT_ID)
    finally:
        db.close()


def _check_records(path: str, product_ids: set, allowed: list):
    checks = [(model, column, m.group(1)) for rx, model, column in PATH_RECORDS if (m := rx.fullmatch(path))]
    if product_ids:
        checks += [(Product, "id", pid) for pid in product_ids]
    if not checks:
        return
    db = SessionLocal()
    try:
        for model, column, value in checks:
            rows = db.query(model.tenant_id).filter(getattr(model, column) == value).all()
            if any(tid is not None and tid not in allowed for (tid,) in rows):
                raise Denied(403, DENIED)
    finally:
        db.close()


class TenantGuard:
    """Middleware ASGI. `identify(init_data)` mengembalikan pengguna Telegram yang tanda tangannya sah."""

    def __init__(self, app, identify, is_local_dev, super_owner_id=0):
        self.app = app
        self.identify = identify
        self.is_local_dev = is_local_dev
        self.super_owner_id = super_owner_id

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/") or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        path = scope["path"].rstrip("/")
        method = "GET" if scope["method"] == "HEAD" else scope["method"]
        if any(m == method and rx.fullmatch(path) for m, rx in CUSTOMER_ROUTES):
            return await self.app(scope, receive, send)

        request = Request(scope)
        init_data = request.headers.get("x-telegram-init-data") or request.query_params.get("init_data", "")
        if self.is_local_dev(request, init_data):
            return await self.app(scope, receive, send)
        try:
            scope, receive = await self._restrict(scope, receive, request, path, init_data)
        except Denied as e:
            return await JSONResponse({"detail": e.detail}, status_code=e.status)(scope, receive, send)
        return await self.app(scope, receive, send)

    async def _restrict(self, scope, receive, request, path, init_data):
        tg_user = self.identify(init_data) if init_data else None
        if not tg_user or not tg_user.get("id"):
            raise Denied(401, "Sesi sudah habis. Tutup Mini App ini, lalu buka lagi dari bot.")
        tenant = await run_in_threadpool(_staff_tenant, int(tg_user["id"]), self.super_owner_id)
        if tenant is None:
            raise Denied(401, "Akun Telegram Anda belum terdaftar sebagai Kasir atau Pemilik Toko.")
        allowed = allowed_tenants(tenant)
        pinned = None if is_main_store(tenant) else tenant
        if pinned and path == "/api/mini/simulation":
            raise Denied(403, "Simulasi hanya tersedia untuk Toko Ciamis.")

        query = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        if pinned:
            query = [(k, v) for k, v in query if k != "tenant_id"] + [("tenant_id", str(pinned))]
            headers = [(k, v) for k, v in scope["headers"] if k != b"x-tenant-id"]
            headers.append((b"x-tenant-id", str(pinned).encode()))
            scope = {**scope, "headers": headers, "query_string": urlencode(query).encode()}
        else:
            for k, v in query:
                if k == "tenant_id":
                    _clean(v, allowed)
            for v in request.headers.getlist("x-tenant-id"):
                _clean(v, allowed)

        product_ids = set()
        is_form = request.headers.get("content-type", "").lower().startswith("multipart/")
        if scope["method"] in ("POST", "PUT", "PATCH", "DELETE") and not is_form:
            body, receive = await self._read_body(receive)
            try:
                data = json.loads(body) if body else None
            except ValueError:
                data = None  # ditolak oleh validasi layanannya sendiri
            if isinstance(data, dict):
                if pinned:
                    data["tenant_id"] = pinned
                else:
                    _clean(data.get("tenant_id"), allowed)
                product_ids = _product_ids(data)
                # Tulis ulang supaya layanan membaca isi yang sama dengan yang diperiksa
                body = json.dumps(data).encode()
                headers = [(k, v) for k, v in scope["headers"] if k not in (b"content-length", b"transfer-encoding")]
                headers.append((b"content-length", str(len(body)).encode()))
                scope = {**scope, "headers": headers}
            receive = self._replay(body, receive)
        await run_in_threadpool(_check_records, path, product_ids, allowed)
        return scope, receive

    @staticmethod
    async def _read_body(receive):
        chunks, more = [], True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        return b"".join(chunks), receive

    @staticmethod
    def _replay(body: bytes, receive):
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay
