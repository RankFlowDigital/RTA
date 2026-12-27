"""A newly approved correction for the same event replaces the earlier one — never a duplicate record."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import AuditLog, BreakEvent, CorrectionRequest, Outage, WorkSession
from app.services import attendance, corrections, payroll
from app.services.timeutil import to_db


def outage(db, start, end):
    o = Outage(started_at_utc=to_db(start), ended_at_utc=to_db(end), acknowledged=True, kind="server",
               note="verified", recorded_by="Admin One")
    db.add(o); db.flush()
    return o
from app.services.attendance import ActionError
from tests.conftest import make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
D = date(2026, 10, 5)


def mnl(hh, mm=0):
    return datetime(2026, 10, 5, hh, mm, tzinfo=MNL)


def setup(db):
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0), rate="1500", currency="PHP")
    attendance.clock_in(db, e, now=mnl(5, 0))
    attendance.start_break(db, e, now=mnl(10, 2))
    attendance.end_break(db, e, now=mnl(12, 21))      # forgot to end the break on time
    attendance.clock_out(db, e, now=mnl(14, 0))
    db.commit()
    return admin, e


def breaks_of(db, e):
    s = db.execute(select(WorkSession).where(WorkSession.user_id == e.id, WorkSession.work_date == D)).scalar_one()
    return sorted(s.breaks, key=lambda b: b.start_utc)


def test_second_break_end_correction_replaces_first_no_duplicate(db):
    admin, e = setup(db)
    outage(db, mnl(10, 46), mnl(12, 20))                            # server outage covering 11:32 (informational)
    c1 = corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 23, 30), "typo", e, outage_kind="server")
    with pytest.raises(ActionError):                        # after clock-out: refused, as before
        corrections.approve(db, c1, admin)
    c1 = corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 11, 45), "ended 11:45", e, outage_kind="server")
    corrections.approve(db, c1, admin); db.commit()
    c2 = corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 11, 30), "actually 11:30", e, outage_kind="server")
    corrections.approve(db, c2, admin); db.commit()
    assert db.get(CorrectionRequest, c2.id).outage_id is not None
    bs = breaks_of(db, e)
    assert len(bs) == 1                                      # still one break instance
    assert attendance.compute_day(db, e, D, now=mnl(15)).break_rows[0][2] == mnl(11, 30)
    assert db.get(CorrectionRequest, c1.id).status == "superseded"
    assert db.get(CorrectionRequest, c2.id).status == "approved"
    log = db.execute(select(AuditLog).where(AuditLog.field == "end_superseded")).scalar_one()
    assert log.old_value == f"correction #{c1.id}: 2026-10-05 11:45" and log.new_value == f"correction #{c2.id}: 2026-10-05 11:30"
    assert log.admin_name == admin.full_name and f"#{c1.id}" in log.reason
    # payroll sees only the latest: 88-min break -> no over-break, no deduction
    _, totals = payroll.compute_period(db, date(2026, 9, 26), date(2026, 10, 9), now=mnl(15))
    assert totals[str(e.id)]["break_total"] == 88 and totals[str(e.id)]["break_over"] == 0


def test_break_start_correction_adjusts_existing_break_instead_of_adding_one(db):
    admin, e = setup(db)
    c1 = corrections.create_request(db, e, D, "break_start", datetime(2026, 10, 5, 10, 0), "pressed late", e)
    corrections.approve(db, c1, admin); db.commit()
    bs = breaks_of(db, e)
    assert len(bs) == 1 and bs[0].start_utc == datetime(2026, 10, 5, 2, 0)   # 10:00 MNL in UTC
    c2 = corrections.create_request(db, e, D, "break_start", datetime(2026, 10, 5, 10, 5), "actually 10:05", e)
    corrections.approve(db, c2, admin); db.commit()
    bs = breaks_of(db, e)
    assert len(bs) == 1 and bs[0].start_utc == datetime(2026, 10, 5, 2, 5)
    assert db.get(CorrectionRequest, c1.id).status == "superseded"
    assert attendance.compute_day(db, e, D, now=mnl(15)).breaks.total == 136   # 10:05-12:21


def test_clock_in_recorrection_supersedes_and_keeps_one_session(db):
    admin, e = setup(db)
    c1 = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 4, 55), "early", e)
    corrections.approve(db, c1, admin); db.commit()
    c2 = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 5, 3), "actually 05:03", e)
    corrections.approve(db, c2, admin); db.commit()
    sessions = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalars().all()
    assert len(sessions) == 1
    assert attendance.compute_day(db, e, D, now=mnl(15)).late_minutes == 3
    assert db.get(CorrectionRequest, c1.id).status == "superseded"
    assert "Superseded by correction #%d" % c2.id in db.get(CorrectionRequest, c1.id).admin_note


def test_first_break_start_on_a_day_without_breaks_creates_one(db):
    admin = make_admin(db)
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(5, 0)); attendance.clock_out(db, e, now=mnl(14, 0)); db.commit()
    corrections.approve(db, corrections.create_request(db, e, D, "break_start", datetime(2026, 10, 5, 10, 0), "forgot", e), admin)
    outage(db, mnl(11, 0), mnl(12, 0))                               # covers the required return 11:30
    corrections.approve(db, corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 11, 30), "forgot", e,
                                                       outage_kind="server"), admin)
    db.commit()
    assert len(breaks_of(db, e)) == 1 and attendance.compute_day(db, e, D, now=mnl(15)).breaks.total == 90
