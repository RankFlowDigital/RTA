"""Device lock: only admin-approved devices can sign in.

A "device" is one browser installation on a phone or computer. It proves itself at every login with a
credential that lives only in that browser:

* kind "key"    (HTTPS or localhost): an ECDSA P-256 key pair created by the browser with a NON-extractable
                 private key. At login the browser signs a one-time challenge; the server checks the
                 signature against the approved public key. The private key cannot be read or copied by
                 page scripts.
* kind "secret" (plain-HTTP LAN pages, where browsers disable WebCrypto keys): a random 256-bit secret kept
                 in the browser. Weaker: someone with full access to that browser could copy it. Allowed only
                 while DEVICE_ALLOW_SECRET_FALLBACK is on.

This recognises an approved browser installation, not the physical hardware. Clearing the browser's site
data, another browser or a private window produce a new, unapproved device.

Every successful login creates a server-side session tied to the device; revoking the device (or
deactivating the user) ends those sessions at the next request. Every step is written to device_events.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (DEVICE_APPROVED, DEVICE_PENDING, DEVICE_REJECTED, DEVICE_REVOKED, Device, DeviceEvent,
                      User, UserSession)
from .timeutil import now_utc, to_db

CHALLENGE_TTL_SECONDS = 300
MAX_PENDING_PER_USER = 3
TOUCH_EVERY_SECONDS = 60
SERVER_CONSOLE = "server console"


OTHER_DEVICE_MESSAGE = "Your account is already linked to a registered device. Please log in using that device."


def limit_for(user: User | None) -> int:
    """Approved devices allowed at the same time: one for employees, MAX_DEVICES_PER_USER for admins."""
    if user is not None and user.role == "admin":
        return settings.MAX_DEVICES_PER_USER
    return max(1, settings.EMPLOYEE_MAX_DEVICES)


class DeviceError(Exception):
    """A device check failed; the message is safe to show on the login page."""


# ---------------------------------------------------------------- helpers

def _sha(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def client_ip(request) -> str:
    return (request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "") or "")[:64]


def describe_agent(ua: str) -> str:
    """A short label such as 'Chrome on Android' for the admin list."""
    ua = ua or ""
    browser = ("Edge" if "Edg/" in ua else "Samsung Internet" if "SamsungBrowser" in ua else
               "Firefox" if ("Firefox/" in ua or "FxiOS" in ua) else "Chrome" if ("Chrome/" in ua or "CriOS" in ua)
               else "Safari" if "Safari/" in ua else "Browser")
    system = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua else
              "Windows" if "Windows" in ua else "Mac" if "Macintosh" in ua else "Linux" if "Linux" in ua else "device")
    return f"{browser} on {system}"


def log(db: Session, event: str, user_id: int | None = None, device_id: int | None = None, actor: str = "",
        ip: str = "", detail: str = "") -> DeviceEvent:
    row = DeviceEvent(ts_utc=to_db(now_utc()), event=event, user_id=user_id, device_id=device_id,
                      actor=actor[:128], ip=ip[:64], detail=detail)
    db.add(row)
    db.flush()
    return row


# ---------------------------------------------------------------- login challenge

def new_challenge(session: dict) -> str:
    nonce = secrets.token_urlsafe(32)
    session["dev_nonce"] = nonce
    session["dev_nonce_ts"] = int(now_utc().timestamp())
    return nonce


def take_challenge(session: dict) -> str | None:
    """Return the pending challenge once (single use) if it is still fresh."""
    nonce, ts = session.pop("dev_nonce", None), session.pop("dev_nonce_ts", None)
    if not nonce or ts is None or now_utc().timestamp() - int(ts) > CHALLENGE_TTL_SECONDS:
        return None
    return nonce


def signed_message(nonce: str, username: str) -> bytes:
    return f"rta-login:{nonce}:{username.strip().lower()}".encode()


def _verify_signature(public_key_b64: str, signature_b64: str, message: bytes) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
    except ImportError as ex:  # dependency missing: never let a broken install accept a login
        raise DeviceError("This server is missing the 'cryptography' package. Restart run.bat to install it.") from ex
    try:
        key = serialization.load_der_public_key(base64.b64decode(public_key_b64))
        raw = base64.b64decode(signature_b64)
    except (ValueError, TypeError):
        return False
    if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != "secp256r1" or len(raw) != 64:
        return False
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        key.verify(der, message, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


def credential_from_form(session: dict, username: str, form) -> tuple[str, str, str]:
    """Check the device proof sent with the login form. Returns (kind, fingerprint, public_key_b64).
    Raises DeviceError when the proof is missing or wrong."""
    pub, sig, secret = (form.get("device_pub") or "").strip(), (form.get("device_sig") or "").strip(), \
        (form.get("device_secret") or "").strip()
    nonce = take_challenge(session)
    if pub and sig:
        if not nonce:
            raise DeviceError("The sign-in page expired. Please try again.")
        if not _verify_signature(pub, sig, signed_message(nonce, username)):
            raise DeviceError("This device could not prove its identity. Please try again.")
        return "key", _sha(base64.b64decode(pub)), pub
    if secret:
        if not settings.DEVICE_ALLOW_SECRET_FALLBACK:
            raise DeviceError("This address is not secure enough to register a device. Use the HTTPS address.")
        if len(secret) < 40:
            raise DeviceError("This device could not prove its identity. Please try again.")
        return "secret", _sha("secret:" + secret), ""
    raise DeviceError("This browser could not identify the device. Turn off private browsing, allow site data, "
                      "and use an up-to-date browser.")


# ---------------------------------------------------------------- login decision

def check_login_device(db: Session, user: User, kind: str, fingerprint: str, public_key: str, name: str,
                       user_agent: str, ip: str) -> Device:
    """Called after the password was verified. Returns the approved device, or raises DeviceError (after
    recording a pending registration for a new device)."""
    dev = db.execute(select(Device).where(Device.user_id == user.id, Device.fingerprint == fingerprint)).scalar_one_or_none()
    if (dev is None or dev.status == DEVICE_PENDING) and not user.is_admin \
            and approved_count(db, user.id) >= limit_for(user):
        # An employee already has their registered device: another device is refused outright, with no new
        # request. To switch devices the admin removes the old one first (Admin -> Devices).
        log(db, "login_blocked_other_device", user.id, dev.id if dev else None, user.username, ip,
            "already has a registered device")
        raise DeviceError(OTHER_DEVICE_MESSAGE)
    if dev is None:
        pending = db.execute(select(func.count()).select_from(Device).where(
            Device.user_id == user.id, Device.status == DEVICE_PENDING)).scalar_one()
        if pending >= MAX_PENDING_PER_USER:
            log(db, "login_blocked_unregistered", user.id, None, user.username, ip, "too many pending requests")
            raise DeviceError("This device is not approved. You already have devices waiting for approval; "
                              "ask your admin.")
        dev = Device(user_id=user.id, name=(name.strip() or describe_agent(user_agent))[:128], kind=kind,
                     public_key=public_key, fingerprint=fingerprint, status=DEVICE_PENDING,
                     user_agent=(user_agent or "")[:512], created_at=to_db(now_utc()), created_ip=ip)
        db.add(dev)
        db.flush()
        log(db, "registration_requested", user.id, dev.id, user.username, ip, f"{dev.name} · {dev.kind}")
        raise DeviceError("WAITING")
    if dev.status == DEVICE_PENDING:
        log(db, "login_blocked_pending", user.id, dev.id, user.username, ip)
        raise DeviceError("WAITING")
    if dev.status in (DEVICE_REVOKED, DEVICE_REJECTED):
        log(db, f"login_blocked_{dev.status}", user.id, dev.id, user.username, ip)
        raise DeviceError("This device is not allowed to sign in. Ask your admin.")
    return dev


def register_at_join(db: Session, user: User, kind: str, fingerprint: str, public_key: str, name: str,
                     user_agent: str, ip: str) -> Device:
    """A new hire's device, sent with the invite form: recorded as pending, decided with the account."""
    dev = Device(user_id=user.id, name=(name.strip() or describe_agent(user_agent))[:128], kind=kind,
                 public_key=public_key, fingerprint=fingerprint, status=DEVICE_PENDING,
                 user_agent=(user_agent or "")[:512], created_at=to_db(now_utc()), created_ip=ip)
    db.add(dev)
    db.flush()
    log(db, "registration_requested", user.id, dev.id, user.username, ip, f"{dev.name} · {dev.kind} · invite")
    return dev


def pending_for_user(db: Session, user_id: int) -> list[Device]:
    return list(db.execute(select(Device).where(Device.user_id == user_id, Device.status == DEVICE_PENDING)
                           .order_by(Device.id)).scalars())


def approve_pending_for_user(db: Session, user_id: int, actor: str, ip: str = "") -> int:
    """Approve the devices a person registered while signing up (up to the per-person limit)."""
    n = 0
    for dev in pending_for_user(db, user_id):
        try:
            approve(db, dev, actor, ip=ip)
            n += 1
        except DeviceError:
            break
    return n


def start_session(db: Session, user: User, device: Device, ip: str) -> str:
    """Create the server-side session; returns the token to keep in the signed cookie."""
    token = secrets.token_urlsafe(32)
    now = to_db(now_utc())
    db.add(UserSession(id=_sha(token), user_id=user.id, device_id=device.id, created_at=now,
                       expires_at=now + timedelta(seconds=settings.SESSION_MAX_AGE), last_seen_at=now, ip=ip))
    device.last_seen_at, device.last_ip = now, ip
    log(db, "login_allowed", user.id, device.id, user.username, ip)
    db.flush()
    return token


def session_ok(db: Session, token: str | None, user: User, ip: str = "") -> bool:
    """True when this cookie token is a live session of this user on a still-approved device."""
    if not token:
        return False
    row = db.get(UserSession, _sha(token))
    now = to_db(now_utc())
    if row is None or row.user_id != user.id or row.revoked_at is not None or row.expires_at <= now:
        return False
    dev = db.get(Device, row.device_id)
    if dev is None or dev.user_id != user.id or dev.status != DEVICE_APPROVED:
        return False
    if (now - row.last_seen_at).total_seconds() >= TOUCH_EVERY_SECONDS:
        row.last_seen_at = now
        dev.last_seen_at, dev.last_ip = now, ip or dev.last_ip
        db.commit()
    return True


def end_session(db: Session, token: str | None) -> None:
    if token:
        row = db.get(UserSession, _sha(token))
        if row is not None and row.revoked_at is None:
            row.revoked_at = to_db(now_utc())
            db.flush()


# ---------------------------------------------------------------- admin decisions

def _end_device_sessions(db: Session, device_id: int) -> int:
    now = to_db(now_utc())
    rows = db.execute(select(UserSession).where(UserSession.device_id == device_id,
                                                UserSession.revoked_at.is_(None))).scalars().all()
    for r in rows:
        r.revoked_at = now
    return len(rows)


def approved_count(db: Session, user_id: int, exclude: int | None = None) -> int:
    stmt = select(func.count()).select_from(Device).where(Device.user_id == user_id, Device.status == DEVICE_APPROVED)
    if exclude:
        stmt = stmt.where(Device.id != exclude)
    return db.execute(stmt).scalar_one()


def approve(db: Session, device: Device, actor: str, name: str = "", ip: str = "") -> None:
    if device.status == DEVICE_APPROVED:
        raise DeviceError("That device is already approved.")
    owner = db.get(User, device.user_id)
    limit = limit_for(owner)
    if approved_count(db, device.user_id, exclude=device.id) >= limit:
        raise DeviceError("This person already has a registered device. Remove it first, then approve the new one."
                          if limit == 1 else f"This person already has {limit} approved devices. Remove one first.")
    old = device.status
    device.status, device.decided_at, device.decided_by = DEVICE_APPROVED, to_db(now_utc()), actor
    if name.strip():
        device.name = name.strip()[:128]
    log(db, "approved", device.user_id, device.id, actor, ip, f"was {old}")
    if approved_count(db, device.user_id) >= limit:
        # The person is at their limit: any other request still waiting is closed, so nothing is left to review.
        for other in pending_for_user(db, device.user_id):
            if other.id != device.id:
                other.status, other.decided_at, other.decided_by = DEVICE_REJECTED, to_db(now_utc()), actor
                other.note = "another device was approved"
                log(db, "rejected", other.user_id, other.id, actor, ip, "another device was approved")


def reject(db: Session, device: Device, actor: str, reason: str = "", ip: str = "") -> None:
    if device.status != DEVICE_PENDING:
        raise DeviceError("Only a pending device can be rejected; revoke an approved one instead.")
    device.status, device.decided_at, device.decided_by, device.note = DEVICE_REJECTED, to_db(now_utc()), actor, reason
    log(db, "rejected", device.user_id, device.id, actor, ip, reason)


def revoke(db: Session, device: Device, actor: str, reason: str = "", ip: str = "") -> int:
    if device.status != DEVICE_APPROVED:
        raise DeviceError("Only an approved device can be revoked.")
    device.status, device.decided_at, device.decided_by, device.note = DEVICE_REVOKED, to_db(now_utc()), actor, reason
    n = _end_device_sessions(db, device.id)
    log(db, "revoked", device.user_id, device.id, actor, ip, f"{reason} · {n} session(s) ended".strip(" ·"))
    return n


def revoke_all_for_user(db: Session, user_id: int, actor: str, reason: str) -> int:
    n = 0
    for d in db.execute(select(Device).where(Device.user_id == user_id, Device.status == DEVICE_APPROVED)).scalars():
        revoke(db, d, actor, reason)
        n += 1
    return n


def admin_has_approved_device(db: Session) -> bool:
    from ..models import ROLE_ADMIN
    return db.execute(select(Device.id).join(User, User.id == Device.user_id).where(
        User.role == ROLE_ADMIN, User.is_active.is_(True), Device.status == DEVICE_APPROVED)).first() is not None


def listing(db: Session, user_id: int = 0) -> list[Device]:
    order = {DEVICE_PENDING: 0, DEVICE_APPROVED: 1, DEVICE_REVOKED: 2, DEVICE_REJECTED: 3}
    stmt = select(Device)
    if user_id:
        stmt = stmt.where(Device.user_id == user_id)
    rows = list(db.execute(stmt).scalars())
    return sorted(rows, key=lambda d: (order.get(d.status, 9), -(d.created_at.timestamp() if d.created_at else 0)))


def recent_events(db: Session, user_id: int = 0, limit: int = 100) -> list[DeviceEvent]:
    stmt = select(DeviceEvent).order_by(DeviceEvent.ts_utc.desc(), DeviceEvent.id.desc()).limit(limit)
    if user_id:
        stmt = stmt.where(DeviceEvent.user_id == user_id)
    return list(db.execute(stmt).scalars())
