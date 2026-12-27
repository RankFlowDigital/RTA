"""Automatic absence evaluation: only after the shift has ended in the employee's timezone."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Absence, User, WorkSession
from . import schedule as sched_svc
from .timeutil import local_date, local_datetime, now_utc, to_db


def evaluate_absences(db: Session, now: datetime | None = None, lookback_days: int = 30) -> int:
    """Create Absence rows for every workday whose shift ended with no clock-in. Returns count created."""
    now = now or now_utc()
    created = 0
    for user in sched_svc.active_employees(db):
        tz = sched_svc.employee_timezone(db, user.id)
        today = local_date(now, tz)
        d = today - timedelta(days=lookback_days)
        while d <= today:
            if _should_mark_absent(db, user, d, now):
                db.add(Absence(user_id=user.id, date=d, created_at=to_db(now)))
                db.flush()
                created += 1
            d += timedelta(days=1)
    return created


def _should_mark_absent(db: Session, user: User, d: date, now: datetime) -> bool:
    sched = sched_svc.schedule_for(db, user.id, d)
    if sched is None:
        return False  # no schedule effective yet on that day
    exc = sched_svc.exception_for(db, user.id, d)
    if not sched_svc.is_workday(sched, d, exc):
        return False
    if exc is not None and exc.kind != "working_day":
        return False
    shift_end = local_datetime(d, sched.end_time, sched.timezone)
    if now <= shift_end:
        return False
    has_session = db.execute(select(WorkSession.id).where(WorkSession.user_id == user.id,
                                                          WorkSession.work_date == d)).first()
    if has_session:
        return False
    already = db.execute(select(Absence.id).where(Absence.user_id == user.id, Absence.date == d)).first()
    if already is not None:
        return False
    # Power-outage guard: if the server was down during any part of the shift, the employee may simply
    # have been unable to clock in. Never mark that automatically; the admin reviews it instead.
    from . import recovery
    shift_start = local_datetime(d, sched.start_time, sched.timezone)
    if recovery.outages_overlapping(db, shift_start, shift_end):
        return False
    return True


def mark_absent(db: Session, user_id: int, d: date, now: datetime | None = None) -> bool:
    """Admin-initiated absence (e.g. after reviewing an outage day). Idempotent."""
    now = now or now_utc()
    if db.execute(select(Absence.id).where(Absence.user_id == user_id, Absence.date == d)).first():
        return False
    db.add(Absence(user_id=user_id, date=d, created_at=to_db(now)))
    db.flush()
    return True


def clear_absence(db: Session, user_id: int, d: date) -> bool:
    """Remove an absence (e.g. after a correction adds a clock-in or an exception is set)."""
    row = db.execute(select(Absence).where(Absence.user_id == user_id, Absence.date == d)).scalar_one_or_none()
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True
