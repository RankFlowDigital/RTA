from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models import BreakEvent, MonthlySummary, PayrollReport, WorkSession
from app.services import attendance, exports, payroll, retention
from tests.conftest import make_employee

MNL = ZoneInfo("Asia/Manila")


def _work(db, e, d: date):
    attendance.clock_in(db, e, now=datetime(d.year, d.month, d.day, 9, 0, tzinfo=MNL))
    attendance.start_break(db, e, now=datetime(d.year, d.month, d.day, 12, 0, tzinfo=MNL))
    attendance.end_break(db, e, now=datetime(d.year, d.month, d.day, 12, 30, tzinfo=MNL))
    attendance.clock_out(db, e, now=datetime(d.year, d.month, d.day, 17, 30, tzinfo=MNL))


def test_cleanup_deletes_old_raw_data_but_keeps_exports(db, tmp_root):
    e = make_employee(db, effective_from=date(2026, 1, 1))
    payroll.set_anchor(db, date(2026, 10, 2))
    now = datetime(2026, 9, 27, 3, 0, tzinfo=MNL)
    old_days = [date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 20)]     # > 30 days old
    recent_days = [date(2026, 9, 1), date(2026, 9, 21)]                     # within 30 days
    for d in old_days + recent_days:
        _work(db, e, d)
    assert db.execute(select(WorkSession)).scalars().all().__len__() == 5

    res = retention.run_retention(db, now=now, retention_days=30)
    db.commit()
    assert res["cutoff"] == "2026-08-28"
    assert res["sessions_deleted"] == 3 and res["breaks_deleted"] == 3
    remaining = {s.work_date for s in db.execute(select(WorkSession)).scalars()}
    assert remaining == set(recent_days)
    assert len(db.execute(select(BreakEvent)).scalars().all()) == 2

    # Reports covering the deleted data were generated and finalized before deletion
    reps = db.execute(select(PayrollReport)).scalars().all()
    periods = {(r.period_start, r.period_end) for r in reps}
    assert (date(2026, 7, 25), date(2026, 8, 7)) in periods and (date(2026, 8, 8), date(2026, 8, 21)) in periods
    assert all(r.finalized for r in reps)
    for r in reps:
        assert Path(r.xlsx_path).exists() and Path(r.csv_path).exists()
    ms = exports.get_monthly(db, 2026, 8)
    assert ms is not None and Path(ms.xlsx_path).exists() and "exports/monthly" in ms.xlsx_path.replace("\\", "/")
    # The finalized August report still shows the (now deleted) worked days
    import json
    aug = next(r for r in reps if r.period_start == date(2026, 7, 25))
    assert json.loads(aug.totals_json)[str(e.id)]["days_worked"] == 2
    # A backup was written before deletion
    assert res["backup"].startswith("attendance-") and (tmp_root / "backups" / res["backup"]).exists()

    # Running again is a no-op and keeps everything
    res2 = retention.run_retention(db, now=now, retention_days=30)
    assert res2["sessions_deleted"] == 0
    assert (tmp_root / "backups" / res["backup"]).exists()
    for r in db.execute(select(PayrollReport)).scalars():
        assert Path(r.xlsx_path).exists()


def test_previous_month_summary_generated(db):
    e = make_employee(db, effective_from=date(2026, 1, 1))
    _work(db, e, date(2026, 8, 10))
    assert retention.ensure_previous_month_summary(db, now=datetime(2026, 9, 1, 2, 0, tzinfo=MNL)) is True
    ms = db.execute(select(MonthlySummary)).scalar_one()
    assert (ms.year, ms.month) == (2026, 8) and Path(ms.xlsx_path).exists()
    assert retention.ensure_previous_month_summary(db, now=datetime(2026, 9, 2, 2, 0, tzinfo=MNL)) is False
