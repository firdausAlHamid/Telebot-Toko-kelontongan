"""
Schedule Service — Business logic for store operational hours.
Separated from Telegram handlers following Single Responsibility Principle.
"""

import logging
from datetime import date
from database import SessionLocal, StoreSchedule
from store_service import UNTIL_REOPENED
from transaction_service import format_date_indo

logger = logging.getLogger(__name__)

# =============================================================================
# CRUD OPERATIONS
# =============================================================================

def create_schedule(start_date, end_date, status, operating_hours=None, reason=None, tenant_id=None):
    """Create a new schedule period."""
    db = SessionLocal()
    
    schedule = StoreSchedule(
        start_date=start_date,
        end_date=end_date,
        status=status,
        operating_hours=operating_hours,
        reason=reason,
        is_active=True,
        tenant_id=tenant_id,
    )
    db.add(schedule)
    db.commit()
    schedule_id = schedule.id
    db.close()

    logger.info(f"Created store schedule #{schedule_id}")
    return schedule_id, "Jadwal operasional berhasil ditambahkan!"


def list_schedules(active_only=True, tenant_id=None):
    """List all store schedules."""
    db = SessionLocal()
    query = db.query(StoreSchedule)

    if active_only:
        query = query.filter(StoreSchedule.is_active == True)
        
    if tenant_id:
        query = query.filter(StoreSchedule.tenant_id == tenant_id)

    schedules = query.order_by(StoreSchedule.id.desc()).all()

    result = []
    today = date.today()

    for s in schedules:
        is_expired = s.end_date < today
        is_upcoming = s.start_date > today
        
        status_label = "🔴 Berakhir" if is_expired else ("🟡 Mendatang" if is_upcoming else "🟢 Berlangsung")

        result.append({
            "id": s.id,
            "start_date": s.start_date,
            "end_date": s.end_date,
            "start_date_str": format_date_indo(s.start_date),
            "end_date_str": "dibuka lagi" if s.end_date == UNTIL_REOPENED else format_date_indo(s.end_date),
            "status": s.status,
            "operating_hours": s.operating_hours or "-",
            "reason": s.reason or "-",
            "is_active": s.is_active,
            "status_label": status_label,
        })

    db.close()
    return result


def delete_schedule(schedule_id):
    """Soft-delete a schedule."""
    db = SessionLocal()
    schedule = db.query(StoreSchedule).filter(StoreSchedule.id == schedule_id).first()

    if not schedule:
        db.close()
        return False, "Jadwal tidak ditemukan."

    schedule.is_active = False
    db.commit()
    db.close()

    logger.info(f"Deleted (soft) schedule #{schedule_id}")
    return True, "Jadwal berhasil dihapus."

