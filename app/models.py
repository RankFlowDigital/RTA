from __future__ import annotations

from datetime import date, datetime, time

from sqlalchemy import (Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, Time,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base

ROLE_ADMIN = "admin"
ROLE_EMPLOYEE = "employee"

PAY_DAILY = "daily"
PAY_HOURLY = "hourly"

CURRENCIES = {"PHP": "₱", "USD": "$"}
TIMEZONE_LABELS = {"Asia/Manila": "Philippines time (Asia/Manila)",
                   "America/Los_Angeles": "Pacific time (America/Los_Angeles)"}

APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"

EXCEPTION_KINDS = {
    "day_off": "Scheduled day off",
    "holiday": "Holiday",
    "leave": "Approved leave",
    "exception": "Approved attendance exception",
    "working_day": "Temporary working day",
}
NON_WORKING_EXCEPTIONS = {"day_off", "holiday", "leave", "exception"}

CORRECTION_KINDS = {
    "clock_in": "Clock in",
    "clock_out": "Clock out",
    "break_start": "Break start",
    "break_end": "Break end",
}


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default=ROLE_EMPLOYEE)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    approval_status: Mapped[str] = mapped_column(String(16), nullable=False, default=APPROVAL_APPROVED)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Email used for the online (Cloudflare) sign-in; optional and never shown to other employees.
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)

    schedules: Mapped[list["ScheduleVersion"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    rates: Mapped[list["PayRate"]] = relationship(back_populates="user", cascade="all, delete-orphan")

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def is_approved(self) -> bool:
        return self.approval_status == APPROVAL_APPROVED


class Invite(Base):
    """Single-use employee invitation link; expires 24 hours after creation."""
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    note: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    created_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    used_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False, default="")  # new hire's online sign-in email


class ScheduleVersion(Base):
    __tablename__ = "schedule_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Manila")
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    workdays: Mapped[str] = mapped_column(String(32), nullable=False, default="0,1,2,3,4")  # Mon=0
    grace_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    standard_paid_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=480)
    break_allowance_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=90)
    paid_break_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user: Mapped[User] = relationship(back_populates="schedules")

    # True on the transient object built from the admin's Global Default Shift Schedule
    # (never persisted; used only when an employee has no individual schedule at all).
    is_global_default: bool = False

    @property
    def workday_set(self) -> set[int]:
        return {int(x) for x in self.workdays.split(",") if x.strip() != ""}


class PayRate(Base):
    __tablename__ = "pay_rates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    pay_type: Mapped[str] = mapped_column(String(16), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="PHP")
    rate: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user: Mapped[User] = relationship(back_populates="rates")


class WorkSession(Base):
    __tablename__ = "work_sessions"
    __table_args__ = (UniqueConstraint("user_id", "work_date", name="uq_session_user_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    clock_in_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    clock_out_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="employee")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    breaks: Mapped[list["BreakEvent"]] = relationship(back_populates="session", cascade="all, delete-orphan",
                                                      order_by="BreakEvent.start_utc")


class BreakEvent(Base):
    __tablename__ = "break_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("work_sessions.id"), nullable=False, index=True)
    start_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    end_utc: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="employee")

    session: Mapped[WorkSession] = relationship(back_populates="breaks")


class DayException(Base):
    __tablename__ = "day_exceptions"
    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_exception_user_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class Absence(Base):
    __tablename__ = "absences"
    __table_args__ = (UniqueConstraint("user_id", "date", name="uq_absence_user_date"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class CorrectionRequest(Base):
    __tablename__ = "correction_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    proposed_local: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # naive, employee tz
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    admin_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    outage_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="")   # power | server (late clock-in cause)
    outage_id: Mapped[int | None] = mapped_column(Integer, nullable=True)              # matching outage record (if any)
    outage_source: Mapped[str] = mapped_column(String(24), nullable=False, default="")  # recorded | employee_reported
    created_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    reviewed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user: Mapped[User] = relationship(foreign_keys=[user_id])


class AuditLog(Base):
    """Append-only. There is no route that updates or deletes rows."""
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    admin_id: Mapped[int] = mapped_column(Integer, nullable=False)
    admin_name: Mapped[str] = mapped_column(String(128), nullable=False)
    employee_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    employee_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    entity: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    old_value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    new_value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    correction_request_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")


class PayrollReport(Base):
    __tablename__ = "payroll_reports"
    __table_args__ = (UniqueConstraint("period_start", "period_end", name="uq_payroll_period"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    finalized_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    lines_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    totals_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    xlsx_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    csv_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")


class MonthlySummary(Base):
    __tablename__ = "monthly_summaries"
    __table_args__ = (UniqueConstraint("year", "month", name="uq_monthly"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    month: Mapped[int] = mapped_column(Integer, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    data_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    xlsx_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    csv_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")


class Outage(Base):
    """A period the server was not running (power cut, crash, PC off), detected on restart from the
    last heartbeat. Used to avoid false absences and to tell the admin what needs review."""
    __tablename__ = "outages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)  # last heartbeat
    ended_at_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False)                # server back
    details_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    acknowledged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="server")   # server (detected) | power (admin-recorded)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)               # None = affects everyone
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")  # empty = detected automatically


OUTAGE_KINDS = {"power": "Power outage", "server": "Server outage"}


class SystemLog(Base):
    __tablename__ = "system_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    message: Mapped[str] = mapped_column(Text, nullable=False)


# --- Admin-only payment report (Wise payout) -----------------------------------------

EMPLOYMENT_TYPES = {"full_time": "Full-time", "part_time": "Part-time", "contractor": "Contractor", "custom": "Custom"}
PAYOUT_FREQUENCIES = {"biweekly": "Bi-weekly", "monthly": "Monthly", "weekly": "Weekly", "custom": "Custom"}
PAY_BASES = {"hourly": "Hourly", "daily": "Daily", "fixed_period": "Fixed Per Pay Period",
             "fixed_monthly": "Fixed Monthly"}
PAYMENT_ROUTES = {"direct": "Direct to Contractor", "mel_wise": "Send to Mel's Wise Account for Distribution"}


class PaymentProfile(Base):
    """Admin-only payout details for one employee/contractor. Never exposed to employees."""
    __tablename__ = "payment_profiles"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    employment_type: Mapped[str] = mapped_column(String(16), nullable=False, default="contractor")
    payout_frequency: Mapped[str] = mapped_column(String(16), nullable=False, default="biweekly")
    pay_basis: Mapped[str] = mapped_column(String(16), nullable=False, default="hourly")
    fixed_amount: Mapped[str] = mapped_column(String(32), nullable=False, default="")  # decimal text, per pay period
    wise_email: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    payment_route: Mapped[str] = mapped_column(String(16), nullable=False, default="direct")
    include_in_report: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    admin_notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PaymentReport(Base):
    """Snapshot of an email-ready payment report for one pay period (draft or finalized)."""
    __tablename__ = "payment_reports"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")  # draft | finalized
    generated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    generated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finalized_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paid_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    wise_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")     # rate, time, fee, override, results
    lines_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")    # per-contractor snapshot (+ paid flags)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")  # totals, counts, warnings
    content_text: Mapped[str] = mapped_column(Text, nullable=False, default="")    # email-ready text
    content_html: Mapped[str] = mapped_column(Text, nullable=False, default="")


# ---------------------------------------------------------------- device lock

DEVICE_PENDING = "pending"
DEVICE_APPROVED = "approved"
DEVICE_REJECTED = "rejected"
DEVICE_REVOKED = "revoked"
DEVICE_KINDS = {"key": "Browser key (cannot be copied out of the browser)",
                "secret": "Browser secret (HTTP fallback, weaker)"}


class Device(Base):
    """A browser installation on a phone or computer that an admin approved (or has yet to approve)."""
    __tablename__ = "devices"
    __table_args__ = (UniqueConstraint("user_id", "fingerprint", name="uq_device_user_fp"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="key")
    public_key: Mapped[str] = mapped_column(Text, nullable=False, default="")   # base64 SPKI for kind "key"
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)  # sha256 hex
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=DEVICE_PENDING)
    user_agent: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class UserSession(Base):
    """Server-side login session tied to one device, so it can be ended at once."""
    __tablename__ = "user_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)            # sha256 hex of the cookie token
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DeviceEvent(Base):
    """Append-only record of device registration, decisions, revocations and login attempts."""
    __tablename__ = "device_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts_utc: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    event: Mapped[str] = mapped_column(String(48), nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    device_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
