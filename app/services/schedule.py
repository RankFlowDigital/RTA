"""Effective-dated schedule and pay-rate lookups, day exceptions, settings."""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (APPROVAL_APPROVED, APPROVAL_PENDING, CURRENCIES, NON_WORKING_EXCEPTIONS, DayException,
                      PayRate, ScheduleVersion, Setting, User)
from .timeutil import now_utc, to_db

DEFAULT_START = time(9, 0)
DEFAULT_END = time(17, 30)
DEFAULT_WORKDAYS = "0,1,2,3,4"


# --- settings -------------------------------------------------------------

def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))
    db.flush()


# --- global default shift schedule -----------------------------------------

DEFAULT_SCHEDULE_KEY = "default_schedule"
DEFAULT_SCHEDULE = dict(timezone="Asia/Manila", start_time="09:00", end_time="17:30", workdays="0,1,2,3,4",
                        grace_minutes=0, standard_paid_minutes=480, break_allowance_minutes=90,
                        paid_break_minutes=30)


def get_default_schedule(db: Session) -> dict:
    """The admin-managed Global Default Shift Schedule (falls back to built-in defaults)."""
    import json
    data = dict(DEFAULT_SCHEDULE)
    raw = get_setting(db, DEFAULT_SCHEDULE_KEY, "")
    if raw:
        try:
            data.update({k: v for k, v in json.loads(raw).items() if k in DEFAULT_SCHEDULE})
        except ValueError:
            pass
    else:
        # legacy setting from before the global schedule existed
        data["grace_minutes"] = int(get_setting(db, "default_grace_minutes", "0") or 0)
    return data


def set_default_schedule(db: Session, *, timezone: str, start_time: time, end_time: time, workdays: str,
                         grace_minutes: int, standard_paid_minutes: int, break_allowance_minutes: int,
                         paid_break_minutes: int) -> dict:
    import json
    if end_time <= start_time:
        raise ValueError("End time must be after start time (no overnight shifts in version 1).")
    if paid_break_minutes > break_allowance_minutes:
        raise ValueError("Paid break minutes cannot exceed the break allowance.")
    if not workdays:
        raise ValueError("Select at least one workday.")
    if grace_minutes < 0 or grace_minutes > 240:
        raise ValueError("Grace minutes must be between 0 and 240.")
    data = dict(timezone=timezone, start_time=start_time.strftime("%H:%M"), end_time=end_time.strftime("%H:%M"),
                workdays=workdays, grace_minutes=int(grace_minutes), standard_paid_minutes=int(standard_paid_minutes),
                break_allowance_minutes=int(break_allowance_minutes), paid_break_minutes=int(paid_break_minutes))
    set_setting(db, DEFAULT_SCHEDULE_KEY, json.dumps(data))
    set_setting(db, "default_grace_minutes", str(int(grace_minutes)))  # keep legacy key in sync
    return data


def default_schedule_version(db: Session, user_id: int) -> ScheduleVersion:
    """Transient (never saved) ScheduleVersion built from the global default for an employee."""
    d = get_default_schedule(db)
    sv = ScheduleVersion(user_id=user_id, effective_from=date(2000, 1, 1), timezone=d["timezone"],
                         start_time=time.fromisoformat(d["start_time"]), end_time=time.fromisoformat(d["end_time"]),
                         workdays=d["workdays"], grace_minutes=int(d["grace_minutes"]),
                         standard_paid_minutes=int(d["standard_paid_minutes"]),
                         break_allowance_minutes=int(d["break_allowance_minutes"]),
                         paid_break_minutes=int(d["paid_break_minutes"]), created_at=to_db(now_utc()))
    sv.is_global_default = True
    return sv


def has_individual_schedule(db: Session, user_id: int) -> bool:
    return db.execute(select(ScheduleVersion.id).where(ScheduleVersion.user_id == user_id).limit(1)).first() is not None


def employees_on_default(db: Session) -> list[User]:
    """Approved employees that have no individual schedule and therefore follow the global default."""
    return [u for u in all_employees(db) if not has_individual_schedule(db, u.id)]


# --- schedules ------------------------------------------------------------

def schedule_for(db: Session, user_id: int, on: date) -> ScheduleVersion | None:
    """Schedule effective on a date. An employee's own versions always win; the global default is used
    only when the employee has no individual schedule at all."""
    stmt = (select(ScheduleVersion)
            .where(ScheduleVersion.user_id == user_id, ScheduleVersion.effective_from <= on)
            .order_by(ScheduleVersion.effective_from.desc(), ScheduleVersion.id.desc()).limit(1))
    row = db.execute(stmt).scalar_one_or_none()
    if row is not None:
        return row
    if has_individual_schedule(db, user_id):
        return None  # individual schedule exists but starts later than this date
    return default_schedule_version(db, user_id)


def current_schedule(db: Session, user_id: int) -> ScheduleVersion | None:
    """Schedule as of today in UTC date (good enough for 'current timezone' lookups)."""
    sched = schedule_for(db, user_id, now_utc().date())
    if sched is None:
        # maybe only future-dated versions exist; take earliest
        stmt = (select(ScheduleVersion).where(ScheduleVersion.user_id == user_id)
                .order_by(ScheduleVersion.effective_from.asc()).limit(1))
        sched = db.execute(stmt).scalar_one_or_none()
    return sched


def add_schedule_version(db: Session, user_id: int, effective_from: date, *, timezone: str,
                         start_time: time, end_time: time, workdays: str, grace_minutes: int = 0,
                         standard_paid_minutes: int = 480, break_allowance_minutes: int = 90,
                         paid_break_minutes: int = 30) -> ScheduleVersion:
    if end_time <= start_time:
        raise ValueError("End time must be after start time (no overnight shifts in version 1).")
    if paid_break_minutes > break_allowance_minutes:
        raise ValueError("Paid break minutes cannot exceed the break allowance.")
    sv = ScheduleVersion(user_id=user_id, effective_from=effective_from, timezone=timezone,
                         start_time=start_time, end_time=end_time, workdays=workdays,
                         grace_minutes=grace_minutes, standard_paid_minutes=standard_paid_minutes,
                         break_allowance_minutes=break_allowance_minutes,
                         paid_break_minutes=paid_break_minutes, created_at=to_db(now_utc()))
    db.add(sv)
    db.flush()
    return sv


def employee_timezone(db: Session, user_id: int) -> str:
    sched = current_schedule(db, user_id)
    return sched.timezone if sched else "Asia/Manila"


# --- pay rates ------------------------------------------------------------

def rate_for(db: Session, user_id: int, on: date) -> PayRate | None:
    stmt = (select(PayRate).where(PayRate.user_id == user_id, PayRate.effective_from <= on)
            .order_by(PayRate.effective_from.desc(), PayRate.id.desc()).limit(1))
    return db.execute(stmt).scalar_one_or_none()


def add_pay_rate(db: Session, user_id: int, effective_from: date, pay_type: str, rate: Decimal,
                 currency: str = "PHP") -> PayRate:
    if pay_type not in ("daily", "hourly"):
        raise ValueError("Pay type must be daily or hourly.")
    if currency not in CURRENCIES:
        raise ValueError("Currency must be USD or PHP.")
    if rate < 0:
        raise ValueError("Rate cannot be negative.")
    pr = PayRate(user_id=user_id, effective_from=effective_from, pay_type=pay_type, rate=rate, currency=currency,
                 created_at=to_db(now_utc()))
    db.add(pr)
    db.flush()
    return pr


# --- day exceptions -------------------------------------------------------

def exception_for(db: Session, user_id: int, on: date) -> DayException | None:
    stmt = select(DayException).where(DayException.user_id == user_id, DayException.date == on)
    return db.execute(stmt).scalar_one_or_none()


def is_workday(sched: ScheduleVersion, on: date, exc: DayException | None) -> bool:
    if exc is not None:
        if exc.kind in NON_WORKING_EXCEPTIONS:
            return False
        if exc.kind == "working_day":
            return True
    return on.weekday() in sched.workday_set


def active_employees(db: Session) -> list[User]:
    """Approved + active employees (the ones that appear in attendance and payroll)."""
    stmt = (select(User).where(User.role == "employee", User.is_active.is_(True),
                               User.approval_status == APPROVAL_APPROVED).order_by(User.full_name))
    return list(db.execute(stmt).scalars())


def all_employees(db: Session) -> list[User]:
    """All approved employees, active first (deactivated ones still show in past payroll)."""
    stmt = (select(User).where(User.role == "employee", User.approval_status == APPROVAL_APPROVED)
            .order_by(User.is_active.desc(), User.full_name))
    return list(db.execute(stmt).scalars())


def pending_employees(db: Session) -> list[User]:
    stmt = (select(User).where(User.role == "employee", User.approval_status == APPROVAL_PENDING)
            .order_by(User.created_at.asc()))
    return list(db.execute(stmt).scalars())
