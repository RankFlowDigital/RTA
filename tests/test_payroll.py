import json
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.services import attendance, payroll
from app.services import schedule as sched_svc
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


DAY = date(2026, 9, 21)  # Monday


def _worked(db, e, cin, cout, breaks=()):
    attendance.clock_in(db, e, now=cin)
    for bs, be in breaks:
        attendance.start_break(db, e, now=bs)
        attendance.end_break(db, e, now=be)
    attendance.clock_out(db, e, now=cout)


def test_biweekly_friday_periods():
    anchor = date(2026, 10, 2)  # Friday
    assert payroll.period_for(anchor, date(2026, 10, 2)) == (date(2026, 9, 19), date(2026, 10, 2))
    assert payroll.period_for(anchor, date(2026, 9, 19)) == (date(2026, 9, 19), date(2026, 10, 2))
    assert payroll.period_for(anchor, date(2026, 9, 18)) == (date(2026, 9, 5), date(2026, 9, 18))
    assert payroll.period_for(anchor, date(2026, 10, 3)) == (date(2026, 10, 3), date(2026, 10, 16))
    assert payroll.period_for(anchor, date(2027, 1, 1)) == (date(2026, 12, 26), date(2027, 1, 8))
    for s, e in payroll.periods_around(anchor, date(2026, 9, 27)):
        assert s.weekday() == 5 and e.weekday() == 4 and (e - s).days == 13
    with pytest.raises(ValueError):
        payroll.period_for(date(2026, 10, 1), date(2026, 10, 1))


def test_daily_rate_deductions(db):
    # 9-hour shift 05:00-14:00 = 8 paid hours + 60 min unpaid break built in. Minute rate = 960/8/60 = 2.00
    e = make_employee(db, pay_type="daily", rate="960", start=time(5, 0), end=time(14, 0))
    _worked(db, e, mnl(2026, 9, 21, 5, 10), mnl(2026, 9, 21, 13, 45),
            breaks=[(mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 10, 10))])  # late 10, early 15, break 70
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert day.shift_minutes == 540 and day.unpaid_break_allowance == 60
    assert day.breaks.unpaid == 40 and day.deductible_break_minutes == 0   # 40 unpaid < 60 built in
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, DAY))
    assert pay["base_pay"] == Decimal("960.00")
    assert pay["late_deduction"] == Decimal("20.00")
    assert pay["early_deduction"] == Decimal("30.00")
    assert pay["unpaid_break_deduction"] == Decimal("0.00")
    assert pay["total_deduction"] == Decimal("50.00")
    assert pay["net_pay"] == Decimal("910.00")
    assert pay["payable_minutes"] == 455


def test_full_nine_hour_shift_with_90_min_break_is_full_pay(db):
    e = make_employee(db, pay_type="daily", rate="800", start=time(5, 0), end=time(14, 0))
    _worked(db, e, mnl(2026, 9, 21, 5, 0), mnl(2026, 9, 21, 14, 0),
            breaks=[(mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 10, 30))])  # 90 min: 30 paid + 60 unpaid
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert day.breaks.paid == 30 and day.breaks.unpaid == 60 and day.deductible_break_minutes == 0
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, DAY))
    assert pay["payable_minutes"] == 480                     # 9 h - 60 min unpaid = 8 paid hours
    assert pay["total_deduction"] == Decimal("0.00") and pay["net_pay"] == Decimal("800.00")
    assert pay["deduction_reasons"] == ""


def test_hourly_rate_calculation(db):
    e = make_employee(db, pay_type="hourly", rate="120", start=time(5, 0), end=time(14, 0))  # minute 2.00
    _worked(db, e, mnl(2026, 9, 21, 5, 0), mnl(2026, 9, 21, 14, 0),
            breaks=[(mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 10, 40))])  # 100 min -> 70 unpaid, 10 beyond 60
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, DAY))
    assert pay["payable_minutes"] == 470
    assert pay["base_pay"] == Decimal("960.00")               # 480 paid minutes x 2.00
    assert pay["unpaid_break_deduction"] == Decimal("20.00")   # only the 10 min beyond the built-in 60
    assert pay["net_pay"] == Decimal("940.00")


def test_over_break_not_deducted_twice(db):
    e = make_employee(db, pay_type="daily", rate="960", start=time(5, 0), end=time(14, 0))  # minute rate 2.00
    _worked(db, e, mnl(2026, 9, 21, 5, 0), mnl(2026, 9, 21, 14, 0),
            breaks=[(mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 10, 40))])  # 100 min break
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    assert day.breaks.unpaid == 70 and day.breaks.over == 10
    assert day.deductible_break_minutes == 10                    # 70 unpaid - 60 built into the 9-hour shift
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, DAY))
    # 10 min x 2.00 = 20; the over-break is those same 10 minutes, NOT deducted again on top
    assert pay["unpaid_break_deduction"] == Decimal("20.00")
    assert pay["total_deduction"] == Decimal("20.00")
    assert pay["net_pay"] == Decimal("940.00")


def test_day_off_work_has_no_pay_and_no_deductions(db):
    e = make_employee(db, pay_type="daily", rate="960")
    _worked(db, e, mnl(2026, 9, 19, 10, 0), mnl(2026, 9, 19, 13, 0))  # Saturday
    day = attendance.compute_day(db, e, date(2026, 9, 19), now=mnl(2026, 9, 19, 15))
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, date(2026, 9, 19)))
    assert day.overtime_minutes == 180
    assert pay["net_pay"] == Decimal("0") and pay["total_deduction"] == Decimal("0")


def test_rate_effective_date_keeps_past_payroll(db):
    e = make_employee(db, pay_type="daily", rate="800")
    _worked(db, e, mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 17, 30))
    sched_svc.add_pay_rate(db, e.id, date(2026, 9, 22), "daily", Decimal("1000"))
    _worked(db, e, mnl(2026, 9, 22, 9, 0), mnl(2026, 9, 22, 17, 30))
    d1 = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 23, 9))
    d2 = attendance.compute_day(db, e, date(2026, 9, 22), now=mnl(2026, 9, 23, 9))
    assert payroll.compute_pay(d1, sched_svc.rate_for(db, e.id, DAY))["net_pay"] == Decimal("800.00")
    assert payroll.compute_pay(d2, sched_svc.rate_for(db, e.id, date(2026, 9, 22)))["net_pay"] == Decimal("1000.00")


def test_period_totals_and_finalize_snapshot(db, tmp_root):
    e = make_employee(db, pay_type="daily", rate="960")
    payroll.set_anchor(db, date(2026, 10, 2))
    _worked(db, e, mnl(2026, 9, 21, 9, 10), mnl(2026, 9, 21, 17, 30))  # late 10 -> 940
    _worked(db, e, mnl(2026, 9, 22, 9, 0), mnl(2026, 9, 22, 17, 30))   # 960
    now = mnl(2026, 10, 3, 9)
    lines, totals = payroll.compute_period(db, date(2026, 9, 19), date(2026, 10, 2), now=now)
    assert len(lines) == 14
    t = totals[str(e.id)]
    assert t["days_worked"] == 2 and t["late_minutes"] == 10 and t["net_pay"] == "1900.00"
    rep = payroll.finalize_period(db, date(2026, 9, 19), date(2026, 10, 2), by="tester", now=now)
    assert rep.finalized and rep.xlsx_path.endswith(".xlsx") and rep.csv_path.endswith(".csv")
    from pathlib import Path
    assert Path(rep.xlsx_path).exists() and Path(rep.csv_path).exists()
    # A later rate change and a later anchor change must not alter the finalized snapshot
    sched_svc.add_pay_rate(db, e.id, date(2026, 9, 1), "daily", Decimal("5000"))
    payroll.set_anchor(db, date(2026, 10, 9))
    rep2 = payroll.finalize_period(db, date(2026, 9, 19), date(2026, 10, 2), by="tester", now=now)
    assert json.loads(rep2.totals_json)[str(e.id)]["net_pay"] == "1900.00"


def test_custom_range_payroll_export_over_http(client, db, tmp_root):
    from tests.conftest import login, make_admin
    make_admin(db)
    e = make_employee(db, pay_type="daily", rate="800")
    payroll.set_anchor(db, date(2026, 10, 9))
    _worked(db, e, mnl(2026, 9, 28, 9, 14), mnl(2026, 9, 28, 17, 30))
    db.commit()
    token = login(client, "admin", "adminpass123")
    # any range, even the still-open current cycle, downloads as Excel
    r = client.post("/admin/exports/payroll", data={"csrf_token": token, "start": "2026-09-26", "end": "2026-10-09",
                                                    "employee_id": "0", "download": "xlsx"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "payroll_range_2026-09-26_to_2026-10-09" in r.headers["content-disposition"]
    # the file is kept in exports/payroll and contains the day's deduction
    from openpyxl import load_workbook
    saved = sorted((tmp_root / "exports" / "payroll").glob("payroll_range_2026-09-26_to_2026-10-09*.xlsx"))
    assert saved
    ws = load_workbook(saved[-1])["Daily detail"]
    rows = list(ws.iter_rows(values_only=True))
    header = rows[2]
    late_col = header.index("Late deduction")
    day = next(r for r in rows[3:] if r[1] == "2026-09-28")
    assert day[late_col] == 23.33
    # single-employee CSV variant
    r = client.post("/admin/exports/payroll", data={"csrf_token": token, "start": "2026-09-26", "end": "2026-10-09",
                                                    "employee_id": str(e.id), "download": "csv"})
    assert r.status_code == 200 and "_alice_" in r.headers["content-disposition"]
    assert "Late 14 min" in r.text


def test_late_with_normal_break_deducts_only_late_minutes(db):
    # Mel's example: PHP 800/day, 14 min late, normal 90-min break on a 9-hour shift -> only 23.33 deducted
    e = make_employee(db, pay_type="daily", rate="800", start=time(5, 0), end=time(14, 0))
    _worked(db, e, mnl(2026, 9, 21, 5, 14), mnl(2026, 9, 21, 14, 0),
            breaks=[(mnl(2026, 9, 21, 9, 0), mnl(2026, 9, 21, 10, 30))])
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 18))
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, DAY))
    assert pay["late_deduction"] == Decimal("23.33") and pay["unpaid_break_deduction"] == Decimal("0.00")
    assert pay["net_pay"] == Decimal("776.67")


def test_running_pay_matches_final_pay_at_end_of_shift(db):
    # A shorter break never earns back late minutes: running pay is capped by what the day can still pay.
    e = make_employee(db, pay_type="daily", rate="960", start=time(5, 0), end=time(14, 0))  # minute 2.00
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 5, 30))                                # 30 min late
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 10, 0))                               # 60 min break
    rate = sched_svc.rate_for(db, e.id, DAY)
    day = attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 13, 59))
    live = payroll.accrued_pay_now(day, rate, now=mnl(2026, 9, 21, 13, 59))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 14, 0))
    final = payroll.compute_pay(attendance.compute_day(db, e, DAY, now=mnl(2026, 9, 21, 15)), rate)
    assert live["payable_minutes"] == 450 == final["payable_minutes"]
    assert live["net_pay"] == Decimal("900.00") == final["net_pay"]
