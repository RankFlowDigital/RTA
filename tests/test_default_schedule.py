import re
from datetime import date, datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.auth import hash_password
from app.models import ROLE_EMPLOYEE, ScheduleVersion, User
from app.services import absences, attendance
from app.services import schedule as sched_svc
from app.services.timeutil import to_db
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def make_default_only_employee(db, username="dora", full_name="Dora Default"):
    """Approved employee with a pay rate but NO individual schedule versions."""
    u = User(username=username, full_name=full_name, role=ROLE_EMPLOYEE, password_hash=hash_password("password123"),
             is_active=True, created_at=to_db(datetime(2026, 1, 1, tzinfo=timezone.utc)))
    db.add(u)
    db.flush()
    sched_svc.add_pay_rate(db, u.id, date(2026, 1, 1), "daily", Decimal("800"))
    db.commit()
    return u


def test_built_in_default_applies_when_no_individual_schedule(db):
    e = make_default_only_employee(db)
    sv = sched_svc.schedule_for(db, e.id, date(2026, 9, 21))
    assert sv.is_global_default and sv.start_time == time(9, 0) and sv.workday_set == {0, 1, 2, 3, 4}
    assert db.execute(select(ScheduleVersion).where(ScheduleVersion.user_id == e.id)).first() is None  # never persisted
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 7))
    r = attendance.compute_day(db, e, date(2026, 9, 21), now=mnl(2026, 9, 21, 10))
    assert r.is_workday and r.late_minutes == 7
    assert e in sched_svc.employees_on_default(db)


def test_editing_default_propagates_only_to_employees_without_own_schedule(db):
    on_default = make_default_only_employee(db)
    own = make_employee(db, username="alice", start=time(9, 0), end=time(17, 30))
    sched_svc.set_default_schedule(db, timezone="America/Los_Angeles", start_time=time(8, 0), end_time=time(16, 30),
                                   workdays="1,2,3,4,5", grace_minutes=10, standard_paid_minutes=480,
                                   break_allowance_minutes=60, paid_break_minutes=15)
    db.commit()
    d = sched_svc.schedule_for(db, on_default.id, date(2026, 9, 21))     # Monday
    assert d.is_global_default and d.timezone == "America/Los_Angeles" and d.start_time == time(8, 0)
    assert sched_svc.is_workday(d, date(2026, 9, 21), None) is False       # Monday is now a day off
    assert sched_svc.is_workday(d, date(2026, 9, 26), None) is True        # Saturday is a workday
    assert d.grace_minutes == 10 and d.break_allowance_minutes == 60 and d.paid_break_minutes == 15
    o = sched_svc.schedule_for(db, own.id, date(2026, 9, 21))
    assert not o.is_global_default and o.timezone == "Asia/Manila" and o.start_time == time(9, 0)
    assert sched_svc.employees_on_default(db) == [on_default]
    assert sched_svc.get_setting(db, "default_grace_minutes") == "10"   # legacy key kept in sync


def test_individual_schedule_always_wins_and_no_default_before_its_start(db):
    e = make_default_only_employee(db)
    sched_svc.add_schedule_version(db, e.id, date(2026, 10, 1), timezone="Asia/Manila", start_time=time(10, 0),
                                   end_time=time(18, 30), workdays="0,1,2,3,4")
    db.commit()
    assert sched_svc.schedule_for(db, e.id, date(2026, 10, 5)).start_time == time(10, 0)
    # Once an individual schedule exists, the default is never used for that employee — not even before it starts.
    assert sched_svc.schedule_for(db, e.id, date(2026, 9, 21)) is None
    assert e not in sched_svc.employees_on_default(db)


def test_absences_use_default_schedule(db):
    e = make_default_only_employee(db)
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 17, 0), lookback_days=0) == 0   # shift not over
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 17, 31), lookback_days=0) == 1  # default 17:30 end
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 20, 23, 0), lookback_days=0) == 0   # Sunday


def test_settings_form_and_audit_over_http(client, db):
    make_admin(db)
    e = make_default_only_employee(db)
    db.commit()
    token = login(client, "admin", "adminpass123")
    r = client.get("/admin/settings")
    assert "Global default shift schedule" in r.text and "Dora Default" in r.text
    r = client.post("/admin/settings/default-schedule", data={
        "csrf_token": token, "timezone": "Asia/Manila", "start_time": "08:30", "end_time": "17:00",
        "workdays": ["0", "1", "2", "3", "4", "5"], "grace_minutes": "5", "standard_paid_minutes": "480",
        "break_allowance_minutes": "90", "paid_break_minutes": "30", "reason": "new office hours"},
        follow_redirects=True)
    assert "Global default shift schedule saved" in r.text
    d = sched_svc.get_default_schedule(db)
    assert d["start_time"] == "08:30" and d["workdays"] == "0,1,2,3,4,5" and d["grace_minutes"] == 5
    assert sched_svc.schedule_for(db, e.id, date(2026, 9, 26)).start_time == time(8, 30)
    r = client.get("/admin/audit")
    assert "default_schedule" in r.text and "new office hours" in r.text
    # validation
    r = client.post("/admin/settings/default-schedule", data={
        "csrf_token": token, "timezone": "Asia/Manila", "start_time": "18:00", "end_time": "09:00",
        "workdays": ["0"], "grace_minutes": "0", "standard_paid_minutes": "480",
        "break_allowance_minutes": "90", "paid_break_minutes": "30"}, follow_redirects=True)
    assert "End time must be after start time" in r.text
    assert sched_svc.get_default_schedule(db)["start_time"] == "08:30"  # unchanged


def test_approval_can_follow_default(client, db):
    from app.services import invites
    admin = make_admin(db)
    inv = invites.create_invite(db, admin, now=datetime(2026, 9, 27, 8, tzinfo=timezone.utc))
    u = invites.accept_invite(db, inv, "Nico Newhire", "nico", "password123", now=datetime(2026, 9, 27, 8, tzinfo=timezone.utc))
    db.commit()
    token = login(client, "admin", "adminpass123")
    r = client.post(f"/admin/employees/{u.id}/approve", data={
        "csrf_token": token, "use_default_schedule": "1", "pay_type": "daily", "currency": "PHP", "rate": "700",
        "effective_from": "2026-09-28"}, follow_redirects=True)
    assert "approved" in r.text
    assert not sched_svc.has_individual_schedule(db, u.id)
    assert sched_svc.schedule_for(db, u.id, date(2026, 9, 28)).is_global_default
    r = client.get(f"/admin/employees/{u.id}/settings")
    assert "Following the global default shift schedule" in r.text
    r = client.get("/admin/employees")
    assert ">default</span>" in r.text
