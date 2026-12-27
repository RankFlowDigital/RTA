"""Small JSON endpoints used by the live timers. Employee endpoint never exposes pay data."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..auth import require_admin, require_employee
from ..database import get_db
from ..models import User
from ..services import attendance
from ..services import schedule as sched_svc
from ..services.timeutil import now_utc, to_local

def _today(now=None):
    """Calendar date on the admin PC (SERVER_TIMEZONE), not UTC."""
    from zoneinfo import ZoneInfo
    from ..config import settings as _s
    return (now or now_utc()).astimezone(ZoneInfo(_s.SERVER_TIMEZONE)).date()


router = APIRouter(prefix="/api")


def day_status_payload(day: attendance.DayResult) -> dict:
    from ..services.payroll import paid_breakdown
    now_local = to_local(now_utc(), day.tz)
    pb = paid_breakdown(day)
    return {
        "paid": {"regular_minutes": pb["regular"], "paid_break_minutes": pb["paid_break"],
                 "total_minutes": pb["total"], "standard_minutes": pb["standard"], "open": pb["open"],
                 # seconds-precise figures for the live tick on an open day (exact at server_time)
                 "regular_seconds": day.paid_work_seconds,
                 "paid_break_seconds": min(day.shift_break_seconds, day.breaks.paid_allowance * 60),
                 "paid_break_allowance_seconds": day.breaks.paid_allowance * 60,
                 "cap_seconds": max(0, pb["standard"] - day.late_minutes - day.deductible_break_minutes) * 60},
        "date": day.date.isoformat(), "timezone": day.tz, "status": day.status, "status_label": day.status_label,
        "server_time": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "clock_in": day.clock_in.strftime("%H:%M:%S") if day.clock_in else None,
        "clock_out": day.clock_out.strftime("%H:%M:%S") if day.clock_out else None,
        "scheduled_start": day.scheduled_start.strftime("%H:%M") if day.scheduled_start else None,
        "scheduled_end": day.scheduled_end.strftime("%H:%M") if day.scheduled_end else None,
        "is_workday": day.is_workday, "span_minutes": day.span_minutes, "net_work_minutes": day.net_work_minutes,
        "paid_work_minutes": day.paid_work_minutes, "paid_work_seconds": day.paid_work_seconds,
        "early_clockin_minutes": day.early_clockin_minutes,
        "late_minutes": day.late_minutes, "early_minutes": day.early_minutes,
        "overtime_minutes": day.overtime_minutes,
        "break": {"total": day.breaks.total, "paid": day.breaks.paid, "unpaid": day.breaks.unpaid,
                  "over": day.breaks.over, "remaining": day.breaks.remaining, "allowance": day.breaks.allowance,
                  "paid_allowance": day.breaks.paid_allowance},
        "on_break": day.on_break,
        "open_break_started": day.open_break_started.strftime("%H:%M:%S") if day.open_break_started else None,
        "can_start_break": day.can_start_break, "break_block_reason": day.break_block_reason,
    }


@router.get("/me/status")
def my_status(user: User = Depends(require_employee), db: Session = Depends(get_db)):
    return day_status_payload(attendance.today_for(db, user))


@router.get("/admin/live")
def admin_live(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    from ..models import CURRENCIES
    from ..services import payroll

    now = now_utc()
    employees = sched_svc.active_employees(db)
    rows, working, on_break, late, absent = [], [], [], [], []
    for emp in employees:
        d = attendance.today_for(db, emp, now=now)
        p = day_status_payload(d)
        p["employee"] = emp.full_name
        p["employee_id"] = emp.id
        rows.append(p)
        if d.status == "working":
            working.append({"employee": emp.full_name, "employee_id": emp.id, "clock_in": p["clock_in"],
                            "clock_in_sort": d.clock_in.isoformat()})
        elif d.status == "on_break":
            started = d.open_break_started or d.clock_in
            on_break.append({"employee": emp.full_name, "employee_id": emp.id,
                             "break_started": started.strftime("%H:%M:%S"), "sort": started.isoformat()})
        if d.late_minutes > 0:
            late.append({"employee": emp.full_name, "employee_id": emp.id, "late_minutes": d.late_minutes,
                         "sort": d.clock_in.isoformat() if d.clock_in else ""})
        if d.absent:
            absent.append({"employee": emp.full_name, "employee_id": emp.id})
    working.sort(key=lambda w: w["clock_in_sort"])
    on_break.sort(key=lambda w: w["sort"])   # first to start a break first
    late.sort(key=lambda w: w["sort"])
    net = {}
    anchor = payroll.get_anchor(db)
    period = None
    if anchor:
        period = payroll.period_for(anchor, _today(now))
        net = {cur: str(amount) for cur, amount in payroll.live_period_net(db, period[0], period[1], employees,
                                                                         now=now).items()}
    return {"employees": rows, "working": working, "on_break": len(on_break), "on_break_list": on_break,
            "late_list": late, "absent_list": absent,
            "late_today": sum(1 for r in rows if r["late_minutes"] > 0),
            "total_late_minutes": sum(r["late_minutes"] for r in rows),
            "total_unpaid_break": sum(r["break"]["unpaid"] for r in rows),
            "net_by_currency": net, "currency_symbols": CURRENCIES,
            "period": [period[0].isoformat(), period[1].isoformat()] if period else None,
            "server_time": to_local(now, "Asia/Manila").strftime("%H:%M:%S")}
