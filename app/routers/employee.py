"""Employee-only pages. Every query is filtered by the logged-in user's id."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from ..auth import require_employee, verify_csrf
from ..database import get_db
from ..models import CORRECTION_KINDS, OUTAGE_KINDS, User
from ..services import attendance, corrections, deadline
from ..services import schedule as sched_svc
from ..services.attendance import ActionError
from ..services.timeutil import local_date, now_utc, parse_date
from ..templating import flash, render

router = APIRouter(prefix="/me")


def _ctx(request: Request, user: User, extra: dict | None = None) -> dict:
    ctx = {"user": user}
    ctx.update(extra or {})
    return ctx


@router.get("")
def dashboard(request: Request, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    from ..services import time_summary
    from ..services.payroll import paid_breakdown
    day = attendance.today_for(db, user)
    sched = sched_svc.current_schedule(db, user.id)
    tz = sched_svc.employee_timezone(db, user.id)
    ps, pe, plabel = time_summary.period_for_employee(db, local_date(now_utc(), tz))
    period = time_summary.summarize(db, user, ps, pe)
    return render(request, "employee/dashboard.html", _ctx(request, user, {"day": day, "sched": sched,
                                                                            "paid": paid_breakdown(day),
                                                                            "period": period, "period_label": plabel}))


@router.post("/action/{action}", dependencies=[Depends(verify_csrf)])
def do_action(action: str, request: Request, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    fn = {"clock_in": attendance.clock_in, "clock_out": attendance.clock_out,
          "break_start": attendance.start_break, "break_end": attendance.end_break}.get(action)
    if fn is None:
        flash(request, "Unknown action.", "error")
        return RedirectResponse("/me", status_code=303)
    try:
        fn(db, user)
        db.commit()
        flash(request, {"clock_in": "Clocked in.", "clock_out": "Clocked out. See you next time!",
                        "break_start": "Break started.", "break_end": "Break ended. Welcome back."}[action])
    except ActionError as e:
        db.rollback()
        flash(request, str(e), "error")
    return RedirectResponse("/me", status_code=303)


@router.get("/history")
def history(request: Request, user: User = Depends(require_employee), db: Session = Depends(get_db),
            start: str = "", end: str = ""):
    tz = sched_svc.employee_timezone(db, user.id)
    today = local_date(now_utc(), tz)
    try:
        d_end = parse_date(end) if end else today
        d_start = parse_date(start) if start else d_end - timedelta(days=13)
    except ValueError:
        d_end, d_start = today, today - timedelta(days=13)
    if d_start > d_end:
        d_start, d_end = d_end, d_start
    if (d_end - d_start).days > 92:
        d_start = d_end - timedelta(days=92)
    from ..services import time_summary
    from ..services.payroll import paid_breakdown
    days = attendance.days_in_range(db, user, d_start, d_end)
    days.reverse()
    paid = {d.date: paid_breakdown(d) for d in days}
    summary = time_summary.summarize(db, user, d_start, d_end)
    totals = dict(late=sum(d.late_minutes for d in days), early=sum(d.early_minutes for d in days),
                  absences=sum(1 for d in days if d.absent), worked=sum(1 for d in days if d.session),
                  break_total=sum(d.breaks.total for d in days), unpaid=sum(d.breaks.unpaid for d in days),
                  over=sum(d.breaks.over for d in days), overtime=sum(d.overtime_minutes for d in days),
                  paid_regular=sum(p["regular"] for p in paid.values()),
                  paid_break=sum(p["paid_break"] for p in paid.values()),
                  paid_total=sum(p["total"] for p in paid.values()))
    return render(request, "employee/history.html", _ctx(request, user, {
        "days": days, "paid": paid, "start": d_start.isoformat(), "end": d_end.isoformat(), "totals": totals,
        "summary": summary}))


@router.get("/corrections")
def corrections_page(request: Request, user: User = Depends(require_employee), db: Session = Depends(get_db)):
    tz = sched_svc.employee_timezone(db, user.id)
    return render(request, "employee/corrections.html", _ctx(request, user, {
        "kinds": CORRECTION_KINDS, "outage_kinds": OUTAGE_KINDS, "requests": corrections.for_employee(db, user.id),
        "expired": {r.id for r in corrections.for_employee(db, user.id) if r.status == "pending" and corrections.is_expired(db, r)},
        "locked_message": deadline.LOCKED_MESSAGE,
        "today": local_date(now_utc(), tz).isoformat()}))


@router.post("/corrections", dependencies=[Depends(verify_csrf)])
def corrections_submit(request: Request, user: User = Depends(require_employee), db: Session = Depends(get_db),
                       work_date: str = Form(...), kind: str = Form(...), proposed_time: str = Form(...),
                       reason: str = Form(...), outage_kind: str = Form("")):
    try:
        d = parse_date(work_date)
        t = datetime.strptime(proposed_time.strip(), "%H:%M").time()
        tz = sched_svc.employee_timezone(db, user.id)
        if d > local_date(now_utc(), tz):
            raise ActionError("You cannot request a correction for a future date.")
        corrections.create_request(db, user, d, kind, datetime.combine(d, t), reason, created_by=user,
                                   outage_kind=outage_kind)
        db.commit()
        flash(request, "Correction request submitted. Your admin will review it.")
    except (ValueError, ActionError) as e:
        db.rollback()
        flash(request, str(e) if str(e) else "Invalid date or time.", "error")
    return RedirectResponse("/me/corrections", status_code=303)
