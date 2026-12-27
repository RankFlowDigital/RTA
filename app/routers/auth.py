from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import (get_current_user, hash_password, login_user, logout_user, validate_password_strength,
                    verify_csrf, verify_password)
from ..database import get_db
from ..models import ROLE_ADMIN, User
from ..services import invites, payroll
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

@router.get("/join/{token}")
def join_page(token: str, request: Request, db: Session = Depends(get_db)):
    inv = invites.get_invite(db, token)
    status = invites.invite_status(inv)
    if status != "valid":
        msg = {"used": "This invite link has already been used.", "expired": "This invite link has expired.",
               "revoked": "This invite link was cancelled.", "missing": "This invite link is not valid."}[status]
        return render(request, "join.html", {"user": None, "invalid": msg}, status_code=410 if inv else 404)
    return render(request, "join.html", {"user": None, "token": token, "note": inv.note,
                                         "expires": from_db(inv.expires_at)})


@router.post("/join/{token}", dependencies=[Depends(verify_csrf)])
def join_submit(token: str, request: Request, db: Session = Depends(get_db), full_name: str = Form(...),
                username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    inv = invites.get_invite(db, token)
    try:
        if password != password2:
            raise ActionError("Passwords do not match.")
        u = invites.accept_invite(db, inv, full_name, username, password)
        db.commit()
    except ActionError as e:
        db.rollback()
        status = invites.invite_status(inv)
        if status != "valid":
            return render(request, "join.html", {"user": None, "invalid": str(e)}, status_code=410)
        return render(request, "join.html", {"user": None, "token": token, "note": inv.note,
                                             "expires": from_db(inv.expires_at), "error": str(e),
                                             "full_name": full_name, "username": username}, status_code=400)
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
    login_user(request, admin)
    flash(request, "Admin account created. Welcome!")
    return RedirectResponse("/admin", status_code=303)


@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db), user: User | None = Depends(get_current_user)):
    if not _admin_exists(db):
        return RedirectResponse("/setup", status_code=303)
    if user is not None:
        return RedirectResponse(_landing(user), status_code=303)
    return render(request, "login.html", {"user": None})


@router.post("/login", dependencies=[Depends(verify_csrf)])
def login_submit(request: Request, db: Session = Depends(get_db), username: str = Form(...),
                 password: str = Form(...)):
    u = db.execute(select(User).where(User.username == username.strip().lower())).scalar_one_or_none()
    if u is None or not verify_password(password, u.password_hash):
        return render(request, "login.html", {"user": None, "error": "Invalid username or password."},
                      status_code=401)
    if not u.is_active:
        return render(request, "login.html", {"user": None, "error": "This account is deactivated. Ask your admin."},
                      status_code=403)
    if u.approval_status == "rejected":
        return render(request, "login.html", {"user": None, "error": "This account was not approved. Ask your admin."},
                      status_code=403)
    login_user(request, u)
    return RedirectResponse(_landing(u), status_code=303)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request):
    logout_user(request)
    return RedirectResponse("/login", status_code=303)
