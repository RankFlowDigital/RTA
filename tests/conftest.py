"""Test fixtures: isolated temp database + export folders, helper factories."""
import os
import re
import tempfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="lapt-test-"))
os.environ["DATA_ROOT"] = str(_TMP)
os.environ["DATABASE_PATH"] = str(_TMP / "test.db")
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["SECRET_KEY"] = "test-secret-key"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.auth import hash_password  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import ROLE_ADMIN, ROLE_EMPLOYEE, User  # noqa: E402
from app.services import schedule as sched_svc  # noqa: E402
from app.services.timeutil import to_db  # noqa: E402

UTC = timezone.utc


@pytest.fixture()
def db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    s = SessionLocal()
    try:
        yield s
        s.commit()
    finally:
        s.close()


@pytest.fixture()
def tmp_root():
    return _TMP


def make_admin(db, username="admin", password="adminpass123"):
    u = User(username=username, full_name="Admin One", role=ROLE_ADMIN, password_hash=hash_password(password),
             is_active=True, created_at=to_db(datetime(2026, 1, 1, tzinfo=UTC)))
    db.add(u)
    db.flush()
    return u


def make_employee(db, username="alice", full_name="Alice Cruz", tz="Asia/Manila", start=time(9, 0),
                  end=time(17, 30), workdays="0,1,2,3,4", grace=0, pay_type="daily", rate="800",
                  effective_from=date(2026, 1, 1), password="password123", currency="PHP"):
    u = User(username=username, full_name=full_name, role=ROLE_EMPLOYEE, password_hash=hash_password(password),
             is_active=True, created_at=to_db(datetime(2026, 1, 1, tzinfo=UTC)))
    db.add(u)
    db.flush()
    sched_svc.add_schedule_version(db, u.id, effective_from, timezone=tz, start_time=start, end_time=end,
                                   workdays=workdays, grace_minutes=grace)
    sched_svc.add_pay_rate(db, u.id, effective_from, pay_type, Decimal(rate), currency)
    db.commit()
    return u


@pytest.fixture()
def client(db):
    from app.main import app
    return TestClient(app, client=("127.0.0.1", 12345))


def login(client, username, password):
    r = client.get("/login")
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', r.text).group(1)
    r = client.post("/login", data={"csrf_token": token, "username": username, "password": password},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    # login rotates the session (and CSRF token); fetch the fresh token from the landing page
    r = client.get("/", follow_redirects=True)
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', r.text).group(1)


@pytest.fixture(autouse=True)
def _frozen_deadline_clock(monkeypatch):
    """Most tests use fixed dates in Sep/Oct 2026. Freeze the correction-deadline clock just after those
    dates so the two-business-day window is open; deadline tests set their own `now`."""
    from app.services import deadline
    monkeypatch.setattr(deadline, "now_utc", lambda: datetime(2026, 9, 22, 12, 0, tzinfo=UTC))
