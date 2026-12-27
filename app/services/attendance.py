"""Per-employee, per-day attendance computation and the clock/break actions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Absence, BreakEvent, DayException, ScheduleVersion, User, WorkSession
from . import schedule as sched_svc
from .breaks import BreakSplit, split_break
from .timeutil import from_db, local_date, local_datetime, now_utc, to_db, to_local, whole_minutes

FINAL_HOUR_CUTOFF_MINUTES = 60


class ActionError(Exception):
    """User-facing validation error for clock/break actions."""


@dataclass
class DayResult:
    user_id: int
    date: date
    tz: str
    schedule: ScheduleVersion | None
    is_workday: bool
    exception_kind: str | None
    session: WorkSession | None
    status: str  # off | worked | working | on_break | absent | pending | no_record | extra
    clock_in: datetime | None = None   # aware, local tz
    clock_out: datetime | None = None
    scheduled_start: datetime | None = None
    scheduled_end: datetime | None = None
    span_minutes: int = 0       # clock_out - clock_in (or now - clock_in while open)
    net_work_minutes: int = 0   # span - breaks
    late_minutes: int = 0
    early_minutes: int = 0
    overtime_minutes: int = 0
    breaks: BreakSplit = field(default_factory=lambda: split_break(0))
    on_break: bool = False
    open_break_started: datetime | None = None
    can_start_break: bool = False
    break_block_reason: str = ""
    absent: bool = False
    break_rows: list = field(default_factory=list)  # [(id, start_local, end_local|None, minutes)]
    outage: bool = False  # the server was offline during part of this day's scheduled shift
    # Paid time is only the part of the session inside the scheduled shift:
    early_clockin_minutes: int = 0   # clocked in before shift start (recorded, never paid or overtime)
    shift_window_minutes: int = 0    # minutes between max(clock_in, start) and min(clock_out/now, end)
    shift_break_minutes: int = 0     # break minutes that fall inside that window
    paid_work_minutes: int = 0       # shift_window_minutes - shift_break_minutes (0 on a day off)
    paid_work_seconds: int = 0       # same, at second precision (live dashboard timer only)
    shift_break_seconds: int = 0     # in-window break time at second precision (live dashboard only)
    can_reopen: bool = False         # admin may reopen this clocked-out session (same shift still running)
    # Shift structure: e.g. a 9-hour shift = 8 paid hours + 60 min unpaid break built in.
    shift_minutes: int = 0            # scheduled end - scheduled start
    unpaid_break_allowance: int = 0   # unpaid break minutes already excluded from the paid hours (shift - standard paid)
    deductible_break_minutes: int = 0 # unpaid break minutes beyond that allowance -> the only break minutes deducted

    @property
    def status_label(self) -> str:
        return {
            "off": "Day off", "worked": "Clocked out", "working": "Working", "on_break": "On break",
            "absent": "Absent", "pending": "Not clocked in", "no_record": "No record",
            "extra": "Extra work (day off)",
        }.get(self.status, self.status)

    @property
    def display_work_minutes(self) -> int:
        """Net work shown on screens: paid work inside the shift on workdays, raw net work on days off."""
        return self.paid_work_minutes if self.is_workday else self.net_work_minutes

    @property
    def needs_outage_review(self) -> bool:
        """Workday with no record whose shift overlapped a server outage: not auto-marked absent."""
        return self.status == "no_record" and self.outage


def _session_for(db: Session, user_id: int, on: date) -> WorkSession | None:
    stmt = select(WorkSession).where(WorkSession.user_id == user_id, WorkSession.work_date == on)
    return db.execute(stmt).scalar_one_or_none()


def open_session(db: Session, user_id: int) -> WorkSession | None:
    """Any session that has no clock-out yet (normally today's)."""
    stmt = (select(WorkSession).where(WorkSession.user_id == user_id, WorkSession.clock_out_utc.is_(None))
            .order_by(WorkSession.work_date.desc()).limit(1))
    return db.execute(stmt).scalar_one_or_none()


def compute_day(db: Session, user: User, on: date, now: datetime | None = None,
                session: WorkSession | None = None) -> DayResult:
    """Compute everything about one local date for one employee."""
    now = now or now_utc()
    sched = sched_svc.schedule_for(db, user.id, on)
    not_yet_scheduled = sched is None  # date is before the employee's first schedule version
    if sched is None:
        sched = sched_svc.current_schedule(db, user.id)
    tz = sched.timezone if sched else "Asia/Manila"
    exc = sched_svc.exception_for(db, user.id, on)
    workday = sched_svc.is_workday(sched, on, exc) if (sched and not not_yet_scheduled) else False
    if session is None:
        session = _session_for(db, user.id, on)
    absent = db.execute(select(Absence).where(Absence.user_id == user.id, Absence.date == on)).scalar_one_or_none()

    r = DayResult(user_id=user.id, date=on, tz=tz, schedule=sched, is_workday=workday,
                  exception_kind=exc.kind if exc else None, session=session, status="off")
    if sched:
        r.scheduled_start = local_datetime(on, sched.start_time, tz)
        r.scheduled_end = local_datetime(on, sched.end_time, tz)
        allowance, paid_allow = sched.break_allowance_minutes, sched.paid_break_minutes
        grace = sched.grace_minutes
        std_paid = sched.standard_paid_minutes
    else:
        allowance, paid_allow, grace, std_paid = 90, 30, 0, 480
    if r.scheduled_start and r.scheduled_end and r.scheduled_end > r.scheduled_start:
        r.shift_minutes = whole_minutes(r.scheduled_end - r.scheduled_start)
    # Unpaid break minutes that the shift already leaves out of the paid hours
    # (9 h shift - 8 paid h = 60 min); never more than the unpaid part of the break allowance.
    r.unpaid_break_allowance = max(0, min(allowance - paid_allow, r.shift_minutes - std_paid))

    if workday and r.scheduled_start and r.scheduled_end:
        from . import recovery
        r.outage = bool(recovery.outages_overlapping(db, r.scheduled_start, r.scheduled_end))

    if session is None:
        if absent is not None:
            r.status, r.absent = "absent", True
        elif workday:
            r.status = "pending" if (r.scheduled_end and now < r.scheduled_end) else "no_record"
        else:
            r.status = "off"
        return r

    r.clock_in = to_local(from_db(session.clock_in_utc), tz)
    r.clock_out = to_local(from_db(session.clock_out_utc), tz) if session.clock_out_utc else None
    end_point = r.clock_out or to_local(now, tz)
    r.span_minutes = whole_minutes(end_point - r.clock_in)

    total_break_secs = 0
    for b in session.breaks:
        b_start = from_db(b.start_utc)
        b_end = from_db(b.end_utc) if b.end_utc else now
        if b.end_utc is None:
            r.on_break = True
            r.open_break_started = to_local(b_start, tz)
        secs = max(0, int((b_end - b_start).total_seconds()))
        total_break_secs += secs
        r.break_rows.append((b.id, to_local(b_start, tz), to_local(b_end, tz) if b.end_utc else None, secs // 60))
    r.breaks = split_break(total_break_secs // 60, allowance, paid_allow)
    r.net_work_minutes = max(0, r.span_minutes - r.breaks.total)
    if workday:
        r.deductible_break_minutes = max(0, r.breaks.unpaid - r.unpaid_break_allowance)

    if workday and sched:
        late_delta = whole_minutes(r.clock_in - r.scheduled_start)
        r.late_minutes = late_delta if late_delta > grace else 0
        r.early_clockin_minutes = whole_minutes(r.scheduled_start - r.clock_in)
        # Paid work = time inside the scheduled shift only (early clock-in and time after the end excluded)
        win_start = max(r.clock_in, r.scheduled_start)
        win_end = min(end_point, r.scheduled_end)
        if win_end > win_start:
            r.shift_window_minutes = whole_minutes(win_end - win_start)
            in_window_secs = 0
            for b in session.breaks:
                b_start = to_local(from_db(b.start_utc), tz)
                b_end = to_local(from_db(b.end_utc), tz) if b.end_utc else to_local(now, tz)
                lo, hi = max(b_start, win_start), min(b_end, win_end)
                if hi > lo:
                    in_window_secs += int((hi - lo).total_seconds())
            r.shift_break_minutes = in_window_secs // 60
            r.shift_break_seconds = in_window_secs
            r.paid_work_minutes = max(0, r.shift_window_minutes - r.shift_break_minutes)
            r.paid_work_seconds = max(0, int((win_end - win_start).total_seconds()) - in_window_secs)
        if r.clock_out is not None:
            r.early_minutes = whole_minutes(r.scheduled_end - r.clock_out)
            r.overtime_minutes = whole_minutes(r.clock_out - r.scheduled_end)
        r.status = "worked" if r.clock_out else ("on_break" if r.on_break else "working")
    else:
        # Worked on a day off: extra work only, no late/early, all net work is overtime.
        r.overtime_minutes = r.net_work_minutes if r.clock_out else 0
        r.status = "extra" if r.clock_out else ("on_break" if r.on_break else "working")

    # Can a new break start right now?
    r.can_start_break, r.break_block_reason = _break_permission(r, now, sched)
    if r.clock_out is not None and local_date(now, tz) == on:
        r.can_reopen = (to_local(now, tz) < r.scheduled_end) if (workday and r.scheduled_end) else True
    return r


def _break_permission(r: DayResult, now: datetime, sched: ScheduleVersion | None) -> tuple[bool, str]:
    if r.session is None:
        return False, "Not clocked in."
    if r.clock_out is not None:
        return False, "Already clocked out."
    if r.on_break:
        return False, "Already on break."
    if r.breaks.remaining <= 0:
        return False, f"Break allowance of {r.breaks.allowance} minutes already used."
    if sched and r.scheduled_end and r.is_workday:
        cutoff = r.scheduled_end - timedelta(minutes=FINAL_HOUR_CUTOFF_MINUTES)
        if now >= cutoff:
            return False, "No new breaks during the final 60 minutes of the shift."
    return True, ""


# --- actions (server timestamp only) ----------------------------------------

def _require_approved(user: User) -> None:
    if not user.is_approved:
        raise ActionError("Your account is waiting for admin approval. You cannot clock in or out yet.")


def clock_in(db: Session, user: User, now: datetime | None = None, source: str = "employee") -> WorkSession:
    _require_approved(user)
    now = now or now_utc()
    tz = sched_svc.employee_timezone(db, user.id)
    today = local_date(now, tz)
    existing_open = open_session(db, user.id)
    if existing_open is not None:
        if existing_open.work_date == today:
            raise ActionError("You are already clocked in today.")
        raise ActionError("You are still clocked in from %s. Clock out first." % existing_open.work_date.isoformat())
    if _session_for(db, user.id, today) is not None:
        raise ActionError("You already clocked in today. Submit a correction request if this is wrong.")
    s = WorkSession(user_id=user.id, work_date=today, timezone=tz, clock_in_utc=to_db(now), source=source,
                    created_at=to_db(now))
    db.add(s)
    db.flush()
    return s


def clock_out(db: Session, user: User, now: datetime | None = None) -> WorkSession:
    _require_approved(user)
    now = now or now_utc()
    s = open_session(db, user.id)
    if s is None:
        raise ActionError("You are not clocked in.")
    for b in s.breaks:
        if b.end_utc is None:
            raise ActionError("End your break before clocking out.")
    if to_db(now) <= s.clock_in_utc:
        raise ActionError("Clock-out must be after clock-in.")
    s.clock_out_utc = to_db(now)
    db.flush()
    return s


def start_break(db: Session, user: User, now: datetime | None = None) -> BreakEvent:
    _require_approved(user)
    now = now or now_utc()
    s = open_session(db, user.id)
    if s is None:
        raise ActionError("You must be clocked in to start a break.")
    r = compute_day(db, user, s.work_date, now=now, session=s)
    if not r.can_start_break:
        raise ActionError(r.break_block_reason)
    b = BreakEvent(session=s, start_utc=to_db(now))  # via relationship so s.breaks stays in sync
    db.add(b)
    db.flush()
    return b


def end_break(db: Session, user: User, now: datetime | None = None) -> BreakEvent:
    _require_approved(user)
    now = now or now_utc()
    s = open_session(db, user.id)
    if s is None:
        raise ActionError("You are not clocked in.")
    open_b = next((b for b in s.breaks if b.end_utc is None), None)
    if open_b is None:
        raise ActionError("You are not on a break.")
    if to_db(now) <= open_b.start_utc:
        raise ActionError("Break end must be after break start.")
    open_b.end_utc = to_db(now)
    db.flush()
    return open_b


# --- range helpers ------------------------------------------------------------

def days_in_range(db: Session, user: User, start: date, end: date, now: datetime | None = None) -> list[DayResult]:
    now = now or now_utc()
    out: list[DayResult] = []
    d = start
    while d <= end:
        out.append(compute_day(db, user, d, now=now))
        d += timedelta(days=1)
    return out


def today_for(db: Session, user: User, now: datetime | None = None) -> DayResult:
    """Today's result in the employee's timezone. If a session is still open from a previous
    day, that session is shown instead so the employee can clock out."""
    now = now or now_utc()
    tz = sched_svc.employee_timezone(db, user.id)
    today = local_date(now, tz)
    s = open_session(db, user.id)
    if s is not None and s.work_date != today:
        return compute_day(db, user, s.work_date, now=now, session=s)
    return compute_day(db, user, today, now=now)
