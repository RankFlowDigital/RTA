"""Admin-only: log additional work for an employee (one day, selected dates, or a payroll cutoff).

Uses the normal work-record structure (one WorkSession per employee per date, with BreakEvents) and the
normal attendance/payroll engine; nothing here changes how a day is calculated.

Rules
  * Only the dates the admin ticks are used — no date is assumed to have been worked.
  * A date that already has a work record is a conflict: it is listed and skipped, never replaced or merged
    (edit that record on the Attendance page instead). Overlap with a neighbouring day's record is also a
    conflict. So a date can never be counted twice.
  * Every saved record is audited with the admin, time, values and reason. A batch token makes a resubmitted
    form a no-op.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import Absence, AuditLog, BreakEvent, User, WorkSession
from . import absences, attendance, audit
from . import payroll
from . import schedule as sched_svc
from .timeutil import from_db, local_date, now_utc, to_db, to_local, local_datetime

MAX_DATES = 62
SOURCE = "admin"   # same source value the existing "add a missing record" form uses


@dataclass
class Entry:
    date: date
    ok: bool = True
    conflict: str = ""                          # why this date will NOT be saved
    flags: list[str] = field(default_factory=list)   # warnings; the date is still saved
    day_label: str = ""
    clock_in: str = ""
    clock_out: str = ""
    break_text: str = ""
    span_minutes: int = 0
    break_minutes: int = 0
    work_minutes: int = 0                       # clocked span - break
    payable_minutes: int = 0                    # what payroll will pay for this day (engine)
    overtime_minutes: int = 0
    late_minutes: int = 0
    early_minutes: int = 0
    net_pay: str = ""
    currency: str = ""


def new_token() -> str:
    return secrets.token_hex(8)


def signature(dates: list[date], vals: dict) -> str:
    """What the admin reviewed; saving requires the same dates and times."""
    return "|".join([",".join(d.isoformat() for d in dates)] +
                    [(vals.get(k) or "").strip() for k in ("clock_in", "clock_out", "break_start", "break_end")])


def token_used(db: Session, token: str) -> bool:
    if not token:
        return False
    tag = f"[batch {token}]"
    return db.execute(select(AuditLog.id).where(AuditLog.entity == "work_session", AuditLog.field == "create",
                                                AuditLog.reason.contains(tag)).limit(1)).first() is not None


def parse_dates(values: list[str]) -> list[date]:
    out = set()
    for v in values:
        v = (v or "").strip()
        if v:
            out.add(date.fromisoformat(v))
    if len(out) > MAX_DATES:
        raise ValueError(f"Select at most {MAX_DATES} dates at a time.")
    return sorted(out)


def _tz(db: Session, emp: User, d: date) -> str:
    sched = sched_svc.schedule_for(db, emp.id, d) or sched_svc.current_schedule(db, emp.id)
    return sched.timezone if sched else "Asia/Manila"


def _times(cin: time, cout: time, bstart: time | None, bend: time | None) -> None:
    if cout <= cin:
        raise ValueError("Clock-out must be after clock-in on the same day.")
    if (bstart is None) != (bend is None):
        raise ValueError("Give both break start and break end, or leave both empty.")
    if bstart is not None:
        if bend <= bstart:
            raise ValueError("Break end must be after break start.")
        if bstart < cin or bend > cout:
            raise ValueError("The break must be inside the clock-in / clock-out times.")


def plan(db: Session, emp: User, dates: list[date], cin: time, cout: time, bstart: time | None = None,
         bend: time | None = None, now: datetime | None = None) -> list[Entry]:
    """What would be saved, date by date, computed by the normal engine. Read-only."""
    _times(cin, cout, bstart, bend)
    now = now or now_utc()
    out: list[Entry] = []
    for d in dates:
        tz = _tz(db, emp, d)
        e = Entry(date=d, clock_in=cin.strftime("%H:%M"), clock_out=cout.strftime("%H:%M"),
                  break_text=f"{bstart.strftime('%H:%M')}–{bend.strftime('%H:%M')}" if bstart else "")
        cin_utc = to_db(local_datetime(d, cin, tz))
        cout_utc = to_db(local_datetime(d, cout, tz))
        # --- conflicts (date is skipped)
        existing = db.execute(select(WorkSession).where(WorkSession.user_id == emp.id,
                                                        WorkSession.work_date == d)).scalar_one_or_none()
        if existing is not None:
            e.ok = False
            e.conflict = ("A work record already exists for this date (in %s%s) — kept as is, not replaced. "
                          "Edit it on the Attendance page if it is wrong." % (
                              to_local(from_db(existing.clock_in_utc), existing.timezone).strftime("%H:%M"),
                              ", out " + to_local(from_db(existing.clock_out_utc), existing.timezone).strftime("%H:%M")
                              if existing.clock_out_utc else ", still open"))
        if e.ok:
            for nb in db.execute(select(WorkSession).where(
                    WorkSession.user_id == emp.id, WorkSession.work_date.in_([d - timedelta(days=1), d + timedelta(days=1)]))).scalars():
                nb_end = nb.clock_out_utc or to_db(now)
                if nb.clock_in_utc < cout_utc and nb_end > cin_utc:
                    e.ok = False
                    e.conflict = f"Overlaps the work record of {nb.work_date} — not saved."
        if e.ok and d <= now.date() - timedelta(days=settings.RETENTION_DAYS):
            e.ok = False
            e.conflict = (f"Older than the {settings.RETENTION_DAYS}-day retention window: the nightly cleanup deletes "
                          f"raw work records this old, so it would be removed again. Raise RETENTION_DAYS in .env "
                          f"to keep older records.")
        if e.ok and cout_utc > to_db(now):
            e.ok = False
            e.conflict = "Clock-out is in the future — additional work can only be logged after it happened."
        # --- engine preview on a transient record (never added to the database)
        s = WorkSession(user_id=emp.id, work_date=d, timezone=tz, clock_in_utc=cin_utc, clock_out_utc=cout_utc,
                        source=SOURCE, created_at=to_db(now))
        if bstart is not None:
            s.breaks = [BreakEvent(start_utc=to_db(local_datetime(d, bstart, tz)),
                                   end_utc=to_db(local_datetime(d, bend, tz)), source=SOURCE)]
        day = attendance.compute_day(db, emp, d, now=now, session=s)
        if s in db:                                    # belt and braces: never persist the preview object
            db.expunge(s)
        rate = sched_svc.rate_for(db, emp.id, d)
        pay = payroll.compute_pay(day, rate)
        e.day_label = (d.strftime("%a") + (" · workday" if day.is_workday else " · day off")
                       + (f" · {day.exception_kind}" if day.exception_kind else ""))
        e.span_minutes, e.break_minutes = day.span_minutes, day.breaks.total
        e.work_minutes = day.net_work_minutes
        e.payable_minutes = pay["payable_minutes"]
        e.overtime_minutes, e.late_minutes, e.early_minutes = day.overtime_minutes, day.late_minutes, day.early_minutes
        e.net_pay, e.currency = str(pay["net_pay"]), pay["currency"]
        # --- warnings (date is still saved)
        if not day.is_workday:
            e.flags.append("Not a scheduled workday: the engine records this as extra work / overtime only. "
                           "Current payroll rules pay nothing for day-off work.")
        elif e.late_minutes or e.early_minutes:
            e.flags.append(f"Times differ from the shift ({day.scheduled_start.strftime('%H:%M')}–"
                           f"{day.scheduled_end.strftime('%H:%M')}): late {e.late_minutes} min, early out "
                           f"{e.early_minutes} min will be deducted as usual.")
        if rate is None:
            e.flags.append("No pay rate on file for this date — hours are recorded but no pay is computed.")
        if db.execute(select(Absence.id).where(Absence.user_id == emp.id, Absence.date == d)).first():
            e.flags.append("Marked absent: saving clears the absence (same as adding a missing record).")
        note = payroll.finalized_note(db, d)
        if note:
            e.flags.append(note)
        out.append(e)
    return out


def save(db: Session, admin: User, emp: User, dates: list[date], cin: time, cout: time, bstart: time | None,
         bend: time | None, reason: str, token: str, now: datetime | None = None) -> tuple[list[Entry], list[Entry]]:
    """Re-validate on the server and create the records for the valid dates. Returns (saved, skipped)."""
    if not admin.is_admin:
        raise ValueError("Only an admin can log additional work.")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A reason is required.")
    if not dates:
        raise ValueError("Select at least one date.")
    if not token:
        raise ValueError("Review the entries before saving.")
    if token_used(db, token):
        raise ValueError("These entries were already saved (duplicate submission ignored).")
    entries = plan(db, emp, dates, cin, cout, bstart, bend, now=now)
    saved, skipped = [], []
    for e in entries:
        if not e.ok:
            skipped.append(e)
            continue
        tz = _tz(db, emp, e.date)
        cin_utc = to_db(local_datetime(e.date, cin, tz))
        cout_utc = to_db(local_datetime(e.date, cout, tz))
        s = WorkSession(user_id=emp.id, work_date=e.date, timezone=tz, clock_in_utc=cin_utc, clock_out_utc=cout_utc,
                        source=SOURCE, created_at=to_db(now or now_utc()))
        db.add(s)
        db.flush()
        why = f"Additional work logged by admin: {reason} [batch {token}]"
        fin = payroll.finalized_report_for(db, e.date)
        if fin is not None:
            why += f" | Added after payroll {fin.period_start}..{fin.period_end} was finalized (snapshot unchanged)"
        audit.record(db, admin, emp, "work_session", s.id, "create", "",
                     f"in {e.date} {e.clock_in} out {e.date} {e.clock_out}", why)
        if bstart is not None:
            b = BreakEvent(session_id=s.id, start_utc=to_db(local_datetime(e.date, bstart, tz)),
                           end_utc=to_db(local_datetime(e.date, bend, tz)), source=SOURCE)
            db.add(b)
            db.flush()
            audit.record(db, admin, emp, "break_event", b.id, "create", "", f"{e.date} {e.break_text}", why)
        absences.clear_absence(db, emp.id, e.date)
        saved.append(e)
    db.flush()
    return saved, skipped


def candidate_days(db: Session, emp: User, start: date, end: date, now: datetime | None = None) -> list[dict]:
    """Every calendar date in the range with what is already there, for the date checklist."""
    now = now or now_utc()
    rows = []
    for day in attendance.days_in_range(db, emp, start, end, now=now):
        rows.append(dict(date=day.date, workday=day.is_workday, exception=day.exception_kind or "",
                         has_record=day.session is not None, absent=day.absent,
                         record=(f"{day.clock_in.strftime('%H:%M')}–{day.clock_out.strftime('%H:%M') if day.clock_out else 'open'}"
                                 if day.session is not None else ""),
                         future=day.date > local_date(now, day.tz),
                         shift=(f"{day.scheduled_start.strftime('%H:%M')}–{day.scheduled_end.strftime('%H:%M')}"
                                if day.is_workday and day.scheduled_start else "")))
    return rows
