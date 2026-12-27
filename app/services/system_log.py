from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import SystemLog
from .timeutil import now_utc, to_db

_logger = logging.getLogger("lapt.system")
if not _logger.handlers:
    settings.LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(settings.LOG_DIR / "system.log", maxBytes=2_000_000, backupCount=5,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    _logger.addHandler(handler)
    _logger.setLevel(logging.INFO)


def log(db: Session, message: str, level: str = "INFO") -> None:
    db.add(SystemLog(ts_utc=to_db(now_utc()), level=level, message=message))
    db.flush()
    getattr(_logger, level.lower(), _logger.info)(message)


def recent(db: Session, limit: int = 200) -> list[SystemLog]:
    return list(db.execute(select(SystemLog).order_by(SystemLog.id.desc()).limit(limit)).scalars())
