"""Online access: the email each person uses for the Cloudflare sign-in in front of RTA.

The admin stores emails on the Employees page. The list of people allowed through Cloudflare Access is
  - active, approved admins and employees that have an email, plus
  - people waiting for approval (they signed up through an invite and must be able to come back), plus
  - the email on any invite link that is still valid (a new hire must pass Cloudflare to open the link).
Deactivated or rejected people are left out, so deactivating someone also closes the online door.

When CF_API_TOKEN, CF_ACCOUNT_ID and CF_ACCESS_POLICY_ID are set in .env, RTA writes that list into the
Cloudflare Access policy itself (only its email rules; any other rule is kept). Without them nothing is sent
and the admin can copy the list from the Employees page. A sync never removes the last admin email.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import APPROVAL_APPROVED, APPROVAL_PENDING, ROLE_ADMIN, Invite, User
from . import invites, system_log
from .schedule import get_setting, set_setting
from .timeutil import now_utc

API = "https://api.cloudflare.com/client/v4"
STATUS_KEY = "cf_access_sync_status"
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
# Fields of a Cloudflare Access policy that are not sent back on update.
_READ_ONLY = {"id", "uid", "created_at", "updated_at", "app_count", "reusable", "precedence", "app_id"}


class EmailError(ValueError):
    pass


def normalize_email(raw: str) -> str:
    """'' for blank; otherwise a lower-cased, checked address (raises EmailError)."""
    e = (raw or "").strip().lower()
    if not e:
        return ""
    if len(e) > 254 or not _EMAIL_RE.match(e):
        raise EmailError(f"'{raw.strip()}' is not a valid email address.")
    return e


def set_user_email(db: Session, user: User, raw: str) -> bool:
    """Store (or clear) a person's online sign-in email. True when it changed. Emails are unique per person."""
    e = normalize_email(raw)
    if e:
        other = db.execute(select(User.full_name).where(func.lower(User.email) == e, User.id != user.id)).first()
        if other:
            raise EmailError(f"{e} is already used by {other[0]}.")
    new = e or None
    if (user.email or None) == new:
        return False
    user.email = new
    db.flush()
    return True


def allowed_emails(db: Session) -> list[str]:
    out: set[str] = set()
    for u in db.execute(select(User).where(User.email.is_not(None), User.email != "")).scalars():
        if u.is_active and u.approval_status in (APPROVAL_APPROVED, APPROVAL_PENDING):
            out.add(u.email.lower())
    now = now_utc()
    for inv in db.execute(select(Invite).where(Invite.email != "")).scalars():
        if invites.invite_status(inv, now) == "valid":
            out.add(inv.email.lower())
    return sorted(out)


def admin_emails(db: Session) -> list[str]:
    rows = db.execute(select(User.email).where(User.role == ROLE_ADMIN, User.is_active.is_(True),
                                               User.email.is_not(None), User.email != "")).scalars()
    return sorted({e.lower() for e in rows})


def missing_email(db: Session) -> list[User]:
    """Active, approved people without an email: they cannot use the online address yet."""
    stmt = (select(User).where(User.is_active.is_(True), User.approval_status == APPROVAL_APPROVED)
            .where((User.email.is_(None)) | (User.email == "")).order_by(User.role, User.full_name))
    return list(db.execute(stmt).scalars())


def sync_configured() -> bool:
    return bool(settings.CF_API_TOKEN and settings.CF_ACCOUNT_ID and settings.CF_ACCESS_POLICY_ID)


def last_status(db: Session) -> dict:
    try:
        return json.loads(get_setting(db, STATUS_KEY, "") or "{}")
    except ValueError:
        return {}


def _request(method: str, url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {settings.CF_API_TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "{}")
        except ValueError:
            payload = {}
        msgs = "; ".join(x.get("message", "") for x in payload.get("errors", [])) or e.reason
        raise RuntimeError(f"Cloudflare answered {e.code}: {msgs}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"Could not reach Cloudflare: {e}") from None
    if not payload.get("success", False):
        msgs = "; ".join(x.get("message", "") for x in payload.get("errors", [])) or "unknown error"
        raise RuntimeError(f"Cloudflare refused: {msgs}")
    return payload.get("result") or {}


def sync(db: Session) -> tuple[bool, str]:
    """Write the allowed emails into the Cloudflare Access policy. Never raises; records the outcome."""
    if not sync_configured():
        return False, "not configured"
    emails = allowed_emails(db)
    admins = admin_emails(db)
    if not admins or not set(admins) & set(emails):
        ok, msg = False, "Skipped: no admin email is saved, so the update could lock the admin out."
    else:
        url = f"{API}/accounts/{settings.CF_ACCOUNT_ID}/access/policies/{settings.CF_ACCESS_POLICY_ID}"
        try:
            current = _request("GET", url)
            body = {k: v for k, v in current.items() if k not in _READ_ONLY}
            others = [r for r in (current.get("include") or []) if "email" not in r]
            body["include"] = others + [{"email": {"email": e}} for e in emails]
            body.setdefault("name", "RTA allowed people")
            body.setdefault("decision", "allow")
            _request("PUT", url, body)
            ok, msg = True, f"Cloudflare allow-list updated: {len(emails)} email(s)."
        except RuntimeError as e:
            ok, msg = False, str(e)
    set_setting(db, STATUS_KEY, json.dumps({"ok": ok, "message": msg, "at": now_utc().strftime("%Y-%m-%d %H:%M UTC"),
                                            "count": len(emails)}))
    system_log.log(db, f"Online access sync: {msg}", "INFO" if ok else "WARNING")
    return ok, msg
