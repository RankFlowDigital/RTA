from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AuditLog, User
from .timeutil import now_utc, to_db


def record(db: Session, admin: User, employee: User | None, entity: str, entity_id: int | None, field: str,
           old_value, new_value, reason: str, correction_request_id: int | None = None) -> AuditLog:
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required for every change.")
    row = AuditLog(ts_utc=to_db(now_utc()), admin_id=admin.id, admin_name=admin.full_name,
                   employee_id=employee.id if employee else None,
                   employee_name=employee.full_name if employee else "", entity=entity, entity_id=entity_id,
                   field=field, old_value="" if old_value is None else str(old_value),
                   new_value="" if new_value is None else str(new_value), reason=reason,
                   correction_request_id=correction_request_id)
    db.add(row)
    db.flush()
    return row


def list_logs(db: Session, limit: int = 500, employee_id: int | None = None) -> list[AuditLog]:
    stmt = select(AuditLog).order_by(AuditLog.ts_utc.desc(), AuditLog.id.desc()).limit(limit)
    if employee_id:
        stmt = stmt.where(AuditLog.employee_id == employee_id)
    return list(db.execute(stmt).scalars())
