"""
auth.py — Centralized Role-Based Access Control (RBAC) — V2
=============================================================
Single source of truth for ALL permission checks in the bot.
No other file should implement its own role check.

Role hierarchy:   owner  >  kasir

Registration Flow:
  1. Owner registers via web app → receives an "owner token"
  2. Owner opens the bot → sends the token → account activated
  3. Owner generates "kasir tokens" via the Mini App dashboard
  4. Kasir opens the bot → sends the token → account activated

There is no in-bot registration. The bot only VALIDATES tokens.
"""

import re
import logging
import secrets
from datetime import datetime, timedelta

from database import SessionLocal, BotUser, Tenant, RegistrationToken
from store_mode import real_store_id

try:
    from config import OWNER_TELEGRAM_ID
except Exception:
    OWNER_TELEGRAM_ID = 0

logger = logging.getLogger(__name__)


def _is_super_owner(telegram_id: int) -> bool:
    return bool(OWNER_TELEGRAM_ID and int(telegram_id) == int(OWNER_TELEGRAM_ID))


def _default_tenant_id(db) -> int:
    t = db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()
    return real_store_id(t.id) if t else 1


# ==============================================================================
# ROLE QUERIES
# ==============================================================================

def _get_bot_user(telegram_id: int):
    """Return the active BotUser record or None."""
    db = SessionLocal()
    user = db.query(BotUser).filter(
        BotUser.telegram_id == telegram_id,
        BotUser.is_active == True
    ).first()
    db.close()
    return user


def get_role(telegram_id: int) -> str:
    """
    Returns the role string for a telegram_id.
    'unknown' means the user is not registered (no access).
    """
    user = _get_bot_user(telegram_id)
    if user:
        return user.role
    if _is_super_owner(telegram_id):
        return "owner"
    return "unknown"


PERMISSIONS = {
    "trx:create": ["owner", "kasir"],
    "stock:view": ["owner", "kasir"],
    "stock:manage": ["owner", "kasir"],
    "consign:manage": ["owner"],
    "product:manage": ["owner"],
    "product:view": ["owner", "kasir", "customer"],
    "promo:manage": ["owner"],
    "promo:view": ["owner", "kasir", "customer"],
    "schedule:manage": ["owner"],
    "schedule:view": ["owner", "kasir", "customer"],
    "trx:void": ["owner"],
    "report:view_tenant": ["owner"],
    "report:view_shift": ["owner", "kasir"],
    "history:view_tenant": ["owner"],
    "history:view_self": ["owner", "kasir"],
    "voice:manage": ["owner"],
    "panel:manage": ["owner"],
}

def can(telegram_id: int, permission: str) -> bool:
    """Check if the user has a specific permission based on their role."""
    role = get_role(telegram_id)
    allowed_roles = PERMISSIONS.get(permission, [])
    return role in allowed_roles

from functools import wraps
from telegram import Update
from telegram.ext import ConversationHandler

def require(permission: str):
    """Decorator to enforce RBAC permissions on handler functions."""
    def decorator(func):
        @wraps(func)
        async def wrapper(update: Update, context, *args, **kwargs):
            user_id = update.effective_user.id
            if not can(user_id, permission):
                text = "⛔ Akses ditolak. Anda tidak memiliki izin."
                if update.callback_query:
                    await update.callback_query.answer(text, show_alert=True)
                elif update.message:
                    await update.message.reply_text(text)
                return ConversationHandler.END
            return await func(update, context, *args, **kwargs)
        return wrapper
    return decorator

def is_kasir(telegram_id: int) -> bool:
    """Legacy check — use can(user_id, '...') instead."""
    return get_role(telegram_id) in ("kasir", "owner")

def is_owner(telegram_id: int) -> bool:
    """Legacy check — use can(user_id, '...') instead."""
    return get_role(telegram_id) == "owner"

def is_registered(telegram_id: int) -> bool:
    """True if the user has any active role (owner, kasir, or customer)."""
    return get_role(telegram_id) in ("owner", "kasir", "customer")


def has_real_owner() -> bool:
    """True if at least one real Telegram owner (telegram_id > 0) is active in the system."""
    db = SessionLocal()
    try:
        cnt = (
            db.query(BotUser)
            .filter(
                BotUser.is_active == True,  # noqa: E712
                BotUser.role == "owner",
                BotUser.telegram_id > 0,
            )
            .count()
        )
        return cnt > 0
    finally:
        db.close()


def register_customer(
    telegram_id: int,
    username: str | None = None,
    full_name: str | None = None,
    tenant_id: int | None = None,
) -> tuple[bool, str]:
    """Register a user explicitly as customer (never overrides existing owner/kasir)."""
    db = SessionLocal()
    try:
        existing = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()
        if existing and existing.is_active and existing.role in ("owner", "kasir"):
            return True, f"Akun Anda aktif sebagai {existing.role}."
        tid = tenant_id or _default_tenant_id(db)
        if existing:
            existing.role = "customer"
            existing.tenant_id = tid
            existing.telegram_username = username
            existing.full_name = full_name
            existing.is_active = True
        else:
            db.add(BotUser(
                telegram_id=telegram_id,
                telegram_username=username,
                full_name=full_name,
                role="customer",
                tenant_id=tid,
                is_active=True,
            ))
        db.commit()
        return True, "Terdaftar sebagai Pembeli."
    finally:
        db.close()


def claim_initial_owner(
    telegram_id: int,
    username: str | None = None,
    full_name: str | None = None,
    tenant_id: int | None = None,
) -> tuple[bool, str]:
    """Allow the very first real user to become Owner ONLY when no real Owner exists yet."""
    if has_real_owner():
        return False, "❌ Sistem sudah memiliki Pemilik Toko (Owner) terdaftar. Gunakan token atau buat toko baru."

    db = SessionLocal()
    try:
        tid = tenant_id
        if not tid:
            t = db.query(Tenant).filter(Tenant.is_active == True, Tenant.id == 2).first() or db.query(Tenant).filter(Tenant.is_active == True).order_by(Tenant.id).first()  # noqa: E712
            tid = t.id if t else 2
        tenant = db.query(Tenant).filter(Tenant.id == tid).first()
        store_name = tenant.store_name if tenant else "Toko Kelontong"
        if tenant:
            tenant.owner_id = telegram_id

        existing = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()
        if existing:
            existing.role = "owner"
            existing.tenant_id = tid
            existing.telegram_username = username
            existing.full_name = full_name
            existing.is_active = True
            existing.token_validated_at = datetime.now()
        else:
            db.add(BotUser(
                telegram_id=telegram_id,
                telegram_username=username,
                full_name=full_name,
                role="owner",
                tenant_id=tid,
                is_active=True,
                token_validated_at=datetime.now(),
            ))
        db.commit()
        return True, f"✅ Selamat! Anda sekarang terdaftar sebagai *Owner* untuk toko *{store_name}*."
    finally:
        db.close()


def register_new_store_owner(
    telegram_id: int,
    username: str | None,
    full_name: str | None,
    store_name: str,
) -> tuple[bool, str, int | None]:
    """Create a brand-new Tenant store and activate the Telegram user as its Owner."""
    clean_store = (store_name or "").strip()
    if len(clean_store) < 3:
        return False, "❌ Nama toko minimal 3 huruf. Coba ketik ulang nama toko Anda.", None

    db = SessionLocal()
    try:
        existing_staff = db.query(BotUser).filter(
            BotUser.telegram_id == telegram_id,
            BotUser.is_active == True,  # noqa: E712
            BotUser.role.in_(["owner", "kasir"]),
        ).first()
        if existing_staff:
            return False, "❌ Akun Anda sudah terdaftar sebagai Staf/Owner.", existing_staff.tenant_id

        dup = db.query(Tenant).filter(Tenant.store_name.ilike(clean_store)).first()
        if dup:
            return False, f"❌ Nama toko *{clean_store}* sudah dipakai. Gunakan nama toko lain.", None

        from database import Category
        new_t = Tenant(store_name=clean_store, owner_id=telegram_id, is_active=True)
        db.add(new_t)
        db.flush()

        for cname, cicon in [
            ("Sembako", "🍚"),
            ("Makanan", "🍟"),
            ("Minuman", "🥤"),
            ("Kebersihan", "🧼"),
            ("Obat & Mandi", "💊"),
        ]:
            db.add(Category(tenant_id=new_t.id, name=cname, icon=cicon))

        existing_user = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()
        if existing_user:
            existing_user.role = "owner"
            existing_user.tenant_id = new_t.id
            existing_user.telegram_username = username
            existing_user.full_name = full_name
            existing_user.is_active = True
            existing_user.token_validated_at = datetime.now()
        else:
            db.add(BotUser(
                telegram_id=telegram_id,
                telegram_username=username,
                full_name=full_name,
                role="owner",
                tenant_id=new_t.id,
                is_active=True,
                token_validated_at=datetime.now(),
            ))
        db.commit()
        return True, f"🎉 Toko *{clean_store}* berhasil dibuat! Anda sekarang terdaftar sebagai *Owner*.", new_t.id
    finally:
        db.close()


def get_tenant_id(telegram_id: int):
    """Return the tenant_id for a user, or None. Akun Simulasi dibaca sebagai Toko Asli."""
    user = _get_bot_user(telegram_id)
    if user and user.tenant_id:
        return real_store_id(user.tenant_id)
    if _is_super_owner(telegram_id):
        db = SessionLocal()
        tid = _default_tenant_id(db)
        db.close()
        return tid
    return None


def get_store_name(telegram_id: int) -> str | None:
    """Return the store name for a user's tenant, or None."""
    tenant_id = get_tenant_id(telegram_id)
    if not tenant_id:
        return None
    db = SessionLocal()
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    db.close()
    return tenant.store_name if tenant else None


def sync_user_info(telegram_id: int, username: str | None, full_name: str | None):
    """
    Keep telegram_username and full_name up-to-date in DB.
    Called passively on /start — does nothing if user not registered.
    """
    db = SessionLocal()
    user = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()
    if user:
        changed = False
        if username is not None and user.telegram_username != username:
            user.telegram_username = username
            changed = True
        if full_name is not None and user.full_name != full_name:
            user.full_name = full_name
            changed = True
        if changed:
            db.commit()
    db.close()


# ==============================================================================
# TOKEN VALIDATION — Core Auth Function
# ==============================================================================

def validate_and_activate_token(
    telegram_id: int,
    token_str: str,
    username: str | None = None,
    full_name: str | None = None,
) -> tuple[bool, str]:
    """
    Validate a registration token submitted by a Telegram user.

    - Checks if token exists, is not expired, and is not already used.
    - Creates a BotUser with the correct role and tenant.
    - Marks the token as used.

    Returns:
        (success: bool, message: str)
    """
    db = SessionLocal()

    existing = db.query(BotUser).filter(BotUser.telegram_id == telegram_id).first()

    # Support for customer deep linking (e.g., toko_1)
    if token_str.strip().lower().startswith("toko_"):
        if existing and existing.is_active and existing.role in ("owner", "kasir"):
            db.close()
            role_label = "Pemilik Toko (Owner)" if existing.role == "owner" else "Kasir"
            return False, f"Akun kamu sudah aktif sebagai *{role_label}*. Tidak perlu input token lagi."
        tenant_id_str = token_str.strip().lower().split("_")[1]
        try:
            tenant_id = int(tenant_id_str)
            tenant = db.query(Tenant).filter(Tenant.id == tenant_id, Tenant.is_active == True).first()
            if not tenant:
                db.close()
                return False, "❌ Toko tidak ditemukan."
            
            if existing:
                existing.role = "customer"
                existing.tenant_id = tenant_id
                existing.is_active = True
                existing.updated_at = datetime.now()
            else:
                new_user = BotUser(
                    telegram_id=telegram_id,
                    telegram_username=username,
                    full_name=full_name,
                    role="customer",
                    tenant_id=tenant_id,
                    is_active=True
                )
                db.add(new_user)
            db.commit()
            db.close()
            return True, f"✅ Berhasil masuk sebagai Customer di {tenant.store_name}!"
        except ValueError:
            pass

    # Find the token
    token = db.query(RegistrationToken).filter(
        RegistrationToken.token == token_str.strip().upper()
    ).first()

    if not token:
        db.close()
        return False, "❌ Token tidak ditemukan. Pastikan kamu menyalin token dengan benar."

    if token.is_used:
        db.close()
        return False, "❌ Token ini sudah pernah digunakan sebelumnya."

    if datetime.now() > token.expires_at:
        db.close()
        return False, "❌ Token sudah kadaluarsa. Minta token baru dari website atau owner kamu."

    # Guard against redundant token activation; allow active Kasir to promote via POS-OWNER token
    if existing and existing.is_active:
        if token.role == "kasir" and existing.role in ("owner", "kasir"):
            db.close()
            role_label = "Pemilik Toko (Owner)" if existing.role == "owner" else "Kasir"
            return False, f"Akun kamu sudah aktif sebagai *{role_label}*. Tidak perlu input token lagi."
        if token.role == "owner" and existing.role == "owner" and existing.tenant_id == token.tenant_id:
            db.close()
            return False, "Akun kamu sudah aktif sebagai *Pemilik Toko (Owner)*."

    # For kasir tokens, verify the tenant still exists and is active
    if token.role == "kasir" and token.tenant_id:
        tenant = db.query(Tenant).filter(
            Tenant.id == token.tenant_id,
            Tenant.is_active == True
        ).first()
        if not tenant:
            db.close()
            return False, "❌ Toko yang terkait dengan token ini sudah tidak aktif."

    # Activate the user
    if existing:
        existing.telegram_username = username
        existing.full_name = full_name
        existing.role = token.role
        existing.tenant_id = token.tenant_id
        existing.added_by = token.created_by
        existing.is_active = True
        existing.token_validated_at = datetime.now()
    else:
        user = BotUser(
            telegram_id=telegram_id,
            telegram_username=username,
            full_name=full_name,
            role=token.role,
            tenant_id=token.tenant_id,
            added_by=token.created_by,
            is_active=True,
            token_validated_at=datetime.now(),
        )
        db.add(user)

    # Owner token → catat sebagai pemilik tenant & cabut akses owner lama (pindah device / recovery)
    if token.role == "owner" and token.tenant_id:
        t = db.query(Tenant).filter(Tenant.id == token.tenant_id).first()
        if t:
            t.owner_id = telegram_id
        db.query(BotUser).filter(
            BotUser.tenant_id == token.tenant_id,
            BotUser.role == "owner",
            BotUser.telegram_id != telegram_id,
            BotUser.telegram_id > 0,
        ).update({"is_active": False}, synchronize_session=False)

    # Mark token as used
    token.is_used = True
    token.used_by = telegram_id
    db.commit()

    store_name = None
    if token.tenant_id:
        tenant = db.query(Tenant).filter(Tenant.id == token.tenant_id).first()
        store_name = tenant.store_name if tenant else None

    db.close()

    role_label = "Pemilik Toko (Owner)" if token.role == "owner" else "Kasir"
    # Simbol Markdown di nama toko bisa membuat pesannya gagal terkirim
    safe_name = re.sub(r"[_*`\[\]]", " ", store_name or "").strip()
    store_info = f" di toko *{safe_name}*" if safe_name else ""
    logger.info(f"Token activated: telegram_id={telegram_id}, role={token.role}, tenant_id={token.tenant_id}")
    return True, f"✅ Berhasil! Kamu sekarang terdaftar sebagai *{role_label}*{store_info}."


# ==============================================================================
# TOKEN GENERATION — Called by Owner (via Mini App / Bot)
# ==============================================================================

def generate_kasir_token(owner_telegram_id: int) -> tuple[bool, str]:
    """
    Generate a one-time kasir token for the owner's tenant.
    Token expires in 48 hours.

    Returns:
        (success: bool, token_string_or_error_message: str)
    """
    db = SessionLocal()

    owner = db.query(BotUser).filter(
        BotUser.telegram_id == owner_telegram_id,
        BotUser.role == "owner",
        BotUser.is_active == True
    ).first()

    if not owner or not owner.tenant_id:
        if _is_super_owner(owner_telegram_id):
            tid = _default_tenant_id(db)
            owner = BotUser(
                telegram_id=owner_telegram_id,
                role="owner",
                tenant_id=tid,
                is_active=True,
                full_name="Owner",
            )
            db.add(owner)
            db.commit()
            db.refresh(owner)
        else:
            db.close()
            return False, "Akun owner atau tenant tidak ditemukan."

    token_str = "POS-KASIR-" + secrets.token_hex(4).upper()
    expires = datetime.now() + timedelta(hours=48)

    new_token = RegistrationToken(
        token=token_str,
        role="kasir",
        tenant_id=real_store_id(owner.tenant_id),
        created_by=owner_telegram_id,
        expires_at=expires,
    )
    db.add(new_token)
    db.commit()
    db.close()

    logger.info(f"Kasir token generated by owner={owner_telegram_id}, token={token_str}")
    return True, token_str


# ==============================================================================
# USER MANAGEMENT
# ==============================================================================

def deactivate_user(target_telegram_id: int, owner_telegram_id: int) -> tuple[bool, str]:
    """Soft-deactivate a user (is_active = False), ensuring they belong to the owner's tenant."""
    db = SessionLocal()
    owner = db.query(BotUser).filter(BotUser.telegram_id == owner_telegram_id, BotUser.role == "owner").first()
    if not owner:
        db.close()
        return False, "Anda bukan owner."

    user = db.query(BotUser).filter(BotUser.telegram_id == target_telegram_id).first()

    if not user:
        db.close()
        return False, "User tidak ditemukan."
        
    if user.tenant_id != owner.tenant_id:
        db.close()
        return False, "User ini bukan kasir di toko Anda."

    if user.role == "owner":
        db.close()
        return False, "Owner tidak bisa dinonaktifkan melalui bot. Hubungi admin sistem."

    user.is_active = False
    db.commit()
    db.close()

    logger.info(f"User deactivated: telegram_id={target_telegram_id}")
    return True, "User berhasil dinonaktifkan."


def list_kasir_for_owner(owner_telegram_id: int) -> list[dict]:
    """List all active kasir belonging to the same tenant as the owner."""
    db = SessionLocal()
    owner = db.query(BotUser).filter(BotUser.telegram_id == owner_telegram_id).first()

    if not owner or not owner.tenant_id:
        db.close()
        return []

    kasirs = (
        db.query(BotUser)
        .filter(
            BotUser.tenant_id == owner.tenant_id,
            BotUser.role == "kasir",
            BotUser.is_active == True,
        )
        .all()
    )
    db.close()

    return [
        {
            "telegram_id":       k.telegram_id,
            "telegram_username": k.telegram_username,
            "full_name":         k.full_name,
            "created_at":        k.created_at,
        }
        for k in kasirs
    ]


def compute_pickup_code(invoice_no: str, tenant_id: int | None = None) -> str:
    """Return a deterministic 6-digit pickup/payment proof code bound to invoice and tenant."""
    import hashlib
    import hmac
    try:
        from config import API_SECRET_KEY, BOT_TOKEN
    except ImportError:
        API_SECRET_KEY = os.getenv("API_SECRET_KEY", "")
        BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    secret = (API_SECRET_KEY or BOT_TOKEN or "pos-kelontong-pickup-secret").encode("utf-8")
    msg = f"{tenant_id or 0}:{(invoice_no or '').strip().upper()}".encode("utf-8")
    digest = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    num = (int(digest[:8], 16) % 900000) + 100000
    return str(num)
