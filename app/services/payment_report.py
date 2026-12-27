"""Admin-only Payroll Payment Report (email-ready Wise payout list).

Amounts come from the RTA payroll engine (payroll.compute_period): final payable hours inside the
scheduled shift, existing paid/unpaid break, late, early-logout, over-break, absence and approved
correction rules. Nothing is recomputed here. Fixed-basis contractors use their saved fixed amount per
pay period minus the same engine's deductions for the period. All money math is Decimal.
"""
from __future__ import annotations

import html
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (EMPLOYMENT_TYPES, PAY_BASES, PAY_DAILY, PAYMENT_ROUTES, PAYOUT_FREQUENCIES, PayRate,
                      PaymentProfile, PaymentReport, User)
from . import payroll
from . import schedule as sched_svc
from .timeutil import now_utc, to_db, to_local

MEL_WISE_KEY = "mel_wise_email"
USD_ORDER_KEY = "usd_display_order"
# The default order comes from .env (USD_DISPLAY_ORDER) so the public source holds no real names; an order
# saved in System settings always wins. Mel's order is set in his own .env; change only on his instruction.
CENT = Decimal("0.01")
RATE_PLACES = Decimal("0.0001")


# --- formatting ----------------------------------------------------------------------

def q2(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_money(currency: str, amount: Decimal) -> str:
    a = q2(Decimal(amount))
    if currency == "USD":
        return f"${a:,.2f}"
    return f"{currency} {a:,.2f}"


def fmt_hours(minutes: int) -> str:
    return f"{(Decimal(minutes) / Decimal(60)).quantize(CENT, rounding=ROUND_HALF_UP):.2f}"


def _dec(text: str, what: str, allow_empty: bool = False) -> Decimal | None:
    t = (text or "").strip().replace(",", "")
    if t == "":
        if allow_empty:
            return None
        raise ValueError(f"{what} is required.")
    try:
        v = Decimal(t)
    except InvalidOperation:
        raise ValueError(f"{what} is not a valid number.")
    if v < 0:
        raise ValueError(f"{what} cannot be negative.")
    return v


# --- payment profiles -------------------------------------------------------------------

def get_profile(db: Session, user_id: int) -> PaymentProfile | None:
    return db.get(PaymentProfile, user_id)


def profile_or_default(db: Session, user_id: int) -> PaymentProfile:
    p = get_profile(db, user_id)
    return p if p is not None else PaymentProfile(user_id=user_id)


def save_profile(db: Session, user_id: int, form: dict, now: datetime | None = None) -> PaymentProfile:
    now = now or now_utc()
    p = get_profile(db, user_id)
    if p is None:
        p = PaymentProfile(user_id=user_id)
        db.add(p)
    et, pf, pb, route = (form.get("employment_type", "contractor"), form.get("payout_frequency", "biweekly"),
                         form.get("pay_basis", "hourly"), form.get("payment_route", "direct"))
    if et not in EMPLOYMENT_TYPES or pf not in PAYOUT_FREQUENCIES or pb not in PAY_BASES or route not in PAYMENT_ROUTES:
        raise ValueError("Invalid selection.")
    fixed = _dec(form.get("fixed_amount", ""), "Fixed amount per pay period", allow_empty=True)
    if pb.startswith("fixed") and fixed is None:
        raise ValueError("Fixed Amount Per Pay Period is required for a fixed pay basis.")
    p.role = (form.get("role") or "").strip()[:128]
    p.employment_type, p.payout_frequency, p.pay_basis, p.payment_route = et, pf, pb, route
    p.fixed_amount = str(q2(fixed)) if fixed is not None else ""
    p.wise_email = (form.get("wise_email") or "").strip()[:256]
    p.include_in_report = form.get("include_in_report", "yes") == "yes"
    p.admin_notes = (form.get("admin_notes") or "").strip()
    p.updated_at = to_db(now)
    db.flush()
    return p


def usd_display_order(db: Session) -> list[str]:
    """Admin-set display order for USD contractors (names or first names, comma-separated)."""
    from ..config import settings
    raw = sched_svc.get_setting(db, USD_ORDER_KEY, settings.USD_DISPLAY_ORDER)
    return [x.strip() for x in raw.split(",") if x.strip()]


def _order_index(full_name: str, order: list[str]) -> int:
    """Position of this person in the admin-set order; len(order) when not listed (alphabetical tail)."""
    fn = (full_name or "").strip().lower()
    words = fn.split()
    for i, entry in enumerate(order):
        e = entry.lower()
        if fn == e or fn.startswith(e + " ") or e in words:
            return i
    return len(order)


def sort_usd_display(items: list, name_of, order: list[str]) -> list:
    """Stable sort: listed names first in the configured order, everyone else alphabetically after."""
    return sorted(items, key=lambda it: (_order_index(name_of(it), order), (name_of(it) or "").lower()))


def mel_wise_email(db: Session) -> str:
    return sched_svc.get_setting(db, MEL_WISE_KEY, "")


def type_label(p: PaymentProfile) -> str:
    return EMPLOYMENT_TYPES.get(p.employment_type, p.employment_type)


def frequency_label(p: PaymentProfile) -> str:
    return PAYOUT_FREQUENCIES.get(p.payout_frequency, p.payout_frequency)


def rate_label(p: PaymentProfile, rate: PayRate | None) -> str:
    cur = rate.currency if rate else ""
    if p.pay_basis == "fixed_period":
        return f"{fmt_money(cur, Decimal(p.fixed_amount or '0'))} per pay period"
    if p.pay_basis == "fixed_monthly":
        return f"{fmt_money(cur, Decimal(p.fixed_amount or '0'))} per pay period (fixed monthly)"
    if rate is None:
        return "no rate set"
    unit = "per day" if rate.pay_type == PAY_DAILY else "per hour"
    return f"{fmt_money(cur, Decimal(rate.rate))} {unit}"


# --- Wise conversion (Decimal only) ------------------------------------------------------

def compute_conversion(php_total: Decimal, wise: dict) -> dict:
    """Converted USD = PHP ÷ (PHP per USD). Fee in USD is added after conversion; fee in PHP is added
    before. The final amount is rounded UP to the cent so the PHP distribution is never short."""
    rate = _dec(wise.get("rate", ""), "Wise exchange rate")
    if rate == 0:
        raise ValueError("Wise exchange rate must be greater than zero.")
    fee = _dec(wise.get("fee", "0") or "0", "Wise fee amount")
    fee_cur = (wise.get("fee_currency") or "USD").upper()
    if fee_cur not in ("USD", "PHP"):
        raise ValueError("Wise fee currency must be USD or PHP.")
    php_total = Decimal(php_total)
    converted = php_total / rate
    if fee_cur == "USD":
        exact = converted + fee
    else:
        exact = (php_total + fee) / rate
    calculated = exact.quantize(CENT, rounding=ROUND_CEILING)
    override = _dec(wise.get("override", ""), "Override amount", allow_empty=True)
    override_reason = (wise.get("override_reason") or "").strip()
    if override is not None and override != calculated and not override_reason:
        raise ValueError("A reason is required when you override the calculated USD amount to send.")
    final = q2(override) if override is not None else calculated
    # Reconciliation: PHP that Wise would deliver for `final` after the fee
    if fee_cur == "USD":
        php_available = (final - fee) * rate
    else:
        php_available = final * rate - fee
    php_available = q2(php_available)
    ok = php_available >= php_total
    return {
        "rate": str(rate.normalize()) if rate == rate.to_integral() else str(rate),
        "rate_at": (wise.get("rate_at") or "").strip(),
        "fee": str(q2(fee)), "fee_currency": fee_cur,
        "php_total": str(q2(php_total)),
        "converted_before_fee": str(q2(converted)),
        "calculated_usd": str(calculated),
        "override": str(q2(override)) if override is not None else "",
        "override_reason": override_reason,
        "final_usd": str(final),
        "php_available_after_fee": str(php_available),
        "reconciled": ok,
        "shortfall_php": str(q2(php_total - php_available)) if not ok else "0.00",
    }


# --- report building ----------------------------------------------------------------------

@dataclass
class ReportLine:
    employee_id: int
    name: str
    role: str
    section: str            # usd_direct | php_mel | excluded
    currency: str
    amount: str             # final amount in the contractor's currency
    paid_hours: str | None  # "32.00" for hourly/daily, None for fixed
    payable_minutes: int
    rate_label: str
    pay_basis: str
    type: str
    frequency: str
    wise_email: str
    deduction_note: str
    exclusion_reason: str = ""
    paid_at: str = ""
    paid_by: str = ""
    engine: dict = field(default_factory=dict)  # totals from the payroll engine (audit trail)


def _deduction_note(t: dict, currency: str) -> str:
    parts = []
    if t["late_minutes"]:
        parts.append(f"late {t['late_minutes']} min")
    if t["early_minutes"]:
        parts.append(f"early logout {t['early_minutes']} min")
    if t["break_deductible"]:
        parts.append(f"unpaid break beyond allowance {t['break_deductible']} min")
    ded = Decimal(t["total_deduction"])
    note = ""
    if ded > 0:
        note = "Deductions applied (RTA payroll): " + ", ".join(parts) + f" = {fmt_money(currency, ded)}"
    if t["absences"]:
        note += ("; " if note else "") + f"Absent {t['absences']} day(s) (no pay deducted)"
    return note


def build(db: Session, start: date, end: date, wise: dict | None = None, now: datetime | None = None) -> dict:
    """Assemble the report data for a period from the payroll engine + payment profiles."""
    now = now or now_utc()
    employees = sched_svc.all_employees(db)
    lines, totals = payroll.compute_period(db, start, end, now=now, employees=employees)
    payable_by_emp: dict[int, int] = {}
    for ln in lines:
        payable_by_emp[ln["employee_id"]] = payable_by_emp.get(ln["employee_id"], 0) + int(ln["payable_minutes"] or 0)

    out_lines: list[ReportLine] = []
    for u in employees:
        p = get_profile(db, u.id)
        t = totals[str(u.id)]
        rate = sched_svc.rate_for(db, u.id, end)
        currency = t["currency"] or (rate.currency if rate else "")
        engine = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in t.items()}
        if p is None or not p.include_in_report:
            reason = "no payment profile" if p is None else "excluded (Include in Payment Report = No)"
            out_lines.append(ReportLine(u.id, u.full_name, p.role if p else "", "excluded", currency, "0.00", None,
                                        0, rate_label(p, rate) if p else "", p.pay_basis if p else "",
                                        type_label(p) if p else "", frequency_label(p) if p else "",
                                        p.wise_email if p else "", "", reason, engine=engine))
            continue
        if not currency:
            out_lines.append(ReportLine(u.id, u.full_name, p.role, "excluded", "", "0.00", None, 0,
                                        rate_label(p, rate), p.pay_basis, type_label(p), frequency_label(p),
                                        p.wise_email, "", "no pay rate / currency set", engine=engine))
            continue
        pm = payable_by_emp.get(u.id, 0)
        ded = Decimal(t["total_deduction"])
        if p.pay_basis in ("fixed_period", "fixed_monthly"):
            base = Decimal(p.fixed_amount or "0")
            amount = max(Decimal(0), base - ded)
            hours = None
        else:
            amount = Decimal(t["net_pay"])
            hours = fmt_hours(pm)
        note = _deduction_note(t, currency)
        if currency == "USD" and p.payment_route == "direct":
            section = "usd_direct"
        elif currency == "PHP" and p.payment_route == "mel_wise":
            section = "php_mel"
        else:
            section = "excluded"
        excl = ""
        if section == "excluded":
            excl = (f"{currency} with route '{PAYMENT_ROUTES.get(p.payment_route, p.payment_route)}' — the report only "
                    f"lists USD → Direct to Contractor and PHP → Mel's Wise account")
        elif section == "usd_direct" and not p.wise_email:
            excl = "missing Wise email"
        out_lines.append(ReportLine(u.id, u.full_name, p.role, section, currency, str(q2(amount)), hours, pm,
                                    rate_label(p, rate), p.pay_basis, type_label(p), frequency_label(p),
                                    p.wise_email, note, excl, engine=engine))

    usd = sort_usd_display([l for l in out_lines if l.section == "usd_direct"], lambda l: l.name, usd_display_order(db))
    php = [l for l in out_lines if l.section == "php_mel"]
    excluded = [l for l in out_lines if l.section == "excluded"]
    php_total = sum((Decimal(l.amount) for l in php), Decimal(0))
    usd_total = sum((Decimal(l.amount) for l in usd), Decimal(0))
    warnings = [f"{l.name}: {l.exclusion_reason}" for l in out_lines if l.exclusion_reason]
    mel_email = mel_wise_email(db)
    if php and not mel_email:
        warnings.append("Mel's Wise email is not set (System settings → Payment report).")
    conversion, conv_error = None, ""
    if wise is not None and php:
        try:
            conversion = compute_conversion(php_total, wise)
            if not conversion["reconciled"]:
                warnings.append(f"Wise quote is SHORT: the entered rate/fee/amount leaves PHP {conversion['php_available_after_fee']} "
                                f"available but PHP {conversion['php_total']} is required (short by PHP {conversion['shortfall_php']}).")
        except ValueError as ex:
            conv_error = str(ex)
    summary = {
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "usd_count": len(usd), "usd_total": str(q2(usd_total)),
        "php_count": len(php), "php_total": str(q2(php_total)),
        "final_usd_to_send": conversion["final_usd"] if conversion else "",
        "mel_wise_email": mel_email, "warnings": warnings, "excluded": [asdict(l) for l in excluded],
    }
    data = {"start": start, "end": end, "usd": usd, "php": php, "excluded": excluded, "summary": summary,
            "conversion": conversion, "conversion_error": conv_error, "wise_input": wise or {}}
    data["text"] = render_text(data)
    data["html"] = render_html(data)
    return data


# --- rendering ------------------------------------------------------------------------------

def _contractor_block(n: int, l: ReportLine, with_wise: bool) -> list[str]:
    """One contractor: every field on its own line, no blank lines inside the block, one blank line after."""
    out = [f"{n}. Contractor: {l.name}", f"   Role: {l.role or '—'}", f"   Pay Rate: {l.rate_label}",
           f"   Type: {l.type}", f"   Payout Frequency: {l.frequency}"]
    if with_wise:
        out += [f"   Wise: {l.wise_email or '—'}"]
    amt = fmt_money(l.currency, Decimal(l.amount))
    if l.paid_hours is not None:
        amt += f" ({l.paid_hours} paid hours)"
    out += [f"   Amount: {amt}"]
    if l.deduction_note:
        out += [f"   {l.deduction_note}"]
    out += [""]
    return out


SEPARATOR = "________________________________________________________________"


def render_text(d: dict) -> str:
    """Email text. Spacing: no blank lines inside a contractor block; exactly one blank line between
    contractors and between sections."""
    s, c = d["summary"], d["conversion"]
    L = ["Hi Boss,", "",
         f"Here’s the list of everyone we’re going to pay for the pay period {d['start']} to {d['end']}.", "",
         "USD CONTRACTORS — DIRECT PAYMENT", ""]
    n = 0
    for l in d["usd"]:
        n += 1
        L += _contractor_block(n, l, with_wise=True)
    if not d["usd"]:
        L += ["   (none this period)", ""]
    L += ["PHP CONTRACTORS — PAYMENT THROUGH MEL’S WISE ACCOUNT", ""]
    if d["php"]:
        n += 1
        final = fmt_money("USD", Decimal(c["final_usd"])) if c else "[enter the Wise quote to calculate]"
        L += [f"{n}. Contractor: People with PHP Pay",
              f"   Wise: To Mel’s Wise account for distribution ({s['mel_wise_email'] or '—'})",
              f"   Amount (USD Total): {final} for {s['php_count']} contractors",
              "   Note: See People with PHP Pay (Detailed Distribution) and the Conversion Note below.", "",
              SEPARATOR, "",
              "People with PHP Pay (Detailed Distribution)", ""]
        for i, l in enumerate(d["php"], start=1):
            L += _contractor_block(i, l, with_wise=False)
        L += ["Conversion Note:",
              f"- Total in PHP: {fmt_money('PHP', Decimal(s['php_total']))} ({s['php_count']} Contractors)"]
        if c:
            when = f" ({c['rate_at']})" if c["rate_at"] else ""
            L += [f"- Wise Conversion Rate: $1 = PHP {c['rate']}{when}",
                  f"- Wise Fee: {fmt_money(c['fee_currency'], Decimal(c['fee']))}",
                  f"- Total in USD: {final}",
                  f"- Note: Send {final} to Mel’s Wise account for distribution."]
            if c["override"]:
                L += [f"- Admin override of calculated {fmt_money('USD', Decimal(c['calculated_usd']))}: {c['override_reason']}"]
        else:
            L += ["- Wise Conversion Rate: [enter the Wise quote]", "- Wise Fee: [enter the Wise fee]",
                  "- Total in USD: [calculated after the Wise quote is entered]"]
    else:
        L += ["   (none this period)"]
    return tidy_text("\n".join(L))


def _is_block_line(line: str) -> bool:
    st = line.lstrip()
    return line.startswith("   ") or (st[:1].isdigit() and ". Contractor:" in st) or st == "Conversion Note:" \
        or st.startswith("- ")


def tidy_text(text: str) -> str:
    """Normalise spacing (idempotent). Removes blank lines inside a contractor / conversion-note block and
    collapses runs of blank lines to one. Also used to copy reports finalized before this layout, without
    changing their stored snapshot. Wording, indentation and numbering are untouched."""
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n")]
    out: list[str] = []
    for i, ln in enumerate(lines):
        if ln.strip():
            out.append(ln)
            continue
        if not out or not out[-1].strip():
            continue                                      # collapse repeated blank lines
        nxt = next((x for x in lines[i + 1:] if x.strip()), None)
        if nxt is None:
            continue
        inside = _is_block_line(out[-1]) and (nxt.startswith("   ") or nxt.lstrip().startswith("- ")) \
            and not out[-1].strip() == SEPARATOR
        if inside and not (out[-1].startswith("   ") and nxt.strip() == "(none this period)"):
            continue                                      # blank between two fields of the same block
        out.append("")
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


def text_to_html(text: str) -> str:
    """Email-safe HTML of the text: one container, lines joined with <br> (no paragraphs, no per-line
    blocks), so pasting into Gmail / Outlook keeps exactly the same line spacing as the text."""
    rows = []
    for raw in text.rstrip("\n").split("\n"):
        stripped = raw.strip()
        if not stripped:
            rows.append("")
            continue
        indent = "&nbsp;" * (len(raw) - len(raw.lstrip(" ")))
        body = html.escape(stripped)
        if stripped.startswith("Amount"):
            body = f"<strong>{body}</strong>"
        elif stripped.startswith("Wise:") and "@" in stripped:
            email = stripped.split("(")[-1].rstrip(")") if "(" in stripped else stripped[len("Wise:"):].strip()
            body = body.replace(html.escape(email), f'<a href="mailto:{html.escape(email)}">{html.escape(email)}</a>')
        elif stripped.isupper() or stripped.startswith("People with PHP Pay") or stripped == "Conversion Note:":
            body = f"<strong>{body}</strong>"
        rows.append(indent + body)
    return ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.45;margin:0;padding:0">'
            + "<br>\n".join(rows) + "</div>")


def render_html(d: dict) -> str:
    """Same content as the text, as simple email-safe HTML (bold Amount lines, mailto links)."""
    return text_to_html(render_text(d))


def clipboard(text: str) -> dict:
    """What the Copy button puts on the clipboard (plain text + HTML), for new and older snapshots alike."""
    t = tidy_text(text or "")
    return {"text": t, "html": text_to_html(t)}


def standalone_html(d_or_report: dict | PaymentReport) -> str:
    if isinstance(d_or_report, PaymentReport):
        title = f"Payment report {d_or_report.period_start} to {d_or_report.period_end}"
        body, status = clipboard(d_or_report.content_text)["html"], d_or_report.status
    else:
        title = f"Payment report {d_or_report['start']} to {d_or_report['end']}"
        body, status = d_or_report["html"], "preview"
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;font-size:14px;line-height:1.45;color:#111;max-width:820px;margin:32px auto;padding:0 20px}}
.meta{{color:#666;font-size:12px;margin-bottom:18px}}@media print{{.meta{{display:none}}}}</style></head>
<body><div class="meta">{html.escape(title)} · {status} · generated by Local Attendance &amp; Payroll Tracker. Use your browser's Print → Save as PDF for a PDF copy.</div>
{body}</body></html>"""


# --- persistence ----------------------------------------------------------------------------

def get_for_period(db: Session, start: date, end: date) -> PaymentReport | None:
    stmt = (select(PaymentReport).where(PaymentReport.period_start == start, PaymentReport.period_end == end)
            .order_by(PaymentReport.id.desc()).limit(1))
    return db.execute(stmt).scalar_one_or_none()


def list_reports(db: Session) -> list[PaymentReport]:
    return list(db.execute(select(PaymentReport).order_by(PaymentReport.period_end.desc(),
                                                           PaymentReport.id.desc())).scalars())


def save(db: Session, data: dict, admin: User, finalize: bool = False, now: datetime | None = None) -> PaymentReport:
    """Save the current build as the period's draft, or finalize it into a permanent snapshot."""
    now = now or now_utc()
    rep = get_for_period(db, data["start"], data["end"])
    if rep is not None and rep.status == "finalized":
        raise ValueError("This period already has a finalized payment report. Open it under Previous payment reports.")
    if finalize:
        if data["php"] and not data["conversion"]:
            raise ValueError("Enter the Wise quote (rate and fee) before finalizing: the PHP section needs the USD amount to send.")
        if data["conversion_error"]:
            raise ValueError(data["conversion_error"])
        if data["php"] and not data["summary"]["mel_wise_email"]:
            raise ValueError("Set Mel's Wise email in System settings before finalizing.")
    if rep is None:
        rep = PaymentReport(period_start=data["start"], period_end=data["end"], generated_by=admin.full_name,
                            generated_at=to_db(now))
        db.add(rep)
    rep.generated_by, rep.generated_at = admin.full_name, to_db(now)
    rep.wise_json = json.dumps({"input": data["wise_input"], "result": data["conversion"]})
    rep.lines_json = json.dumps([asdict(l) for l in data["usd"] + data["php"] + data["excluded"]])
    rep.summary_json = json.dumps(data["summary"])
    rep.content_text, rep.content_html = data["text"], data["html"]
    if finalize:
        rep.status, rep.finalized_by, rep.finalized_at = "finalized", admin.full_name, to_db(now)
    else:
        rep.status = "draft"
    db.flush()
    return rep


def mark_paid(db: Session, rep: PaymentReport, admin: User, employee_id: int | None = None,
              now: datetime | None = None) -> None:
    """Mark the whole report, or one contractor line, as paid. Never automatic."""
    now = now or now_utc()
    stamp = to_local(now, "Asia/Manila").strftime("%Y-%m-%d %H:%M")
    lines = json.loads(rep.lines_json)
    for l in lines:
        if l["section"] == "excluded":
            continue
        if employee_id is None or l["employee_id"] == employee_id:
            l["paid_at"], l["paid_by"] = stamp, admin.full_name
    rep.lines_json = json.dumps(lines)
    if employee_id is None or all(l.get("paid_at") for l in lines if l["section"] != "excluded"):
        rep.paid_by, rep.paid_at = admin.full_name, to_db(now)
    db.flush()
