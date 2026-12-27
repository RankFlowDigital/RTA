from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services import attendance, payroll
from app.services import schedule as sched_svc
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def test_accrual_is_time_worked_times_hourly_rate(db):
    # Mel's example: three employees logged in for one full hour -> 3.75 + 3.75 + 5.00 = 12.50 USD
    e1 = make_employee(db, username="e1", start=time(5, 0), end=time(14, 0), pay_type="hourly", rate="3.75", currency="USD")
    e2 = make_employee(db, username="e2", start=time(5, 0), end=time(14, 0), pay_type="hourly", rate="3.75", currency="USD")
    e3 = make_employee(db, username="e3", start=time(5, 0), end=time(14, 0), pay_type="daily", rate="40", currency="USD")  # 40/8 = 5.00/h
    p1 = make_employee(db, username="p1", start=time(5, 0), end=time(14, 0), pay_type="daily", rate="1500", currency="PHP")
    for e in (e1, e2, e3, p1):
        attendance.clock_in(db, e, now=mnl(2026, 9, 28, 5, 0))
    now = mnl(2026, 9, 28, 6, 0)
    net = payroll.live_period_net(db, date(2026, 9, 26), date(2026, 10, 9), [e1, e2, e3, p1], now=now)
    assert net["USD"] == Decimal("12.50")
    assert net["PHP"] == Decimal("187.50")          # 60 min x (1500/8/60 = 3.125)


def test_accrual_break_rules_cap_and_schedule_window(db):
    e = make_employee(db, username="u", start=time(5, 0), end=time(14, 0), pay_type="daily", rate="1500")
    d = date(2026, 9, 28)
    rate = sched_svc.rate_for(db, e.id, d)
    attendance.clock_in(db, e, now=mnl(2026, 9, 28, 4, 30))            # early clock-in: minutes before 05:00 not paid
    day = attendance.compute_day(db, e, d, now=mnl(2026, 9, 28, 6, 0))
    assert payroll.accrued_pay_now(day, rate, now=mnl(2026, 9, 28, 6, 0))["payable_minutes"] == 60
    attendance.start_break(db, e, now=mnl(2026, 9, 28, 9, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 28, 10, 10))           # 70 min: 30 paid, 40 unpaid
    day = attendance.compute_day(db, e, d, now=mnl(2026, 9, 28, 11, 0))
    pay = payroll.accrued_pay_now(day, rate, now=mnl(2026, 9, 28, 11, 0))
    assert pay["payable_minutes"] == 360 - 40                          # 05:00-11:00 minus unpaid break
    assert pay["net_pay"] == Decimal("1000.00")                          # 320 x 3.125
    # no overtime: capped at the standard 480 paid minutes even on a 9-hour shift
    day = attendance.compute_day(db, e, d, now=mnl(2026, 9, 28, 13, 59))
    assert payroll.accrued_pay_now(day, rate, now=mnl(2026, 9, 28, 13, 59))["payable_minutes"] == 480
    # once clocked out, the ordinary payroll formula applies
    attendance.clock_out(db, e, now=mnl(2026, 9, 28, 14, 0))
    net = payroll.live_period_net(db, date(2026, 9, 26), date(2026, 10, 9), [e], now=mnl(2026, 9, 28, 15, 0))
    assert net == {"PHP": Decimal("1500.00")}      # 40 unpaid min are inside the 60 built into the 9-hour shift


def test_day_off_work_accrues_nothing(db):
    e = make_employee(db, username="w", pay_type="hourly", rate="10", currency="USD")
    attendance.clock_in(db, e, now=mnl(2026, 9, 27, 10, 0))              # Sunday
    net = payroll.live_period_net(db, date(2026, 9, 26), date(2026, 10, 9), [e], now=mnl(2026, 9, 27, 12, 0))
    assert net == {"USD": Decimal("0.00")}


def test_dashboard_working_list_ordered_by_clock_in(client, db):
    make_admin(db)
    # all-day shift so this real-clock test does not depend on the time of day it runs
    kw = dict(start=time(0, 0), end=time(23, 59), workdays="0,1,2,3,4,5,6")
    a = make_employee(db, username="alice", full_name="Alice Cruz", **kw)
    b = make_employee(db, username="bob", full_name="Bob Reyes", **kw)
    c = make_employee(db, username="cara", full_name="Cara Lim", **kw)
    # clock-ins in the order b, c, a (server clock); c then goes on break
    from app.services.timeutil import now_utc
    from datetime import timedelta
    t0 = now_utc() - timedelta(hours=1)
    attendance.clock_in(db, b, now=t0)
    attendance.clock_in(db, c, now=t0 + timedelta(minutes=5))
    attendance.clock_in(db, a, now=t0 + timedelta(minutes=10))
    attendance.start_break(db, c, now=t0 + timedelta(minutes=20))
    db.commit()
    login(client, "admin", "adminpass123")
    r = client.get("/api/admin/live").json()
    assert [w["employee"] for w in r["working"]] == ["Bob Reyes", "Alice Cruz"]   # Cara is on break
    assert r["on_break"] == 1 and "net_by_currency" in r
    html = client.get("/admin").text
    assert html.index("Bob Reyes") < html.index("Alice Cruz") and '<ol class="who"' in html
