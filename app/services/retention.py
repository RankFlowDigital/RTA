"""SQLite backup and 30-day cleanup of raw attendance data. Exports are never deleted."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import BreakEvent, WorkSession
from . import exports, payroll, system_log
from .timeutil import now_utc


def backup_database(db: Session | None = None, label: str = "auto") -> Path:
    """Consistent online backup of the SQLite file into backups/."""
    settings.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    dest = settings.BACKUP_DIR / f"attendance-{stamp}-{label}.db"
    src = sqlite3.connect(str(settings.DATABASE_PATH))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    if db is not None:
        system_log.log(db, f"Backup written: {dest.name}")
    return dest


def run_retention(db: Session, now: datetime | None = None, retention_days: int | None = None) -> dict:
    """Backup, make sure reports exist, then delete raw sessions/breaks older than the cutoff."""
    now = now or now_utc()
    days = retention_days if retention_days is not None else settings.RETENTION_DAYS
    cutoff = now.date() - timedelta(days=days)
    result = dict(cutoff=cutoff.isoformat(), backup="", sessions_deleted=0, breaks_deleted=0,
                  payroll_finalized=[], monthly_generated=[])

    old_dates = sorted({d for (d,) in db.execute(select(WorkSession.work_date)
                                               .where(WorkSession.work_date < cutoff)).all()})
    if not old_dates:
        system_log.log(db, f"Retention: nothing older than {cutoff} to delete.")
        return result

    backup = backup_database(db, label="pre-cleanup")
    result["backup"] = backup.name

    # Make sure every biweekly period and month touching old data has a saved report.
    anchor = payroll.get_anchor(db)
    periods, months = set(), set()
    for d in old_dates:
        months.add((d.year, d.month))
        if anchor:
            periods.add(payroll.period_for(anchor, d))
    for (s, e) in sorted(periods):
        rep = payroll.get_report(db, s, e)
        if rep is None or not rep.finalized:
            payroll.finalize_period(db, s, e, by="retention-auto", now=now)
            result["payroll_finalized"].append(f"{s}..{e}")
    for (y, m) in sorted(months):
        if exports.get_monthly(db, y, m) is None:
            exports.generate_monthly(db, y, m, now=now)
            result["monthly_generated"].append(f"{y:04d}-{m:02d}")
    if anchor is None:
        system_log.log(db, "Retention: no payroll anchor Friday set; biweekly reports could not be auto-finalized.",
                       level="WARNING")

    old_ids = [i for (i,) in db.execute(select(WorkSession.id).where(WorkSession.work_date < cutoff)).all()]
    if old_ids:
        r1 = db.execute(delete(BreakEvent).where(BreakEvent.session_id.in_(old_ids)))
        r2 = db.execute(delete(WorkSession).where(WorkSession.id.in_(old_ids)))
        result["breaks_deleted"] = r1.rowcount or 0
        result["sessions_deleted"] = r2.rowcount or 0
    db.flush()
    system_log.log(db, "Retention cleanup: deleted %d sessions and %d break events before %s; "
                       "finalized payroll %s; monthly %s; backup %s" %
                   (result["sessions_deleted"], result["breaks_deleted"], cutoff,
                    result["payroll_finalized"] or "-", result["monthly_generated"] or "-", backup.name))
    return result


def ensure_previous_month_summary(db: Session, now: datetime | None = None) -> bool:
    """On/after the 1st of a month, make sure last month's summary exists in exports/monthly/."""
    now = now or now_utc()
    first = now.date().replace(day=1)
    prev = first - timedelta(days=1)
    if exports.get_monthly(db, prev.year, prev.month) is None:
        exports.generate_monthly(db, prev.year, prev.month, now=now)
        system_log.log(db, f"Monthly summary generated automatically for {prev.year:04d}-{prev.month:02d}.")
        return True
    return False
