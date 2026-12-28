from __future__ import annotations

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


settings.ensure_dirs()
DATABASE_URL = f"sqlite:///{settings.DATABASE_PATH}"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    # Power-loss safety: fsync on every commit so a clock-in/out that was confirmed to the
    # employee survives a sudden shutdown (WAL + NORMAL only guarantees app-crash safety).
    cursor.execute("PRAGMA synchronous=FULL")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from . import models  # noqa: F401  (register models)

    Base.metadata.create_all(bind=engine)
    _migrate()


# Columns added after the first release. create_all() never alters existing tables, so add them here.
_ADDED_COLUMNS = [
    ("users", "approval_status", "VARCHAR(16) NOT NULL DEFAULT 'approved'"),
    ("pay_rates", "currency", "VARCHAR(8) NOT NULL DEFAULT 'PHP'"),
    ("correction_requests", "outage_kind", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("correction_requests", "outage_id", "INTEGER"),
    ("correction_requests", "outage_source", "VARCHAR(24) NOT NULL DEFAULT ''"),
    ("outages", "kind", "VARCHAR(16) NOT NULL DEFAULT 'server'"),
    ("outages", "user_id", "INTEGER"),
    ("outages", "note", "TEXT NOT NULL DEFAULT ''"),
    ("outages", "recorded_by", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("users", "email", "VARCHAR(254)"),
    ("invites", "email", "VARCHAR(254) NOT NULL DEFAULT ''"),
]


def _migrate() -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        for table, column, ddl in _ADDED_COLUMNS:
            cols = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
            if column not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
