import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models import AuditLog, CorrectionRequest, WorkSession
from app.services import attendance, corrections
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")


def test_unauthenticated_redirects_to_login(client, db):
    make_admin(db)
    db.commit()
    for path in ("/me", "/admin", "/admin/payroll", "/admin/audit"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/api/me/status").status_code == 401


def test_setup_page_only_before_first_admin(client, db):
    assert client.get("/setup").status_code == 200
    make_admin(db)
    db.commit()
    assert client.get("/setup", follow_redirects=False).status_code == 303


def test_employee_cannot_reach_admin_pages_or_pay_data(client, db):
    make_admin(db)
    make_employee(db, username="alice", rate="1234.56")
    db.commit()
    login(client, "alice", "password123")
    for path in ("/admin", "/admin/employees", "/admin/attendance", "/admin/corrections", "/admin/payroll",
                 "/admin/monthly", "/admin/exports", "/admin/audit", "/admin/settings", "/api/admin/live"):
        r = client.get(path)
        assert r.status_code == 403, path
    # Own pages work and never show the rate
    for path in ("/me", "/me/history", "/me/corrections"):
        r = client.get(path)
        assert r.status_code == 200 and "1234.56" not in r.text
    assert "1234.56" not in client.get("/api/me/status").text


def test_employee_post_to_admin_route_is_forbidden(client, db):
    make_admin(db)
    e = make_employee(db)
    db.commit()
    token = login(client, "alice", "password123")
    r = client.post(f"/admin/employees/{e.id}/password", data={"csrf_token": token, "password": "hacked123"})
    assert r.status_code == 403


def test_employee_sees_only_own_records(client, db):
    make_admin(db)
    a = make_employee(db, username="alice", full_name="Alice Cruz")
    b = make_employee(db, username="bob", full_name="Bob Reyes")
    attendance.clock_in(db, b, now=datetime(2026, 9, 21, 9, 0, tzinfo=MNL))
    db.commit()
    login(client, "alice", "password123")
    r = client.get("/me/history?start=2026-09-21&end=2026-09-21")
    assert "Bob" not in r.text
    r = client.get("/api/me/status")
    assert r.json()["status"] != "working"


def test_admin_can_reach_admin_pages(client, db):
    make_admin(db)
    make_employee(db)
    db.commit()
    login(client, "admin", "adminpass123")
    for path in ("/admin", "/admin/employees", "/admin/attendance", "/admin/corrections", "/admin/exports",
                 "/admin/audit", "/admin/settings", "/admin/monthly", "/api/admin/live"):
        assert client.get(path).status_code == 200, path
    assert client.get("/me").status_code == 403


def test_csrf_required_on_post(client, db):
    make_admin(db)
    make_employee(db)
    db.commit()
    login(client, "alice", "password123")
    r = client.post("/me/action/clock_in", data={})
    assert r.status_code == 403


def test_correction_approval_creates_audit_log(db):
    admin = make_admin(db)
    e = make_employee(db)
    cr = corrections.create_request(db, e, date(2026, 9, 21), "clock_in", datetime(2026, 9, 21, 9, 5),
                                    "Forgot to clock in", created_by=e)
    corrections.approve(db, cr, admin, "ok")
    db.commit()
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    assert s.work_date == date(2026, 9, 21) and s.source == "correction"
    log = db.execute(select(AuditLog)).scalar_one()
    assert log.admin_name == "Admin One" and log.employee_name == "Alice Cruz"
    assert log.field == "clock_in" and log.old_value == "" and log.new_value == "2026-09-21 09:05"
    assert log.correction_request_id == cr.id and "Forgot to clock in" in log.reason
    assert db.get(CorrectionRequest, cr.id).status == "approved"


def test_correction_clock_out_records_original_value(db):
    admin = make_admin(db)
    e = make_employee(db)
    attendance.clock_in(db, e, now=datetime(2026, 9, 21, 9, 0, tzinfo=MNL))
    attendance.clock_out(db, e, now=datetime(2026, 9, 21, 17, 0, tzinfo=MNL))
    cr = corrections.create_request(db, e, date(2026, 9, 21), "clock_out", datetime(2026, 9, 21, 17, 30),
                                    "Left at 17:30 actually", created_by=e)
    corrections.approve(db, cr, admin)
    log = db.execute(select(AuditLog)).scalar_one()
    assert log.old_value == "2026-09-21 17:00" and log.new_value == "2026-09-21 17:30"
    r = attendance.compute_day(db, e, date(2026, 9, 21), now=datetime(2026, 9, 22, 9, tzinfo=MNL))
    assert r.early_minutes == 0


def test_end_to_end_clock_flow_over_http(client, db):
    make_admin(db)
    make_employee(db)
    db.commit()
    token = login(client, "alice", "password123")
    r = client.post("/me/action/clock_in", data={"csrf_token": token}, follow_redirects=True)
    assert "Clocked in." in r.text
    st = client.get("/api/me/status").json()
    assert st["status"] == "working" and st["clock_in"]
    r = client.post("/me/action/clock_in", data={"csrf_token": token}, follow_redirects=True)
    assert "already clocked in" in r.text.lower() or "still clocked in" in r.text.lower()
