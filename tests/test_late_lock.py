"""Correction requests: any employee request can be submitted and the admin approves or rejects it directly.
An outage cause is optional; when given, the request shows whether a server/admin outage record matches."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import AuditLog, CorrectionRequest, Outage, WorkSession
from app.services import attendance, corrections, payroll
from app.services.attendance import ActionError
from app.services.timeutil import to_db
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
D = date(2026, 10, 5)


def mnl(hh, mm=0):
    return datetime(2026, 10, 5, hh, mm, tzinfo=MNL)


def setup(db, late_min=25):
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(5, late_min))
    attendance.clock_out(db, e, now=mnl(14, 0))
    db.commit()
    return admin, e


def outage(db, start, end, kind="power", user_id=None):
    o = Outage(started_at_utc=to_db(start), ended_at_utc=to_db(end), acknowledged=True, kind=kind,
               user_id=user_id, note="verified", recorded_by="Admin One")
    db.add(o); db.flush()
    return o


def test_late_clockin_request_without_cause_can_be_submitted_and_approved(db):
    admin, e = setup(db)
    cr = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 5, 0), "traffic", e)
    assert cr.status == "pending" and cr.outage_kind == "" and cr.outage_source == ""
    assert not corrections.preview(db, cr)["blocked"]
    corrections.approve(db, cr, admin, "ok")
    assert attendance.compute_day(db, e, D, now=mnl(15)).late_minutes == 0
    log = db.execute(select(AuditLog).where(AuditLog.correction_request_id == cr.id, AuditLog.field == "clock_in")).scalar_one()
    assert log.old_value == "2026-10-05 05:25" and log.new_value == "2026-10-05 05:00" and "25 min late" in log.reason


def test_outage_cause_is_informational(db):
    admin, e = setup(db)
    # no record: employee-reported, still approvable
    cr = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 5, 0), "brownout", e, outage_kind="power")
    assert cr.outage_source == "employee_reported" and cr.outage_id is None
    corrections.approve(db, cr, admin)
    log = db.execute(select(AuditLog).where(AuditLog.correction_request_id == cr.id, AuditLog.field == "clock_in")).scalar_one()
    assert "Power outage — employee-reported" in log.reason
    # with a matching record: linked at submission and named in the audit
    e2 = make_employee(db, username="bob", start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e2, now=mnl(5, 25)); attendance.clock_out(db, e2, now=mnl(14, 0)); db.commit()
    o = outage(db, mnl(4, 50), mnl(5, 30), kind="server")
    cr2 = corrections.create_request(db, e2, D, "clock_in", datetime(2026, 10, 5, 5, 0), "server down", e2, outage_kind="server")
    assert cr2.outage_source == "recorded" and cr2.outage_id == o.id
    corrections.approve(db, cr2, admin)
    log2 = db.execute(select(AuditLog).where(AuditLog.correction_request_id == cr2.id, AuditLog.field == "clock_in")).scalar_one()
    assert "matches recorded Server outage #%d" % o.id in log2.reason
    with pytest.raises(ActionError):
        corrections.create_request(db, e, D, "clock_out", datetime(2026, 10, 5, 14, 0), "x", e, outage_kind="traffic")


def test_break_end_request_approve_and_reject(db):
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0), rate="1500", currency="PHP")
    attendance.clock_in(db, e, now=mnl(5, 0))
    attendance.start_break(db, e, now=mnl(10, 2))
    attendance.end_break(db, e, now=mnl(12, 21))
    attendance.clock_out(db, e, now=mnl(14, 0)); db.commit()
    assert attendance.compute_day(db, e, D, now=mnl(15)).breaks.over == 49
    cr = corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 11, 30), "forgot to press End break", e)
    assert not corrections.preview(db, cr)["blocked"]
    corrections.approve(db, cr, admin, "ok"); db.commit()
    day = attendance.compute_day(db, e, D, now=mnl(15))
    assert day.breaks.total == 88 and day.breaks.over == 0
    _, totals = payroll.compute_period(db, date(2026, 9, 26), date(2026, 10, 9), now=mnl(15))
    assert totals[str(e.id)]["unpaid_break_deduction"] == "0.00"
    # reject path still works and leaves the record alone
    cr2 = corrections.create_request(db, e, D, "clock_out", datetime(2026, 10, 5, 14, 30), "x", e)
    corrections.reject(db, cr2, admin, "not supported")
    assert cr2.status == "rejected" and attendance.compute_day(db, e, D, now=mnl(15)).clock_out == mnl(14, 0)


def test_admin_page_shows_approve_and_reject_for_every_pending_request(client, db):
    admin, e = setup(db)
    corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 5, 0), "brownout", e, outage_kind="power")
    corrections.create_request(db, e, D, "clock_out", datetime(2026, 10, 5, 14, 5), "x", e)
    db.commit()
    login(client, "admin", "adminpass123")
    r = client.get("/admin/corrections")
    assert r.status_code == 200
    assert r.text.count("Approve &amp; apply") + r.text.count("Approve & apply") == 2 and r.text.count(">Reject<") == 2
    assert "verified_outage" not in r.text and "cannot apply" not in r.text
    assert "employee-reported outage" in r.text


def test_admin_manual_edits_work_again(client, db):
    admin, e = setup(db)
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalar_one()
    tok = login(client, "admin", "adminpass123")
    r = client.post(f"/admin/attendance/session/{s.id}/edit",
                    data={"csrf_token": tok, "clock_in": "05:00", "clock_out": "14:00", "reason": "verified"},
                    follow_redirects=True)
    assert r.status_code == 200 and "Late clock-ins are final" not in r.text
    db.expire_all()
    assert attendance.compute_day(db, e, D, now=mnl(15)).late_minutes == 0


def test_admin_can_record_outage_via_settings(client, db):
    admin, e = setup(db)
    tok = login(client, "admin", "adminpass123")
    r = client.post("/admin/settings/outage/record", data={"csrf_token": tok, "kind": "power",
                                                            "start_local": "2026-10-05T04:40", "end_local": "2026-10-05T06:10",
                                                            "employee_id": str(e.id), "note": "utility advisory"},
                    follow_redirects=True)
    assert r.status_code == 200 and "recorded" in r.text
    db.expire_all()
    o = db.execute(select(Outage).where(Outage.kind == "power")).scalar_one()
    assert o.user_id == e.id and o.recorded_by == admin.full_name
