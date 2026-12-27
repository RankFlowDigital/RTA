"""Paid time counts only inside the scheduled shift.

* Clocking in early does not create paid time before the shift starts.
* Clocking in on time starts paid time at the scheduled shift start.
* Clocking in late starts paid time at the actual clock-in time and creates late minutes.
"""
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services import attendance, payroll
from app.services import schedule as sched_svc
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")
DAY = date(2026, 9, 28)  # Monday


def mnl(hh, mm=0, d=28):
    return datetime(2026, 9, d, hh, mm, tzinfo=MNL)


def early_shift(db, **kw):
    # 05:00-13:30 shift, ₱800/day → hourly 100, minute 1.6667
    return make_employee(db, start=time(5, 0), end=time(13, 30), **kw)


def test_early_clockin_is_recorded_but_not_paid_before_shift_start(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(4, 30))
    rate = sched_svc.rate_for(db, e.id, DAY)

    r = attendance.compute_day(db, e, DAY, now=mnl(4, 59))
    assert r.early_clockin_minutes == 30
    assert r.late_minutes == 0
    assert r.paid_work_minutes == 0
    assert r.overtime_minutes == 0
    assert r.span_minutes == 29           # raw clocked span is still recorded
    assert payroll.accrued_pay_now(r, rate, now=mnl(4, 59))["payable_minutes"] == 0

    # Paid time starts at 05:00 sharp
    r = attendance.compute_day(db, e, DAY, now=mnl(6, 0))
    assert r.paid_work_minutes == 60
    assert r.paid_work_seconds == 3600
    assert r.display_work_minutes == 60
    pay = payroll.accrued_pay_now(r, rate, now=mnl(6, 0))
    assert pay["payable_minutes"] == 60
    assert pay["net_pay"] == Decimal("100.00")


def test_on_time_clockin_paid_from_shift_start(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(5, 0))
    r = attendance.compute_day(db, e, DAY, now=mnl(7, 0))
    assert r.early_clockin_minutes == 0 and r.late_minutes == 0
    assert r.paid_work_minutes == 120


def test_late_clockin_paid_from_actual_clockin_and_late_minutes_kept(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(5, 14))
    attendance.clock_out(db, e, now=mnl(13, 30))
    r = attendance.compute_day(db, e, DAY, now=mnl(14, 0))
    assert r.late_minutes == 14
    assert r.early_clockin_minutes == 0
    assert r.paid_work_minutes == 8 * 60 + 30 - 14  # 13:30 - 05:14 = 496 min
    # Existing late deduction is unchanged: 14 x (800/8/60) = 23.33
    pay = payroll.compute_pay(r, sched_svc.rate_for(db, e.id, DAY))
    assert pay["late_deduction"] == Decimal("23.33")
    assert pay["net_pay"] == Decimal("776.67")


def test_full_day_with_early_in_and_overtime_pays_same_as_before(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(4, 30))
    attendance.start_break(db, e, now=mnl(9, 0))
    attendance.end_break(db, e, now=mnl(9, 30))
    attendance.clock_out(db, e, now=mnl(14, 15))  # 45 min after shift end
    r = attendance.compute_day(db, e, DAY, now=mnl(15, 0))
    assert r.early_clockin_minutes == 30
    assert r.overtime_minutes == 45                 # after-shift time is overtime only
    assert r.shift_window_minutes == 510            # 05:00-13:30
    assert r.shift_break_minutes == 30
    assert r.paid_work_minutes == 480
    assert r.net_work_minutes == 555                # raw span - breaks, unchanged
    pay = payroll.compute_pay(r, sched_svc.rate_for(db, e.id, DAY))
    assert pay["total_deduction"] == Decimal("0.00")
    assert pay["net_pay"] == Decimal("800.00")


def test_break_straddling_shift_start_counts_only_inside_window(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(4, 30))
    attendance.start_break(db, e, now=mnl(4, 50))
    attendance.end_break(db, e, now=mnl(5, 10))
    r = attendance.compute_day(db, e, DAY, now=mnl(6, 0))
    assert r.breaks.total == 20         # break rules unchanged (whole break counts toward allowance)
    assert r.shift_break_minutes == 10  # only the part after 05:00 reduces paid work
    assert r.paid_work_minutes == 50


def test_day_off_work_is_unaffected(db):
    e = early_shift(db)
    sat = date(2026, 9, 26)
    attendance.clock_in(db, e, now=mnl(6, 0, d=26))
    attendance.clock_out(db, e, now=mnl(8, 0, d=26))
    r = attendance.compute_day(db, e, sat, now=mnl(9, 0, d=26))
    assert r.status == "extra" and r.overtime_minutes == 120
    assert r.paid_work_minutes == 0 and r.display_work_minutes == 120
    assert payroll.compute_pay(r, sched_svc.rate_for(db, e.id, sat))["net_pay"] == Decimal("0.00")


def test_payroll_line_carries_early_clockin(db):
    e = early_shift(db)
    attendance.clock_in(db, e, now=mnl(4, 45))
    attendance.clock_out(db, e, now=mnl(13, 30))
    lines, totals = payroll.compute_period(db, DAY, DAY, now=mnl(14, 0))
    line = [l for l in lines if l["employee_id"] == e.id][0]
    assert line["early_clockin_minutes"] == 15
    assert line["net_work_minutes"] == 510
    assert line["work_minutes"] == 525
    assert line["net_pay"] == "800.00"
