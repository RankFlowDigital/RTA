"""Power-outage recovery: nothing is lost, timers continue, no false absences, no duplicates."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from app.database import SessionLocal, engine
from app.models import Absence, Outage, WorkSession
from app.services import absences, attendance, recovery
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def test_commits_are_power_loss_safe():
    with engine.connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert c.execute(text("PRAGMA synchronous")).scalar() == 2  # FULL


def test_open_session_and_break_survive_restart_and_continue(db):
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(2026, 9, 28, 5, 3))
    attendance.start_break(db, e, now=mnl(2026, 9, 28, 9, 0))
    db.commit()
    # "power cut" at 09:10, server back at 10:00: a brand-new DB session (fresh process) sees the same state
    fresh = SessionLocal()
    try:
        day = attendance.compute_day(fresh, e, date(2026, 9, 28), now=mnl(2026, 9, 28, 10, 0))
        assert day.status == "on_break" and day.on_break
        assert day.clock_in == mnl(2026, 9, 28, 5, 3)          # original clock-in kept
        assert day.span_minutes == 297 and day.late_minutes == 3   # 05:03 -> 10:00, late applied as normal
        assert day.breaks.total == 60 and day.breaks.unpaid == 30  # break continued through the outage
        assert fresh.execute(select(WorkSession)).scalars().all().__len__() == 1  # no duplicate record
    finally:
        fresh.close()


def test_outage_is_detected_once_and_snapshots_open_sessions(db):
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    attendance.clock_in(db, e, now=mnl(2026, 9, 28, 5, 0))
    recovery.heartbeat(db, now=mnl(2026, 9, 28, 8, 0))     # last heartbeat before the power cut
    db.commit()
    o = recovery.detect_outage_on_startup(db, now=mnl(2026, 9, 28, 9, 30))
    assert o is not None
    assert o.started_at_utc == mnl(2026, 9, 28, 8, 0).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    import json
    det = json.loads(o.details_json)
    assert det["minutes"] == 90 and det["affected"][0]["employee"] == "Alice Cruz"
    assert det["affected"][0]["status"] == "working" and det["affected"][0]["still_open"]
    # a second startup for the same gap (e.g. reload) must not create another outage
    o2 = recovery.detect_outage_on_startup(db, now=mnl(2026, 9, 28, 9, 31))
    assert o2 is None or o2.id == o.id
    assert len(db.execute(select(Outage)).scalars().all()) == 1
    # a clean restart (short gap) records nothing
    recovery.heartbeat(db, now=mnl(2026, 9, 28, 12, 0))
    assert recovery.detect_outage_on_startup(db, now=mnl(2026, 9, 28, 12, 1)) is None
    assert len(db.execute(select(Outage)).scalars().all()) == 1


def test_no_false_absence_when_server_was_down_during_shift(db):
    e = make_employee(db, start=time(5, 0), end=time(14, 0))          # never clocked in on 2026-09-28
    recovery.heartbeat(db, now=mnl(2026, 9, 28, 4, 0))
    recovery.detect_outage_on_startup(db, now=mnl(2026, 9, 28, 15, 0))  # offline 04:00-15:00, whole shift
    db.commit()
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 28, 16, 0), lookback_days=0) == 0
    day = attendance.compute_day(db, e, date(2026, 9, 28), now=mnl(2026, 9, 28, 16, 0))
    assert day.outage and day.needs_outage_review and not day.absent
    # the admin can still decide: mark absent by hand (idempotent)
    assert absences.mark_absent(db, e.id, date(2026, 9, 28)) is True
    assert absences.mark_absent(db, e.id, date(2026, 9, 28)) is False
    assert len(db.execute(select(Absence)).scalars().all()) == 1
    # a day whose shift did not overlap the outage is still evaluated normally
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 29, 15, 0), lookback_days=0) == 1


def test_partial_overlap_also_holds_absence(db):
    make_employee(db, start=time(5, 0), end=time(14, 0))
    recovery.heartbeat(db, now=mnl(2026, 9, 28, 13, 50))
    recovery.detect_outage_on_startup(db, now=mnl(2026, 9, 28, 14, 30))   # last 10 min of the shift
    db.commit()
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 28, 15, 0), lookback_days=0) == 0
