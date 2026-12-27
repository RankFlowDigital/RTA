"""Employee-facing pages show time-based records only — never money."""
import json
import re
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from app.services import attendance, payroll, time_summary
from app.services import schedule as sched_svc
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
MONEY = re.compile(r"(₱|\$\s?\d|PHP\s?\d|USD\s?\d|net pay|minute rate|hourly rate|daily rate|deduction amount)", re.I)


def test_period_summary_is_time_based_and_matches_payroll_minutes(db):
    make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    e = make_employee(db, start=time(5, 0), end=time(14, 0), rate="1500", currency="PHP")
    d = date(2026, 10, 5)
    attendance.clock_in(db, e, now=datetime(2026, 10, 5, 5, 14, tzinfo=MNL))       # 14 late
    attendance.start_break(db, e, now=datetime(2026, 10, 5, 9, 0, tzinfo=MNL))
    attendance.end_break(db, e, now=datetime(2026, 10, 5, 10, 40, tzinfo=MNL))     # 100 min: 10 over / 10 deductible
    attendance.clock_out(db, e, now=datetime(2026, 10, 5, 13, 45, tzinfo=MNL))     # 15 early
    db.commit()
    s = time_summary.summarize(db, e, date(2026, 9, 26), date(2026, 10, 9), now=datetime(2026, 10, 5, 15, tzinfo=MNL))
    assert (s["late_minutes"], s["early_minutes"], s["over_break_minutes"], s["deductible_break_minutes"]) == (14, 15, 10, 10)
    assert s["deduction_minutes"] == 39 and s["payable_minutes"] == 480 - 39 and s["payable_hours"] == 7.35
    assert s["payable_workdays"] == 1 and s["days_worked"] == 1
    # same minutes the payroll engine deducts
    _, totals = payroll.compute_period(db, date(2026, 9, 26), date(2026, 10, 9), now=datetime(2026, 10, 5, 15, tzinfo=MNL))
    t = totals[str(e.id)]
    assert t["late_minutes"] + t["early_minutes"] + t["break_deductible"] == s["deduction_minutes"]
    assert all(k not in s for k in ("net_pay", "rate", "currency", "amount"))


def test_employee_pages_never_show_money(client, db):
    make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    e = make_employee(db, start=time(0, 0), end=time(23, 59), workdays="0,1,2,3,4,5,6", rate="1500", currency="PHP")
    from app.services.timeutil import now_utc
    from datetime import timedelta
    attendance.clock_in(db, e, now=now_utc() - timedelta(minutes=30))
    db.commit()
    login(client, "alice", "password123")
    for url in ("/me", "/me/history", "/me/corrections"):
        r = client.get(url)
        assert r.status_code == 200, url
        body = re.sub(r"<script.*?</script>", "", r.text, flags=re.S)
        assert not MONEY.search(body), (url, MONEY.search(body).group(0))
    j = json.dumps(client.get("/api/me/status").json()).lower()
    for k in ("rate", "net_pay", "currency", "usd", "php", "wise", "amount", "deduction"):
        assert k not in j, k
    assert "Payable work" in client.get("/me").text and "Deduction minutes" in client.get("/me").text
