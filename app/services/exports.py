"""Excel (openpyxl) and CSV writers for payroll, monthly summary and attendance exports."""
from __future__ import annotations

import calendar
import csv
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import MonthlySummary
from . import schedule as sched_svc
from .attendance import days_in_range
from .timeutil import now_utc, to_db

PAYROLL_COLUMNS = [
    ("employee", "Employee"), ("date", "Date"), ("weekday", "Day"), ("status", "Status"),
    ("scheduled_shift", "Scheduled shift"), ("clock_in", "Clock in"), ("clock_out", "Clock out"),
    ("work_minutes", "Clocked span (min)"), ("early_clockin_minutes", "Early clock-in (min, unpaid)"),
    ("net_work_minutes", "Net work in shift (min)"),
    ("late_minutes", "Late (min)"), ("early_minutes", "Early logout (min)"),
    ("break_total", "Break total (min)"), ("break_paid", "Paid break (min)"),
    ("break_unpaid", "Unpaid break (min)"), ("break_over", "Over-break (min, inside unpaid)"),
    ("break_deductible", "Unpaid break deducted (min, beyond shift allowance)"),
    ("overtime_minutes", "Overtime (min, unpaid)"), ("pay_type", "Pay type"), ("currency", "Currency"),
    ("rate", "Rate"), ("hourly_rate", "Hourly rate"), ("minute_rate", "Minute rate"),
    ("payable_minutes", "Payable minutes"), ("base_pay", "Base pay"), ("late_deduction", "Late deduction"),
    ("early_deduction", "Early logout deduction"), ("unpaid_break_deduction", "Unpaid-break deduction"),
    ("total_deduction", "Total deduction"), ("net_pay", "Net pay"), ("deduction_reasons", "Deduction reasons"),
    ("absent", "Absence"),
]
TOTAL_COLUMNS = [
    ("employee", "Employee"), ("currency", "Currency"), ("days_worked", "Days worked"), ("absences", "Absences"),
    ("late_minutes", "Late (min)"), ("early_minutes", "Early logout (min)"), ("break_total", "Break total (min)"),
    ("break_paid", "Paid break (min)"), ("break_unpaid", "Unpaid break (min)"), ("break_over", "Over-break (min)"),
    ("break_deductible", "Unpaid break deducted (min)"),
    ("overtime_minutes", "Overtime (min)"), ("base_pay", "Base pay"), ("late_deduction", "Late deduction"),
    ("early_deduction", "Early logout deduction"), ("unpaid_break_deduction", "Unpaid-break deduction"),
    ("total_deduction", "Total deduction"), ("net_pay", "Net pay"),
]
PAY_KEYS = {"pay_type", "currency", "rate", "hourly_rate", "minute_rate", "payable_minutes", "base_pay",
            "late_deduction", "early_deduction", "unpaid_break_deduction", "total_deduction", "net_pay"}
ATTENDANCE_COLUMNS = [c for c in PAYROLL_COLUMNS if c[0] not in PAY_KEYS]

HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def _num(v):
    if isinstance(v, str):
        try:
            if v.strip() == "":
                return v
            return float(Decimal(v)) if "." in v else int(v)
        except Exception:
            return v
    return v


def _sheet(ws, columns, rows, title_row: str | None = None):
    r = 1
    if title_row:
        ws.cell(row=1, column=1, value=title_row).font = Font(bold=True, size=13)
        r = 3
    for i, (_, label) in enumerate(columns, start=1):
        c = ws.cell(row=r, column=i, value=label)
        c.fill, c.font = HEADER_FILL, HEADER_FONT
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for row in rows:
        r += 1
        for i, (key, _) in enumerate(columns, start=1):
            ws.cell(row=r, column=i, value=_num(row.get(key, "")))
    for i, (_, label) in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(28, len(label) + 2))
    ws.freeze_panes = ws.cell(row=(4 if title_row else 2), column=1)


def _csv(path: Path, columns, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([label for _, label in columns])
        for row in rows:
            w.writerow([row.get(key, "") for key, _ in columns])


def write_payroll_files(start: date, end: date, lines: list[dict], totals: dict, stem: str | None = None,
                        title: str | None = None) -> tuple[Path, Path]:
    d = settings.EXPORT_DIR / "payroll"
    d.mkdir(parents=True, exist_ok=True)
    stem = stem or f"payroll_{start.isoformat()}_to_{end.isoformat()}"
    wb = Workbook()
    ws = wb.active
    ws.title = "Totals"
    _sheet(ws, TOTAL_COLUMNS, list(totals.values()), title or f"Biweekly payroll {start} to {end} (Sat-Fri)")
    ws2 = wb.create_sheet("Daily detail")
    _sheet(ws2, PAYROLL_COLUMNS, lines, "Per-employee, per-day detail. Over-break is inside unpaid break; not deducted twice.")
    xlsx = d / f"{stem}.xlsx"
    wb.save(xlsx)
    csv_path = d / f"{stem}.csv"
    _csv(csv_path, PAYROLL_COLUMNS, lines)
    return xlsx, csv_path


def write_attendance_files(name: str, lines: list[dict], out_dir: Path | None = None) -> tuple[Path, Path]:
    d = out_dir or (settings.EXPORT_DIR / "attendance")
    d.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    _sheet(wb.active, ATTENDANCE_COLUMNS, lines, name)
    xlsx = d / f"{name}.xlsx"
    wb.save(xlsx)
    csv_path = d / f"{name}.csv"
    _csv(csv_path, ATTENDANCE_COLUMNS, lines)
    return xlsx, csv_path


# --- monthly summary -------------------------------------------------------------

def month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def compute_monthly(db: Session, year: int, month: int, now: datetime | None = None) -> list[dict]:
    from .payroll import compute_period
    start, end = month_range(year, month)
    _, totals = compute_period(db, start, end, now=now)
    rows = []
    for uid, t in totals.items():
        rows.append(dict(employee_id=int(uid), **t))
    return rows


def get_monthly(db: Session, year: int, month: int) -> MonthlySummary | None:
    return db.execute(select(MonthlySummary).where(MonthlySummary.year == year,
                                                   MonthlySummary.month == month)).scalar_one_or_none()


def generate_monthly(db: Session, year: int, month: int, force: bool = False,
                     now: datetime | None = None) -> MonthlySummary:
    now = now or now_utc()
    existing = get_monthly(db, year, month)
    if existing and not force:
        return existing
    rows = compute_monthly(db, year, month, now=now)
    d = settings.EXPORT_DIR / "monthly"
    d.mkdir(parents=True, exist_ok=True)
    stem = f"monthly_summary_{year:04d}-{month:02d}"
    wb = Workbook()
    _sheet(wb.active, TOTAL_COLUMNS, rows, f"Monthly summary {year:04d}-{month:02d}")
    xlsx = d / f"{stem}.xlsx"
    wb.save(xlsx)
    csv_path = d / f"{stem}.csv"
    _csv(csv_path, TOTAL_COLUMNS, rows)
    ms = existing or MonthlySummary(year=year, month=month, generated_at=to_db(now))
    ms.generated_at = to_db(now)
    ms.data_json = json.dumps(rows)
    ms.xlsx_path, ms.csv_path = str(xlsx), str(csv_path)
    db.add(ms)
    db.flush()
    return ms


def list_monthly(db: Session) -> list[MonthlySummary]:
    return list(db.execute(select(MonthlySummary).order_by(MonthlySummary.year.desc(),
                                                            MonthlySummary.month.desc())).scalars())
