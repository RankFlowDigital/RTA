# Local Attendance & Payroll Tracker — Implementation Plan

## 1. Goal

A local-only web app that runs on one admin PC and is reachable by employees on the same
Wi-Fi/LAN from their phones or computers. No cloud, no external DB, no paid APIs, no internet.

## 2. Architecture

| Layer | Choice |
|---|---|
| Language | Python 3.11+ |
| Web framework | FastAPI + Uvicorn (single process) |
| Templates | Jinja2, server-rendered HTML; small vanilla JS for live timers |
| Database | SQLite (`data/attendance.db`) via SQLAlchemy 2.x ORM |
| Auth | PBKDF2-SHA256 password hashes (stdlib `hashlib`, 600k iterations, per-user salt); signed session cookie (Starlette `SessionMiddleware`, HttpOnly, SameSite=Lax); CSRF token on every POST form |
| Time | All timestamps stored as UTC; every calculation converts to the employee's assigned zone with `zoneinfo` |
| Scheduler | APScheduler `BackgroundScheduler` inside the app process: absence check (every 10 min), monthly-summary check + retention (daily) |
| Exports | `openpyxl` (xlsx) and stdlib `csv` |
| Tests | `pytest` (+ `httpx` test client) |

Folder layout:

```
app/
  main.py            app factory, middleware, scheduler startup
  config.py          .env settings
  database.py        engine / session
  models.py          ORM models
  auth.py            hashing, session helpers, role dependencies, CSRF
  services/
    timeutil.py      tz helpers
    schedule.py      effective schedule & rate lookups, exceptions
    attendance.py    per-day computation (late/early/breaks/overtime/status)
    breaks.py        break allowance and cutoff rules
    payroll.py       pay-period generation, pay computation, finalize
    overrides.py     admin status override (reopen an accidentally closed shift)
    payment_report.py admin-only email-ready Wise payment report
    absences.py      absence evaluation
    exports.py       xlsx / csv writers, monthly summary
    retention.py     backup + 30-day cleanup
    audit.py         audit log helper
    system_log.py    local system log (db + logs/system.log)
  routers/           auth, employee, admin, api
  templates/         Jinja2 pages
  static/            style.css, app.js
tests/               pytest suite
data/                attendance.db (created on first run)
backups/             SQLite backups
exports/payroll/     finalized biweekly payroll xlsx/csv
exports/monthly/     monthly summary xlsx/csv
logs/                system.log
```

## 3. Network / security model

* Uvicorn binds to `HOST` from `.env` (default `0.0.0.0` = every interface of the admin PC,
  which on a home/office network means only that LAN). A middleware additionally rejects any
  request whose client IP is not loopback or a private range (10/8, 172.16/12, 192.168/16,
  169.254/16, ::1, fc00::/7) when `PRIVATE_NETWORK_ONLY=true` (default).
* Port configured by `PORT` in `.env` (default 8000).
* Roles: `admin` and `employee`. Every route is guarded by a dependency
  (`require_admin`, `require_employee`, `require_user`). All data access for employees is
  filtered by `current_user.id` on the server; employee URLs never accept another user id.
* Employees never receive pay rates or payroll data in any template or JSON endpoint.
* Server timestamp (`datetime.now(timezone.utc)`) is the only clock used for actions.
* All state-changing routes are POST with CSRF token check.
* First run: if no admin exists, `/setup` creates one; afterwards `/setup` is disabled.

## 4. Data model

* **users** — id, username (unique), full_name, role, password_hash, is_active,
  approval_status (`pending` | `approved` | `rejected`), created_at. Only `approved` users can
  reach `/me`, `/api/me/*` or perform clock/break actions (checked in the auth dependency *and*
  in the attendance service).
* **invites** — token (unique, 256-bit urlsafe), note, created_by, created_at, expires_at
  (= created + 24 h), used_at, used_by, revoked. `/join/<token>` is valid only while not used,
  not expired and not revoked; accepting it creates a `pending` employee and burns the token.
* **schedule_versions** — user_id, effective_from (date), timezone, start_time, end_time,
  workdays ("0,1,2,3,4" Mon=0), grace_minutes, standard_paid_minutes (480),
  break_allowance_minutes (90), paid_break_minutes (30). The schedule effective on a date is
  the latest version with `effective_from <= date`, so changing a schedule later never
  alters past days.
* **settings.default_schedule** — JSON Global Default Shift Schedule managed on the Settings page.
  `schedule_for()` returns the employee's own version when one exists (or `None` for dates before
  their first version); only an employee with **no** individual versions gets a transient
  `ScheduleVersion` built from the default (`is_global_default=True`, never persisted), so edits
  to the default propagate to those employees only.
* **pay_rates** — user_id, effective_from, pay_type (`daily`|`hourly`), currency
  (`PHP`|`USD`), rate. Same effective-date lookup. Schema additions are applied to existing
  databases by `database._migrate()` (ALTER TABLE ADD COLUMN with safe defaults).
* **work_sessions** — user_id, work_date (local date in employee tz), clock_in_utc,
  clock_out_utc (nullable), timezone, source. Unique (user_id, work_date) ⇒ no duplicate
  clock-ins. Clock-out must be after clock-in and only once.
* **break_events** — session_id, start_utc, end_utc (nullable). Only one open break per
  session ⇒ no overlapping breaks.
* **day_exceptions** — user_id, date, kind (`day_off`, `holiday`, `leave`,
  `exception`, `working_day`), note. Unique (user_id, date).
* **absences** — user_id, date, created_at. Unique (user_id, date).
* **correction_requests** — user_id, work_date, kind (`clock_in`, `clock_out`,
  `break_start`, `break_end`), proposed_local (datetime in employee tz), reason, status
  (`pending`, `approved`, `rejected`), admin_note, reviewed_by_id, reviewed_at, created_by_id.
* **audit_logs** — immutable append-only: admin_id/name, employee_id/name, ts_utc, entity,
  entity_id, field, old_value, new_value, reason, correction_request_id.
* **settings** — key/value (payroll anchor Friday, default grace, retention days, etc.)
* **payroll_reports** — period_start, period_end, generated_at, finalized, lines_json
  (snapshot of every computed day), totals_json, xlsx_path, csv_path.
* **monthly_summaries** — year, month, generated_at, xlsx_path, csv_path, data_json.
* **system_logs** — ts_utc, level, message (cleanup, backups, scheduler activity).

## 5. Calculation rules (per employee, per local date)

Let `S` be the effective schedule, `tz` its timezone, `in`/`out` the clock times converted
to `tz`, `start`/`end` the scheduled times on that date.

* **Workday?** weekday ∈ S.workdays, overridden by a day exception:
  `day_off / holiday / leave / exception` ⇒ not a workday; `working_day` ⇒ workday.
* **Late minutes** = whole minutes of `in − start` if that exceeds `grace_minutes`, else 0
  (grace is a tolerance; once exceeded the full lateness counts). Only on workdays.
* **Early-logout minutes** = whole minutes of `end − out` if `out < end`, else 0. Only on
  workdays, only after clock-out.
* **Total work duration** = `out − in` (raw span); **net work** = span − total break.
* **Paid work (inside the shift only)**: `window = [max(in, start), min(out|now, end)]`;
  `paid_work = window − break minutes that fall inside the window`. Time before `start`
  is recorded as **early clock-in minutes** (never paid, never overtime, never payable);
  time after `end` is overtime (recorded only). Clocking in late starts paid time at the
  actual clock-in and the late minutes are still deducted by the existing late rule.
  Screens, the live employee timer, the dashboard's running Net Pay and the payroll
  "Net work in shift" column use this figure; the raw span is still exported.
* **Breaks**: total = Σ(break_end − break_start) in whole minutes.
  `paid = min(total, 30)`, `unpaid = max(0, total − 30)`, `over = max(0, total − 90)`.
  `over` is a subset of `unpaid` and is *never* added again.
  Remaining = `max(0, 90 − total)`.
* **Shift structure / deductible break**: `shift_minutes = end − start` (540 on a 9-hour
  shift). `unpaid_break_allowance = clamp(shift_minutes − standard_paid_minutes, 0, 90 − 30)`
  = 60 on a 9-hour shift: the unpaid break already excluded from the 8 paid hours
  (9 h − 60 min = 8 paid h; the 30-min paid break sits inside the 8 h).
  `deductible_break = max(0, unpaid − unpaid_break_allowance)` — the only break minutes that
  reduce pay (over-break is inside it, never deducted twice).
* **New break allowed** only if: clocked in, not clocked out, no open break,
  `total < 90`, and now < `end − 60 min`. A break that started before the cutoff may still
  be ended normally.
* **Overtime minutes** (informational, never paid): on a non-workday = net work minutes;
  on a workday = minutes worked after scheduled `end`.
* **Absent**: workday AND shift ended (now in tz > end) AND no work session AND no
  exception. Evaluated by the scheduler; stored once in `absences`. No pay deduction in v1.
* **Pay** (only workdays with a session; day-off work is overtime only):
  * daily: `hourly_rate = daily_rate / 8` (8 paid hours incl. the 30-min paid break),
    `minute_rate = hourly_rate / 60`; hourly: `minute_rate = rate / 60`
  * each line also carries currency, hourly_rate, minute_rate (4 dp) and a
    `deduction_reasons` text explaining every deducted minute
  * `base_pay` = daily: `rate`; hourly: `standard_paid_minutes × minute_rate`
  * `late_ded = late × minute_rate`, `early_ded = early × minute_rate`,
    `unpaid_break_ded = deductible_break × minute_rate` (over-break is inside it, not extra)
  * `total_ded = late_ded + early_ded + unpaid_break_ded`
  * `net_pay = base_pay − total_ded` (floor 0); `payable_minutes =
    standard_paid_minutes − late − early − deductible_break`
  * running pay (dashboard, open session) = `min(paid work inside the shift so far + paid break
    so far (≤30), standard_paid_minutes − late − deductible_break) × minute_rate`, so it lands
    on the payroll figure at clock-out
  * Money uses `Decimal`, rounded half-up to 2 places at the day level.
* **Pay periods**: anchor = admin-set payroll Friday. Period `k` ends on
  `anchor + 14k` (Friday) and starts 13 days earlier (Saturday). Changing the anchor only
  affects periods that are not yet finalized; finalized reports keep their snapshot.

## 6. Screens

1 Login · 2 First-time admin setup · 3 Employee dashboard (status card, live work timer,
break dashboard, 4 action buttons) · 4 Employee history (date filter) · 5 Employee
correction request · 6 Admin dashboard · 7 Employee management · 8 Schedule / workday /
timezone / rate settings (versioned) · 9 Attendance review (edit with reason, day
exceptions) · 10 Correction approval · 11 Biweekly payroll (preview / finalize / view) ·
12 Monthly summary · 13 Export center · 14 Audit log · 15 System settings (payroll anchor,
grace default, retention, backup now, cleanup now, system log).

## 6a. Admin status override (reopen shift)

* `services/overrides.reopen_shift()` — admin only (`require_admin` route
  `POST /admin/attendance/session/{id}/reopen`), reason required. Allowed only while
  `DayResult.can_reopen` is true: the session's local date is today and, on a workday, now is
  before the scheduled end. Clears `clock_out_utc` on the *existing* session (no new row) after
  writing two audit rows: `clock_out` (original time → "cleared by admin override at …") and
  `status_override` ("Clocked out" → "Clocked in / Working", with times). Employees stay blocked
  from a second clock-in on the same date by the existing unique (user_id, work_date) rule.

## 6c. Admin-only payment report

* Tables `payment_profiles` (one per user: role, employment_type, payout_frequency, pay_basis,
  fixed_amount, wise_email, payment_route, include_in_report, admin_notes) and
  `payment_reports` (period, status draft/finalized, generated/finalized/paid by+at, wise_json,
  lines_json, summary_json, content_text, content_html). Setting `mel_wise_email`.
* `services/payment_report.build()` calls `payroll.compute_period()` and takes each contractor's
  `net_pay`, deductions and Σ`payable_minutes` from it; fixed-basis contractors use their fixed
  amount per pay period minus the same engine's deductions. Sections: USD+direct → A;
  PHP+mel_wise → B/C; anything else is listed as "not in the email" with the reason.
* `compute_conversion()` is pure `Decimal`: converted = PHP ÷ rate; USD fee added after, PHP fee
  before; final rounded up (ROUND_CEILING) to the cent; optional override needs a reason;
  reconciliation = PHP deliverable after fee ≥ PHP required, else a SHORT warning.
* Finalize stores a frozen snapshot; `mark_paid()` is the only way anything becomes paid.
  All routes are under `require_admin`; employee pages and `/api/me/*` never include payout data.

## 6e. Correction deadline

* `services/deadline.py`: `deadline_for(user, work_date)` walks forward over the employee's business
  days (`schedule.is_workday` with exceptions; Mon–Fri when no schedule) and returns 23:59:59 of the
  2nd one in the employee's timezone; `is_locked()` / `assert_open(..., actor=None)` (raises
  `DeadlinePassed`, an `ActionError` + `ValueError`).
* 2026-11: the deadline binds employees only. `assert_open` returns immediately when `actor` is an
  active admin (`deadline.is_admin`). `corrections.create_request` passes `created_by`; `approve` /
  `reject` pass the admin and also refuse non-admin actors; admin routes (`session_edit`,
  `session_create`, `break_edit`, `employee_exception`, `settings_absence_mark/clear`) pass `actor=user`
  and sit behind `require_admin`. `pending()` lists every pending request; `is_expired()` now only
  means "past the employee deadline" (shown as a label).
* Finalized payroll is never rewritten: `payroll.finalized_report_for(d)`, `finalized_note(d)` (flash +
  audit reason suffix) and `changes_since_final(rep)` (finalized vs. live per employee, read-only) on the
  finalized payroll page.

## 6g. Correction list, admin edit, additional work, email spacing (2026-11)

* `corrections.list_requests(employee_id, status, page, per_page)`: filters first, then
  `ORDER BY (status = 'pending') first, created_at DESC, id DESC`, then OFFSET/LIMIT, plus a total count.
  Admin page: employee filter (All Employees), status filter, pager; Edit on approved/rejected requests
  pre-fills the create form with `edit_of`; the new correction supersedes via the existing `_supersede`.
* `services/additional_work.py`: `plan()` (read-only; engine preview on a transient `WorkSession` passed
  to `compute_day(session=...)`), `save()` (re-plans, saves only `ok` dates, audit `create` with
  `[batch <token>]`, clears an absence like the existing missing-record form), `token_used()`,
  `signature()` (save must match what was reviewed), `candidate_days()`. One record per employee per date
  (existing unique constraint) — conflicts are skipped, never merged. Routes
  `GET/POST /admin/attendance/additional`.
* `payment_report.render_text`: no blank lines inside a contractor block, one blank line between
  contractors and sections; `tidy_text()` (idempotent) also normalises older finalized snapshots for
  display/copy without changing what is stored; `text_to_html()` = one container with `<br>` line breaks;
  `clipboard()`. Copy button writes `text/plain` + `text/html` through a `copy` event (works on http LAN
  pages), falling back to plain text.

## 6d. Outage cause on corrections (informational)

* `services/late_lock.py` keeps the helpers (`is_late_record`, `break_return_due`, `outage_at`,
  `describe`); they are used only to tag a request's `outage_source` (`recorded` + `outage_id`, or
  `employee_reported`) at submission and to word the audit entry at approval. No gate: every request
  can be submitted and approved/rejected by the admin (subject to the deadline and the data-integrity
  checks). Admin-recorded outages (`POST /admin/settings/outage/record`) remain available.

## 6b. Power-outage recovery

* SQLite runs with WAL + `synchronous=FULL`: a confirmed action is on disk before the response.
* `outages` table: started_at (last heartbeat), ended_at (startup), details_json (who was clocked in /
  on break at the time), acknowledged. `recovery.detect_outage_on_startup()` runs once after start;
  a heartbeat setting is refreshed every 30 s; a gap > 3 min = outage (idempotent per start time).
* `absences._should_mark_absent()` returns False when an outage overlaps the scheduled shift; the day
  is flagged `DayResult.outage` / `needs_outage_review` for the admin, who can mark it manually.
* Startup also runs the absence pass and, if the last daily maintenance is older than 24 h, the
  maintenance job (backup, monthly summary, retention).

## 6f. Friendly LAN name (attendance.local)

* `services/mdns.py` announces `_http._tcp.local.` with server `<MDNS_NAME>.local.` (default
  `attendance`) via `zeroconf`, pointing at this PC's private IPv4 addresses (`lan_ips()`), port
  `PORT`. `start()` on app startup (after the scheduler), `stop()` on shutdown; failures are logged,
  never raised. Missing package / no LAN address → `status()["error"]`.
* Scheduler job `mdns_refresh` (every minute) re-registers the service when the IP list changes
  (router reset, new DHCP lease).
* Admin → Settings shows the *Employee link* row: URL, announced/not announced, and the IP fallbacks.
  `run.bat` prints both the name and the current IPv4 addresses at startup.
* Config: `ENABLE_MDNS` (default true), `MDNS_NAME`. No attendance, payroll or record logic touched.

## 6h. Device lock (proof of concept, off by default)

* Tables `devices` (user, name, kind key|secret, public_key, fingerprint, status pending|approved|rejected|revoked,
  decided_by/at, last_seen), `user_sessions` (sha256 of the cookie token → user, device, expires, revoked_at),
  `device_events` (append-only log). Created by `create_all`; no change to existing tables.
* `static/device.js`: in a secure context an ECDSA P-256 key pair is generated with a non-extractable private key
  and kept in IndexedDB; at sign-in it fetches `/login/challenge` and signs `rta-login:<nonce>:<username>`
  (raw r||s). In an insecure context (plain HTTP) a random 32-byte secret is kept instead.
* `services/devices.py`: `credential_from_form` (single-use 5-minute challenge, signature check with
  `cryptography`), `check_login_device` (new → pending + log, pending/rejected/revoked → refused),
  `start_session` / `session_ok` / `end_session`, `approve` (per-user limit) / `reject` / `revoke` (ends sessions),
  `revoke_all_for_user` (on deactivation). `auth.get_current_user` calls `session_ok` on every request when
  `DEVICE_LOCK_ENABLED`, so pages, forms and the JSON API are all covered server-side.
* Admin → Devices (`/admin/devices`, admin only); `python -m app.cli devices | approve-device [id]` at the server.
* `stop_app.ps1` now stops only the copy from its own folder / port, so a test copy can run beside production.

## 7. Retention

Daily job (`RETENTION_HOUR`, default 02:00 server time):

1. Write a consistent SQLite backup to `backups/attendance-YYYYMMDD-HHMMSS.db`
   (SQLite online backup API).
2. Cutoff = today − `RETENTION_DAYS` (30). For every work_date < cutoff, ensure the
   biweekly period containing it is finalized (auto-finalize if not) and the month
   containing it has a monthly summary file (auto-generate if not).
3. Delete `work_sessions` and `break_events` with work_date < cutoff.
4. Record counts in `system_logs` and `logs/system.log`.

Payroll reports, monthly summaries, exported xlsx/csv files, audit logs and correction
requests are never deleted. Monthly summaries for the previous month are also generated on
the first daily run of each new month into `exports/monthly/`.
