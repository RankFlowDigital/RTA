"""Background jobs: absence evaluation, monthly summaries, backup + 30-day cleanup."""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from zoneinfo import ZoneInfo

from .config import settings
from .database import SessionLocal
from .services import absences, recovery, retention, system_log
from .services import schedule as sched_svc
from .services.timeutil import now_utc

log = logging.getLogger("lapt.scheduler")


def job_absences() -> None:
    db = SessionLocal()
    try:
        n = absences.evaluate_absences(db)
        if n:
            system_log.log(db, f"Absence check: {n} absence(s) recorded.")
        db.commit()
    except Exception:
        db.rollback()
        log.exception("absence job failed")
    finally:
        db.close()


def job_heartbeat() -> None:
    db = SessionLocal()
    try:
        recovery.heartbeat(db)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def job_startup_recovery() -> None:
    """Runs once right after the server starts: detect an outage, then catch up."""
    db = SessionLocal()
    try:
        recovery.detect_outage_on_startup(db)
        db.commit()
    except Exception:
        db.rollback()
        log.exception("startup recovery failed")
    finally:
        db.close()
    job_absences()
    # Daily maintenance that was missed while the PC was off (backup, monthly summary, retention).
    db = SessionLocal()
    try:
        last = sched_svc.get_setting(db, "last_maintenance_utc", "")
        due = True
        if last:
            from datetime import datetime, timedelta
            due = now_utc() - datetime.fromisoformat(last) > timedelta(hours=24)
    finally:
        db.close()
    if due:
        log.info("Daily maintenance is overdue (PC was off?) - running it now.")
        job_daily_maintenance()


def job_daily_maintenance() -> None:
    db = SessionLocal()
    try:
        retention.ensure_previous_month_summary(db)
        retention.run_retention(db)
        sched_svc.set_setting(db, "last_maintenance_utc", now_utc().isoformat())
        db.commit()
    except Exception:
        db.rollback()
        log.exception("daily maintenance failed")
        try:
            system_log.log(db, "Daily maintenance failed; see console/log.", level="ERROR")
            db.commit()
        except Exception:
            pass
    finally:
        db.close()


def job_mdns_refresh() -> None:
    """Keep attendance.local pointing at this PC's current LAN address."""
    from .services import mdns
    try:
        mdns.refresh()
    except Exception:
        pass


def start_scheduler(app) -> BackgroundScheduler:
    tz = ZoneInfo(settings.SERVER_TIMEZONE)
    sched = BackgroundScheduler(timezone=tz)
    sched.add_job(job_absences, IntervalTrigger(minutes=settings.ABSENCE_CHECK_MINUTES), id="absences",
                  replace_existing=True, max_instances=1, coalesce=True)
    sched.add_job(job_daily_maintenance, CronTrigger(hour=settings.RETENTION_HOUR, minute=5), id="maintenance",
                  replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=20 * 3600)
    sched.add_job(job_mdns_refresh, IntervalTrigger(minutes=1), id="mdns_refresh", replace_existing=True)
    sched.add_job(job_heartbeat, IntervalTrigger(seconds=recovery.HEARTBEAT_SECONDS), id="heartbeat",
                  replace_existing=True, max_instances=1, coalesce=True)
    sched.start()
    app.state.scheduler = sched
    # Right after startup: detect a power outage / crash, then catch up absences and maintenance.
    sched.add_job(job_startup_recovery, "date", id="startup_recovery")
    log.info("Scheduler started (absence check every %s min, maintenance daily at %02d:05 %s)",
             settings.ABSENCE_CHECK_MINUTES, settings.RETENTION_HOUR, settings.SERVER_TIMEZONE)
    return sched
