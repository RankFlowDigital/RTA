"""Approved corrections are reflected immediately in every calculation and report, and approvals that
would make a record invalid (clock-in inside a break, break ending after clock-out) are refused."""
import json
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.models import Outage
from app.services import attendance, corrections, payment_report, payroll
from app.services import schedule as sched_svc
from app.services.timeutil import to_db


def power_outage(db, start, end, user_id=None):
    o = Outage(started_at_utc=to_db(start), ended_at_utc=to_db(end), acknowledged=True, kind="power",
               user_id=user_id, note="verified", recorded_by="Admin One")
    db.add(o); db.flush()
    return o

from app.services.attendance import ActionError
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
D = date(2026, 10, 5)   # Monday
START, END = date(2026, 9, 26), date(2026, 10, 9)


def mnl(hh, mm=0):
    return datetime(2026, 10, 5, hh, mm, tzinfo=MNL)


def setup(db):
    admin = make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    e = make_employee(db, start=time(5, 0), end=time(14, 0), rate="1500", currency="PHP")
    payment_report.save_profile(db, e.id, dict(role="Editor", employment_type="full_time", payout_frequency="biweekly",
                                               pay_basis="daily", wise_email="", payment_route="mel_wise",
                                               include_in_report="yes"))
    # forgot to clock in on time: clocked in 11:30, break 12:00-12:30, out 14:00
    attendance.clock_in(db, e, now=mnl(11, 30))
    attendance.start_break(db, e, now=mnl(12, 0))
    attendance.end_break(db, e, now=mnl(12, 30))
    attendance.clock_out(db, e, now=mnl(14, 0))
    db.commit()
    return admin, e


def test_approved_correction_flows_into_every_report_immediately(db):
    admin, e = setup(db)
    before = attendance.compute_day(db, e, D, now=mnl(15))
    assert before.late_minutes == 390
    power_outage(db, mnl(4, 40), mnl(11, 20))      # verified outage covering the 05:00 shift start
    cr = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 5, 0), "power was out", e,
                                    outage_kind="power")
    corrections.approve(db, cr, admin, "ok")
    db.commit()
    # attendance
    after = attendance.compute_day(db, e, D, now=mnl(15))
    assert after.late_minutes == 0 and after.clock_in == mnl(5, 0) and after.paid_work_minutes == 510
    # payroll period totals
    _, totals = payroll.compute_period(db, START, END, now=mnl(15))
    assert totals[str(e.id)]["late_minutes"] == 0 and totals[str(e.id)]["net_pay"] == "1500.00"
    # payment report (no draft/snapshot involved)
    data = payment_report.build(db, START, END, now=mnl(15))
    line = [l for l in data["php"] if l.employee_id == e.id][0]
    assert line.amount == "1500.00" and line.deduction_note == ""
    # a saved draft is also recalculated live (only a finalized snapshot is frozen)
    payment_report.save(db, data, admin, finalize=False); db.commit()
    cr2 = corrections.create_request(db, e, D, "clock_out", datetime(2026, 10, 5, 13, 30), "left early", e)
    corrections.approve(db, cr2, admin); db.commit()
    data2 = payment_report.build(db, START, END, now=mnl(15))
    line2 = [l for l in data2["php"] if l.employee_id == e.id][0]
    assert "early logout 30 min" in line2.deduction_note and line2.amount == "1406.25"   # 30 x 3.125


def test_clock_in_correction_inside_a_break_is_refused_and_previewed(db):
    admin, e = setup(db)
    # the mistake from 2026-10-05: a break-end time submitted as a clock-in correction
    power_outage(db, mnl(4, 50), mnl(6, 0))
    cr = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 12, 30), "break ended", e,
                                    outage_kind="server")
    pv = corrections.preview(db, cr)
    assert pv["current"] == "11:30" and pv["proposed"] == "12:30" and "break" in pv["blocked"]
    with pytest.raises(ActionError):
        corrections.approve(db, cr, admin)
    assert attendance.compute_day(db, e, D, now=mnl(15)).clock_in == mnl(11, 30)   # record untouched
    # a plausible-but-late clock-in is allowed, with a warning in the preview
    cr2 = corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 7, 0), "late", e, outage_kind="power")
    pv2 = corrections.preview(db, cr2)
    assert not pv2["blocked"] and any("120 min late" in w for w in pv2["warnings"])


def test_break_end_after_clock_out_is_refused(db):
    admin, e = setup(db)
    power_outage(db, mnl(13, 0), mnl(14, 0))     # covers the required return (break 12:00 + 90 min = 13:30)
    cr = corrections.create_request(db, e, D, "break_end", datetime(2026, 10, 5, 23, 30), "typo", e, outage_kind="power")
    assert "clock-out" in corrections.preview(db, cr)["blocked"]
    with pytest.raises(ActionError):
        corrections.approve(db, cr, admin)


def test_corrections_page_shows_preview_and_blocks_invalid(client, db):
    admin, e = setup(db)
    power_outage(db, mnl(4, 50), mnl(6, 0))
    corrections.create_request(db, e, D, "clock_in", datetime(2026, 10, 5, 12, 30), "break ended", e, outage_kind="server")
    db.commit()
    login(client, "admin", "adminpass123")
    r = client.get("/admin/corrections")
    assert r.status_code == 200 and "cannot apply" in r.text and "now: 11:30" in r.text
