"""Admin status override: reopen a shift after an accidental clock-out."""
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import AuditLog, WorkSession
from app.services import attendance, overrides, payroll
from app.services import schedule as sched_svc
from app.services.attendance import ActionError
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
DAY = date(2026, 9, 28)  # Monday


def mnl(hh, mm=0, d=28):
    return datetime(2026, 9, d, hh, mm, tzinfo=MNL)


def setup(db):
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(5, 0))
    attendance.clock_out(db, e, now=mnl(9, 59))  # accidental clock-out
    db.commit()
    return admin, e


def test_employee_cannot_clock_in_again_after_clock_out(db):
    _, e = setup(db)
    with pytest.raises(ActionError):
        attendance.clock_in(db, e, now=mnl(10, 5))
    r = attendance.compute_day(db, e, DAY, now=mnl(10, 5))
    assert r.status == "worked" and r.can_reopen is True
    # next scheduled shift (next day) works normally
    attendance.clock_in(db, e, now=mnl(5, 0, d=29))


def test_admin_reopen_restores_working_without_duplicate_and_logs_audit(db):
    admin, e = setup(db)
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    overrides.reopen_shift(db, admin, e, s, "Accidental clock-out", now=mnl(10, 5))
    db.commit()

    sessions = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalars().all()
    assert len(sessions) == 1 and sessions[0].clock_out_utc is None   # same record, no duplicate
    r = attendance.compute_day(db, e, DAY, now=mnl(11, 0))
    assert r.status == "working" and r.clock_in == mnl(5, 0)           # timer continues from original clock-in
    assert r.paid_work_minutes == 360

    logs = db.execute(select(AuditLog).where(AuditLog.employee_id == e.id).order_by(AuditLog.id)).scalars().all()
    assert [l.field for l in logs] == ["clock_out", "status_override"]
    assert logs[0].old_value == "2026-09-28 09:59:00" and "cleared by admin override" in logs[0].new_value
    assert logs[1].old_value.startswith("Clocked out") and logs[1].new_value.startswith("Clocked in / Working")
    assert all(l.admin_name == admin.full_name and l.reason == "Accidental clock-out" for l in logs)


def test_reopen_requires_reason_and_same_shift(db):
    admin, e = setup(db)
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    with pytest.raises(ValueError):
        overrides.reopen_shift(db, admin, e, s, "   ", now=mnl(10, 5))
    with pytest.raises(ValueError):  # shift ended at 14:00
        overrides.reopen_shift(db, admin, e, s, "late notice", now=mnl(14, 1))
    assert attendance.compute_day(db, e, DAY, now=mnl(14, 1)).can_reopen is False
    with pytest.raises(ValueError):  # next day
        overrides.reopen_shift(db, admin, e, s, "late notice", now=mnl(8, 0, d=29))
    assert s.clock_out_utc is not None


def test_existing_rules_still_apply_after_reopen(db):
    admin, e = setup(db)
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    overrides.reopen_shift(db, admin, e, s, "Accidental clock-out", now=mnl(10, 5))
    attendance.start_break(db, e, now=mnl(11, 0))
    attendance.end_break(db, e, now=mnl(11, 40))     # 40 min: 30 paid, 10 unpaid
    with pytest.raises(ActionError):                  # no new break in the final 60 min
        attendance.start_break(db, e, now=mnl(13, 10))
    attendance.clock_out(db, e, now=mnl(13, 45))      # 15 min early
    db.commit()
    r = attendance.compute_day(db, e, DAY, now=mnl(15, 0))
    assert r.early_minutes == 15 and r.breaks.unpaid == 10 and r.late_minutes == 0
    pay = payroll.compute_pay(r, sched_svc.rate_for(db, e.id, DAY))
    assert r.deductible_break_minutes == 0               # 10 unpaid min are inside the 60 built into the 9-h shift
    assert pay["total_deduction"] == Decimal("25.00")    # 15 early min x 1.6667
    assert pay["net_pay"] == Decimal("775.00")


def test_reopen_route_admin_only(client, db):
    # The route uses the real clock, so build a session on today's local date inside an all-day shift.
    from datetime import timedelta
    from app.services.timeutil import now_utc
    admin = make_admin(db)
    e = make_employee(db, start=time(0, 0), end=time(23, 59), workdays="0,1,2,3,4,5,6")
    now = now_utc()
    if now.astimezone(MNL).time() < time(0, 3):
        pytest.skip("too close to local midnight")
    attendance.clock_in(db, e, now=now - timedelta(minutes=2))
    attendance.clock_out(db, e, now=now - timedelta(minutes=1))
    db.commit()
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    # employee cannot use the override route
    tok = login(client, "alice", "password123")
    r = client.post(f"/admin/attendance/session/{s.id}/reopen", data={"csrf_token": tok, "reason": "x"},
                    follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    db.expire_all()
    assert s.clock_out_utc is not None
    # admin can
    client.cookies.clear()
    tok = login(client, "admin", "adminpass123")
    r = client.post(f"/admin/attendance/session/{s.id}/reopen", data={"csrf_token": tok, "reason": "Accidental"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert s.clock_out_utc is None
