"""Strict two-business-day correction deadline (11:59 PM employee time on the 2nd business day after the work date)."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import Outage, WorkSession
from app.services import attendance, corrections, deadline
from app.services import schedule as sched_svc
from app.services.attendance import ActionError
from app.services.timeutil import to_db
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
LA = ZoneInfo("America/Los_Angeles")
MSG = "Correction period has ended. Attendance, late, and overbreak records for this work date are final."


def mnl(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def test_deadline_examples_monday_and_friday(db):
    make_admin(db)
    e = make_employee(db)                                   # Mon–Fri, Asia/Manila
    assert deadline.deadline_for(db, e, date(2026, 10, 5)) == mnl(2026, 10, 7, 23, 59).replace(second=59)   # Mon -> Wed
    assert deadline.deadline_for(db, e, date(2026, 10, 2)) == mnl(2026, 10, 6, 23, 59).replace(second=59)   # Fri -> Tue
    # a holiday exception in between does not count as a business day: Mon Oct 5 -> Thu Oct 8
    from app.models import DayException
    db.add(DayException(user_id=e.id, date=date(2026, 10, 6), kind="holiday", note="x", created_by_id=e.id,
                        created_at=to_db(mnl(2026, 10, 1)))); db.flush()
    assert deadline.deadline_for(db, e, date(2026, 10, 5)).date() == date(2026, 10, 8)
    # employee timezone is respected (Los Angeles)
    la = make_employee(db, username="la", tz="America/Los_Angeles")
    dl = deadline.deadline_for(db, la, date(2026, 10, 5))
    assert dl.tzinfo.key == "America/Los_Angeles" and dl.date() == date(2026, 10, 7) and dl.hour == 23


def test_window_open_until_1159pm_then_locked(db):
    make_admin(db)
    e = make_employee(db)
    d = date(2026, 10, 5)
    assert not deadline.is_locked(db, e, d, now=mnl(2026, 10, 7, 23, 59))
    assert deadline.is_locked(db, e, d, now=mnl(2026, 10, 8, 0, 0))
    # weekend does not count: Friday Oct 2 is still open on Monday and Tuesday, locked Wednesday
    assert not deadline.is_locked(db, e, date(2026, 10, 2), now=mnl(2026, 10, 6, 23, 0))
    assert deadline.is_locked(db, e, date(2026, 10, 2), now=mnl(2026, 10, 7, 0, 1))


def test_employee_blocked_after_deadline_but_admin_can_still_decide(db, monkeypatch):
    """Updated rule (Mel, 2026-11): the deadline limits employees only. Admins may decide or edit any date."""
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(2026, 10, 5, 5, 20)); attendance.clock_out(db, e, now=mnl(2026, 10, 5, 14, 0)); db.commit()
    db.add(Outage(started_at_utc=to_db(mnl(2026, 10, 5, 4, 50)), ended_at_utc=to_db(mnl(2026, 10, 5, 5, 30)),
                  acknowledged=True, kind="power", note="v", recorded_by="Admin One")); db.flush()
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 10, 7, 20, 0))
    cr = corrections.create_request(db, e, date(2026, 10, 5), "clock_in", datetime(2026, 10, 5, 5, 0), "power", e, outage_kind="power")
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 10, 8, 0, 1))
    # employee: new requests for that date are refused with the exact message, outage or not
    with pytest.raises(ActionError) as ex:
        corrections.create_request(db, e, date(2026, 10, 5), "clock_out", datetime(2026, 10, 5, 14, 5), "x", e)
    assert str(ex.value) == MSG
    # the pending request is past the employee deadline but still awaits the admin and can be approved
    assert corrections.is_expired(db, cr) and cr in corrections.pending(db)
    corrections.approve(db, cr, admin, "ok")
    assert attendance.compute_day(db, e, date(2026, 10, 5), now=mnl(2026, 10, 8, 9)).late_minutes == 0
    # an employee account can never approve or reject, whatever the date
    cr2 = corrections.create_request(db, e, date(2026, 10, 5), "clock_out", datetime(2026, 10, 5, 14, 5), "x", admin)
    with pytest.raises(ActionError):
        corrections.approve(db, cr2, e, "self-approve")
    with pytest.raises(ActionError):
        corrections.reject(db, cr2, e, "x")
    assert cr2.status == "pending"


def test_admin_manual_changes_allowed_after_deadline_and_audited(client, db, monkeypatch):
    from app.models import AuditLog
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(2026, 10, 5, 5, 0))
    attendance.start_break(db, e, now=mnl(2026, 10, 5, 10, 0)); attendance.end_break(db, e, now=mnl(2026, 10, 5, 11, 0))
    attendance.clock_out(db, e, now=mnl(2026, 10, 5, 13, 30)); db.commit()
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 11, 20, 9, 0))      # weeks later
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    b = s.breaks[0]
    tok = login(client, "admin", "adminpass123")
    calls = [
        (f"/admin/attendance/session/{s.id}/edit", {"clock_in": "05:00", "clock_out": "14:00", "reason": "late fix"}),
        (f"/admin/attendance/break/{b.id}/edit", {"start": "10:05", "end": "11:00", "reason": "late fix"}),
        ("/admin/attendance/session/create", {"employee_id": str(e.id), "work_date": "2026-10-02", "clock_in": "05:00",
                                              "clock_out": "14:00", "reason": "late fix"}),
    ]
    for url, data in calls:
        r = client.post(url, data={"csrf_token": tok, **data}, follow_redirects=True)
        assert r.status_code == 200 and MSG not in r.text, url
    db.expire_all()
    day = attendance.compute_day(db, e, date(2026, 10, 5), now=mnl(2026, 11, 20, 9))
    assert day.early_minutes == 0 and day.breaks.total == 55
    logs = db.execute(select(AuditLog).where(AuditLog.employee_id == e.id)).scalars().all()
    assert {(l.field, l.admin_name) for l in logs} >= {("clock_out", "Admin One"), ("start", "Admin One"), ("create", "Admin One")}
    r = client.get("/admin/attendance?employee_id=%d&start=2026-10-05&end=2026-10-05" % e.id)
    assert "past employee deadline" in r.text and f"/admin/attendance/session/{s.id}/edit" in r.text
    # the employee is still refused for the same date
    client.cookies.clear()
    tok = login(client, "alice", "password123")
    r = client.post("/me/corrections", data={"csrf_token": tok, "work_date": "2026-10-05", "kind": "clock_out",
                                            "proposed_time": "14:05", "reason": "x"}, follow_redirects=True)
    assert MSG in r.text
    # and cannot reach the admin edit routes at all
    r = client.post(f"/admin/attendance/session/{s.id}/edit", data={"csrf_token": tok, "clock_in": "04:00", "reason": "x"},
                    follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    db.expire_all()
    assert attendance.compute_day(db, e, date(2026, 10, 5), now=mnl(2026, 11, 20, 9)).clock_in.hour == 5


def test_employee_page_shows_deadline_message(client, db, monkeypatch):
    make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(2026, 10, 5, 5, 0)); attendance.clock_out(db, e, now=mnl(2026, 10, 5, 14, 0)); db.commit()
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 10, 8, 9, 0))
    tok = login(client, "alice", "password123")
    r = client.post("/me/corrections", data={"csrf_token": tok, "work_date": "2026-10-05", "kind": "clock_out",
                                            "proposed_time": "14:05", "reason": "x"}, follow_redirects=True)
    assert MSG in r.text
