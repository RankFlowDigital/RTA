import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import PayRate, ScheduleVersion, User
from app.services import attendance, invites, payroll
from app.services import schedule as sched_svc
from app.services.attendance import ActionError
from tests.conftest import login, make_admin, make_employee

UTC = timezone.utc
MNL = ZoneInfo("Asia/Manila")
T0 = datetime(2026, 9, 27, 8, 0, tzinfo=UTC)


# ------------------------------------------------------------------ invites

def test_invite_is_single_use(db):
    admin = make_admin(db)
    inv = invites.create_invite(db, admin, "Maria", now=T0)
    assert invites.invite_status(inv, T0) == "valid"
    u = invites.accept_invite(db, inv, "Maria Santos", "maria", "password123", now=T0 + timedelta(hours=1))
    assert u.approval_status == "pending" and inv.used_by_id == u.id
    assert invites.invite_status(inv, T0 + timedelta(hours=1)) == "used"
    with pytest.raises(ActionError, match="already been used"):
        invites.accept_invite(db, inv, "Other", "other", "password123", now=T0 + timedelta(hours=2))


def test_invite_expires_after_24_hours(db):
    admin = make_admin(db)
    inv = invites.create_invite(db, admin, now=T0)
    assert invites.invite_status(inv, T0 + timedelta(hours=23, minutes=59)) == "valid"
    assert invites.invite_status(inv, T0 + timedelta(hours=24)) == "expired"
    with pytest.raises(ActionError, match="expired"):
        invites.accept_invite(db, inv, "Late Person", "late", "password123", now=T0 + timedelta(hours=25))


def test_invite_tokens_are_unique_and_revocable(db):
    admin = make_admin(db)
    a, b = invites.create_invite(db, admin, now=T0), invites.create_invite(db, admin, now=T0)
    assert a.token != b.token and len(a.token) >= 32
    invites.revoke(db, a)
    assert invites.invite_status(a, T0) == "revoked"
    with pytest.raises(ActionError, match="cancelled"):
        invites.accept_invite(db, a, "X Y", "xy", "password123", now=T0)


def test_invite_validation(db):
    admin = make_admin(db)
    make_employee(db, username="alice")
    inv = invites.create_invite(db, admin, now=T0)
    with pytest.raises(ActionError, match="already taken"):
        invites.accept_invite(db, inv, "Alice Two", "alice", "password123", now=T0)
    with pytest.raises(ActionError, match="at least 8"):
        invites.accept_invite(db, inv, "Bob B", "bobby", "short", now=T0)
    assert invites.invite_status(inv, T0) == "valid"  # failed attempts do not burn the link


# ------------------------------------------------------------------ pending approval gating

def test_pending_employee_cannot_clock_in(db):
    admin = make_admin(db)
    inv = invites.create_invite(db, admin, now=T0)
    u = invites.accept_invite(db, inv, "Pending Person", "pend", "password123", now=T0)
    for fn in (attendance.clock_in, attendance.clock_out, attendance.start_break, attendance.end_break):
        with pytest.raises(ActionError, match="waiting for admin approval"):
            fn(db, u, now=T0)
    assert u not in sched_svc.active_employees(db) and u in sched_svc.pending_employees(db)


def test_join_flow_and_approval_over_http(client, db):
    make_admin(db)
    db.commit()
    # admin creates an invite
    token = login(client, "admin", "adminpass123")
    r = client.post("/admin/invites/create", data={"csrf_token": token, "note": "Maria"}, follow_redirects=True)
    link = re.search(r'/join/([A-Za-z0-9_\-]+)', r.text).group(1)
    client.post("/logout", data={"csrf_token": token})

    # employee opens the link and signs up
    r = client.get(f"/join/{link}")
    assert r.status_code == 200 and "Submit for approval" in r.text
    csrf = re.search(r'name="csrf_token" value="([0-9a-f]+)"', r.text).group(1)
    r = client.post(f"/join/{link}", data={"csrf_token": csrf, "full_name": "Maria Santos", "username": "maria",
                                           "password": "password123", "password2": "password123"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/pending"
    assert client.get(f"/join/{link}").status_code == 410       # link burned
    assert client.get("/me", follow_redirects=False).headers["location"] == "/pending"
    assert client.get("/api/me/status").status_code == 403
    r = client.get("/pending")
    csrf = re.search(r'name="csrf_token" value="([0-9a-f]+)"', r.text).group(1)
    assert client.post("/me/action/clock_in", data={"csrf_token": csrf}, follow_redirects=False).status_code == 303
    assert db.execute(select(User).where(User.username == "maria")).scalar_one().approval_status == "pending"
    client.post("/logout", data={"csrf_token": csrf})

    # admin approves with schedule + pay
    token = login(client, "admin", "adminpass123")
    maria = db.execute(select(User).where(User.username == "maria")).scalar_one()
    r = client.get(f"/admin/employees/{maria.id}/settings")
    assert "Approve this account" in r.text
    r = client.post(f"/admin/employees/{maria.id}/approve", data={
        "csrf_token": token, "timezone": "America/Los_Angeles", "start_time": "08:00", "end_time": "16:30",
        "grace_minutes": "5", "workdays": ["0", "1", "2", "3"], "pay_type": "daily", "currency": "USD",
        "rate": "120", "effective_from": "2026-09-28"}, follow_redirects=True)
    assert "approved" in r.text
    db.expire_all()
    maria = db.get(User, maria.id)
    assert maria.approval_status == "approved" and maria.is_active
    sv = db.execute(select(ScheduleVersion).where(ScheduleVersion.user_id == maria.id)).scalar_one()
    assert sv.timezone == "America/Los_Angeles" and sv.workdays == "0,1,2,3" and sv.grace_minutes == 5
    pr = db.execute(select(PayRate).where(PayRate.user_id == maria.id)).scalar_one()
    assert pr.currency == "USD" and Decimal(pr.rate) == Decimal("120") and pr.effective_from == date(2026, 9, 28)
    client.post("/logout", data={"csrf_token": token})

    # employee can now use the dashboard, but never sees the rate
    login(client, "maria", "password123")
    r = client.get("/me")
    assert r.status_code == 200 and "Break dashboard" in r.text and "120" not in r.text and "USD" not in r.text


def test_reject_blocks_login(client, db):
    admin = make_admin(db)
    inv = invites.create_invite(db, admin, now=T0)
    u = invites.accept_invite(db, inv, "Nope Person", "nope", "password123", now=T0)
    db.commit()
    token = login(client, "admin", "adminpass123")
    client.post(f"/admin/employees/{u.id}/reject", data={"csrf_token": token, "reason": "duplicate"})
    client.post("/logout", data={"csrf_token": token})
    r = client.get("/login")
    csrf = re.search(r'name="csrf_token" value="([0-9a-f]+)"', r.text).group(1)
    r = client.post("/login", data={"csrf_token": csrf, "username": "nope", "password": "password123"})
    assert r.status_code == 403


# ------------------------------------------------------------------ daily-rate formula, currency, reasons

def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def test_daily_rate_800_late_14_minutes_example(db):
    e = make_employee(db, pay_type="daily", rate="800", currency="PHP")
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 14))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    day = attendance.compute_day(db, e, date(2026, 9, 21), now=mnl(2026, 9, 21, 18))
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, date(2026, 9, 21)))
    assert pay["hourly_rate"] == "100.00"
    assert pay["minute_rate"] == "1.6667"
    assert pay["late_deduction"] == Decimal("23.33")
    assert pay["net_pay"] == Decimal("776.67")
    assert pay["currency"] == "PHP"
    assert pay["deduction_reasons"] == "Late 14 min (in 09:14, shift starts 09:00)"


def test_deduction_reasons_and_over_break_once(db):
    e = make_employee(db, pay_type="daily", rate="800", currency="USD")
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, e, now=mnl(2026, 9, 21, 12, 0))
    attendance.end_break(db, e, now=mnl(2026, 9, 21, 13, 40))     # 100 min
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 10))    # 20 early
    day = attendance.compute_day(db, e, date(2026, 9, 21), now=mnl(2026, 9, 21, 18))
    pay = payroll.compute_pay(day, sched_svc.rate_for(db, e.id, date(2026, 9, 21)))
    minute = Decimal("800") / 8 / 60
    # 09:00-17:30 is an 8.5-hour shift: 30 unpaid minutes are built in, so 70 unpaid -> 40 deducted (not 70, not 70+10)
    assert day.unpaid_break_allowance == 30 and day.deductible_break_minutes == 40
    assert pay["unpaid_break_deduction"] == (40 * minute).quantize(Decimal("0.01"))   # 66.67
    assert pay["early_deduction"] == (20 * minute).quantize(Decimal("0.01"))
    assert pay["total_deduction"] == Decimal("100.00")
    reasons = pay["deduction_reasons"]
    assert "Early logout 20 min" in reasons
    assert "Unpaid break 40 min beyond the 30 min already excluded" in reasons
    assert "100 total - 30 paid = 70 unpaid" in reasons
    assert "includes 10 min over-break" in reasons and "not deducted twice" in reasons
    assert pay["currency"] == "USD"


def test_period_totals_carry_currency(db):
    e = make_employee(db, pay_type="hourly", rate="12.5", currency="USD")
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    attendance.clock_out(db, e, now=mnl(2026, 9, 21, 17, 30))
    lines, totals = payroll.compute_period(db, date(2026, 9, 19), date(2026, 10, 2), now=mnl(2026, 10, 3, 9))
    t = totals[str(e.id)]
    assert t["currency"] == "USD" and t["net_pay"] == "100.00"   # 480 min x 12.5/60
    line = next(l for l in lines if l["date"] == "2026-09-21")
    assert line["currency"] == "USD" and line["minute_rate"] == "0.2083" and line["deduction_reasons"] == ""


def test_currency_must_be_usd_or_php(db):
    e = make_employee(db)
    with pytest.raises(ValueError):
        sched_svc.add_pay_rate(db, e.id, date(2026, 9, 1), "daily", Decimal("100"), "EUR")
