"""
store_mode.py — Dua set data untuk toko yang sama: Simulasi (latihan) dan Toko Asli.

Pelanggan dan bot Telegram selalu memakai Toko Asli. Simulasi hanya bisa dibuka kasir/owner lewat aplikasi.
Akun lama yang terdaftar di toko Simulasi tidak perlu dipindah: cukup dibaca sebagai Toko Asli.
"""

from __future__ import annotations

from database import SessionLocal, Tenant

SIM_TENANT_ID = 2
REAL_TENANT_ID = 3

_real_store_ready = False


def _has_real_store() -> bool:
    """Toko Asli sudah ada dan aktif. Hasil positif disimpan karena dipanggil di hampir setiap pesan."""
    global _real_store_ready
    if not _real_store_ready:
        db = SessionLocal()
        try:
            _real_store_ready = db.query(Tenant.id).filter(
                Tenant.id == REAL_TENANT_ID, Tenant.is_active.is_(True)
            ).first() is not None
        finally:
            db.close()
    return _real_store_ready


def real_store_id(tenant_id: int | None) -> int | None:
    """Simulasi -> Toko Asli; toko lain tidak berubah."""
    if tenant_id == SIM_TENANT_ID and _has_real_store():
        return REAL_TENANT_ID
    return tenant_id


def store_team(tenant_id: int | None) -> list:
    """Simulasi dan Toko Asli dijaga orang yang sama, jadi kasir/owner-nya digabung."""
    pair = [SIM_TENANT_ID, REAL_TENANT_ID]
    return pair if tenant_id in pair else [tenant_id]


def data_mode(tenant_id: int | None) -> str:
    """Nilai ?data= supaya dashboard terbuka di set data yang benar."""
    return "simulasi" if tenant_id == SIM_TENANT_ID else "asli"
