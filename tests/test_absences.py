from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models import Absence, DayException
from app.services import absences, attendance
from app.services.timeutil import to_db
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")


def mnl(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def _absent_dates(db, uid):
    return {d for (d,) in db.execute(select(Absence.date).where(Absence.user_id == uid)).all()}


def test_absence_only_after_shift_end(db):
    e = make_employee(db)  # Mon-Fri 09:00-17:30 Manila
    # Monday 2026-09-21 at 17:00 -> shift not over yet
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 17, 0), lookback_days=0) == 0
    assert date(2026, 9, 21) not in _absent_dates(db, e.id)
    # 17:31 -> shift ended, no clock-in -> absent
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 17, 31), lookback_days=0) == 1
    assert _absent_dates(db, e.id) == {date(2026, 9, 21)}
    # running again does not duplicate
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 18, 0), lookback_days=0) == 0
    r = attendance.compute_day(db, e, date(2026, 9, 21), now=mnl(2026, 9, 21, 18))
    assert r.absent and r.status == "absent"


def test_no_absence_when_clocked_in(db):
    e = make_employee(db)
    attendance.clock_in(db, e, now=mnl(2026, 9, 21, 9, 0))
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 21, 18, 0), lookback_days=0) == 0


def test_no_absence_on_weekend(db):
    e = make_employee(db)
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 20, 23, 0), lookback_days=0) == 0  # Sunday
    assert absences.evaluate_absences(db, now=mnl(2026, 9, 19, 23, 0), lookback_days=0) == 0  # Saturday


def test_exception_prevents_absence_and_working_day_enables_it(db):
    e = make_employee(db)
    db.add(DayException(user_id=e.id, date=date(2026, 9, 21), kind="holiday", note="", created_at=to_db(mnl(2026, 9, 1, 9))))
    db.add(DayException(user_id=e.id, date=date(2026, 9, 19), kind="working_day", note="", created_at=to_db(mnl(2026, 9, 1, 9))))
    db.flush()
    absences.evaluate_absences(db, now=mnl(2026, 9, 21, 23, 0), lookback_days=5)
    got = _absent_dates(db, e.id)
    assert date(2026, 9, 19) in got        # Saturday made a temporary working day -> absent
    assert date(2026, 9, 21) not in got    # Monday holiday -> never absent
    assert date(2026, 9, 20) not in got    # ordinary Sunday
    assert got == {date(2026, 9, 16), date(2026, 9, 17), date(2026, 9, 18), date(2026, 9, 19)}


def test_lookback_catches_up_after_downtime(db):
    e = make_employee(db)
    # PC was off all week; on Friday night it evaluates Mon..Fri
    n = absences.evaluate_absences(db, now=mnl(2026, 9, 25, 23, 0), lookback_days=6)
    assert n == 5
    assert _absent_dates(db, e.id) == {date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23),
                                       date(2026, 9, 24), date(2026, 9, 25)}


def test_pacific_absence_uses_pacific_shift_end(db):
    e = make_employee(db, tz="America/Los_Angeles")
    # Monday 2026-09-21 17:30 PDT == 00:30 UTC Sept 22. At 00:00 UTC shift not over; at 00:31 it is.
    utc = ZoneInfo("UTC")
    assert absences.evaluate_absences(db, now=datetime(2026, 9, 22, 0, 0, tzinfo=utc), lookback_days=0) == 0
    assert absences.evaluate_absences(db, now=datetime(2026, 9, 22, 0, 31, tzinfo=utc), lookback_days=0) == 1
    assert _absent_dates(db, e.id) == {date(2026, 9, 21)}
