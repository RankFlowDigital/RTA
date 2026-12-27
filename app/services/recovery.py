"""Power-outage / unexpected-shutdown recovery.

Design: nothing about attendance lives in memory. Every clock/break action is committed to SQLite
(WAL + synchronous=FULL) the moment it happens, and every status/timer is recomputed from the stored
UTC timestamps. So after a power cut the only things to do on restart are:

  1. detect that the server was down (gap since the last heartbeat) and record an Outage;
  2. snapshot who was clocked in / on break at that moment for the admin;
  3. make sure absence evaluation does not punish employees whose shift overlapped the outage;
  4. catch up scheduled maintenance that was missed.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Outage, User, WorkSession
from . import schedule as sched_svc
from . import system_log
from .timeutil import from_db, now_utc, to_db, to_local

HEARTBEAT_KEY = "server_heartbeat_utc"
HEARTBEAT_SECONDS = 30
OUTAGE_THRESHOLD_MINUTES = 3  # a gap longer than this between heartbeats counts as an outage


def heartbeat(db: Session, now: datetime | None = None) -> None:
    now = now or now_utc()
    sched_svc.set_setting(db, HEARTBEAT_KEY, now.isoformat())


def last_heartbeat(db: Session) -> datetime | None:
    v = sched_svc.get_setting(db, HEARTBEAT_KEY, "")
    return datetime.fromisoformat(v) if v else None


def open_sessions_at(db: Session, at: datetime) -> list[dict]:
    """Sessions that were open (no clock-out) at `at`, with whether a break was open then."""
    rows = []
    stmt = (select(WorkSession, User).join(User, User.id == WorkSession.user_id)
            .where(WorkSession.clock_in_utc <= to_db(at))
            .where((WorkSession.clock_out_utc.is_(None)) | (WorkSession.clock_out_utc > to_db(at))))
    for s, u in db.execute(stmt).all():
        on_break = any(b.start_utc <= to_db(at) and (b.end_utc is None or b.end_utc > to_db(at)) for b in s.breaks)
        rows.append(dict(user_id=u.id, employee=u.full_name, work_date=s.work_date.isoformat(),
                         clock_in=to_local(from_db(s.clock_in_utc), s.timezone).strftime("%Y-%m-%d %H:%M"),
                         timezone=s.timezone, status="on_break" if on_break else "working",
                         still_open=s.clock_out_utc is None))
    return rows


def detect_outage_on_startup(db: Session, now: datetime | None = None) -> Outage | None:
    """Called once when the server starts. Records an Outage if the last heartbeat is old.
    Never creates, changes or deletes attendance records."""
    now = now or now_utc()
    last = last_heartbeat(db)
    heartbeat(db, now)
    if last is None:
        system_log.log(db, "Server started (first run, no previous heartbeat).")
        return None
    gap = now - last
    if gap <= timedelta(minutes=OUTAGE_THRESHOLD_MINUTES):
        system_log.log(db, f"Server started; previous heartbeat {int(gap.total_seconds())}s ago (clean restart).")
        return None
    # Guard against duplicates if startup runs twice (e.g. reload): same start => same outage.
    existing = db.execute(select(Outage).where(Outage.started_at_utc == to_db(last))).scalar_one_or_none()
    if existing:
        return existing
    affected = open_sessions_at(db, last)
    o = Outage(started_at_utc=to_db(last), ended_at_utc=to_db(now),
               details_json=json.dumps(dict(affected=affected,
                                            minutes=int(gap.total_seconds() // 60))))
    db.add(o)
    db.flush()
    names = ", ".join(a["employee"] for a in affected) or "nobody"
    system_log.log(db, f"OUTAGE RECOVERY: server was offline from {last.isoformat(timespec='minutes')} to "
                       f"{now.isoformat(timespec='minutes')} UTC ({int(gap.total_seconds() // 60)} min). "
                       f"Open sessions preserved and continuing from their original clock-in: {names}. "
                       f"Absence checks for shifts overlapping the outage are held for admin review.",
                   level="WARNING")
    return o


def outages_overlapping(db: Session, start: datetime, end: datetime) -> list[Outage]:
    """Outages that intersect the aware [start, end] window."""
    s, e = to_db(start), to_db(end)
    return list(db.execute(select(Outage).where(Outage.started_at_utc < e, Outage.ended_at_utc > s)).scalars())


def unacknowledged(db: Session) -> list[Outage]:
    return list(db.execute(select(Outage).where(Outage.acknowledged.is_(False))
                           .order_by(Outage.started_at_utc.desc())).scalars())


def recent(db: Session, limit: int = 10) -> list[Outage]:
    return list(db.execute(select(Outage).order_by(Outage.started_at_utc.desc()).limit(limit)).scalars())


def acknowledge(db: Session, outage_id: int) -> bool:
    o = db.get(Outage, outage_id)
    if o is None:
        return False
    o.acknowledged = True
    db.flush()
    return True
