"""Employee invite links: unique, single-use, expire after 24 hours."""
from __future__ import annotations

import secrets
import socket
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import APPROVAL_PENDING, ROLE_EMPLOYEE, Invite, User
from ..auth import hash_password, validate_password_strength
from .attendance import ActionError
from .timeutil import from_db, now_utc, to_db

INVITE_HOURS = 24


def create_invite(db: Session, admin: User, note: str = "", now: datetime | None = None) -> Invite:
    now = now or now_utc()
    inv = Invite(token=secrets.token_urlsafe(32), note=note.strip()[:128], created_by_id=admin.id,
                 created_at=to_db(now), expires_at=to_db(now + timedelta(hours=INVITE_HOURS)))
    db.add(inv)
    db.flush()
    return inv


def get_invite(db: Session, token: str) -> Invite | None:
    if not token or len(token) > 64:
        return None
    return db.execute(select(Invite).where(Invite.token == token)).scalar_one_or_none()


def invite_status(inv: Invite | None, now: datetime | None = None) -> str:
    """valid | used | expired | revoked | missing"""
    now = now or now_utc()
    if inv is None:
        return "missing"
    if inv.revoked:
        return "revoked"
    if inv.used_at is not None:
        return "used"
    if from_db(inv.expires_at) <= now:
        return "expired"
    return "valid"


def list_invites(db: Session, limit: int = 50) -> list[Invite]:
    return list(db.execute(select(Invite).order_by(Invite.id.desc()).limit(limit)).scalars())


def revoke(db: Session, inv: Invite) -> None:
    inv.revoked = True
    db.flush()


def accept_invite(db: Session, inv: Invite, full_name: str, username: str, password: str,
                  now: datetime | None = None) -> User:
    """Create a Pending-approval employee from a valid invite and burn the token."""
    now = now or now_utc()
    status = invite_status(inv, now)
    if status != "valid":
        raise ActionError({"used": "This invite link has already been used.",
                           "expired": "This invite link has expired. Ask your admin for a new one.",
                           "revoked": "This invite link was cancelled by the admin.",
                           "missing": "Invalid invite link."}[status])
    full_name, username = full_name.strip(), username.strip().lower()
    if len(full_name) < 2:
        raise ActionError("Please enter your full name.")
    if not (3 <= len(username) <= 32) or not all(c.isalnum() or c in "._-" for c in username):
        raise ActionError("Username must be 3-32 characters: letters, numbers, dots, dashes or underscores.")
    err = validate_password_strength(password)
    if err:
        raise ActionError(err)
    if db.execute(select(User.id).where(User.username == username)).first():
        raise ActionError("That username is already taken. Please choose another.")
    u = User(username=username, full_name=full_name, role=ROLE_EMPLOYEE, password_hash=hash_password(password),
             is_active=True, approval_status=APPROVAL_PENDING, created_at=to_db(now))
    if inv.email and not db.execute(select(User.id).where(User.email == inv.email)).first():
        u.email = inv.email                       # the online sign-in email the admin put on the invite
    db.add(u)
    db.flush()
    inv.used_at, inv.used_by_id = to_db(now), u.id
    db.flush()
    return u


def lan_ip() -> str | None:
    """Best-effort LAN IP of this PC (no packets are sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip if not ip.startswith("127.") else None
    except OSError:
        return None
