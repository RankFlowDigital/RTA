from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import (get_current_user, hash_password, login_user, logout_user, validate_password_strength,
                    verify_csrf, verify_password)
from ..config import settings
from ..database import get_db
from ..models import ROLE_ADMIN, User
from ..services import devices, invites, online_access, payroll
from ..services.attendance import ActionError
from ..services.timeutil import from_db, now_utc, to_db
from ..templating import flash, render

router = APIRouter()


def _admin_exists(db: Session) -> bool:
    return db.execute(select(User.id).where(User.role == ROLE_ADMIN)).first() is not None


@router.get("/")
def home(request: Request, db: Session = Depends(get_db), user: User | None = Depends(get_current_user)):
    if not _admin_exists(db):
        return RedirectResponse("/setup", status_code=303)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(_landing(user), status_code=303)


def _landing(user: User) -> str:
    if user.is_admin:
        return "/admin"
    return "/me" if user.is_approved else "/pending"


# --- employee invite link -------------------------------------------------

def _join_ctx(token: str, inv, **extra) -> dict:
    return {"user": None, "token": token, "note": inv.note, "expires": from_db(inv.expires_at),
            "email": inv.email or "", "email_required": bool(settings.PUBLIC_BASE_URL),
            "online": settings.PUBLIC_BASE_URL, "device_lock": settings.DEVICE_LOCK_ENABLED, **extra}


@router.get("/join/{token}")
def join_page(token: str, request: Request, db: Session = Depends(get_db)):
    inv = invites.get_invite(db, token)
    status = invites.invite_status(inv)
    if status != "valid":
        msg = {"used": "This invite link has already been used.", "expired": "This invite link has expired.",
               "revoked": "This invite link was cancelled.", "missing": "This invite link is not valid."}[status]
        return render(request, "join.html", {"user": None, "invalid": msg}, status_code=410 if inv else 404)
    return render(request, "join.html", _join_ctx(token, inv))


@router.get("/join/{token}/challenge")
def join_challenge(token: str, request: Request, db: Session = Depends(get_db)):
    """One-time challenge for registering the new hire's device on the invite page (valid links only)."""
    if invites.invite_status(invites.get_invite(db, token)) != "valid":
        return JSONResponse({"error": "invalid invite"}, status_code=404)
    return JSONResponse({"nonce": devices.new_challenge(request.session)}, headers={"Cache-Control": "no-store"})


@router.post("/join/{token}", dependencies=[Depends(verify_csrf)])
async def join_submit(token: str, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    full_name, username = form.get("full_name", ""), form.get("username", "")
    password, password2, email = form.get("password", ""), form.get("password2", ""), form.get("email", "")
    inv = invites.get_invite(db, token)
    ip = devices.client_ip(request)
    try:
        if password != password2:
            raise ActionError("Passwords do not match.")
        try:
            email = online_access.normalize_email(email)
        except online_access.EmailError as ex:
            raise ActionError(str(ex)) from None
        if not email and settings.PUBLIC_BASE_URL and invites.invite_status(inv) == "valid" and not inv.email:
            raise ActionError("Please enter your email address. You will use it to sign in from outside the office.")
        # The device this person signs up on, recorded for the admin to approve together with the account.
        cred = None
        if form.get("device_pub") or form.get("device_secret"):
            try:
                cred = devices.credential_from_form(request.session, username, form)
            except devices.DeviceError as ex:
                if settings.DEVICE_LOCK_ENABLED:
                    raise ActionError(str(ex)) from None
        elif settings.DEVICE_LOCK_ENABLED:
            raise ActionError("This browser could not identify the device. Turn off private browsing, allow site "
                              "data, and use an up-to-date browser.")
        u = invites.accept_invite(db, inv, full_name, username, password)
        if email:
            try:
                online_access.set_user_email(db, u, email)
            except online_access.EmailError as ex:
                raise ActionError(str(ex)) from None
        if cred:
            devices.register_at_join(db, u, cred[0], cred[1], cred[2], form.get("device_name", ""),
                                     request.headers.get("user-agent", ""), ip)
        db.commit()
    except ActionError as e:
        db.rollback()
        status = invites.invite_status(inv)
        if status != "valid":
            return render(request, "join.html", {"user": None, "invalid": str(e)}, status_code=410)
        return render(request, "join.html", _join_ctx(token, inv, error=str(e), full_name=full_name,
                                                      username=username, email=email or inv.email or ""),
                      status_code=400)
    if online_access.sync_configured() and u.email:
        online_access.sync(db)               # lets this new email through Cloudflare to see the pending page
        db.commit()
    if settings.DEVICE_LOCK_ENABLED:
        flash(request, "Account created. Your admin will approve your account and this device; then sign in here.")
        return RedirectResponse("/login", status_code=303)
    login_user(request, u)
    return RedirectResponse("/pending", status_code=303)


@router.get("/pending")
def pending_page(request: Request, user: User | None = Depends(get_current_user)):
    if user is None:
        return RedirectResponse("/login", status_code=303)
    if user.is_admin or user.is_approved:
        return RedirectResponse(_landing(user), status_code=303)
    return render(request, "pending.html", {"user": user})


@router.get("/setup")
def setup_page(request: Request, db: Session = Depends(get_db)):
    if _admin_exists(db):
        return RedirectResponse("/login", status_code=303)
    return render(request, "setup.html", {"user": None})


@router.post("/setup", dependencies=[Depends(verify_csrf)])
def setup_submit(request: Request, db: Session = Depends(get_db), full_name: str = Form(...),
                 username: str = Form(...), password: str = Form(...), password2: str = Form(...),
                 payroll_friday: str = Form("")):
    if _admin_exists(db):
        return RedirectResponse("/login", status_code=303)
    err = validate_password_strength(password)
    if password != password2:
        err = "Passwords do not match."
    if err:
        return render(request, "setup.html", {"user": None, "error": err}, status_code=400)
    admin = User(username=username.strip().lower(), full_name=full_name.strip(), role=ROLE_ADMIN,
                 password_hash=hash_password(password), is_active=True, created_at=to_db(now_utc()))
    db.add(admin)
    db.flush()
    if payroll_friday.strip():
        try:
            payroll.set_anchor(db, date.fromisoformat(payroll_friday))
        except ValueError as e:
            db.rollback()
            return render(request, "setup.html", {"user": None, "error": str(e)}, status_code=400)
    db.commit()
    if settings.DEVICE_LOCK_ENABLED:
        flash(request, "Admin account created. Sign in to register this device, then approve it at the server PC "
                       "with: python -m app.cli approve-device")
        return RedirectResponse("/login", status_code=303)
    login_user(request, admin)
    flash(request, "Admin account created. Welcome!")
    return RedirectResponse("/admin", status_code=303)


@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(get_current_user)):
    if not _admin_exists(db):
        return RedirectResponse("/setup", status_code=303)
    if user is not None:
        return RedirectResponse(_landing(user), status_code=303)
    return render(request, "login.html", {"user": None, "device_lock": settings.DEVICE_LOCK_ENABLED})


@router.get("/login/challenge")
def login_challenge(request: Request):
    """One-time challenge the browser signs with its device key at sign-in."""
    return JSONResponse({"nonce": devices.new_challenge(request.session)}, headers={"Cache-Control": "no-store"})


def _login_error(request: Request, message: str, status_code: int, **extra):
    return render(request, "login.html", {"user": None, "error": message,
                                          "device_lock": settings.DEVICE_LOCK_ENABLED, **extra},
                  status_code=status_code)


@router.post("/login", dependencies=[Depends(verify_csrf)])
async def login_submit(request: Request, db: Session = Depends(get_db), username: str = Form(...),
                       password: str = Form(...)):
    u = db.execute(select(User).where(User.username == username.strip().lower())).scalar_one_or_none()
    if u is None or not verify_password(password, u.password_hash):
        if settings.DEVICE_LOCK_ENABLED:
            devices.take_challenge(request.session)
        return _login_error(request, "Invalid username or password.", 401)
    if not u.is_active:
        return _login_error(request, "This account is deactivated. Ask your admin.", 403)
    if u.approval_status == "rejected":
        return _login_error(request, "This account was not approved. Ask your admin.", 403)
    if not settings.DEVICE_LOCK_ENABLED:
        login_user(request, u)
        return RedirectResponse(_landing(u), status_code=303)
    # Device lock: the password alone is not enough; this browser must be an approved device of this user.
    form = await request.form()
    ip = devices.client_ip(request)
    try:
        try:
            kind, fp, pub = devices.credential_from_form(request.session, u.username, form)
        except devices.DeviceError as ex:
            devices.log(db, "login_blocked_no_proof", u.id, None, u.username, ip, str(ex))
            raise
        dev = devices.check_login_device(db, u, kind, fp, pub, form.get("device_name") or "",
                                         request.headers.get("user-agent", ""), ip)
    except devices.DeviceError as ex:
        db.commit()
        if str(ex) == "WAITING":
            return _login_error(request, "", 403, waiting=True)
        return _login_error(request, str(ex), 403)
    login_user(request, u)
    request.session["sid"] = devices.start_session(db, u, dev, ip)
    db.commit()
    return RedirectResponse(_landing(u), status_code=303)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request, db: Session = Depends(get_db)):
    if settings.DEVICE_LOCK_ENABLED:
        devices.end_session(db, request.session.get("sid"))
        db.commit()
    logout_user(request)
    return RedirectResponse("/login", status_code=303)
