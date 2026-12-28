"""Admin maintenance: clear every attendance record for a range of dates.

Removes, for all employees and the dates given (each employee's own calendar date):
  shifts and their breaks, absences, correction requests (any status), day exceptions, and outage records that
  overlap those days. Optionally also removes shifts that were never clocked out and started before the range.
Optionally marks the cleared days as "Holiday" for every active employee, so the automatic absence check does not
mark them absent again and nothing is left to review.

Safety: a full database backup is written first; dates inside a FINALIZED payroll period are refused (finalized
payroll is never changed); audit logs, the system log, payroll and payment reports are never touched. One audit
entry records what was removed.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (Absence, BreakEvent, CorrectionRequest, DayException, Outage, PayrollReport, User,
                      WorkSession)
from . import audit, retention, system_log
from . import schedule as sched_svc
from .timeutil import now_utc, to_db

MAX_DAYS = 62
HOLIDAY_NOTE = "Cleared by admin"


class ClearError(ValueError):
    pass


def _check_range(start: date, end: date) -> None:
    if end < start:
        raise ClearError("The end date is before the start date.")
    if (end - start).days + 1 > MAX_DAYS:
        raise ClearError(f"Clear at most {MAX_DAYS} days at a time.")


def _finalized_overlap(db: Session, start: date, end: date) -> list[PayrollReport]:
    return list(db.execute(select(PayrollReport).where(PayrollReport.finalized.is_(True),
                                                       PayrollReport.period_start <= end,
                                                       PayrollReport.period_end >= start)).scalars())


def _utc_window(start: date, end: date) -> tuple[datetime, datetime]:
    """The range as UTC instants, wide enough for every supported timezone (Manila and Pacific)."""
    lo = datetime.combine(start, time(0), ZoneInfo("Asia/Manila"))                 # earliest local midnight
    hi = datetime.combine(end + timedelta(days=1), time(0), ZoneInfo("America/Los_Angeles"))
    return to_db(lo), to_db(hi)


def _rows(db: Session, start: date, end: date, remove_stale_open: bool) -> dict:
    sessions = list(db.execute(select(WorkSession).where(WorkSession.work_date.between(start, end))).scalars())
    stale = []
    if remove_stale_open:
        stale = list(db.execute(select(WorkSession).where(WorkSession.clock_out_utc.is_(None),
                                                          WorkSession.work_date < start)).scalars())
    ids = [s.id for s in sessions + stale]
    lo, hi = _utc_window(start, end)
    return {
        "sessions": sessions, "stale": stale,
        "breaks": list(db.execute(select(BreakEvent).where(BreakEvent.session_id.in_(ids))).scalars()) if ids else [],
        "absences": list(db.execute(select(Absence).where(Absence.date.between(start, end))).scalars()),
        "corrections": list(db.execute(select(CorrectionRequest)
                                       .where(CorrectionRequest.work_date.between(start, end))).scalars()),
        "exceptions": list(db.execute(select(DayException).where(DayException.date.between(start, end))).scalars()),
        "outages": list(db.execute(select(Outage).where(Outage.started_at_utc < hi, Outage.ended_at_utc > lo)).scalars()),
    }


def preview(db: Session, start: date, end: date, remove_stale_open: bool = False) -> dict:
    _check_range(start, end)
    rows = _rows(db, start, end, remove_stale_open)
    names = {u.id: u.full_name for u in db.execute(select(User)).scalars()}
    days = (end - start).days + 1
    return {
        "counts": {k: len(v) for k, v in rows.items()},
        "worked": sorted({(names.get(s.user_id, "?"), s.work_date.isoformat()) for s in rows["sessions"]}),
        "stale": [(names.get(s.user_id, "?"), s.work_date.isoformat()) for s in rows["stale"]],
        "finalized": [(p.period_start.isoformat(), p.period_end.isoformat()) for p in _finalized_overlap(db, start, end)],
        "holiday_rows": days * len(sched_svc.active_employees(db)),
        "days": days,
    }


def clear(db: Session, admin: User, start: date, end: date, mark_holiday: bool, remove_stale_open: bool,
          reason: str) -> dict:
    """Do the clear in one transaction (caller commits). Returns the counts removed / added."""
    _check_range(start, end)
    if not (reason or "").strip():
        raise ClearError("A reason is required.")
    fin = _finalized_overlap(db, start, end)
    if fin:
        raise ClearError("These dates are inside a finalized payroll period "
                         f"({fin[0].period_start} to {fin[0].period_end}); finalized payroll is never changed.")
    backup = retention.backup_database(db, label="pre-clear")
    rows = _rows(db, start, end, remove_stale_open)
    models = {"breaks": BreakEvent, "sessions": WorkSession, "stale": WorkSession, "absences": Absence,
              "corrections": CorrectionRequest, "exceptions": DayException, "outages": Outage}
    for key in ("breaks", "sessions", "stale", "absences", "corrections", "exceptions", "outages"):
        ids = [r.id for r in rows[key]]
        if ids:
            db.execute(delete(models[key]).where(models[key].id.in_(ids)).execution_options(synchronize_session=False))
    db.flush()
    db.expire_all()
    added = 0
    if mark_holiday:
        now = to_db(now_utc())
        for emp in sched_svc.active_employees(db):
            d = start
            while d <= end:
                db.add(DayException(user_id=emp.id, date=d, kind="holiday", note=HOLIDAY_NOTE,
                                    created_by_id=admin.id, created_at=now))
                added += 1
                d += timedelta(days=1)
        db.flush()
    counts = {k: len(v) for k, v in rows.items()}
    counts["holidays_added"] = added
    summary = (f"{start}..{end}: removed {counts['sessions']} shift(s), {counts['breaks']} break(s), "
               f"{counts['absences']} absence(s), {counts['corrections']} correction(s), "
               f"{counts['exceptions']} exception(s), {counts['outages']} outage record(s)"
               + (f", {counts['stale']} open shift(s) from before the range" if counts["stale"] else "")
               + (f"; marked {added} employee-day(s) as Holiday" if added else "")
               + f"; backup {backup.name}")
    audit.record(db, admin, None, "attendance", None, "clear_dates", "", summary, reason)
    system_log.log(db, f"Dates cleared by {admin.full_name}: {summary}", "WARNING")
    counts["backup"] = backup.name
    return counts
