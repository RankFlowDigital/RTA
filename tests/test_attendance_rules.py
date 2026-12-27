from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services import attendance
from app.services.attendance import ActionError
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")
LA = ZoneInfo("America/Los_Angeles")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


# Monday 2026-09-21 is a workday
DAY = date(2026, 9, 21)


def test_late_arrival_minutes(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 12))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert r.late_minutes == 12
    assert r.early_minutes == 0


def test_on_time_is_not_late(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 8, 55))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 10))
    assert r.late_minutes == 0 and r.status == "working"


def test_grace_period_configurable(db):
    e = make_employee(db, grace=10)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 8))
    assert attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 10)).late_minutes == 0
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    e2 = make_employee(db, username="bob", grace=10)
    attendance.clock_in(db, e2, now=mnl(2026, 9, 21, 9, 15))
    assert attendance.compute_day(db, e2, DAY, now=mnl(2026, 9, 21, 10)).late_minutes == 15


def test_early_logout_minutes(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 16, 45))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert r.early_minutes == 45
    assert r.overtime_minutes == 0
    assert r.status == "worked"


def test_overtime_after_shift_end_recorded_not_paid(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 18, 20))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 19))
    assert r.overtime_minutes == 50 and r.early_minutes == 0


def test_weekend_work_is_extra_only(db):
    e = make_employee(db)
    sat = date(2026, 9, 19)
    attendance.clock_in(db, e, now=mnl(2026, 9, 19, 11, 0))
    attendance.clock_out(db, e, now=mnl(2026, 9, 19, 14, 0))
    r = attendance.compute_day(db, e, sat, now=mnl(2026, 9, 19, 15))
    assert r.is_workday is False
    assert r.status == "extra"
    assert r.late_minutes == 0 and r.early_minutes == 0
    assert r.overtime_minutes == 180


def test_day_off_without_work_is_off_not_absent(db):
    e = make_employee(db)
    r = attendance.compute_day(db, e, date(2026, 9, 20), now=mnl(2026, 9, 20, 23))  # Sunday
    assert r.status == "off" and not r.absent


def test_paid_unpaid_break_split_in_day(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 13, 10))  # 70 min
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert (r.breaks.total, r.breaks.paid, r.breaks.unpaid, r.breaks.over) == (70, 30, 40, 0)
    assert r.span_minutes == 510 and r.net_work_minutes == 440


def test_multiple_breaks_accumulate_and_block_at_limit(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 10, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 10, 30))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 13, 0))  # total 90
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 13, 5))
    assert r.breaks.remaining == 0 and r.can_start_break is False
    with pytest.raises(ActionError, match="allowance"):
        attendance.start_break(db, e, now=mnl(2026, 9, 21, 13, 5))


def test_over_break_flagged(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 13, 40))  # 100 min
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 14))
    assert (r.breaks.unpaid, r.breaks.over) == (70, 10)


def test_final_hour_break_restriction(db):
    e = make_employee(db)  # shift ends 17:30, cutoff 16:30
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    assert attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 16, 29)).can_start_break is True
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 16, 30))
    assert r.can_start_break is False and "final 60" in r.break_block_reason
    with pytest.raises(ActionError, match="final 60"):
        attendance.start_break(db, e, now=mnl(2026, 9, 21, 16, 45))


def test_break_started_before_cutoff_can_end_normally(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 16, 20))
    b = attendance.end_break(db, e, now=mnl(2026, 9, 21, 16, 50))
    assert b.end_utc is not None


def test_invalid_action_sequences(db):
    e = make_employee(db)
    with pytest.raises(ActionError):
        attendance.clock_out(db, e, now=mnl(2026, 9, 21, 9, 0))      # not clocked in
    with pytest.raises(ActionError):
        attendance.start_break(db, e, now=mnl(2026, 9, 21, 9, 0))    # not clocked in
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    with pytest.raises(ActionError):
        attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 5))       # duplicate clock-in
    with pytest.raises(ActionError):
        attendance.end_break(db, e, now=mnl(2026, 9, 21, 9, 5))      # not on break
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 0))
    with pytest.raises(ActionError):
        attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 5))   # overlapping break
    with pytest.raises(ActionError):
        attendance.clock_out(db, e, now=mnl(2026, 9, 21, 12, 5))     # clock out while on break
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 12, 30))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    with pytest.raises(ActionError):
        attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 35))    # duplicate clock-out
    with pytest.raises(ActionError):
        attendance.clock_in(db, e, now=mnl(2026, 9, 21, 18, 0))      # second clock-in same day


def test_manila_timezone_work_date_and_lateness(db):
    e = make_employee(db, tz="Asia/Manila")
    # 01:05 UTC on 2026-09-21 == 09:05 Manila (same date)
    attendance.clock_in(db, e, now=datetime(2026, 9, 21, 1, 5, tzinfo=ZoneInfo("UTC")))
    r = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 10))
    assert r.session.work_date == DAY and r.late_minutes == 5
    # 23:30 UTC Sept 20 == 07:30 Manila Sept 21 -> belongs to Sept 21 in Manila
    e2 = make_employee(db, username="carl")
    s = attendance.clock_in(db, e2, now=datetime(2026, 9, 20, 23, 30, tzinfo=ZoneInfo("UTC")))
    assert s.work_date == DAY


def test_pacific_timezone_with_dst_change(db):
    e = make_employee(db, tz="America/Los_Angeles")
    # Friday 2026-03-06 (PST, UTC-8): 09:10 local == 17:10 UTC
    attendance.clock_in(db, e, now=datetime(2026, 3, 6, 17, 10, tzinfo=ZoneInfo("UTC")))
    attendance.clock_out(db, e, now=datetime(2026, 3, 7, 1, 30, tzinfo=ZoneInfo("UTC")))  # 17:30 PST
    r = attendance.compute_day(db, e, date(2026, 3, 6), now=datetime(2026, 3, 7, 3, tzinfo=ZoneInfo("UTC")))
    assert r.late_minutes == 10 and r.early_minutes == 0
    # Monday 2026-03-09 is after DST start (PDT, UTC-7): 09:10 local == 16:10 UTC
    attendance.clock_in(db, e, now=datetime(2026, 3, 9, 16, 10, tzinfo=ZoneInfo("UTC")))
    attendance.clock_out(db, e, now=datetime(2026, 3, 10, 0, 0, tzinfo=ZoneInfo("UTC")))  # 17:00 PDT
    r2 = attendance.compute_day(db, e, date(2026, 3, 9), now=datetime(2026, 3, 10, 3, tzinfo=ZoneInfo("UTC")))
    assert r2.session.work_date == date(2026, 3, 9)
    assert r2.late_minutes == 10 and r2.early_minutes == 30


def test_schedule_change_does_not_affect_past_days(db):
    from app.services import schedule as sched_svc
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 30))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    # later: start moves to 10:00 effective next day
    sched_svc.add_schedule_version(db, e.id, date(2026, 9, 22), timezone="Asia/Manila", start_time=time(10, 0),
                                   end_time=time(18, 30), workdays="0,1,2,3,4")
    assert attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 23, 9)).late_minutes == 30
    attendance.clock_in(db, e, now=mnl(2026, 9, 22, 9, 30))
    assert attendance.compute_day(db, e, date(2026, 9, 22), now=mnl(2026, 9, 22, 11)).late_minutes == 0
