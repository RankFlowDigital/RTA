"""Strict rules: a late clock-in and a break end are final. Either can be corrected only when a verified
power or server outage was in progress at the relevant moment — the scheduled shift start for a clock-in,
the required break-return time (break start + break allowance) for a break end. Applies to employees
(requests) and admins (approvals and manual edits). No other reason is accepted.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import OUTAGE_KINDS, BreakEvent, Outage, User, WorkSession
from .attendance import DayResult, compute_day
from .timeutil import from_db, now_utc, to_db, to_local

LATE_FINAL = "Late Clock-In is final — No Power or Server Outage Recorded around this time."
BREAK_FINAL = "Break End is final — No Power or Server Outage Recorded around this time."
FINAL_MESSAGE = ("Late clock-ins are final. A late clock-in can only be corrected when a verified power outage or "
                 "server outage covered the start of the shift.")
BREAK_MESSAGE = ("Break ends are final. A break end can only be corrected when a verified power outage or server "
                 "outage covered the time the employee was required to be back from break.")


def day_for(db: Session, user: User, work_date: date, session: WorkSession | None = None,
            now: datetime | None = None) -> DayResult:
    return compute_day(db, user, work_date, now=now or now_utc(), session=session)


def is_late_record(day: DayResult) -> bool:
    """A workday record whose clock-in is after the scheduled start (beyond grace)."""
    return day.session is not None and day.is_workday and day.late_minutes > 0


def break_return_due(day: DayResult, b: BreakEvent) -> datetime:
    """When the employee was required to be back from this break: break start + break allowance."""
    return to_local(from_db(b.start_utc), day.tz) + timedelta(minutes=day.breaks.allowance)


def outage_at(db: Session, user_id: int, instant: datetime) -> Outage | None:
    """The outage record (detected server outage or admin-recorded power/server outage, for everyone or
    for this employee) that was in progress at the given moment. None = no verified outage."""
    at = to_db(instant)
    stmt = (select(Outage).where(Outage.started_at_utc <= at, Outage.ended_at_utc >= at)
            .order_by(Outage.started_at_utc))
    for o in db.execute(stmt).scalars():
        if o.user_id is None or o.user_id == user_id:
            return o
    return None


def covering_outage(db: Session, user_id: int, day: DayResult) -> Outage | None:
    """Outage in progress at the scheduled shift start (late clock-in rule)."""
    return outage_at(db, user_id, day.scheduled_start) if day.scheduled_start is not None else None


def describe(o: Outage, tz: str) -> str:
    s, e = to_local(from_db(o.started_at_utc), tz), to_local(from_db(o.ended_at_utc), tz)
    who = "" if o.user_id is None else " (this employee)"
    return f"{OUTAGE_KINDS.get(o.kind, o.kind)} #{o.id} {s.strftime('%Y-%m-%d %H:%M')}–{e.strftime('%H:%M')} {tz}{who}"


NEEDS_VERIFICATION = ("Employee-reported outage: no server/admin outage record covers this moment. To approve, "
                      "tick \"I verified this outage with the employee\" and add a note.")


def check_override(db: Session, user: User, day: DayResult, outage_kind: str,
                   admin_verified: bool = False) -> tuple[Outage | None, str]:
    """Late clock-in: (verified outage, '') when the record may be changed, else (None, blocking reason).
    With no covering outage record the change is still allowed when the admin explicitly verified the
    employee-reported outage (`admin_verified`); the outage then returns as None."""
    if not is_late_record(day):
        return None, ""
    if outage_kind not in OUTAGE_KINDS:
        return None, FINAL_MESSAGE + " Select Power outage or Server outage as the cause of this request."
    o = covering_outage(db, user.id, day)
    if o is None and admin_verified:
        return None, ""
    if o is None:
        start = day.scheduled_start.strftime("%H:%M on %Y-%m-%d")
        return None, (LATE_FINAL + f" No server/admin outage record covers the shift start at {start} {day.tz}. "
                      + NEEDS_VERIFICATION)
    return o, ""


def check_break_end_override(db: Session, user: User, day: DayResult, b: BreakEvent,
                             outage_kind: str, admin_verified: bool = False) -> tuple[Outage | None, str]:
    """Break end: (verified outage, '') when the break end may be changed, else (None, blocking reason).
    Same admin-verification path as check_override()."""
    if outage_kind not in OUTAGE_KINDS:
        return None, BREAK_MESSAGE + " Select Power outage or Server outage as the cause of this request."
    due = break_return_due(day, b)
    o = outage_at(db, user.id, due)
    if o is None and admin_verified:
        return None, ""
    if o is None:
        return None, (BREAK_FINAL + f" No server/admin outage record covers the required break-return time "
                      f"{due.strftime('%H:%M on %Y-%m-%d')} {day.tz} (break started "
                      f"{to_local(from_db(b.start_utc), day.tz).strftime('%H:%M')} + {day.breaks.allowance}-min allowance). "
                      + NEEDS_VERIFICATION)
    return o, ""
