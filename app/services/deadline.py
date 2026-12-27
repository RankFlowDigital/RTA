"""Strict correction deadline: a work date can be corrected only until 11:59 PM (employee's timezone) on
the second business day after it. Business days follow the employee's assigned workweek (schedule
workdays, minus day-off / holiday / leave exceptions). After that the date's attendance, late, break,
over-break, absence, payable-hours and deduction records are final for employees (outage-based requests
included).

Admins are exempt: an admin may correct any work date regardless of age (Mel's instruction). Every admin
path still requires a reason and writes the normal audit entry, and finalized payroll / payment-report
snapshots are never rewritten (see payroll.finalized_report_for).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..models import ROLE_ADMIN, User
from . import schedule as sched_svc
from .attendance import ActionError
from .timeutil import now_utc

BUSINESS_DAYS = 2
LOCKED_MESSAGE = "Correction period has ended. Attendance, late, and overbreak records for this work date are final."


class DeadlinePassed(ActionError, ValueError):
    """Raised by every path that would change a locked work date (caught as either exception type)."""


def _is_business_day(db: Session, user_id: int, on: date) -> bool:
    sched = sched_svc.schedule_for(db, user_id, on) or sched_svc.current_schedule(db, user_id)
    exc = sched_svc.exception_for(db, user_id, on)
    if sched is None:
        return on.weekday() < 5 and (exc is None or exc.kind == "working_day")
    return sched_svc.is_workday(sched, on, exc)


def deadline_for(db: Session, user: User, work_date: date) -> datetime:
    """Aware datetime (employee tz) at which the correction window for work_date closes."""
    tz = sched_svc.schedule_for(db, user.id, work_date)
    tzname = tz.timezone if tz else sched_svc.employee_timezone(db, user.id)
    d, counted = work_date, 0
    while counted < BUSINESS_DAYS:
        d += timedelta(days=1)
        if _is_business_day(db, user.id, d):
            counted += 1
        if (d - work_date).days > 60:   # safety: an employee with no workdays at all
            break
    return datetime.combine(d, time(23, 59, 59), tzinfo=ZoneInfo(tzname))


def is_locked(db: Session, user: User, work_date: date, now: datetime | None = None) -> bool:
    return (now or now_utc()) > deadline_for(db, user, work_date)


def is_admin(actor: User | None) -> bool:
    return actor is not None and actor.role == ROLE_ADMIN and bool(actor.is_active)


def assert_open(db: Session, user: User, work_date: date, now: datetime | None = None,
                actor: User | None = None) -> None:
    """Raise when the window is closed. `actor` is who is making the change: an active admin is exempt
    (age-based limits apply to employees only). Server-side check, independent of what the UI shows."""
    if is_admin(actor):
        return
    if is_locked(db, user, work_date, now):
        raise DeadlinePassed(LOCKED_MESSAGE)
