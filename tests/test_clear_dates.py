"""Admin maintenance: clear a range of dates, keep it empty, never touch finalized payroll."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings
from app.models import (Absence, BreakEvent, CorrectionRequest, DayException, Outage, PayrollReport, WorkSession)
from app.services import absences, attendance, clear_dates, corrections
from app.services.timeutil import to_db
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def _n(db, model, *where):
    return db.execute(select(func.count()).select_from(model).where(*where)).scalar_one()


def _seed(db):
    admin = make_admin(db)
    a = make_employee(db)                                         # Mon-Fri 09:00-17:30
    b = make_employee(db, username="bob", full_name="Bob Reyes")
    # worked inside the range (Mon 2026-09-21) with a break
    attendance.clock_in(db, a, now=mnl(2026, 9, 21, 9, 0))
    attendance.start_break(db, a, now=mnl(2026, 9, 21, 12, 0))
    attendance.end_break(db, a, now=mnl(2026, 9, 21, 12, 30))
    attendance.clock_out(db, a, now=mnl(2026, 9, 21, 17, 30))
    # worked outside the range (Fri 2026-09-18): must stay
    attendance.clock_in(db, a, now=mnl(2026, 9, 18, 9, 0))
    attendance.clock_out(db, a, now=mnl(2026, 9, 18, 17, 30))
    # a shift never clocked out, from before the range (Thu 2026-09-17)
    attendance.clock_in(db, b, now=mnl(2026, 9, 17, 9, 0))
    db.add(DayException(user_id=b.id, date=date(2026, 9, 22), kind="exception", note="", created_at=to_db(mnl(2026, 9, 22, 8))))
    db.add(Outage(started_at_utc=to_db(mnl(2026, 9, 22, 10)), ended_at_utc=to_db(mnl(2026, 9, 22, 11)), acknowledged=True))
    db.add(Outage(started_at_utc=to_db(mnl(2026, 9, 10, 10)), ended_at_utc=to_db(mnl(2026, 9, 10, 11)), acknowledged=True))
    db.commit()
    absences.evaluate_absences(db, now=mnl(2026, 9, 24, 18, 0), lookback_days=10)
    corrections.create_request(db, b, date(2026, 9, 23), "clock_in", datetime(2026, 9, 23, 9, 5), "forgot", created_by=b)
    db.commit()
    return admin, a, b


def test_preview_then_clear_leaves_range_empty_and_keeps_it_empty(db):
    admin, a, b = _seed(db)
    start, end = date(2026, 9, 21), date(2026, 9, 23)
    p = clear_dates.preview(db, start, end, remove_stale_open=True)
    assert p["counts"]["sessions"] == 1 and p["counts"]["breaks"] == 1 and p["counts"]["stale"] == 1
    assert p["counts"]["corrections"] == 1 and p["counts"]["exceptions"] == 1 and p["counts"]["outages"] == 1
    assert p["counts"]["absences"] == 3 and p["worked"] == [("Alice Cruz", "2026-09-21")]
    c = clear_dates.clear(db, admin, start, end, mark_holiday=True, remove_stale_open=True, reason="test")
    db.commit()
    rng = (start, end)
    assert _n(db, WorkSession, WorkSession.work_date.between(*rng)) == 0
    assert _n(db, WorkSession, WorkSession.clock_out_utc.is_(None)) == 0              # stale open shift gone
    assert _n(db, WorkSession, WorkSession.work_date == date(2026, 9, 18)) == 1        # outside range kept
    assert _n(db, BreakEvent) == 0
    assert _n(db, Absence, Absence.date.between(*rng)) == 0
    assert _n(db, CorrectionRequest) == 0
    assert _n(db, Outage) == 1                                                          # Sept 10 kept
    assert _n(db, DayException, DayException.kind == "holiday", DayException.date.between(*rng)) == 6
    assert c["holidays_added"] == 6 and c["backup"].endswith("pre-clear.db")
    # the absence check runs again later: the cleared days stay empty
    absences.evaluate_absences(db, now=mnl(2026, 9, 25, 18, 0), lookback_days=10)
    db.commit()
    assert _n(db, Absence, Absence.date.between(*rng)) == 0
    day = attendance.compute_day(db, a, date(2026, 9, 22), now=mnl(2026, 9, 25, 18))
    assert not day.absent and day.late_minutes == 0


def test_finalized_payroll_is_refused(db):
    admin, a, b = _seed(db)
    db.add(PayrollReport(period_start=date(2026, 9, 19), period_end=date(2026, 10, 2), generated_at=to_db(mnl(2026, 10, 3, 9)),
                         finalized=True, finalized_by="x", lines_json="[]", totals_json="{}"))
    db.commit()
    try:
        clear_dates.clear(db, admin, date(2026, 9, 21), date(2026, 9, 23), True, False, "test")
        raise AssertionError("should refuse")
    except clear_dates.ClearError as ex:
        assert "finalized" in str(ex)
    db.rollback()
    assert _n(db, WorkSession, WorkSession.work_date == date(2026, 9, 21)) == 1


def test_admin_page_needs_typed_confirmation(client, db):
    admin, a, b = _seed(db)
    tok = login(client, "admin", "adminpass123")
    r = client.get("/admin/maintenance/clear-dates?start=2026-09-21&end=2026-09-23&stale=1")
    assert r.status_code == 200 and "Alice Cruz 2026-09-21" in r.text and "Bob Reyes (since 2026-09-17)" in r.text
    form = {"csrf_token": tok, "start": "2026-09-21", "end": "2026-09-23", "stale": "1", "holiday": "1",
            "reason": "owner decision", "confirm": "clear"}
    client.post("/admin/maintenance/clear-dates", data=form, follow_redirects=True)
    assert _n(db, WorkSession, WorkSession.work_date == date(2026, 9, 21)) == 1     # not confirmed: nothing removed
    form["confirm"] = "CLEAR"
    r = client.post("/admin/maintenance/clear-dates", data=form, follow_redirects=True)
    assert "Cleared 2026-09-21 to 2026-09-23" in r.text
    db.expire_all()
    assert _n(db, WorkSession, WorkSession.work_date == date(2026, 9, 21)) == 0
    assert "clear_dates" in client.get("/admin/audit").text


def test_range_limits(db):
    for s, e in ((date(2026, 9, 23), date(2026, 9, 21)), (date(2026, 1, 1), date(2026, 6, 1))):
        try:
            clear_dates.preview(db, s, e)
            raise AssertionError("should refuse")
        except clear_dates.ClearError:
            pass
