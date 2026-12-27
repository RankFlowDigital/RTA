"""Admin status override: reopen a shift after an accidental clock-out.

Only an admin can do this, only during the same scheduled shift, and always with a reason.
The original clock-out and the override are both written to the audit log. The existing
work session is reopened in place (its clock-out is cleared) so no duplicate clock-in record
is created and every payroll, break, late and deduction rule keeps applying to that session.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from ..models import User, WorkSession
from . import audit
from .attendance import compute_day, open_session
from .timeutil import from_db, now_utc, to_local

PREV_STATUS = "Clocked out"
NEW_STATUS = "Clocked in / Working"


def reopen_shift(db: Session, admin: User, employee: User, session: WorkSession, reason: str,
                 now: datetime | None = None) -> WorkSession:
    now = now or now_utc()
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required to reopen a shift.")
    if session.user_id != employee.id:
        raise ValueError("Session does not belong to this employee.")
    if session.clock_out_utc is None:
        raise ValueError(f"{employee.full_name} is not clocked out.")
    if open_session(db, employee.id) is not None:
        raise ValueError(f"{employee.full_name} already has an open shift.")
    day = compute_day(db, employee, session.work_date, now=now, session=session)
    if not day.can_reopen:  # same local date and, on a workday, before the scheduled end
        raise ValueError("The scheduled shift for %s has already ended. Use Attendance → Edit to change the "
                         "clock-out time instead." % session.work_date.isoformat())

    tz = session.timezone
    original_out = to_local(from_db(session.clock_out_utc), tz).strftime("%Y-%m-%d %H:%M:%S")
    when = to_local(now, tz).strftime("%Y-%m-%d %H:%M:%S")
    # 1) the original clock-out event, 2) the status override — both with admin name, time, reason.
    audit.record(db, admin, employee, "work_session", session.id, "clock_out",
                 original_out, f"(cleared by admin override at {when} {tz})", reason)
    audit.record(db, admin, employee, "work_session", session.id, "status_override",
                 f"{PREV_STATUS} (at {original_out} {tz})", f"{NEW_STATUS} (restored at {when} {tz})", reason)
    session.clock_out_utc = None
    db.flush()
    return session
