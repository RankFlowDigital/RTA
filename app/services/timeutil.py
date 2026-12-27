"""Timezone helpers. All DB datetimes are naive UTC; convert at the edges."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


def now_utc() -> datetime:
    """Server clock, timezone-aware UTC. The only source of truth for actions."""
    return datetime.now(UTC)


def to_db(dt: datetime) -> datetime:
    """Aware datetime -> naive UTC for SQLite storage."""
    if dt.tzinfo is None:
        raise ValueError("expected aware datetime")
    return dt.astimezone(UTC).replace(tzinfo=None)


def from_db(dt: datetime | None) -> datetime | None:
    """Naive UTC from SQLite -> aware UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=UTC)


def to_local(dt: datetime | None, tz: str) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(ZoneInfo(tz))


def local_date(dt_utc: datetime, tz: str) -> date:
    return to_local(dt_utc, tz).date()


def local_datetime(d: date, t: time, tz: str) -> datetime:
    """Aware datetime for a local wall time in tz (DST-safe via zoneinfo)."""
    return datetime.combine(d, t, tzinfo=ZoneInfo(tz))


def whole_minutes(delta: timedelta) -> int:
    """Whole minutes in a duration, never negative."""
    secs = int(delta.total_seconds())
    if secs <= 0:
        return 0
    return secs // 60


def fmt_local(dt: datetime | None, tz: str, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if dt is None:
        return ""
    return to_local(dt, tz).strftime(fmt)


def fmt_time(dt: datetime | None, tz: str) -> str:
    return fmt_local(dt, tz, "%H:%M")


def parse_date(s: str) -> date:
    return date.fromisoformat(s.strip())


def parse_time(s: str) -> time:
    s = s.strip()
    if len(s) == 5:
        return time.fromisoformat(s + ":00")
    return time.fromisoformat(s)


def hm(minutes: int) -> str:
    """Minutes -> 'Hh MMm'."""
    minutes = int(minutes or 0)
    return f"{minutes // 60}h {minutes % 60:02d}m"
