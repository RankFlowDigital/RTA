"""Employee-facing, time-only summary of a date range. Minutes / hours / days — never money.

Everything comes from the same per-day engine the payroll uses (compute_day + paid_breakdown), so the
minutes shown here are exactly the minutes the payroll values; only the rates and amounts are left out.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from ..models import User
from . import payroll
from .attendance import days_in_range
from .timeutil import now_utc


def period_for_employee(db: Session, today: date) -> tuple[date, date, str]:
    """The current biweekly pay period when the payroll Friday is set, else the last 14 days."""
    anchor = payroll.get_anchor(db)
    if anchor:
        s, e = payroll.period_for(anchor, today)
        return s, e, "pay period (Sat–Fri)"
    return today - timedelta(days=13), today, "last 14 days"


def summarize(db: Session, user: User, start: date, end: date, now: datetime | None = None) -> dict:
    now = now or now_utc()
    days = days_in_range(db, user, start, end, now=now)
    t = dict(start=start, end=end, scheduled_workdays=0, days_worked=0, payable_workdays=0, absences=0,
             late_minutes=0, early_minutes=0, over_break_minutes=0, deductible_break_minutes=0,
             deduction_minutes=0, payable_minutes=0, regular_minutes=0, paid_break_minutes=0,
             break_total_minutes=0, unpaid_break_minutes=0, extra_minutes=0, early_clockin_minutes=0,
             open_day=False)
    for d in days:
        if d.is_workday:
            t["scheduled_workdays"] += 1
        if d.session is not None:
            t["days_worked"] += 1
        if d.absent:
            t["absences"] += 1
        pb = payroll.paid_breakdown(d)
        if d.is_workday and d.session is not None and pb["total"] > 0:
            t["payable_workdays"] += 1
        t["payable_minutes"] += pb["total"]
        t["regular_minutes"] += pb["regular"]
        t["paid_break_minutes"] += pb["paid_break"]
        t["late_minutes"] += d.late_minutes
        t["early_minutes"] += d.early_minutes
        t["over_break_minutes"] += d.breaks.over
        t["deductible_break_minutes"] += d.deductible_break_minutes
        t["break_total_minutes"] += d.breaks.total
        t["unpaid_break_minutes"] += d.breaks.unpaid
        t["extra_minutes"] += d.overtime_minutes
        t["early_clockin_minutes"] += d.early_clockin_minutes
        if d.session is not None and d.clock_out is None:
            t["open_day"] = True
    # Deduction minutes = exactly the minutes the payroll deducts (late + early logout + unpaid break beyond allowance)
    t["deduction_minutes"] = t["late_minutes"] + t["early_minutes"] + t["deductible_break_minutes"]
    t["payable_hours"] = round(t["payable_minutes"] / 60, 2)
    return t
