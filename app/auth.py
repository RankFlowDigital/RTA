"""Password hashing, session login, role-based access dependencies, CSRF."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from .config import settings
from .database import get_db
from .models import ROLE_ADMIN, ROLE_EMPLOYEE, User

_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        _ITERATIONS, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_b64, digest_b64 = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def validate_password_strength(password: str) -> str | None:
    if len(password) < 8:
        return "Password must be at least 8 characters."
    return None


# --- session helpers -------------------------------------------------------

def login_user(request: Request, user: User) -> None:
    request.session.clear()
    request.session["uid"] = user.id
    request.session["role"] = user.role
    request.session["csrf"] = secrets.token_hex(16)


def logout_user(request: Request) -> None:
    request.session.clear()


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_hex(16)
        request.session["csrf"] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    """Dependency for POST routes. Reads the token from the form or header."""
    expected = request.session.get("csrf")
    supplied = request.headers.get("x-csrf-token")
    if supplied is None:
        form = await request.form()
        supplied = form.get("csrf_token")
    if not expected or not supplied or not hmac.compare_digest(str(supplied), expected):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing CSRF token.")


# --- role dependencies -----------------------------------------------------

def get_current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if user is None or not user.is_active:
        request.session.clear()
        return None
    if settings.DEVICE_LOCK_ENABLED:
        # Device lock: the cookie must point at a live server-side session on a still-approved device.
        from .services import devices
        if not devices.session_ok(db, request.session.get("sid"), user, devices.client_ip(request)):
            request.session.clear()
            return None
    return user


class NotLoggedIn(Exception):
    pass


def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise NotLoggedIn()
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if user.role != ROLE_ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access only.")
    return user


class PendingApproval(Exception):
    """Employee is logged in but the admin has not approved the account yet."""


def require_employee(user: User = Depends(require_user)) -> User:
    if user.role != ROLE_EMPLOYEE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Employee access only.")
    if not user.is_approved:
        raise PendingApproval()
    return user
