"""Correction requests: creation, approval (applies the change + audit), rejection."""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..models import CORRECTION_KINDS, OUTAGE_KINDS, AuditLog, BreakEvent, CorrectionRequest, User, WorkSession
from . import absences, audit, deadline, late_lock
from . import schedule as sched_svc
from .attendance import ActionError
from .timeutil import from_db, now_utc, to_db, to_local, local_datetime


def create_request(db: Session, employee: User, work_date: date, kind: str, proposed_local: datetime,
                   reason: str, created_by: User, outage_kind: str = "") -> CorrectionRequest:
    if kind not in CORRECTION_KINDS:
        raise ActionError("Unknown correction type.")
    if not reason.strip():
        raise ActionError("A reason is required.")
    if proposed_local.date() != work_date:
        raise ActionError("Proposed time must be on the selected date.")
    # strict two-business-day window for employees; an admin creating the request is exempt
    deadline.assert_open(db, employee, work_date, actor=created_by)
    outage_kind = (outage_kind or "").strip().lower()
    if outage_kind and outage_kind not in OUTAGE_KINDS:
        raise ActionError("Unknown outage cause.")
    # Any request can be submitted; the admin approves or rejects it. When an outage cause is given, note
    # whether a server/admin outage record covers the moment (informational only).
    outage_match = None
    outage_source = ""
    if outage_kind and kind in ("clock_in", "break_end"):
        day = late_lock.day_for(db, employee, work_date)
        moment = None
        if kind == "clock_in" and late_lock.is_late_record(day):
            moment = day.scheduled_start
        elif kind == "break_end" and day.session is not None and day.session.breaks:
            proposed_utc = to_db(local_datetime(work_date, proposed_local.time(), day.tz))
            target = _target_break(day.session, "break_end", proposed_utc)
            if target is not None:
                moment = late_lock.break_return_due(day, target)
        if moment is not None:
            outage_match = late_lock.outage_at(db, employee.id, moment)
            outage_source = "recorded" if outage_match is not None else "employee_reported"
    cr = CorrectionRequest(user_id=employee.id, work_date=work_date, kind=kind,
                           proposed_local=proposed_local.replace(tzinfo=None), reason=reason.strip(),
                           outage_kind=outage_kind, outage_id=outage_match.id if outage_match else None,
                           outage_source=outage_source, created_by_id=created_by.id, created_at=to_db(now_utc()))
    db.add(cr)
    db.flush()
    return cr


def pending(db: Session) -> list[CorrectionRequest]:
    """Requests awaiting the admin's decision. Admins can decide any of them, including ones past the
    employee correction deadline."""
    return list(db.execute(select(CorrectionRequest).where(CorrectionRequest.status == "pending")
                           .order_by(CorrectionRequest.created_at.asc(), CorrectionRequest.id.asc())).scalars())


def is_expired(db: Session, cr: CorrectionRequest) -> bool:
    """True when the work date is past the employee correction deadline (employees can no longer submit
    for it; the admin can still decide the request)."""
    emp = db.get(User, cr.user_id)
    return emp is not None and deadline.is_locked(db, emp, cr.work_date)


def for_employee(db: Session, user_id: int, limit: int = 100) -> list[CorrectionRequest]:
    return list(db.execute(select(CorrectionRequest).where(CorrectionRequest.user_id == user_id)
                           .order_by(CorrectionRequest.created_at.desc()).limit(limit)).scalars())


def _list_query(employee_id: int = 0, status: str = ""):
    """Admin list: awaiting approval first, then processed; newest submission first inside each group
    (submission time = created_at, never the work date). id breaks ties so paging is stable."""
    stmt = select(CorrectionRequest)
    if employee_id:
        stmt = stmt.where(CorrectionRequest.user_id == employee_id)
    if status == "pending":
        stmt = stmt.where(CorrectionRequest.status == "pending")
    elif status == "processed":
        stmt = stmt.where(CorrectionRequest.status != "pending")
    elif status:
        stmt = stmt.where(CorrectionRequest.status == status)
    group = case((CorrectionRequest.status == "pending", 0), else_=1)
    return stmt.order_by(group, CorrectionRequest.created_at.desc(), CorrectionRequest.id.desc())


def list_requests(db: Session, employee_id: int = 0, status: str = "", page: int = 1,
                  per_page: int = 50) -> tuple[list[CorrectionRequest], int]:
    """One page of the admin list (filters applied before ordering and paging) + total matching rows."""
    stmt = _list_query(employee_id, status)
    total = db.execute(select(func.count()).select_from(stmt.order_by(None).subquery())).scalar_one()
    page = max(1, page)
    rows = list(db.execute(stmt.offset((page - 1) * per_page).limit(per_page)).scalars())
    return rows, total


def all_requests(db: Session, limit: int = 300) -> list[CorrectionRequest]:
    return list(db.execute(_list_query().limit(limit)).scalars())


def reject(db: Session, cr: CorrectionRequest, admin: User, note: str) -> None:
    if not deadline.is_admin(admin):
        raise ActionError("Only an admin can reject a correction request.")
    if cr.status == "pending":
        deadline.assert_open(db, db.get(User, cr.user_id), cr.work_date, actor=admin)
    if cr.status != "pending":
        raise ActionError("Request is no longer pending.")
    cr.status, cr.admin_note = "rejected", note.strip()
    cr.reviewed_by_id, cr.reviewed_at = admin.id, to_db(now_utc())
    db.flush()


def _target_break(session: WorkSession, kind: str, proposed_utc: datetime) -> BreakEvent | None:
    """The one break instance a break_start / break_end correction refers to, so a correction always
    adjusts that break instead of creating a second one.
      * an open break (no end yet) is always the target;
      * otherwise the break whose start is nearest to the proposed time (break_start) or the latest
        break that starts before the proposed time (break_end);
      * None only when the session has no break at all (break_start then creates the first one).
    """
    if not session.breaks:
        return None
    open_b = next((b for b in session.breaks if b.end_utc is None), None)
    if open_b is not None:
        return open_b
    if kind == "break_start":
        return min(session.breaks, key=lambda b: abs((b.start_utc - proposed_utc).total_seconds()))
    before = [b for b in session.breaks if b.start_utc < proposed_utc]
    return max(before, key=lambda b: b.start_utc) if before else session.breaks[-1]


def _previous_approved(db: Session, cr: CorrectionRequest, break_id: int | None = None) -> CorrectionRequest | None:
    """The most recent approved correction for the same employee, date and event (same break instance
    for break corrections) — the one this approval supersedes."""
    stmt = (select(CorrectionRequest)
            .where(CorrectionRequest.user_id == cr.user_id, CorrectionRequest.work_date == cr.work_date,
                   CorrectionRequest.kind == cr.kind, CorrectionRequest.status == "approved",
                   CorrectionRequest.id != cr.id)
            .order_by(CorrectionRequest.reviewed_at.desc(), CorrectionRequest.id.desc()))
    for prev in db.execute(stmt).scalars():
        if break_id is None:
            return prev
        touched = db.execute(select(AuditLog.entity_id).where(AuditLog.correction_request_id == prev.id,
                                                              AuditLog.entity == "break_event")).scalars().all()
        if break_id in touched:
            return prev
    return None


def _supersede(db: Session, cr: CorrectionRequest, prev: CorrectionRequest | None, admin: User, emp: User,
               entity: str, entity_id: int, field: str, old_value: str, new_value: str, now_db: datetime) -> None:
    """Mark the earlier approved correction as superseded and leave a clear audit trail."""
    if prev is None:
        return
    prev.status = "superseded"
    prev.admin_note = (prev.admin_note + " | " if prev.admin_note else "") + \
        f"Superseded by correction #{cr.id} on {now_db.strftime('%Y-%m-%d %H:%M')} UTC by {admin.full_name}"
    audit.record(db, admin, emp, entity, entity_id, field + "_superseded",
                 f"correction #{prev.id}: {old_value}", f"correction #{cr.id}: {new_value}",
                 f"Replaced earlier approved correction #{prev.id} with #{cr.id}: {cr.reason}", cr.id)


def approve(db: Session, cr: CorrectionRequest, admin: User, note: str = "", admin_verified: bool = False) -> None:
    """Apply the proposed time to the attendance record and write an audit entry."""
    if not deadline.is_admin(admin):
        raise ActionError("Only an admin can approve a correction request.")
    if cr.status != "pending":
        raise ActionError("Request is no longer pending.")
    emp = db.get(User, cr.user_id)
    deadline.assert_open(db, emp, cr.work_date, actor=admin)   # employees' window; admins exempt
    sched = sched_svc.schedule_for(db, emp.id, cr.work_date) or sched_svc.current_schedule(db, emp.id)
    tz = sched.timezone if sched else "Asia/Manila"
    proposed_utc = to_db(local_datetime(cr.work_date, cr.proposed_local.time(), tz))
    reason = f"Correction request #{cr.id}: {cr.reason}" + (f" | Admin: {note.strip()}" if note.strip() else "")
    from .payroll import finalized_report_for   # local import: payroll -> attendance, no cycle
    fin = finalized_report_for(db, cr.work_date)
    fin_note = (f" | Applied after payroll {fin.period_start}..{fin.period_end} was finalized (snapshot unchanged)"
                if fin is not None else "")
    reason += fin_note
    session = db.execute(select(WorkSession).where(WorkSession.user_id == emp.id,
                                                   WorkSession.work_date == cr.work_date)).scalar_one_or_none()
    now_db = to_db(now_utc())

    if cr.kind == "clock_in":
        if session is None:
            session = WorkSession(user_id=emp.id, work_date=cr.work_date, timezone=tz, clock_in_utc=proposed_utc,
                                  source="correction", created_at=now_db)
            db.add(session)
            db.flush()
            audit.record(db, admin, emp, "work_session", session.id, "clock_in", "",
                         _fmt(proposed_utc, tz), reason, cr.id)
            absences.clear_absence(db, emp.id, cr.work_date)
        else:
            if session.clock_out_utc and proposed_utc >= session.clock_out_utc:
                raise ActionError("Proposed clock-in must be before the existing clock-out.")
            first_break = min((b.start_utc for b in session.breaks), default=None)
            if first_break is not None and proposed_utc >= first_break:
                raise ActionError("Proposed clock-in %s is after a recorded break that started at %s. A clock-in cannot "
                                  "be inside or after a break — this is probably a break-end request." %
                                  (_fmt(proposed_utc, tz)[-5:], _fmt(first_break, tz)[-5:]))
            day = late_lock.day_for(db, emp, cr.work_date, session=session)
            if late_lock.is_late_record(day):
                reason = (f"Correction request #{cr.id} — late clock-in corrected by admin. {_outage_text(db, cr, tz)}"
                          f"original clock-in {_fmt(session.clock_in_utc, tz)} ({day.late_minutes} min late); corrected to "
                          f"{_fmt(proposed_utc, tz)}. Employee reason: {cr.reason}"
                          + (f" | Admin: {note.strip()}" if note.strip() else "") + fin_note)
            old = session.clock_in_utc
            session.clock_in_utc = proposed_utc
            audit.record(db, admin, emp, "work_session", session.id, "clock_in", _fmt(old, tz),
                         _fmt(proposed_utc, tz), reason, cr.id)
            _supersede(db, cr, _previous_approved(db, cr), admin, emp, "work_session", session.id, "clock_in",
                       _fmt(old, tz), _fmt(proposed_utc, tz), now_db)
    elif cr.kind == "clock_out":
        if session is None:
            raise ActionError("No clock-in exists for that date; approve a clock-in correction first.")
        if proposed_utc <= session.clock_in_utc:
            raise ActionError("Proposed clock-out must be after clock-in.")
        for b in session.breaks:
            if b.end_utc is None:
                raise ActionError("There is an open break on that day; correct the break end first.")
            if b.end_utc > proposed_utc:
                raise ActionError("Proposed clock-out %s is before the end of a recorded break (%s–%s). Fix the break "
                                  "end first under Attendance → Edit." % (_fmt(proposed_utc, tz)[-5:], _fmt(b.start_utc, tz)[-5:],
                                                                         _fmt(b.end_utc, tz)[-5:]))
        old = session.clock_out_utc
        session.clock_out_utc = proposed_utc
        audit.record(db, admin, emp, "work_session", session.id, "clock_out", _fmt(old, tz),
                     _fmt(proposed_utc, tz), reason, cr.id)
        _supersede(db, cr, _previous_approved(db, cr), admin, emp, "work_session", session.id, "clock_out",
                   _fmt(old, tz), _fmt(proposed_utc, tz), now_db)
    elif cr.kind == "break_start":
        if session is None:
            raise ActionError("No clock-in exists for that date.")
        if proposed_utc < session.clock_in_utc or (session.clock_out_utc and proposed_utc > session.clock_out_utc):
            raise ActionError("Break start must be inside the work session.")
        target = _target_break(session, "break_start", proposed_utc)
        if target is None:
            b = BreakEvent(session=session, start_utc=proposed_utc, source="correction")
            db.add(b)
            db.flush()
            audit.record(db, admin, emp, "break_event", b.id, "start", "", _fmt(proposed_utc, tz), reason, cr.id)
        else:
            # Same break instance: replace its start (never a second break for the same period)
            if target.end_utc is not None and proposed_utc >= target.end_utc:
                raise ActionError("Break start %s must be before that break's end at %s." %
                                  (_fmt(proposed_utc, tz)[-5:], _fmt(target.end_utc, tz)[-5:]))
            for other in session.breaks:
                if other is not target and other.end_utc and other.start_utc < proposed_utc < other.end_utc:
                    raise ActionError("Break start %s falls inside another recorded break (%s–%s)." %
                                      (_fmt(proposed_utc, tz)[-5:], _fmt(other.start_utc, tz)[-5:], _fmt(other.end_utc, tz)[-5:]))
            old = target.start_utc
            target.start_utc = proposed_utc
            target.source = "correction"
            audit.record(db, admin, emp, "break_event", target.id, "start", _fmt(old, tz), _fmt(proposed_utc, tz), reason, cr.id)
            _supersede(db, cr, _previous_approved(db, cr, break_id=target.id), admin, emp, "break_event", target.id,
                       "start", _fmt(old, tz), _fmt(proposed_utc, tz), now_db)
    elif cr.kind == "break_end":
        if session is None:
            raise ActionError("No clock-in exists for that date.")
        open_b = _target_break(session, "break_end", proposed_utc)
        if open_b is None:
            raise ActionError("No break exists on that day to end.")
        if proposed_utc <= open_b.start_utc:
            raise ActionError("Break end must be after the break start.")
        if session.clock_out_utc and proposed_utc > session.clock_out_utc:
            raise ActionError("Break end %s is after the clock-out at %s. A break cannot end after the shift was "
                              "clocked out." % (_fmt(proposed_utc, tz)[-5:], _fmt(session.clock_out_utc, tz)[-5:]))
        for other in session.breaks:
            if other is not open_b and other.start_utc > open_b.start_utc and proposed_utc > other.start_utc:
                raise ActionError("Break end %s overlaps the next recorded break starting at %s." %
                                  (_fmt(proposed_utc, tz)[-5:], _fmt(other.start_utc, tz)[-5:]))
        day = late_lock.day_for(db, emp, cr.work_date, session=session)
        due = late_lock.break_return_due(day, open_b)
        reason = (f"Correction request #{cr.id} — break end corrected by admin. {_outage_text(db, cr, tz)}"
                  f"break started {_fmt(open_b.start_utc, tz)}, required return {due.strftime('%H:%M')}; original break end "
                  f"{_fmt(open_b.end_utc, tz) or '(open)'}; corrected to {_fmt(proposed_utc, tz)}. Employee reason: {cr.reason}"
                  + (f" | Admin: {note.strip()}" if note.strip() else "") + fin_note)
        old = open_b.end_utc
        open_b.end_utc = proposed_utc
        open_b.source = "correction"
        audit.record(db, admin, emp, "break_event", open_b.id, "end", _fmt(old, tz), _fmt(proposed_utc, tz),
                     reason, cr.id)
        _supersede(db, cr, _previous_approved(db, cr, break_id=open_b.id), admin, emp, "break_event", open_b.id,
                   "end", _fmt(old, tz), _fmt(proposed_utc, tz), now_db)
    else:
        raise ActionError("Unknown correction type.")

    cr.status, cr.admin_note = "approved", note.strip()
    cr.reviewed_by_id, cr.reviewed_at = admin.id, now_db
    db.flush()


def preview(db: Session, cr: CorrectionRequest) -> dict:
    """What approving this request would do: current value, proposed value, warnings, and a blocking reason
    when the result would be invalid. Purely informational; approve() enforces the same rules."""
    emp = db.get(User, cr.user_id)
    sched = sched_svc.schedule_for(db, emp.id, cr.work_date) or sched_svc.current_schedule(db, emp.id)
    tz = sched.timezone if sched else "Asia/Manila"
    proposed_utc = to_db(local_datetime(cr.work_date, cr.proposed_local.time(), tz))
    session = db.execute(select(WorkSession).where(WorkSession.user_id == emp.id,
                                                   WorkSession.work_date == cr.work_date)).scalar_one_or_none()
    hm = lambda u: _fmt(u, tz)[-5:] if u else "—"
    out = {"current": "—", "proposed": hm(proposed_utc), "warnings": [], "blocked": ""}
    if cr.kind == "clock_in":
        if session is None:
            out["current"] = "no record (a new clock-in will be created)"
        else:
            out["current"] = hm(session.clock_in_utc)
            first_break = min((b.start_utc for b in session.breaks), default=None)
            if first_break is not None and proposed_utc >= first_break:
                out["blocked"] = ("after the break that started at %s — probably meant as a break-end request"
                                  % hm(first_break))
            elif session.clock_out_utc and proposed_utc >= session.clock_out_utc:
                out["blocked"] = "after the clock-out at %s" % hm(session.clock_out_utc)
        if sched and not out["blocked"]:
            start_utc = to_db(local_datetime(cr.work_date, sched.start_time, tz))
            late = int((proposed_utc - start_utc).total_seconds() // 60)
            if late > 0:
                out["warnings"].append("would record %d min late (shift starts %s)" % (late, sched.start_time.strftime("%H:%M")))
    elif cr.kind == "clock_out":
        if session is None:
            out["blocked"] = "no clock-in exists for that date"
        else:
            out["current"] = hm(session.clock_out_utc)
            if proposed_utc <= session.clock_in_utc:
                out["blocked"] = "before the clock-in at %s" % hm(session.clock_in_utc)
            elif any(b.end_utc and b.end_utc > proposed_utc for b in session.breaks):
                late_b = next(b for b in session.breaks if b.end_utc and b.end_utc > proposed_utc)
                out["blocked"] = ("before the end of a recorded break (%s–%s). That break end looks wrong — fix it first "
                                  "under Attendance → Edit, then approve this." % (hm(late_b.start_utc), hm(late_b.end_utc)))
            elif sched:
                end_utc = to_db(local_datetime(cr.work_date, sched.end_time, tz))
                early = int((end_utc - proposed_utc).total_seconds() // 60)
                if early > 0:
                    out["warnings"].append("would record %d min early logout" % early)
    elif cr.kind == "break_start":
        if session is None:
            out["blocked"] = "no clock-in exists for that date"
        else:
            target = _target_break(session, "break_start", proposed_utc)
            out["current"] = "new break" if target is None else "%s (break %s–%s will be adjusted)" % (
                hm(target.start_utc), hm(target.start_utc), hm(target.end_utc))
            if proposed_utc < session.clock_in_utc or (session.clock_out_utc and proposed_utc > session.clock_out_utc):
                out["blocked"] = "outside the work session (%s–%s)" % (hm(session.clock_in_utc), hm(session.clock_out_utc))
            elif target is not None and target.end_utc is not None and proposed_utc >= target.end_utc:
                out["blocked"] = "after that break's end at %s" % hm(target.end_utc)
    elif cr.kind == "break_end":
        if session is None:
            out["blocked"] = "no clock-in exists for that date"
        elif not session.breaks:
            out["blocked"] = "no break exists on that day"
        else:
            b = _target_break(session, "break_end", proposed_utc)
            out["current"] = hm(b.end_utc) + (" (break started %s)" % hm(b.start_utc))
            if proposed_utc <= b.start_utc:
                out["blocked"] = "before the break start at %s" % hm(b.start_utc)
            elif session.clock_out_utc and proposed_utc > session.clock_out_utc:
                out["blocked"] = "after the clock-out at %s" % hm(session.clock_out_utc)
            else:
                mins = int((proposed_utc - b.start_utc).total_seconds() // 60)
                if mins > 90:
                    out["warnings"].append("break would be %d min long (over the 90-min allowance)" % mins)
    return out


def _outage_text(db: Session, cr: CorrectionRequest, tz: str) -> str:
    """Audit wording for the outage cause (informational): recorded outage, or employee-reported."""
    if not cr.outage_kind:
        return ""
    label = OUTAGE_KINDS.get(cr.outage_kind, cr.outage_kind)
    if cr.outage_id:
        from ..models import Outage
        o = db.get(Outage, cr.outage_id)
        if o is not None:
            return f"Cause: {label} — matches recorded {late_lock.describe(o, tz)}; "
    return f"Cause: {label} — employee-reported (no server/admin outage record); "


def _fmt(dt_utc: datetime | None, tz: str) -> str:
    if dt_utc is None:
        return ""
    return to_local(from_db(dt_utc), tz).strftime("%Y-%m-%d %H:%M")
