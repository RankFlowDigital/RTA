"""Admin-only pages. Every route depends on require_admin."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import hash_password, require_admin, validate_password_strength, verify_csrf
from ..config import settings
from ..database import get_db
from ..models import (APPROVAL_APPROVED, APPROVAL_PENDING, APPROVAL_REJECTED, CORRECTION_KINDS, CURRENCIES,
                      EMPLOYMENT_TYPES, EXCEPTION_KINDS, OUTAGE_KINDS, PAY_BASES, PAYMENT_ROUTES, PAYOUT_FREQUENCIES, ROLE_ADMIN, ROLE_EMPLOYEE,
                      TIMEZONE_LABELS, BreakEvent, CorrectionRequest, DayException, Invite, Outage, PaymentReport, PayRate,
                      ScheduleVersion, User, WorkSession)
from ..services import (absences, additional_work, attendance, clear_dates, devices, audit, corrections, deadline, exports, invites, mdns, overrides, payment_report, payroll,
                        online_access, recovery, retention, system_log)
from ..services import schedule as sched_svc
from ..services.attendance import ActionError
from ..services.timeutil import (from_db, local_date, local_datetime, now_utc, parse_date, parse_time, to_db,
                                 to_local)
from ..templating import flash, render

def _today(now=None):
    """Calendar date on the admin PC (SERVER_TIMEZONE), not UTC."""
    from zoneinfo import ZoneInfo
    from ..config import settings as _s
    return (now or now_utc()).astimezone(ZoneInfo(_s.SERVER_TIMEZONE)).date()


router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


def _emp(db: Session, emp_id: int) -> User:
    u = db.get(User, emp_id)
    if u is None or u.role != ROLE_EMPLOYEE:
        raise HTTPException(404, "Employee not found.")
    return u


def _invite_base(request: Request) -> str:
    """Base URL for invite links: the online address when PUBLIC_BASE_URL is set, otherwise the address of the
    page the admin is on (the LAN IP instead of localhost, so it works from employee devices)."""
    if settings.PUBLIC_BASE_URL:
        return settings.PUBLIC_BASE_URL
    host = request.url.hostname or "localhost"
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    if host in ("localhost", "127.0.0.1", "::1"):
        ip = invites.lan_ip()
        if ip:
            host = ip
    default_port = 443 if request.url.scheme == "https" else 80
    return f"{request.url.scheme}://{host}" + ("" if port == default_port else f":{port}")


def _sync_online_access(request: Request, db: Session) -> None:
    """After a change to who may sign in, update the Cloudflare allow-list (only when configured in .env).
    A failed update never undoes the change in RTA; the admin sees a warning and can press 'Update now'."""
    if not online_access.sync_configured():
        return
    ok, msg = online_access.sync(db)
    db.commit()
    if not ok:
        flash(request, f"Online access list not updated: {msg}", "error")


def _back(request: Request, default: str) -> RedirectResponse:
    ref = request.headers.get("referer", "")
    return RedirectResponse(ref if ref.startswith(str(request.base_url).rstrip("/")) else default, status_code=303)


# ---------------------------------------------------------------- dashboard

@router.get("")
def dashboard(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    now = now_utc()
    employees = sched_svc.active_employees(db)
    rows = [(e, attendance.today_for(db, e, now=now)) for e in employees]
    # Currently clocked in (not on break), first to clock in first.
    working = [e for e, d in sorted(((e, d) for e, d in rows if d.status == "working"), key=lambda r: r[1].clock_in)]
    working_rows = [(e, d) for e, d in sorted(((e, d) for e, d in rows if d.status == "working"),
                                              key=lambda r: r[1].clock_in)]
    on_break = [e for e, d in rows if d.status == "on_break"]
    # On break: first to start their (current) break first.
    on_break_rows = sorted(((e, d) for e, d in rows if d.status == "on_break"),
                           key=lambda r: (r[1].open_break_started or r[1].clock_in))
    late = sorted(((e, d) for e, d in rows if d.late_minutes > 0), key=lambda r: r[1].clock_in)
    absent = [e for e, d in rows if d.absent]
    absent_rows = [(e, d) for e, d in rows if d.absent]
    total_late = sum(d.late_minutes for _, d in rows)
    total_unpaid = sum(d.breaks.unpaid for _, d in rows)
    pend = corrections.pending(db)
    pending_accounts = sched_svc.pending_employees(db)
    anchor = payroll.get_anchor(db)
    period = summary = None
    if anchor:
        period = payroll.period_for(anchor, _today(now))
        _, totals = payroll.compute_period(db, period[0], period[1], now=now, employees=employees)
        # Live figure: open sessions are valued as if the employee clocked out right now.
        net_by_cur = payroll.live_period_net(db, period[0], period[1], employees, now=now)
        summary = dict(net_by_cur=net_by_cur,
                       days=sum(t["days_worked"] for t in totals.values()),
                       absences=sum(t["absences"] for t in totals.values()),
                       late=sum(t["late_minutes"] for t in totals.values()),
                       report=payroll.get_report(db, *period))
    return render(request, "admin/dashboard.html", {
        "user": user, "rows": rows, "working": working, "working_rows": working_rows, "on_break": on_break,
        "on_break_rows": on_break_rows, "late": late, "absent": absent, "absent_rows": absent_rows,
        "total_late": total_late, "total_unpaid": total_unpaid, "pending": pend, "anchor": anchor,
        "period": period, "summary": summary, "employee_count": len(employees),
        "pending_accounts": pending_accounts, "currencies": CURRENCIES,
        "outages": [(o, json.loads(o.details_json or "{}")) for o in recovery.unacknowledged(db)],
        "outage_review": [(e, d) for e, d in rows if d.needs_outage_review]})


# ---------------------------------------------------------------- employees

@router.get("/employees")
def employees(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    emps = sched_svc.all_employees(db)
    info = {e.id: (sched_svc.current_schedule(db, e.id), sched_svc.rate_for(db, e.id, _today())) for e in emps}
    now = now_utc()
    inv_rows = [(i, invites.invite_status(i, now), from_db(i.expires_at)) for i in invites.list_invites(db)]
    names = {u.id: u.full_name for u in db.execute(select(User)).scalars()}
    return render(request, "admin/employees.html", {
        "user": user, "employees": emps, "info": info, "today": _today(now).isoformat(),
        "pending": sched_svc.pending_employees(db), "invites": inv_rows,
        "pending_devices": {p.id: devices.pending_for_user(db, p.id) for p in sched_svc.pending_employees(db)}, "invite_base": _invite_base(request),
        "names": names, "currencies": CURRENCIES, "tz_labels": TIMEZONE_LABELS,
        "new_invite": request.session.pop("new_invite", None), "default_schedule": sched_svc.get_default_schedule(db),
        "online": {"emails": online_access.allowed_emails(db), "missing": online_access.missing_email(db),
                   "admins": list(db.execute(select(User).where(User.role == ROLE_ADMIN).order_by(User.id)).scalars()),
                   "sync": online_access.sync_configured(), "status": online_access.last_status(db),
                   "public": settings.PUBLIC_BASE_URL}})


@router.post("/online-access/admin-email", dependencies=[Depends(verify_csrf)])
def online_admin_email(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                       admin_id: int = Form(...), email: str = Form("")):
    a = db.get(User, admin_id)
    if a is None or a.role != ROLE_ADMIN:
        raise HTTPException(404, "Admin not found.")
    old = a.email or ""
    try:
        if online_access.set_user_email(db, a, email):
            audit.record(db, user, None, "user", a.id, "email", old, a.email or "", "Online sign-in email (admin)")
        db.commit()
        flash(request, "Admin email saved.")
        _sync_online_access(request, db)
    except online_access.EmailError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return RedirectResponse("/admin/employees#online-access", status_code=303)


@router.post("/online-access/sync", dependencies=[Depends(verify_csrf)])
def online_sync(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    if not online_access.sync_configured():
        flash(request, "Automatic Cloudflare update is not set up yet (CF_API_TOKEN, CF_ACCOUNT_ID, "
                       "CF_ACCESS_POLICY_ID in .env).", "error")
    else:
        ok, msg = online_access.sync(db)
        db.commit()
        flash(request, msg, "ok" if ok else "error")
    return RedirectResponse("/admin/employees#online-access", status_code=303)


# ---------------------------------------------------------------- invites & approval

@router.post("/invites/create", dependencies=[Depends(verify_csrf)])
def invite_create(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                  note: str = Form(""), email: str = Form("")):
    try:
        em = online_access.normalize_email(email)
    except online_access.EmailError as ex:
        flash(request, str(ex), "error")
        return RedirectResponse("/admin/employees#invites", status_code=303)
    inv = invites.create_invite(db, user, note)
    inv.email = em
    audit.record(db, user, None, "invite", inv.id, "create", "", f"invite for '{inv.note}' (24h)"
                 + (f" email {em}" if em else ""), "Invite link created")
    db.commit()
    request.session["new_invite"] = inv.token
    flash(request, "Invite link created. Copy it and send it to the employee; it expires in 24 hours.")
    if em:
        _sync_online_access(request, db)
    return RedirectResponse("/admin/employees#invites", status_code=303)


@router.post("/invites/{inv_id}/revoke", dependencies=[Depends(verify_csrf)])
def invite_revoke(inv_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    inv = db.get(Invite, inv_id)
    if inv is None:
        raise HTTPException(404, "Invite not found.")
    invites.revoke(db, inv)
    audit.record(db, user, None, "invite", inv.id, "revoked", "", "true", "Invite link cancelled")
    db.commit()
    flash(request, "Invite link cancelled.")
    if inv.email:
        _sync_online_access(request, db)
    return RedirectResponse("/admin/employees#invites", status_code=303)


@router.post("/employees/{emp_id}/approve", dependencies=[Depends(verify_csrf)])
async def employee_approve(emp_id: int, request: Request, user: User = Depends(require_admin),
                           db: Session = Depends(get_db)):
    """Approve a pending account and set schedule + pay in one step."""
    e = _emp(db, emp_id)
    if e.approval_status != APPROVAL_PENDING:
        flash(request, "This account is not pending approval.", "error")
        return RedirectResponse(f"/admin/employees/{emp_id}/settings", status_code=303)
    form = await request.form()
    try:
        workdays = ",".join(sorted({str(int(x)) for x in form.getlist("workdays")}))
        tz = form.get("timezone", "Asia/Manila")
        if form.get("use_default_schedule") != "1":
            if not workdays:
                raise ValueError("Select at least one workday.")
            if tz not in settings.SUPPORTED_TIMEZONES:
                raise ValueError("Unsupported timezone.")
        eff = parse_date(form.get("effective_from", ""))
        use_default = form.get("use_default_schedule") == "1"
        dflt = sched_svc.get_default_schedule(db)
        if not use_default:
            sv = sched_svc.add_schedule_version(
                db, e.id, eff, timezone=tz, start_time=parse_time(form.get("start_time", dflt["start_time"])),
                end_time=parse_time(form.get("end_time", dflt["end_time"])), workdays=workdays,
                grace_minutes=int(form.get("grace_minutes", str(dflt["grace_minutes"])) or 0))
        pr = sched_svc.add_pay_rate(db, e.id, eff, form.get("pay_type", "daily"), Decimal(form.get("rate", "0") or "0"),
                                    form.get("currency", "PHP"))
        e.approval_status, e.is_active = APPROVAL_APPROVED, True
        audit.record(db, user, e, "user", e.id, "approval_status", "pending", "approved",
                     form.get("reason") or "Account approved")
        dev_ok = devices.approve_pending_for_user(db, e.id, user.full_name, devices.client_ip(request))
        if use_default:
            audit.record(db, user, e, "schedule_version", None, "schedule", "", "follows global default schedule",
                         "Set at approval")
        else:
            audit.record(db, user, e, "schedule_version", sv.id, "schedule", "",
                         f"from {eff}: {sv.start_time}-{sv.end_time} {tz} days={workdays} grace={sv.grace_minutes}",
                         "Set at approval")
        audit.record(db, user, e, "pay_rate", pr.id, "rate", "", f"from {eff}: {pr.pay_type} {pr.currency} {pr.rate}",
                     "Set at approval")
        db.commit()
        flash(request, f"{e.full_name} approved. They can now log in and clock in."
                       + (f" {dev_ok} device(s) approved with the account." if dev_ok else ""))
        _sync_online_access(request, db)
    except (ValueError, InvalidOperation) as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return RedirectResponse(f"/admin/employees/{emp_id}/settings", status_code=303)


@router.post("/employees/{emp_id}/reject", dependencies=[Depends(verify_csrf)])
def employee_reject(emp_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                    reason: str = Form("")):
    e = _emp(db, emp_id)
    if e.approval_status != APPROVAL_PENDING:
        flash(request, "This account is not pending approval.", "error")
        return RedirectResponse("/admin/employees", status_code=303)
    e.approval_status, e.is_active = APPROVAL_REJECTED, False
    audit.record(db, user, e, "user", e.id, "approval_status", "pending", "rejected", reason or "Account rejected")
    for dev in devices.pending_for_user(db, e.id):
        devices.reject(db, dev, user.full_name, "account rejected", devices.client_ip(request))
    db.commit()
    flash(request, f"{e.full_name} rejected; they can no longer log in.")
    _sync_online_access(request, db)
    return RedirectResponse("/admin/employees", status_code=303)


@router.post("/employees/create", dependencies=[Depends(verify_csrf)])
def employee_create(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                    full_name: str = Form(...), username: str = Form(...), password: str = Form(...),
                    timezone: str = Form("Asia/Manila"), start_time: str = Form("09:00"), end_time: str = Form("17:30"),
                    pay_type: str = Form("daily"), currency: str = Form("PHP"), rate: str = Form("0"),
                    effective_from: str = Form(""), use_default_schedule: str = Form(""), email: str = Form("")):
    username = username.strip().lower()
    err = validate_password_strength(password)
    if not err:
        try:
            email = online_access.normalize_email(email)
        except online_access.EmailError as ex:
            err = str(ex)
    if not err and db.execute(select(User.id).where(User.username == username)).first():
        err = "Username already exists."
    if timezone not in settings.SUPPORTED_TIMEZONES and use_default_schedule != "1":
        err = "Unsupported timezone."
    if err:
        flash(request, err, "error")
        return RedirectResponse("/admin/employees", status_code=303)
    try:
        eff = parse_date(effective_from) if effective_from else _today()
        u = User(username=username, full_name=full_name.strip(), role=ROLE_EMPLOYEE,
                 password_hash=hash_password(password), is_active=True, created_at=to_db(now_utc()))
        db.add(u)
        db.flush()
        if email:
            online_access.set_user_email(db, u, email)
        dflt = sched_svc.get_default_schedule(db)
        if use_default_schedule != "1":
            sched_svc.add_schedule_version(db, u.id, eff, timezone=timezone, start_time=parse_time(start_time),
                                           end_time=parse_time(end_time), workdays=dflt["workdays"],
                                           grace_minutes=int(dflt["grace_minutes"]),
                                           standard_paid_minutes=int(dflt["standard_paid_minutes"]),
                                           break_allowance_minutes=int(dflt["break_allowance_minutes"]),
                                           paid_break_minutes=int(dflt["paid_break_minutes"]))
        sched_svc.add_pay_rate(db, u.id, eff, pay_type, Decimal(rate or "0"), currency)
        audit.record(db, user, u, "user", u.id, "create", "", f"{u.full_name} ({u.username})"
                     + (" — follows global default schedule" if use_default_schedule == "1" else ""), "Employee created")
        db.commit()
        flash(request, f"Employee {u.full_name} created.")
        if email:
            _sync_online_access(request, db)
    except (ValueError, InvalidOperation) as e:
        db.rollback()
        flash(request, str(e) or "Invalid input.", "error")
    return RedirectResponse("/admin/employees", status_code=303)


@router.post("/employees/{emp_id}/edit", dependencies=[Depends(verify_csrf)])
def employee_edit(emp_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                  full_name: str = Form(...), username: str = Form(...), reason: str = Form(""),
                  email: str | None = Form(None)):
    e = _emp(db, emp_id)
    username = username.strip().lower()
    email_changed = False
    try:
        if username != e.username and db.execute(select(User.id).where(User.username == username)).first():
            raise ValueError("Username already exists.")
        changes = []
        if e.full_name != full_name.strip():
            audit.record(db, user, e, "user", e.id, "full_name", e.full_name, full_name.strip(), reason or "Profile edit")
            e.full_name = full_name.strip()
            changes.append("name")
        if e.username != username:
            audit.record(db, user, e, "user", e.id, "username", e.username, username, reason or "Profile edit")
            e.username = username
            changes.append("username")
        if email is not None:
            old_email = e.email or ""
            if online_access.set_user_email(db, e, email):
                audit.record(db, user, e, "user", e.id, "email", old_email, e.email or "", reason or "Online sign-in email")
                changes.append("email")
                email_changed = True
        db.commit()
        flash(request, "Employee updated." if changes else "No changes.")
        if email_changed:
            _sync_online_access(request, db)
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return RedirectResponse(f"/admin/employees/{emp_id}/settings", status_code=303)


@router.post("/employees/{emp_id}/password", dependencies=[Depends(verify_csrf)])
def employee_password(emp_id: int, request: Request, user: User = Depends(require_admin),
                      db: Session = Depends(get_db), password: str = Form(...)):
    e = _emp(db, emp_id)
    err = validate_password_strength(password)
    if err:
        flash(request, err, "error")
    else:
        e.password_hash = hash_password(password)
        audit.record(db, user, e, "user", e.id, "password", "(hidden)", "(reset)", "Password reset by admin")
        db.commit()
        flash(request, f"Password reset for {e.full_name}.")
    return _back(request, "/admin/employees")


@router.post("/employees/{emp_id}/toggle", dependencies=[Depends(verify_csrf)])
def employee_toggle(emp_id: int, request: Request, user: User = Depends(require_admin),
                    db: Session = Depends(get_db), reason: str = Form("")):
    e = _emp(db, emp_id)
    new = not e.is_active
    audit.record(db, user, e, "user", e.id, "is_active", e.is_active, new,
                 reason or ("Reactivated" if new else "Deactivated"))
    e.is_active = new
    ended = 0
    if not new:
        # A deactivated person keeps no approved device and no live session.
        ended = devices.revoke_all_for_user(db, e.id, user.full_name, "account deactivated")
    db.commit()
    flash(request, f"{e.full_name} {'reactivated' if new else 'deactivated'}."
                   + (f" {ended} approved device(s) revoked." if ended else ""))
    if e.email:
        _sync_online_access(request, db)
    return _back(request, "/admin/employees")


# ---------------------------------------------------------------- schedule / rate settings

@router.get("/employees/{emp_id}/settings")
def employee_settings(emp_id: int, request: Request, user: User = Depends(require_admin),
                      db: Session = Depends(get_db)):
    e = _emp(db, emp_id)
    scheds = list(db.execute(select(ScheduleVersion).where(ScheduleVersion.user_id == e.id)
                             .order_by(ScheduleVersion.effective_from.desc(), ScheduleVersion.id.desc())).scalars())
    rates = list(db.execute(select(PayRate).where(PayRate.user_id == e.id)
                            .order_by(PayRate.effective_from.desc(), PayRate.id.desc())).scalars())
    excs = list(db.execute(select(DayException).where(DayException.user_id == e.id)
                           .order_by(DayException.date.desc()).limit(60)).scalars())
    return render(request, "admin/employee_settings.html", {
        "user": user, "emp": e, "schedules": scheds, "rates": rates, "current": sched_svc.current_schedule(db, e.id),
        "exceptions": excs, "exception_kinds": EXCEPTION_KINDS, "today": _today().isoformat(),
        "weekdays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "currencies": CURRENCIES,
        "tz_labels": TIMEZONE_LABELS, "default_grace": sched_svc.get_setting(db, "default_grace_minutes", "0"),
        "default_schedule": sched_svc.get_default_schedule(db),
        "on_default": not sched_svc.has_individual_schedule(db, e.id),
        "pp": payment_report.profile_or_default(db, e.id), "employment_types": EMPLOYMENT_TYPES,
        "payout_frequencies": PAYOUT_FREQUENCIES, "pay_bases": PAY_BASES, "payment_routes": PAYMENT_ROUTES})


@router.post("/employees/{emp_id}/schedule", dependencies=[Depends(verify_csrf)])
async def employee_schedule(emp_id: int, request: Request, user: User = Depends(require_admin),
                            db: Session = Depends(get_db)):
    e = _emp(db, emp_id)
    form = await request.form()
    try:
        workdays = ",".join(sorted({str(int(x)) for x in form.getlist("workdays")}))
        if not workdays:
            raise ValueError("Select at least one workday.")
        tz = form.get("timezone", "Asia/Manila")
        if tz not in settings.SUPPORTED_TIMEZONES:
            raise ValueError("Unsupported timezone.")
        eff = parse_date(form.get("effective_from", ""))
        sv = sched_svc.add_schedule_version(
            db, e.id, eff, timezone=tz, start_time=parse_time(form.get("start_time", "09:00")),
            end_time=parse_time(form.get("end_time", "17:30")), workdays=workdays,
            grace_minutes=int(form.get("grace_minutes", "0") or 0),
            standard_paid_minutes=int(form.get("standard_paid_minutes", "480") or 480),
            break_allowance_minutes=int(form.get("break_allowance_minutes", "90") or 90),
            paid_break_minutes=int(form.get("paid_break_minutes", "30") or 30))
        audit.record(db, user, e, "schedule_version", sv.id, "schedule", "",
                     f"from {eff}: {sv.start_time}-{sv.end_time} {tz} days={workdays} grace={sv.grace_minutes}",
                     form.get("reason") or "New schedule version")
        db.commit()
        flash(request, f"Schedule version effective {eff} saved. Past days keep their old schedule.")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid schedule input.", "error")
    return RedirectResponse(f"/admin/employees/{emp_id}/settings", status_code=303)


@router.post("/employees/{emp_id}/rate", dependencies=[Depends(verify_csrf)])
def employee_rate(emp_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                  effective_from: str = Form(...), pay_type: str = Form(...), rate: str = Form(...),
                  currency: str = Form("PHP"), reason: str = Form("")):
    e = _emp(db, emp_id)
    try:
        eff = parse_date(effective_from)
        pr = sched_svc.add_pay_rate(db, e.id, eff, pay_type, Decimal(rate), currency)
        audit.record(db, user, e, "pay_rate", pr.id, "rate", "", f"from {eff}: {pay_type} {pr.currency} {pr.rate}",
                     reason or "New pay rate version")
        db.commit()
        flash(request, f"Rate effective {eff} saved. Earlier days keep the earlier rate.")
    except (ValueError, InvalidOperation) as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid rate.", "error")
    return RedirectResponse(f"/admin/employees/{emp_id}/settings", status_code=303)


@router.post("/employees/{emp_id}/exception", dependencies=[Depends(verify_csrf)])
def employee_exception(emp_id: int, request: Request, user: User = Depends(require_admin),
                       db: Session = Depends(get_db), date_str: str = Form(..., alias="date"),
                       kind: str = Form(...), note: str = Form(""), reason: str = Form("")):
    e = _emp(db, emp_id)
    try:
        d = parse_date(date_str)
        deadline.assert_open(db, e, d, actor=user)
        if kind == "remove":
            ex = sched_svc.exception_for(db, e.id, d)
            if ex:
                audit.record(db, user, e, "day_exception", ex.id, "kind", ex.kind, "(removed)", reason or "Exception removed")
                db.delete(ex)
        else:
            if kind not in EXCEPTION_KINDS:
                raise ValueError("Unknown exception kind.")
            ex = sched_svc.exception_for(db, e.id, d)
            old = ex.kind if ex else ""
            if ex:
                ex.kind, ex.note = kind, note.strip()
            else:
                ex = DayException(user_id=e.id, date=d, kind=kind, note=note.strip(), created_by_id=user.id,
                                  created_at=to_db(now_utc()))
                db.add(ex)
                db.flush()
            audit.record(db, user, e, "day_exception", ex.id, "kind", old, kind, reason or note or "Day exception set")
            if kind != "working_day":
                absences.clear_absence(db, e.id, d)
        db.commit()
        flash(request, f"Day exception for {d} saved.")
    except ValueError as ex_:
        db.rollback()
        flash(request, str(ex_) or "Invalid input.", "error")
    return _back(request, f"/admin/employees/{emp_id}/settings")


# ---------------------------------------------------------------- attendance review

@router.get("/attendance")
def attendance_review(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                      employee_id: int = 0, start: str = "", end: str = ""):
    emps = sched_svc.all_employees(db)
    today = _today()
    try:
        d_end = parse_date(end) if end else today
        d_start = parse_date(start) if start else d_end - timedelta(days=6)
    except ValueError:
        d_end, d_start = today, today - timedelta(days=6)
    if d_start > d_end:
        d_start, d_end = d_end, d_start
    if (d_end - d_start).days > 62:
        d_start = d_end - timedelta(days=62)
    targets = [e for e in emps if e.id == employee_id] if employee_id else emps
    blocks, locked = [], {}
    for e in targets:
        days = attendance.days_in_range(db, e, d_start, d_end)
        blocks.append((e, list(reversed(days))))
        for d in days:
            locked[(e.id, d.date)] = deadline.is_locked(db, e, d.date)
    return render(request, "admin/attendance.html", {
        "user": user, "employees": emps, "employee_id": employee_id, "start": d_start.isoformat(),
        "end": d_end.isoformat(), "blocks": blocks, "exception_kinds": EXCEPTION_KINDS, "locked": locked,
        "locked_message": deadline.LOCKED_MESSAGE})


@router.post("/attendance/session/{session_id}/edit", dependencies=[Depends(verify_csrf)])
def session_edit(session_id: int, request: Request, user: User = Depends(require_admin),
                 db: Session = Depends(get_db), clock_in: str = Form(""), clock_out: str = Form(""),
                 reason: str = Form("")):
    s = db.get(WorkSession, session_id)
    if s is None:
        raise HTTPException(404, "Session not found.")
    e = _emp(db, s.user_id)
    try:
        deadline.assert_open(db, e, s.work_date, actor=user)
        if not reason.strip():
            raise ValueError("A reason is required to edit attendance.")
        tz = s.timezone
        new_in = to_db(local_datetime(s.work_date, parse_time(clock_in), tz)) if clock_in.strip() else s.clock_in_utc
        new_out = (to_db(local_datetime(s.work_date, parse_time(clock_out), tz)) if clock_out.strip()
                   else None)
        if new_out is not None and new_out <= new_in:
            raise ValueError("Clock-out must be after clock-in.")
        for b in s.breaks:
            if b.start_utc < new_in or (new_out and b.end_utc and b.end_utc > new_out):
                raise ValueError("Times conflict with a recorded break; edit the break first.")
        reason, hist = _hist_reason(db, s.work_date, reason.strip())
        if new_in != s.clock_in_utc:
            audit.record(db, user, e, "work_session", s.id, "clock_in", _f(s.clock_in_utc, tz), _f(new_in, tz), reason)
            s.clock_in_utc = new_in
        if new_out != s.clock_out_utc:
            audit.record(db, user, e, "work_session", s.id, "clock_out", _f(s.clock_out_utc, tz), _f(new_out, tz), reason)
            s.clock_out_utc = new_out
        db.commit()
        flash(request, "Attendance record updated and logged." + hist, "warn" if hist else "ok")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid time.", "error")
    return _back(request, "/admin/attendance")


@router.post("/attendance/session/{session_id}/reopen", dependencies=[Depends(verify_csrf)])
def session_reopen(session_id: int, request: Request, user: User = Depends(require_admin),
                   db: Session = Depends(get_db), reason: str = Form("")):
    """Admin status override: put an accidentally clocked-out employee back to Clocked in / Working."""
    s = db.get(WorkSession, session_id)
    if s is None:
        raise HTTPException(404, "Session not found.")
    e = _emp(db, s.user_id)
    try:
        overrides.reopen_shift(db, user, e, s, reason)
        db.commit()
        flash(request, f"{e.full_name} is back to Clocked in / Working. The override was logged.")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return _back(request, "/admin")


@router.post("/attendance/session/create", dependencies=[Depends(verify_csrf)])
def session_create(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                   employee_id: int = Form(...), work_date: str = Form(...), clock_in: str = Form(...),
                   clock_out: str = Form(""), reason: str = Form("")):
    e = _emp(db, employee_id)
    try:
        if not reason.strip():
            raise ValueError("A reason is required.")
        d = parse_date(work_date)
        deadline.assert_open(db, e, d, actor=user)
        sched = sched_svc.schedule_for(db, e.id, d) or sched_svc.current_schedule(db, e.id)
        tz = sched.timezone if sched else "Asia/Manila"
        if db.execute(select(WorkSession.id).where(WorkSession.user_id == e.id, WorkSession.work_date == d)).first():
            raise ValueError("A record already exists for that date; edit it instead.")
        cin = to_db(local_datetime(d, parse_time(clock_in), tz))
        cout = to_db(local_datetime(d, parse_time(clock_out), tz)) if clock_out.strip() else None
        if cout is not None and cout <= cin:
            raise ValueError("Clock-out must be after clock-in.")
        s = WorkSession(user_id=e.id, work_date=d, timezone=tz, clock_in_utc=cin, clock_out_utc=cout,
                        source="admin", created_at=to_db(now_utc()))
        db.add(s)
        db.flush()
        reason, hist = _hist_reason(db, d, reason.strip())
        audit.record(db, user, e, "work_session", s.id, "create", "", f"in {_f(cin, tz)} out {_f(cout, tz)}", reason)
        absences.clear_absence(db, e.id, d)
        db.commit()
        flash(request, "Attendance record created and logged." + hist, "warn" if hist else "ok")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return _back(request, "/admin/attendance")


# ---------------------------------------------------------------- additional work (admin only)

def _opt_time(v: str):
    return parse_time(v) if (v or "").strip() else None


def _additional_ctx(request, user, db, employee_id: int, start: str, end: str, period: str):
    emps = sched_svc.all_employees(db)
    anchor = payroll.get_anchor(db)
    today = _today()
    periods = payroll.periods_around(anchor, today, back=6, forward=0) if anchor else []
    ctx = {"user": user, "employees": emps, "employee_id": employee_id, "periods": periods, "period": period,
           "start": start, "end": end, "emp": None, "days": [], "max_dates": additional_work.MAX_DATES}
    if period:
        try:
            a, b = period.split("|")
            start, end = a, b
        except ValueError:
            pass
    if employee_id and start:
        e = _emp(db, employee_id)
        d1 = parse_date(start)
        d2 = parse_date(end) if end else d1
        if d2 < d1:
            d1, d2 = d2, d1
        if (d2 - d1).days >= additional_work.MAX_DATES:
            d2 = d1 + timedelta(days=additional_work.MAX_DATES - 1)
        sched = sched_svc.schedule_for(db, e.id, d1) or sched_svc.current_schedule(db, e.id)
        ctx.update(emp=e, start=d1.isoformat(), end=d2.isoformat(),
                   days=additional_work.candidate_days(db, e, d1, d2),
                   default_in=sched.start_time.strftime("%H:%M") if sched else "",
                   default_out=sched.end_time.strftime("%H:%M") if sched else "")
    return ctx


@router.get("/attendance/additional")
def additional_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                    employee_id: int = 0, start: str = "", end: str = "", period: str = ""):
    try:
        ctx = _additional_ctx(request, user, db, employee_id, start, end, period)
    except ValueError as ex:
        flash(request, str(ex) or "Invalid date.", "error")
        return RedirectResponse("/admin/attendance/additional", status_code=303)
    return render(request, "admin/additional_work.html", ctx)


@router.post("/attendance/additional", dependencies=[Depends(verify_csrf)])
async def additional_submit(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    form = await request.form()
    action = form.get("action", "review")
    employee_id = int(form.get("employee_id") or 0)
    start, end = form.get("start", ""), form.get("end", "")
    e = _emp(db, employee_id)
    vals = dict(clock_in=form.get("clock_in", ""), clock_out=form.get("clock_out", ""),
                break_start=form.get("break_start", ""), break_end=form.get("break_end", ""),
                reason=form.get("reason", ""))
    try:
        dates = additional_work.parse_dates(form.getlist("dates"))
        if not dates:
            raise ValueError("Tick at least one date that was actually worked.")
        cin, cout = parse_time(vals["clock_in"]), parse_time(vals["clock_out"])
        bs, be = _opt_time(vals["break_start"]), _opt_time(vals["break_end"])
        if not vals["reason"].strip():
            raise ValueError("A reason is required.")
        signature = additional_work.signature(dates, vals)
        if action == "save":
            if form.get("reviewed", "") != signature:
                raise ValueError("The dates or times changed after the review. Press 'Review entries' again, then save.")
            saved, skipped = additional_work.save(db, user, e, dates, cin, cout, bs, be, vals["reason"],
                                                  form.get("token", ""))
            db.commit()
            mins = sum(x.work_minutes for x in saved)
            msg = (f"Additional work saved for {e.full_name}: {len(saved)} date(s), "
                   f"{mins // 60}h {mins % 60:02d}m worked. Logged in the audit trail.")
            if skipped:
                msg += f" Skipped {len(skipped)} conflicting date(s): " + ", ".join(str(x.date) for x in skipped) + "."
            if any(payroll.finalized_report_for(db, x.date) for x in saved):
                msg += " Some dates are in a finalized payroll period: that snapshot is unchanged (see 'Changed after finalization' on the payroll page)."
            flash(request, msg, "warn" if skipped else "ok")
            return RedirectResponse(f"/admin/attendance?employee_id={e.id}&start={dates[0]}&end={dates[-1]}",
                                    status_code=303)
        entries = additional_work.plan(db, e, dates, cin, cout, bs, be)
        ctx = _additional_ctx(request, user, db, employee_id, start, end, "")
        ok = [x for x in entries if x.ok]
        ctx.update(entries=entries, selected={d.isoformat() for d in dates}, vals=vals,
                   token=additional_work.new_token(), reviewed=signature, ok_count=len(ok),
                   ok_work=sum(x.work_minutes for x in ok), ok_payable=sum(x.payable_minutes for x in ok),
                   ok_overtime=sum(x.overtime_minutes for x in ok))
        return render(request, "admin/additional_work.html", ctx)
    except (ValueError, ActionError) as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
        q = f"employee_id={employee_id}&start={start}&end={end}"
        return RedirectResponse(f"/admin/attendance/additional?{q}", status_code=303)


@router.post("/attendance/break/{break_id}/edit", dependencies=[Depends(verify_csrf)])
def break_edit(break_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
               start: str = Form(""), end: str = Form(""), reason: str = Form(""), delete: str = Form("")):
    b = db.get(BreakEvent, break_id)
    if b is None:
        raise HTTPException(404, "Break not found.")
    s = b.session
    e = _emp(db, s.user_id)
    tz = s.timezone
    try:
        deadline.assert_open(db, e, s.work_date, actor=user)
        if not reason.strip():
            raise ValueError("A reason is required to edit a break.")
        reason, hist = _hist_reason(db, s.work_date, reason.strip())
        if delete == "1":
            audit.record(db, user, e, "break_event", b.id, "delete", f"{_f(b.start_utc, tz)} - {_f(b.end_utc, tz)}",
                         "(deleted)", reason)
            db.delete(b)
        else:
            new_start = to_db(local_datetime(s.work_date, parse_time(start), tz)) if start.strip() else b.start_utc
            new_end = to_db(local_datetime(s.work_date, parse_time(end), tz)) if end.strip() else None
            if new_end is not None and new_end <= new_start:
                raise ValueError("Break end must be after break start.")
            if new_start < s.clock_in_utc or (s.clock_out_utc and new_end and new_end > s.clock_out_utc):
                raise ValueError("Break must be inside the work session.")
            if new_start != b.start_utc:
                audit.record(db, user, e, "break_event", b.id, "start", _f(b.start_utc, tz), _f(new_start, tz), reason)
                b.start_utc = new_start
            if new_end != b.end_utc:
                audit.record(db, user, e, "break_event", b.id, "end", _f(b.end_utc, tz), _f(new_end, tz), reason)
                b.end_utc = new_end
        db.commit()
        flash(request, "Break updated and logged." + hist, "warn" if hist else "ok")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid time.", "error")
    return _back(request, "/admin/attendance")


def _hist_reason(db: Session, d, reason: str) -> tuple[str, str]:
    """(audit reason, flash suffix) for an admin change on a date inside an already-finalized payroll period."""
    fin = payroll.finalized_report_for(db, d)
    if fin is None:
        return reason, ""
    return (reason + f" | Changed after payroll {fin.period_start}..{fin.period_end} was finalized (snapshot unchanged)",
            " " + payroll.finalized_note(db, d))


def _f(dt_utc, tz: str) -> str:
    return to_local(from_db(dt_utc), tz).strftime("%Y-%m-%d %H:%M") if dt_utc else ""


# ---------------------------------------------------------------- corrections

CORRECTION_STATUS_FILTERS = {"": "All statuses", "pending": "Awaiting approval", "processed": "Processed (any)",
                             "approved": "Approved", "rejected": "Rejected", "superseded": "Superseded"}
CORRECTIONS_PER_PAGE = 50


@router.get("/corrections")
def corrections_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                     employee_id: int = 0, status: str = "", page: int = 1, edit: int = 0):
    if status not in CORRECTION_STATUS_FILTERS:
        status = ""
    emps = sched_svc.all_employees(db)
    if employee_id and db.get(User, employee_id) is None:
        employee_id = 0
    reqs, total = corrections.list_requests(db, employee_id=employee_id, status=status, page=page,
                                            per_page=CORRECTIONS_PER_PAGE)
    pages = max(1, -(-total // CORRECTIONS_PER_PAGE))
    page = min(max(1, page), pages)
    if page > 1 and not reqs and total:
        reqs, total = corrections.list_requests(db, employee_id=employee_id, status=status, page=page,
                                                per_page=CORRECTIONS_PER_PAGE)
    names = {u.id: u.full_name for u in db.execute(select(User)).scalars()}
    expired = {r.id for r in reqs if r.status == "pending" and corrections.is_expired(db, r)}
    previews = {r.id: corrections.preview(db, r) for r in reqs if r.status == "pending"}
    editing = db.get(CorrectionRequest, edit) if edit else None
    qs = lambda p: "/admin/corrections?" + "&".join(  # noqa: E731
        f"{k}={v}" for k, v in (("employee_id", employee_id), ("status", status), ("page", p)) if v)
    return render(request, "admin/corrections.html", {
        "user": user, "requests": reqs, "names": names, "kinds": CORRECTION_KINDS, "previews": previews,
        "expired": expired, "locked_message": deadline.LOCKED_MESSAGE,
        "outage_kinds": OUTAGE_KINDS, "employees": emps, "today": _today().isoformat(),
        "employee_id": employee_id, "status": status, "status_filters": CORRECTION_STATUS_FILTERS,
        "page": page, "pages": pages, "total": total, "page_url": qs, "editing": editing})


@router.post("/corrections/create", dependencies=[Depends(verify_csrf)])
def corrections_create(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                       employee_id: int = Form(...), work_date: str = Form(...), kind: str = Form(...),
                       proposed_time: str = Form(...), reason: str = Form(...), approve_now: str = Form(""),
                       outage_kind: str = Form(""), edit_of: int = Form(0)):
    e = _emp(db, employee_id)
    try:
        d = parse_date(work_date)
        t = datetime.strptime(proposed_time.strip(), "%H:%M").time()
        if edit_of:
            orig = db.get(CorrectionRequest, edit_of)
            if orig is None or orig.user_id != e.id:
                raise ValueError("The correction being edited was not found for this employee.")
            if reason.strip() and not reason.strip().startswith(f"Admin edit of correction #{edit_of}"):
                reason = f"Admin edit of correction #{edit_of}: {reason.strip()}"
        cr = corrections.create_request(db, e, d, kind, datetime.combine(d, t), reason, created_by=user,
                                        outage_kind=outage_kind)
        if approve_now == "1":
            corrections.approve(db, cr, user, "Created and approved by admin")
        db.commit()
        hist = payroll.finalized_note(db, d) if approve_now == "1" else ""
        flash(request, "Correction request created" + (" and approved." if approve_now == "1" else ".")
              + (" " + hist if hist else ""), "warn" if hist else "ok")
        if edit_of:
            return RedirectResponse(f"/admin/corrections?employee_id={e.id}", status_code=303)
    except (ValueError, ActionError) as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return _back(request, "/admin/corrections")


@router.post("/corrections/{cr_id}/{decision}", dependencies=[Depends(verify_csrf)])
def corrections_decide(cr_id: int, decision: str, request: Request, user: User = Depends(require_admin),
                       db: Session = Depends(get_db), note: str = Form(""), verified_outage: str = Form("")):
    cr = db.get(CorrectionRequest, cr_id)
    if cr is None:
        raise HTTPException(404, "Request not found.")
    try:
        if decision == "approve":
            corrections.approve(db, cr, user, note)
            hist = payroll.finalized_note(db, cr.work_date)
            flash(request, f"Request #{cr.id} approved and applied." + (" " + hist if hist else ""),
                  "warn" if hist else "ok")
        elif decision == "reject":
            corrections.reject(db, cr, user, note)
            flash(request, f"Request #{cr.id} rejected.")
        else:
            raise ActionError("Unknown decision.")
        db.commit()
    except (ValueError, ActionError) as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return _back(request, "/admin/corrections")


# ---------------------------------------------------------------- payroll

@router.get("/payroll")
def payroll_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                 start: str = "", end: str = ""):
    anchor = payroll.get_anchor(db)
    if anchor is None:
        flash(request, "Set the payroll Friday in System settings first.", "error")
        return RedirectResponse("/admin/settings", status_code=303)
    today = _today()
    periods = payroll.periods_around(anchor, today)
    reports = {(r.period_start, r.period_end): r for r in payroll.list_reports(db)}
    ctx = {"user": user, "periods": periods, "reports": reports, "today": today, "anchor": anchor}
    if start and end:
        s, e = parse_date(start), parse_date(end)
        rep = payroll.get_report(db, s, e)
        if rep and rep.finalized:
            lines, totals, final = json.loads(rep.lines_json), json.loads(rep.totals_json), rep
            ctx["changed_after_final"] = payroll.changes_since_final(db, rep)
        else:
            lines, totals = payroll.compute_period(db, s, e)
            final = None
        lines, totals = _usd_display_order(db, lines, totals)
        ctx.update(sel=(s, e), lines=lines, totals=totals, final=final,
                   columns=exports.PAYROLL_COLUMNS, total_columns=exports.TOTAL_COLUMNS)
    return render(request, "admin/payroll.html", ctx)


def _usd_display_order(db: Session, lines: list[dict], totals: dict) -> tuple[list[dict], dict]:
    """Display-only ordering for the payroll page: USD contractors in the admin-set order first,
    then everyone else alphabetically. Stored data and exports are untouched."""
    order = payment_report.usd_display_order(db)
    def key(name: str, cur: str):
        usd = (cur or "") == "USD"
        return (0 if usd else 1, payment_report._order_index(name, order) if usd else 0, (name or "").lower())
    cur_by_name = {t.get("employee", ""): t.get("currency", "") for t in totals.values()}
    ordered_totals = dict(sorted(totals.items(), key=lambda kv: key(kv[1].get("employee", ""), kv[1].get("currency", ""))))
    ordered_lines = sorted(lines, key=lambda l: key(l.get("employee", ""), cur_by_name.get(l.get("employee", ""), l.get("currency", ""))))
    return ordered_lines, ordered_totals


@router.post("/payroll/finalize", dependencies=[Depends(verify_csrf)])
def payroll_finalize(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                     start: str = Form(...), end: str = Form(...)):
    s, e = parse_date(start), parse_date(end)
    if e > _today():
        flash(request, "You can only finalize a period that has ended.", "error")
        return RedirectResponse(f"/admin/payroll?start={s}&end={e}", status_code=303)
    rep = payroll.finalize_period(db, s, e, by=user.full_name)
    audit.record(db, user, None, "payroll_report", rep.id, "finalized", "", f"{s}..{e}", "Payroll finalized")
    system_log.log(db, f"Payroll {s}..{e} finalized by {user.full_name}.")
    db.commit()
    flash(request, f"Payroll {s} to {e} finalized. Files saved to exports/payroll/.")
    return RedirectResponse(f"/admin/payroll?start={s}&end={e}", status_code=303)


# ---------------------------------------------------------------- payment report (admin only)

def _pr_ctx(request, user, db, s, e, data=None, wise=None, rep=None):
    anchor = payroll.get_anchor(db)
    periods = payroll.periods_around(anchor, _today()) if anchor else []
    return {"user": user, "sel": (s, e), "periods": periods, "today": _today(), "data": data, "wise": wise or {},
            "rep": rep, "mel_wise_email": payment_report.mel_wise_email(db),
            "rep_lines": json.loads(rep.lines_json) if rep else [],
            "rep_summary": json.loads(rep.summary_json) if rep else {},
            "rep_wise": json.loads(rep.wise_json) if rep else {}}


def _wise_from_form(form) -> dict | None:
    keys = ("wise_rate", "wise_rate_at", "wise_fee", "wise_fee_currency", "usd_override", "override_reason")
    if not any((form.get(k) or "").strip() for k in ("wise_rate", "wise_fee")):
        return None
    w = {"rate": form.get("wise_rate", ""), "rate_at": form.get("wise_rate_at", ""), "fee": form.get("wise_fee", "0"),
         "fee_currency": form.get("wise_fee_currency", "USD"), "override": form.get("usd_override", ""),
         "override_reason": form.get("override_reason", "")}
    if not (w["rate_at"] or "").strip():
        w["rate_at"] = to_local(now_utc(), "Asia/Manila").strftime("%Y-%m-%d %H:%M") + " Asia/Manila"
    return w


@router.get("/payroll/payment-report")
def payment_report_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                        start: str = "", end: str = ""):
    anchor = payroll.get_anchor(db)
    if anchor is None:
        flash(request, "Set the payroll Friday in System settings first.", "error")
        return RedirectResponse("/admin/settings", status_code=303)
    if start and end:
        s, e = parse_date(start), parse_date(end)
    else:
        s, e = payroll.period_for(anchor, _today())
    rep = payment_report.get_for_period(db, s, e)
    if rep is not None and rep.status == "finalized":
        return RedirectResponse(f"/admin/payroll/payment-reports/{rep.id}", status_code=303)
    wise = json.loads(rep.wise_json).get("input") if rep else None   # reuse the draft's Wise inputs
    data = payment_report.build(db, s, e, wise=wise)
    form_wise = {"wise_rate": wise.get("rate", ""), "wise_rate_at": wise.get("rate_at", ""), "wise_fee": wise.get("fee", ""),
                 "wise_fee_currency": wise.get("fee_currency", "USD"), "usd_override": wise.get("override", ""),
                 "override_reason": wise.get("override_reason", "")} if wise else {}
    return render(request, "admin/payment_report.html", _pr_ctx(request, user, db, s, e, data, form_wise, rep))


@router.post("/payroll/payment-report", dependencies=[Depends(verify_csrf)])
async def payment_report_action(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    form = await request.form()
    s, e = parse_date(form.get("start", "")), parse_date(form.get("end", ""))
    action = form.get("action", "preview")
    wise = _wise_from_form(form)
    data = payment_report.build(db, s, e, wise=wise)
    form_wise = {k: form.get(k, "") for k in ("wise_rate", "wise_rate_at", "wise_fee", "wise_fee_currency",
                                              "usd_override", "override_reason")}
    if wise and not form_wise.get("wise_rate_at"):
        form_wise["wise_rate_at"] = wise["rate_at"]
    if action == "download":
        html_doc = payment_report.standalone_html(data)
        return HTMLResponse(html_doc, headers={"Content-Disposition": f'attachment; filename="payment_report_{s}_to_{e}.html"'})
    if action in ("save_draft", "finalize"):
        try:
            rep = payment_report.save(db, data, user, finalize=(action == "finalize"))
            audit.record(db, user, None, "payment_report", rep.id, "finalized" if action == "finalize" else "draft",
                         "", f"{s}..{e}", "Payment report finalized" if action == "finalize" else "Payment report draft saved")
            db.commit()
            if action == "finalize":
                flash(request, f"Payment report {s} to {e} finalized and saved as a permanent snapshot.")
                return RedirectResponse(f"/admin/payroll/payment-reports/{rep.id}", status_code=303)
            flash(request, "Draft saved. Nothing has been marked as paid.")
            rep = payment_report.get_for_period(db, s, e)
        except ValueError as ex:
            db.rollback()
            flash(request, str(ex), "error")
            rep = payment_report.get_for_period(db, s, e)
    else:
        rep = payment_report.get_for_period(db, s, e)
        if data["conversion_error"]:
            flash(request, data["conversion_error"], "error")
    return render(request, "admin/payment_report.html", _pr_ctx(request, user, db, s, e, data, form_wise, rep))


@router.get("/payroll/payment-reports")
def payment_reports_list(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    reps = payment_report.list_reports(db)
    return render(request, "admin/payment_reports.html", {"user": user, "reports": reps,
                                                          "summaries": {r.id: json.loads(r.summary_json) for r in reps}})


@router.get("/payroll/payment-reports/{rep_id}")
def payment_report_view(rep_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    rep = db.get(PaymentReport, rep_id)
    if rep is None:
        raise HTTPException(404, "Payment report not found.")
    ctx = _pr_ctx(request, user, db, rep.period_start, rep.period_end, rep=rep)
    ctx["clip"] = payment_report.clipboard(rep.content_text)   # display/copy spacing only; snapshot unchanged
    return render(request, "admin/payment_report_view.html", ctx)


@router.get("/payroll/payment-reports/{rep_id}/download")
def payment_report_download(rep_id: int, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    rep = db.get(PaymentReport, rep_id)
    if rep is None:
        raise HTTPException(404, "Payment report not found.")
    name = f"payment_report_{rep.period_start}_to_{rep.period_end}.html"
    return HTMLResponse(payment_report.standalone_html(rep), headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/payroll/payment-reports/{rep_id}/paid", dependencies=[Depends(verify_csrf)])
def payment_report_paid(rep_id: int, request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                        employee_id: str = Form("")):
    rep = db.get(PaymentReport, rep_id)
    if rep is None:
        raise HTTPException(404, "Payment report not found.")
    if rep.status != "finalized":
        flash(request, "Finalize the report before marking payments as paid.", "error")
        return RedirectResponse(f"/admin/payroll/payment-reports/{rep.id}", status_code=303)
    eid = int(employee_id) if employee_id.strip() else None
    payment_report.mark_paid(db, rep, user, employee_id=eid)
    audit.record(db, user, None, "payment_report", rep.id, "paid", "", f"employee {eid}" if eid else "all",
                 "Marked as paid by admin")
    db.commit()
    flash(request, "Marked as paid." if eid else "Whole report marked as paid.")
    return RedirectResponse(f"/admin/payroll/payment-reports/{rep.id}", status_code=303)


@router.post("/employees/{emp_id}/payment-profile", dependencies=[Depends(verify_csrf)])
async def employee_payment_profile(emp_id: int, request: Request, user: User = Depends(require_admin),
                                   db: Session = Depends(get_db)):
    e = _emp(db, emp_id)
    form = await request.form()
    try:
        p = payment_report.save_profile(db, e.id, form)
        audit.record(db, user, e, "payment_profile", e.id, "profile", "",
                     f"{p.employment_type}/{p.payout_frequency}/{p.pay_basis}/{p.payment_route}/include={p.include_in_report}",
                     (form.get("reason") or "").strip() or "Payment profile updated")
        db.commit()
        flash(request, "Payment profile saved (admin only).")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return RedirectResponse(f"/admin/employees/{e.id}/settings#payment", status_code=303)


@router.post("/settings/payment", dependencies=[Depends(verify_csrf)])
def settings_payment(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                     mel_wise_email: str = Form(""), usd_display_order: str = Form("")):
    old = payment_report.mel_wise_email(db)
    new = mel_wise_email.strip()
    sched_svc.set_setting(db, payment_report.MEL_WISE_KEY, new)
    if old != new:
        audit.record(db, user, None, "settings", None, payment_report.MEL_WISE_KEY, old, new, "Mel's Wise email changed")
    old_o = ", ".join(payment_report.usd_display_order(db))
    new_o = ", ".join(x.strip() for x in (usd_display_order or "").split(",") if x.strip())
    sched_svc.set_setting(db, payment_report.USD_ORDER_KEY, new_o)
    if old_o != new_o:
        audit.record(db, user, None, "settings", None, payment_report.USD_ORDER_KEY, old_o, new_o,
                     "USD contractor display order changed")
    db.commit()
    flash(request, "Payment report settings saved.")
    return RedirectResponse("/admin/settings", status_code=303)


# ---------------------------------------------------------------- monthly

@router.get("/monthly")
def monthly_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                 year: int = 0, month: int = 0):
    today = _today()
    ctx = {"user": user, "summaries": exports.list_monthly(db), "today": today, "columns": exports.TOTAL_COLUMNS}
    if year and month:
        ms = exports.get_monthly(db, year, month)
        rows = json.loads(ms.data_json) if ms else exports.compute_monthly(db, year, month)
        ctx.update(sel=(year, month), rows=rows, saved=ms)
    return render(request, "admin/monthly.html", ctx)


@router.post("/monthly/generate", dependencies=[Depends(verify_csrf)])
def monthly_generate(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                     year: int = Form(...), month: int = Form(...), force: str = Form("")):
    ms = exports.generate_monthly(db, year, month, force=(force == "1"))
    system_log.log(db, f"Monthly summary {year:04d}-{month:02d} generated by {user.full_name}.")
    db.commit()
    flash(request, f"Monthly summary saved: {Path(ms.xlsx_path).name}")
    return RedirectResponse(f"/admin/monthly?year={year}&month={month}", status_code=303)


# ---------------------------------------------------------------- exports

def _export_files() -> list[dict]:
    out = []
    for sub in ("payroll", "monthly", "attendance"):
        d = settings.EXPORT_DIR / sub
        if d.exists():
            for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if p.suffix in (".xlsx", ".csv"):
                    out.append(dict(folder=sub, name=p.name, rel=f"{sub}/{p.name}", size=p.stat().st_size,
                                    modified=datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")))
    return out


@router.get("/exports")
def exports_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    today = _today()
    anchor = payroll.get_anchor(db)
    # Default the custom range to the current pay cycle when an anchor exists.
    rs, re_ = (payroll.period_for(anchor, today) if anchor else (today - timedelta(days=13), today))
    return render(request, "admin/exports.html", {"user": user, "files": _export_files(),
                                                  "employees": sched_svc.all_employees(db),
                                                  "export_dir": str(settings.EXPORT_DIR),
                                                  "today": today.isoformat(),
                                                  "range_start": rs.isoformat(), "range_end": re_.isoformat()})


@router.post("/exports/attendance", dependencies=[Depends(verify_csrf)])
def exports_attendance(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                       start: str = Form(...), end: str = Form(...), employee_id: int = Form(0)):
    s, e = parse_date(start), parse_date(end)
    emps = [ _emp(db, employee_id) ] if employee_id else sched_svc.all_employees(db)
    lines = []
    for u in emps:
        for d in attendance.days_in_range(db, u, s, e):
            lines.append(payroll.build_line(d, u, None).__dict__)
    name = f"attendance_{s}_to_{e}" + (f"_{emps[0].username}" if employee_id else "")
    exports.write_attendance_files(name, lines)
    db.commit()
    flash(request, f"Attendance export saved: {name}.xlsx / .csv")
    return RedirectResponse("/admin/exports", status_code=303)


@router.post("/exports/payroll", dependencies=[Depends(verify_csrf)])
def exports_payroll_range(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                          start: str = Form(...), end: str = Form(...), employee_id: int = Form(0),
                          download: str = Form("")):
    """Payroll report (with pay columns) for ANY date range, e.g. the current, still-open pay cycle.
    Numbers reflect the data at the moment of export; use Finalize on the Payroll page to freeze a period."""
    try:
        s, e = parse_date(start), parse_date(end)
    except ValueError:
        flash(request, "Invalid dates.", "error")
        return RedirectResponse("/admin/exports", status_code=303)
    if s > e:
        s, e = e, s
    if (e - s).days > 366:
        flash(request, "Range is limited to one year.", "error")
        return RedirectResponse("/admin/exports", status_code=303)
    emps = [_emp(db, employee_id)] if employee_id else None
    lines, totals = payroll.compute_period(db, s, e, employees=emps)
    stem = f"payroll_range_{s}_to_{e}" + (f"_{emps[0].username}" if emps else "") + \
        f"_generated-{now_utc().strftime('%Y%m%d-%H%M')}"
    xlsx, csv_path = exports.write_payroll_files(s, e, lines, totals, stem=stem,
                                                 title=f"Payroll report {s} to {e} (custom range, live data as of "
                                                       f"{now_utc().strftime('%Y-%m-%d %H:%M')} UTC)")
    system_log.log(db, f"Custom payroll export {s}..{e} by {user.full_name}: {xlsx.name}")
    db.commit()
    if download in ("xlsx", "csv"):
        p = xlsx if download == "xlsx" else csv_path
        return FileResponse(str(p), filename=p.name)
    flash(request, f"Payroll export saved: {xlsx.name} / .csv")
    return RedirectResponse("/admin/exports", status_code=303)


@router.get("/exports/download/{folder}/{name}")
def exports_download(folder: str, name: str, user: User = Depends(require_admin)):
    if folder not in ("payroll", "monthly", "attendance") or "/" in name or "\\" in name or ".." in name:
        raise HTTPException(404, "File not found.")
    p = (settings.EXPORT_DIR / folder / name).resolve()
    if not p.is_file() or settings.EXPORT_DIR.resolve() not in p.parents:
        raise HTTPException(404, "File not found.")
    return FileResponse(str(p), filename=name)


# ---------------------------------------------------------------- audit log

@router.get("/audit")
def audit_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
               employee_id: int = 0):
    return render(request, "admin/audit.html", {"user": user, "logs": audit.list_logs(db, employee_id=employee_id or None),
                                                "employees": sched_svc.all_employees(db), "employee_id": employee_id,
                                                "server_tz": settings.SERVER_TIMEZONE})


# ---------------------------------------------------------------- system settings

@router.get("/settings")
def settings_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    anchor = payroll.get_anchor(db)
    backups = sorted(settings.BACKUP_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]
    return render(request, "admin/settings.html", {
        "user": user, "anchor": anchor, "default_grace": sched_svc.get_setting(db, "default_grace_minutes", "0"),
        "default_schedule": sched_svc.get_default_schedule(db), "on_default": sched_svc.employees_on_default(db),
        "last_heartbeat": recovery.last_heartbeat(db),
        "outage_history": [(o, json.loads(o.details_json or "{}")) for o in recovery.recent(db)],
        "tz_labels": TIMEZONE_LABELS, "weekdays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "settings": settings, "logs": system_log.recent(db), "backups": backups,
        "mel_wise_email": payment_report.mel_wise_email(db),
        "usd_display_order": ", ".join(payment_report.usd_display_order(db)),
        "outage_kinds": OUTAGE_KINDS, "employees": sched_svc.all_employees(db),
        "mdns": mdns.status(),
        "next_periods": payroll.periods_around(anchor, _today(), back=0, forward=3) if anchor else []})


@router.post("/settings", dependencies=[Depends(verify_csrf)])
def settings_save(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                  payroll_friday: str = Form(""), default_grace: str = Form("0")):
    try:
        if payroll_friday.strip():
            old = payroll.get_anchor(db)
            new = parse_date(payroll_friday)
            payroll.set_anchor(db, new)
            if old != new:
                audit.record(db, user, None, "settings", None, "payroll_anchor_friday", old, new,
                             "Payroll schedule changed (finalized reports unaffected)")
        g = int(default_grace or 0)
        if g < 0 or g > 240:
            raise ValueError("Grace minutes must be between 0 and 240.")
        old_g = sched_svc.get_setting(db, "default_grace_minutes", "0")
        sched_svc.set_setting(db, "default_grace_minutes", str(g))
        if old_g != str(g):
            audit.record(db, user, None, "settings", None, "default_grace_minutes", old_g, g, "Default grace changed")
        db.commit()
        flash(request, "Settings saved.")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/default-schedule", dependencies=[Depends(verify_csrf)])
async def settings_default_schedule(request: Request, user: User = Depends(require_admin),
                                    db: Session = Depends(get_db)):
    """Create/edit the Global Default Shift Schedule. Applies to every employee without an individual schedule."""
    form = await request.form()
    try:
        tz = form.get("timezone", "Asia/Manila")
        if tz not in settings.SUPPORTED_TIMEZONES:
            raise ValueError("Unsupported timezone.")
        workdays = ",".join(sorted({str(int(x)) for x in form.getlist("workdays")}))
        old = sched_svc.get_default_schedule(db)
        new = sched_svc.set_default_schedule(
            db, timezone=tz, start_time=parse_time(form.get("start_time", "09:00")),
            end_time=parse_time(form.get("end_time", "17:30")), workdays=workdays,
            grace_minutes=int(form.get("grace_minutes", "0") or 0),
            standard_paid_minutes=int(form.get("standard_paid_minutes", "480") or 480),
            break_allowance_minutes=int(form.get("break_allowance_minutes", "90") or 90),
            paid_break_minutes=int(form.get("paid_break_minutes", "30") or 30))
        if old != new:
            fmt = lambda d: f"{d['start_time']}-{d['end_time']} {d['timezone']} days={d['workdays']} grace={d['grace_minutes']} paid={d['standard_paid_minutes']} break={d['break_allowance_minutes']}/{d['paid_break_minutes']}"
            audit.record(db, user, None, "settings", None, "default_schedule", fmt(old), fmt(new),
                         form.get("reason") or "Global default shift schedule changed")
            n = len(sched_svc.employees_on_default(db))
            system_log.log(db, f"Global default shift schedule updated by {user.full_name}; applies to {n} employee(s) "
                               f"without an individual schedule.")
        db.commit()
        flash(request, "Global default shift schedule saved. Employees with their own schedule are not affected.")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return RedirectResponse("/admin/settings#default-schedule", status_code=303)


@router.post("/settings/backup", dependencies=[Depends(verify_csrf)])
def settings_backup(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    p = retention.backup_database(db, label="manual")
    db.commit()
    flash(request, f"Backup written: {p.name}")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/cleanup", dependencies=[Depends(verify_csrf)])
def settings_cleanup(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    res = retention.run_retention(db)
    db.commit()
    flash(request, f"Cleanup done: {res['sessions_deleted']} sessions, {res['breaks_deleted']} breaks removed "
                   f"(before {res['cutoff']}).")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/absence-check", dependencies=[Depends(verify_csrf)])
def settings_absence_check(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    n = absences.evaluate_absences(db)
    if n:
        system_log.log(db, f"Manual absence check by {user.full_name}: {n} recorded.")
    db.commit()
    flash(request, f"Absence check complete: {n} new absence(s).")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/outage/record", dependencies=[Depends(verify_csrf)])
def settings_outage_record(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                           kind: str = Form(...), start_local: str = Form(...), end_local: str = Form(...),
                           employee_id: str = Form(""), note: str = Form("")):
    """Record a verified power/server outage by hand (e.g. a power cut at an employee's location). Only an
    outage record covering a shift start allows a late clock-in to be corrected."""
    from zoneinfo import ZoneInfo
    try:
        if kind not in OUTAGE_KINDS:
            raise ValueError("Choose Power outage or Server outage.")
        if not note.strip():
            raise ValueError("A note describing how the outage was verified is required.")
        tz = ZoneInfo(settings.SERVER_TIMEZONE)
        s_dt = datetime.strptime(start_local.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=tz)
        e_dt = datetime.strptime(end_local.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=tz)
        if e_dt <= s_dt:
            raise ValueError("The outage end must be after its start.")
        uid = int(employee_id) if employee_id.strip() else None
        if uid is not None:
            _emp(db, uid)
        o = Outage(started_at_utc=to_db(s_dt), ended_at_utc=to_db(e_dt), details_json="{}", acknowledged=True,
                   kind=kind, user_id=uid, note=note.strip(), recorded_by=user.full_name)
        db.add(o)
        db.flush()
        who = f"employee #{uid}" if uid else "everyone"
        audit.record(db, user, _emp(db, uid) if uid else None, "outage", o.id, "recorded", "",
                     f"{OUTAGE_KINDS[kind]} {start_local} – {end_local} {settings.SERVER_TIMEZONE} ({who})", note.strip())
        db.commit()
        flash(request, f"{OUTAGE_KINDS[kind]} recorded. Late clock-ins whose shift start falls inside it can now be corrected.")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/settings/outage/{outage_id}/ack", dependencies=[Depends(verify_csrf)])
def settings_outage_ack(outage_id: int, request: Request, user: User = Depends(require_admin),
                        db: Session = Depends(get_db)):
    if recovery.acknowledge(db, outage_id):
        system_log.log(db, f"Outage #{outage_id} reviewed by {user.full_name}.")
        db.commit()
        flash(request, "Outage notice dismissed.")
    return _back(request, "/admin")


@router.post("/settings/absence/mark", dependencies=[Depends(verify_csrf)])
def settings_absence_mark(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                          employee_id: int = Form(...), date_str: str = Form(..., alias="date"),
                          reason: str = Form("")):
    """Admin marks an absence by hand (used for days the automatic check held back because of an outage)."""
    e = _emp(db, employee_id)
    try:
        if not reason.strip():
            raise ValueError("A reason is required.")
        d = parse_date(date_str)
        deadline.assert_open(db, e, d, actor=user)
        if absences.mark_absent(db, e.id, d):
            audit.record(db, user, e, "absence", None, "absent", "", "ABSENT", reason)
            db.commit()
            flash(request, f"{e.full_name} marked absent on {d}.")
        else:
            flash(request, "Already marked absent.", "error")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return _back(request, "/admin/attendance")


@router.post("/settings/absence/clear", dependencies=[Depends(verify_csrf)])
def settings_absence_clear(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                           employee_id: int = Form(...), date_str: str = Form(..., alias="date"),
                           reason: str = Form("")):
    e = _emp(db, employee_id)
    try:
        if not reason.strip():
            raise ValueError("A reason is required.")
        d = parse_date(date_str)
        deadline.assert_open(db, e, d, actor=user)
        if absences.clear_absence(db, e.id, d):
            audit.record(db, user, e, "absence", None, "absent", "ABSENT", "(cleared)", reason)
            db.commit()
            flash(request, "Absence cleared and logged.")
        else:
            flash(request, "No absence found for that date.", "error")
    except ValueError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return _back(request, "/admin/attendance")


# ---------------------------------------------------------------- devices (device lock)

@router.get("/devices")
def devices_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                 employee_id: int = 0):
    from ..models import DEVICE_KINDS
    people = {u.id: u for u in db.execute(select(User)).scalars()}
    rows = devices.listing(db, employee_id)
    everyone = devices.listing(db)
    overview = []
    for p in sorted(people.values(), key=lambda u: (not u.is_admin, u.full_name.lower())):
        if not p.is_active or p.approval_status != APPROVAL_APPROVED:
            continue
        mine = [d for d in everyone if d.user_id == p.id]
        overview.append({"person": p, "limit": devices.limit_for(p),
                         "approved": [d for d in mine if d.status == "approved"],
                         "pending": [d for d in mine if d.status == "pending"]})
    overview.sort(key=lambda r: (not r["pending"], not r["person"].is_admin, r["person"].full_name.lower()))
    return render(request, "admin/devices.html", {
        "user": user, "rows": rows, "people": people, "employee_id": employee_id,
        "employees": sorted(people.values(), key=lambda u: u.full_name.lower()),
        "events": devices.recent_events(db, employee_id), "kinds": DEVICE_KINDS,
        "lock_on": settings.DEVICE_LOCK_ENABLED, "max_devices": settings.MAX_DEVICES_PER_USER,
        "secret_ok": settings.DEVICE_ALLOW_SECRET_FALLBACK,
        "approved_counts": {uid: devices.approved_count(db, uid) for uid in people},
        "limits": {uid: devices.limit_for(p) for uid, p in people.items()}, "overview": overview,
        "pending_total": sum(len(r["pending"]) for r in overview)})


@router.post("/devices/{device_id}/{action}", dependencies=[Depends(verify_csrf)])
def devices_action(device_id: int, action: str, request: Request, user: User = Depends(require_admin),
                   db: Session = Depends(get_db), name: str = Form(""), reason: str = Form("")):
    from ..models import Device
    dev = db.get(Device, device_id)
    if dev is None:
        raise HTTPException(404, "Device not found.")
    owner = db.get(User, dev.user_id)
    ip = devices.client_ip(request)
    try:
        if action == "approve":
            old = dev.status
            others = [d.id for d in devices.pending_for_user(db, dev.user_id) if d.id != dev.id]
            devices.approve(db, dev, user.full_name, name, ip)
            closed = sum(1 for d in devices.pending_for_user(db, dev.user_id) if d.id in others)
            closed = len(others) - closed
            audit.record(db, user, owner, "device", dev.id, "status", old, "approved",
                         reason.strip() or f"Device approved: {dev.name}")
            msg = f"Approved {dev.name} for {owner.full_name}." + (
                f" {closed} other request(s) from this person were closed." if closed else "")
        elif action == "reject":
            devices.reject(db, dev, user.full_name, reason.strip(), ip)
            audit.record(db, user, owner, "device", dev.id, "status", "pending", "rejected",
                         reason.strip() or f"Device rejected: {dev.name}")
            msg = f"Rejected {dev.name}."
        elif action == "revoke":
            if not reason.strip():
                raise devices.DeviceError("A reason is required to remove a device.")
            n = devices.revoke(db, dev, user.full_name, reason.strip(), ip)
            audit.record(db, user, owner, "device", dev.id, "status", "approved", "revoked", reason.strip())
            msg = (f"Removed {dev.name} for {owner.full_name}; it can no longer sign in and {n} open session(s) "
                   "ended. Their next sign-in on a new device will wait here for your approval.")
        elif action == "rename":
            if not name.strip():
                raise devices.DeviceError("Enter a name.")
            audit.record(db, user, owner, "device", dev.id, "name", dev.name, name.strip()[:128], "Device renamed")
            dev.name = name.strip()[:128]
            msg = "Device renamed."
        else:
            raise HTTPException(404, "Unknown action.")
        db.commit()
        flash(request, msg)
    except devices.DeviceError as ex:
        db.rollback()
        flash(request, str(ex), "error")
    return _back(request, "/admin/devices")


# ---------------------------------------------------------------- maintenance: clear a range of dates

@router.get("/maintenance/clear-dates")
def clear_dates_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                     start: str = "", end: str = "", stale: str = ""):
    ctx = {"user": user, "start": start, "end": end, "stale": stale == "1", "preview": None, "error": None}
    if start and end:
        try:
            ctx["preview"] = clear_dates.preview(db, parse_date(start), parse_date(end), stale == "1")
        except (ValueError, clear_dates.ClearError) as ex:
            ctx["error"] = str(ex) or "Invalid dates."
    return render(request, "admin/clear_dates.html", ctx)


@router.post("/maintenance/clear-dates", dependencies=[Depends(verify_csrf)])
def clear_dates_submit(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db),
                       start: str = Form(...), end: str = Form(...), stale: str = Form(""),
                       holiday: str = Form(""), confirm: str = Form(""), reason: str = Form("")):
    back = f"/admin/maintenance/clear-dates?start={start}&end={end}&stale={'1' if stale == '1' else ''}"
    if confirm.strip() != "CLEAR":
        flash(request, "Type CLEAR in capital letters to confirm.", "error")
        return RedirectResponse(back, status_code=303)
    try:
        c = clear_dates.clear(db, user, parse_date(start), parse_date(end), holiday == "1", stale == "1", reason)
        db.commit()
        flash(request, f"Cleared {start} to {end}: {c['sessions'] + c['stale']} shift(s), {c['absences']} absence(s), "
                       f"{c['corrections']} correction(s), {c['exceptions']} exception(s), {c['outages']} outage "
                       f"record(s) removed" + (f"; {c['holidays_added']} employee-day(s) marked Holiday" if c['holidays_added'] else "")
                       + f". Backup: {c['backup']}.")
        return RedirectResponse("/admin/settings", status_code=303)
    except (ValueError, clear_dates.ClearError) as ex:
        db.rollback()
        flash(request, str(ex) or "Invalid input.", "error")
        return RedirectResponse(back, status_code=303)
