"""Biweekly pay periods (Saturday..Friday, anchored on an admin-set Friday) and pay math."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PAY_DAILY, PayRate, PayrollReport, User
from . import schedule as sched_svc
from .attendance import DayResult, days_in_range
from .timeutil import now_utc, to_db, to_local, whole_minutes

PERIOD_DAYS = 14
ANCHOR_KEY = "payroll_anchor_friday"
CENTS = Decimal("0.01")


def q(x: Decimal) -> Decimal:
    return x.quantize(CENTS, rounding=ROUND_HALF_UP)


# --- pay periods -------------------------------------------------------------

def get_anchor(db: Session) -> date | None:
    v = sched_svc.get_setting(db, ANCHOR_KEY, "")
    return date.fromisoformat(v) if v else None


def set_anchor(db: Session, friday: date) -> None:
    if friday.weekday() != 4:
        raise ValueError("Payroll date must be a Friday.")
    sched_svc.set_setting(db, ANCHOR_KEY, friday.isoformat())


def period_for(anchor_friday: date, on: date) -> tuple[date, date]:
    """(start Saturday, end Friday) of the 14-day period containing `on`."""
    if anchor_friday.weekday() != 4:
        raise ValueError("Anchor must be a Friday.")
    offset = (on - anchor_friday).days
    # period ends at anchor + 14k where anchor+14k >= on and anchor+14k-13 <= on
    k = -((-offset) // PERIOD_DAYS)  # ceil(offset / 14)
    end = anchor_friday + timedelta(days=PERIOD_DAYS * k)
    start = end - timedelta(days=PERIOD_DAYS - 1)
    return start, end


def periods_around(anchor_friday: date, on: date, back: int = 6, forward: int = 2) -> list[tuple[date, date]]:
    start, end = period_for(anchor_friday, on)
    out = []
    for k in range(-back, forward + 1):
        s = start + timedelta(days=PERIOD_DAYS * k)
        out.append((s, s + timedelta(days=PERIOD_DAYS - 1)))
    return out


# --- pay computation ---------------------------------------------------------

@dataclass
class PayLine:
    employee_id: int
    employee: str
    date: str
    weekday: str
    status: str
    scheduled_shift: str
    clock_in: str
    clock_out: str
    work_minutes: int
    early_clockin_minutes: int
    net_work_minutes: int
    late_minutes: int
    early_minutes: int
    break_total: int
    break_paid: int
    break_unpaid: int
    break_over: int
    break_deductible: int
    overtime_minutes: int
    pay_type: str
    currency: str
    rate: str
    hourly_rate: str
    minute_rate: str
    payable_minutes: int
    base_pay: str
    late_deduction: str
    early_deduction: str
    unpaid_break_deduction: str
    total_deduction: str
    net_pay: str
    deduction_reasons: str
    absent: str


RATE4 = Decimal("0.0001")


def deduction_reasons(day: DayResult) -> str:
    """Human-readable reason for every deducted minute of the day (empty when nothing is deducted)."""
    parts = []
    if day.late_minutes:
        parts.append("Late %d min (in %s, shift starts %s)" % (
            day.late_minutes, day.clock_in.strftime("%H:%M") if day.clock_in else "?",
            day.scheduled_start.strftime("%H:%M") if day.scheduled_start else "?"))
    if day.early_minutes:
        parts.append("Early logout %d min (out %s, shift ends %s)" % (
            day.early_minutes, day.clock_out.strftime("%H:%M") if day.clock_out else "?",
            day.scheduled_end.strftime("%H:%M") if day.scheduled_end else "?"))
    if day.deductible_break_minutes:
        s = "Unpaid break %d min beyond the %d min already excluded from the %d-hour shift (%d total - %d paid = %d unpaid)" % (
            day.deductible_break_minutes, day.unpaid_break_allowance, round(day.shift_minutes / 60),
            day.breaks.total, day.breaks.paid_allowance, day.breaks.unpaid)
        if day.breaks.over:
            s += "; includes %d min over-break beyond the %d-min limit, not deducted twice" % (
                day.breaks.over, day.breaks.allowance)
        parts.append(s)
    return "; ".join(parts)


def compute_pay(day: DayResult, rate: PayRate | None) -> dict:
    """Money for one day.

    Shift structure: a 9-hour shift = 8 paid hours + 60 min unpaid break. The 30-min paid break is
    inside the 8 paid hours (never added on top). Daily rate covers those 8 paid hours:
        hourly_rate = daily_rate / 8 ; minute_rate = hourly_rate / 60
    Hourly rate: minute_rate = hourly_rate / 60 ; base = standard paid minutes x minute_rate
    Deductions = (late + early logout + unpaid break beyond the shift's built-in unpaid allowance) x minute_rate.
    The built-in unpaid allowance = shift length - standard paid minutes (60 on a 9-hour shift), so the
    60 unpaid minutes of a normal 90-min break are already excluded from the 8 paid hours and are not deducted
    again. Over-break minutes are inside the deductible minutes and are never deducted twice.
    """
    zero = Decimal("0")
    cur = rate.currency if rate else ""
    if rate is None or day.session is None or not day.is_workday:
        # Day off work (extra) is recorded as overtime only. No rate => no pay computed.
        r = Decimal(rate.rate) if rate else None
        hourly = (r / 8 if rate.pay_type == PAY_DAILY else r) if rate else None
        return dict(pay_type=rate.pay_type if rate else "", currency=cur, rate=str(q(r)) if rate else "",
                    hourly_rate=str(q(hourly)) if rate else "",
                    minute_rate=str((hourly / 60).quantize(RATE4)) if rate else "",
                    payable_minutes=0, base_pay=zero, late_deduction=zero, early_deduction=zero,
                    unpaid_break_deduction=zero, total_deduction=zero, net_pay=zero, deduction_reasons="")
    r = Decimal(rate.rate)
    std = Decimal(day.schedule.standard_paid_minutes if day.schedule else 480)
    if rate.pay_type == PAY_DAILY:
        hourly = r / Decimal(8)
        minute_rate = hourly / Decimal(60)
        base = r
    else:
        hourly = r
        minute_rate = r / Decimal(60)
        base = std * minute_rate
    late_ded = Decimal(day.late_minutes) * minute_rate
    early_ded = Decimal(day.early_minutes) * minute_rate
    unpaid_ded = Decimal(day.deductible_break_minutes) * minute_rate  # beyond the shift's built-in unpaid allowance
    total_ded = late_ded + early_ded + unpaid_ded
    net = base - total_ded
    if net < zero:
        net = zero
    payable = int(std) - day.late_minutes - day.early_minutes - day.deductible_break_minutes
    return dict(pay_type=rate.pay_type, currency=cur, rate=str(q(r)), hourly_rate=str(q(hourly)),
                minute_rate=str(minute_rate.quantize(RATE4)), payable_minutes=max(0, payable), base_pay=q(base),
                late_deduction=q(late_ded), early_deduction=q(early_ded), unpaid_break_deduction=q(unpaid_ded),
                total_deduction=q(total_ded), net_pay=q(net), deduction_reasons=deduction_reasons(day))


def paid_breakdown(day: DayResult) -> dict:
    """Paid-hours breakdown for one day, in minutes, using the payroll rules:
        total paid   = the day's payable minutes (max = standard paid minutes, normally 480 = 8 h)
        paid break   = the paid part of the break (first 30 min), counted INSIDE the total, never on top
        regular work = total paid - paid break
    Open (still clocked in) days accrue in real time inside the scheduled shift; closed days use the
    same payable minutes as compute_pay(). Day-off work is extra/overtime only, so it has no paid time.
    """
    std = day.schedule.standard_paid_minutes if day.schedule else 480
    paid_allow = day.schedule.paid_break_minutes if day.schedule else 30
    out = dict(regular=0, paid_break=0, total=0, standard=std, open=day.session is not None and day.clock_out is None)
    if day.session is None or not day.is_workday or day.scheduled_start is None or day.scheduled_end is None:
        return out
    if day.clock_out is None:
        # time-based accrual, never above what the day can still pay after late / deductible break minutes
        cap = max(0, std - day.late_minutes - day.deductible_break_minutes)
        pb = min(day.shift_break_minutes, paid_allow)
        total = max(0, min(day.paid_work_minutes + pb, cap))
    else:
        total = max(0, std - day.late_minutes - day.early_minutes - day.deductible_break_minutes)
        pb = day.breaks.paid
    pb = min(pb, total)
    out.update(regular=total - pb, paid_break=pb, total=total)
    return out


def accrued_pay_now(day: DayResult, rate: PayRate | None, now: datetime | None = None) -> dict:
    """Dashboard-only running pay for a day that is still open (employee clocked in).

    accrued = payable minutes so far x minute rate, where payable minutes = time worked inside the
    scheduled shift so far, with the first `paid_break` break minutes paid and the rest unpaid,
    capped at the day's standard paid minutes (no overtime pay). Closed days use compute_pay().
    """
    now = now or now_utc()
    if day.session is None or day.clock_out is not None:
        return compute_pay(day, rate)
    zero = Decimal("0")
    base = compute_pay(day, rate)  # for the currency / rate fields
    base.update(payable_minutes=0, base_pay=zero, late_deduction=zero, early_deduction=zero,
                unpaid_break_deduction=zero, total_deduction=zero, net_pay=zero)
    if rate is None or not day.is_workday or day.scheduled_start is None or day.scheduled_end is None:
        return base  # day-off work is extra/overtime only and is not paid
    # Payable so far = paid work inside the shift + the paid part of in-shift breaks, capped at the day's standard
    paid_allow = day.schedule.paid_break_minutes if day.schedule else 30
    std = day.schedule.standard_paid_minutes if day.schedule else 480
    payable = paid_breakdown(day)["total"]   # time-based accrual inside the shift, capped by what the day can still pay
    r = Decimal(rate.rate)
    minute_rate = (r / Decimal(8) if rate.pay_type == PAY_DAILY else r) / Decimal(60)
    amount = q(Decimal(payable) * minute_rate)
    base.update(payable_minutes=payable, base_pay=amount, net_pay=amount)
    return base


def live_period_net(db: Session, start: date, end: date, employees: list[User], now: datetime | None = None) -> dict:
    """Running net pay for the period per currency, counting open sessions as 'clocked out now'."""
    now = now or now_utc()
    totals: dict[str, Decimal] = {}
    for u in employees:
        for d in days_in_range(db, u, start, end, now=now):
            if d.session is None:
                continue
            rate = sched_svc.rate_for(db, u.id, d.date)
            if rate is None:
                continue
            pay = accrued_pay_now(d, rate, now)
            totals[rate.currency] = totals.get(rate.currency, Decimal(0)) + pay["net_pay"]
    return {k: q(v) for k, v in totals.items()}


def build_line(day: DayResult, user: User, rate: PayRate | None) -> PayLine:
    pay = compute_pay(day, rate)
    sched = day.schedule
    shift = f"{sched.start_time.strftime('%H:%M')}-{sched.end_time.strftime('%H:%M')} {sched.timezone}" if sched else ""
    if not day.is_workday:
        shift = "Day off" + (f" ({day.exception_kind})" if day.exception_kind else "")
    return PayLine(
        employee_id=user.id, employee=user.full_name, date=day.date.isoformat(), weekday=day.date.strftime("%a"),
        status=day.status_label, scheduled_shift=shift,
        clock_in=day.clock_in.strftime("%H:%M") if day.clock_in else "",
        clock_out=day.clock_out.strftime("%H:%M") if day.clock_out else "",
        work_minutes=day.span_minutes, early_clockin_minutes=day.early_clockin_minutes,
        net_work_minutes=day.display_work_minutes,
        late_minutes=day.late_minutes, early_minutes=day.early_minutes,
        break_total=day.breaks.total, break_paid=day.breaks.paid, break_unpaid=day.breaks.unpaid,
        break_over=day.breaks.over, break_deductible=day.deductible_break_minutes,
        overtime_minutes=day.overtime_minutes,
        pay_type=pay["pay_type"], currency=pay["currency"], rate=pay["rate"], hourly_rate=pay["hourly_rate"],
        minute_rate=pay["minute_rate"], payable_minutes=pay["payable_minutes"],
        base_pay=str(pay["base_pay"]), late_deduction=str(pay["late_deduction"]),
        early_deduction=str(pay["early_deduction"]), unpaid_break_deduction=str(pay["unpaid_break_deduction"]),
        total_deduction=str(pay["total_deduction"]), net_pay=str(pay["net_pay"]),
        deduction_reasons=pay["deduction_reasons"], absent="ABSENT" if day.absent else "",
    )


def compute_period(db: Session, start: date, end: date, now: datetime | None = None,
                   employees: list[User] | None = None) -> tuple[list[dict], dict]:
    """All lines for all employees in the period + per-employee totals."""
    now = now or now_utc()
    employees = employees if employees is not None else sched_svc.all_employees(db)
    lines: list[dict] = []
    totals: dict[str, dict] = {}
    for u in employees:
        days = days_in_range(db, u, start, end, now=now)
        t = dict(employee=u.full_name, currency="", days_worked=0, absences=0, late_minutes=0, early_minutes=0,
                 break_total=0, break_paid=0, break_unpaid=0, break_over=0, break_deductible=0, overtime_minutes=0,
                 base_pay=Decimal(0), late_deduction=Decimal(0), early_deduction=Decimal(0),
                 unpaid_break_deduction=Decimal(0), total_deduction=Decimal(0), net_pay=Decimal(0))
        for d in days:
            rate = sched_svc.rate_for(db, u.id, d.date)
            line = build_line(d, u, rate)
            lines.append(asdict(line))
            if rate is not None:
                t["currency"] = rate.currency
            if d.session is not None:
                t["days_worked"] += 1
            if d.absent:
                t["absences"] += 1
            t["late_minutes"] += d.late_minutes
            t["early_minutes"] += d.early_minutes
            t["break_total"] += d.breaks.total
            t["break_paid"] += d.breaks.paid
            t["break_unpaid"] += d.breaks.unpaid
            t["break_deductible"] += d.deductible_break_minutes
            t["break_over"] += d.breaks.over
            t["overtime_minutes"] += d.overtime_minutes
            t["base_pay"] += Decimal(line.base_pay)
            t["late_deduction"] += Decimal(line.late_deduction)
            t["early_deduction"] += Decimal(line.early_deduction)
            t["unpaid_break_deduction"] += Decimal(line.unpaid_break_deduction)
            t["total_deduction"] += Decimal(line.total_deduction)
            t["net_pay"] += Decimal(line.net_pay)
        for k in ("base_pay", "late_deduction", "early_deduction", "unpaid_break_deduction", "total_deduction",
                  "net_pay"):
            t[k] = str(q(t[k]))
        totals[str(u.id)] = t
    return lines, totals


def get_report(db: Session, start: date, end: date) -> PayrollReport | None:
    stmt = select(PayrollReport).where(PayrollReport.period_start == start, PayrollReport.period_end == end)
    return db.execute(stmt).scalar_one_or_none()


def finalize_period(db: Session, start: date, end: date, by: str, now: datetime | None = None) -> PayrollReport:
    """Snapshot the period into payroll_reports and write xlsx/csv. Idempotent when already final."""
    from .exports import write_payroll_files  # local import to avoid cycle

    now = now or now_utc()
    existing = get_report(db, start, end)
    if existing and existing.finalized:
        return existing
    lines, totals = compute_period(db, start, end, now=now)
    rep = existing or PayrollReport(period_start=start, period_end=end, generated_at=to_db(now))
    rep.generated_at = to_db(now)
    rep.finalized = True
    rep.finalized_by = by
    rep.lines_json = json.dumps(lines)
    rep.totals_json = json.dumps(totals)
    xlsx, csv_path = write_payroll_files(start, end, lines, totals)
    rep.xlsx_path, rep.csv_path = str(xlsx), str(csv_path)
    db.add(rep)
    db.flush()
    return rep


def list_reports(db: Session) -> list[PayrollReport]:
    return list(db.execute(select(PayrollReport).order_by(PayrollReport.period_end.desc())).scalars())


# ---------------------------------------------------------------- edits after finalization

def finalized_report_for(db: Session, on: date) -> PayrollReport | None:
    """The finalized payroll snapshot whose period covers `on`, if any."""
    stmt = select(PayrollReport).where(PayrollReport.period_start <= on, PayrollReport.period_end >= on,
                                       PayrollReport.finalized.is_(True))
    return db.execute(stmt).scalars().first()


def finalized_note(db: Session, on: date) -> str:
    """Plain-language note for an attendance change on a date inside an already-finalized payroll period.
    Finalized snapshots are never rewritten; the live payroll preview shows the difference."""
    rep = finalized_report_for(db, on)
    if rep is None:
        return ""
    return (f"Payroll {rep.period_start}..{rep.period_end} is already finalized: its snapshot and files are "
            f"unchanged. The live recalculation for that period now differs — see 'Changed after "
            f"finalization' on the payroll page and settle it as an adjustment in a later payout.")


def changes_since_final(db: Session, rep: PayrollReport, now: datetime | None = None) -> list[dict]:
    """Per-employee difference between a finalized snapshot and a live recalculation of the same period
    (read-only; nothing is saved)."""
    final_totals = json.loads(rep.totals_json or "{}")
    _, live_totals = compute_period(db, rep.period_start, rep.period_end, now=now)
    out = []
    for key in sorted(set(final_totals) | set(live_totals)):
        f, l = final_totals.get(key, {}), live_totals.get(key, {})
        fn, ln = Decimal(f.get("net_pay") or "0"), Decimal(l.get("net_pay") or "0")
        fl, ll = int(f.get("late_minutes") or 0), int(l.get("late_minutes") or 0)
        if fn != ln or fl != ll or int(f.get("days_worked") or 0) != int(l.get("days_worked") or 0):
            out.append(dict(employee=l.get("employee") or f.get("employee", ""),
                            currency=l.get("currency") or f.get("currency", ""),
                            final_net=str(q(fn)), live_net=str(q(ln)), difference=str(q(ln - fn)),
                            final_days=int(f.get("days_worked") or 0), live_days=int(l.get("days_worked") or 0),
                            final_late=fl, live_late=ll))
    return out
