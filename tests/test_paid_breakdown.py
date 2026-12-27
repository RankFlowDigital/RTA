"""Paid-hours breakdown: regular paid work + paid break = total paid (30-min paid break inside the 8 h, not on top)."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from app.services import attendance, payroll
from app.services import schedule as sched_svc
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")
DAY = date(2026, 9, 28)


def mnl(hh, mm=0):
    return datetime(2026, 9, 28, hh, mm, tzinfo=MNL)


def nine_hour(db, **kw):
    return make_employee(db, start=time(5, 0), end=time(14, 0), **kw)


def test_full_shift_is_7h30_plus_30_equals_8h(db):
    e = nine_hour(db)
    attendance.clock_in(db, e, now=mnl(5, 0))
    attendance.start_break(db, e, now=mnl(9, 0))
    attendance.end_break(db, e, now=mnl(10, 30))   # 90 min: 30 paid + 60 unpaid (built into the 9-h shift)
    attendance.clock_out(db, e, now=mnl(14, 0))
    p = payroll.paid_breakdown(attendance.compute_day(db, e, DAY, now=mnl(15)))
    assert (p["regular"], p["paid_break"], p["total"]) == (450, 30, 480)


def test_breakdown_matches_payroll_payable_minutes(db):
    e = nine_hour(db, rate="800")
    attendance.clock_in(db, e, now=mnl(5, 14))     # 14 late
    attendance.start_break(db, e, now=mnl(9, 0))
    attendance.end_break(db, e, now=mnl(10, 40))   # 100 min -> 10 beyond allowance
    attendance.clock_out(db, e, now=mnl(13, 45))   # 15 early
    d = attendance.compute_day(db, e, DAY, now=mnl(15))
    p = payroll.paid_breakdown(d)
    pay = payroll.compute_pay(d, sched_svc.rate_for(db, e.id, DAY))
    assert p["total"] == 480 - 14 - 15 - 10 == pay["payable_minutes"]
    assert p["paid_break"] == 30 and p["regular"] == p["total"] - 30


def test_live_breakdown_accrues_inside_shift_and_paid_break_inside_total(db):
    e = nine_hour(db)
    attendance.clock_in(db, e, now=mnl(4, 30))     # early clock-in: nothing before 05:00
    p = payroll.paid_breakdown(attendance.compute_day(db, e, DAY, now=mnl(4, 59)))
    assert (p["regular"], p["paid_break"], p["total"]) == (0, 0, 0)
    attendance.start_break(db, e, now=mnl(7, 0))
    p = payroll.paid_breakdown(attendance.compute_day(db, e, DAY, now=mnl(7, 20)))   # 20 min into break
    assert (p["regular"], p["paid_break"], p["total"]) == (120, 20, 140)
    attendance.end_break(db, e, now=mnl(8, 30))    # 90-min break
    p = payroll.paid_breakdown(attendance.compute_day(db, e, DAY, now=mnl(13, 59)))
    assert (p["regular"], p["paid_break"], p["total"]) == (449, 30, 479)
    p = payroll.paid_breakdown(attendance.compute_day(db, e, DAY, now=mnl(14, 30)))  # after shift end, still open
    assert (p["regular"], p["paid_break"], p["total"]) == (450, 30, 480)               # no overtime pay


def test_day_off_has_no_paid_time(db):
    e = nine_hour(db)
    sat = date(2026, 9, 26)
    attendance.clock_in(db, e, now=datetime(2026, 9, 26, 6, 0, tzinfo=MNL))
    attendance.clock_out(db, e, now=datetime(2026, 9, 26, 8, 0, tzinfo=MNL))
    p = payroll.paid_breakdown(attendance.compute_day(db, e, sat, now=datetime(2026, 9, 26, 9, tzinfo=MNL)))
    assert p["total"] == 0 and p["regular"] == 0 and p["paid_break"] == 0
