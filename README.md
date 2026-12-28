# Local Attendance & Payroll Tracker

A local-only web app for employee clock-in/out, breaks, absences, corrections and biweekly
payroll. It runs on one admin PC; employees use their own phones or laptops on the **same
Wi-Fi/LAN**. No cloud, no internet, no external services.

* Python 3.11+, FastAPI, SQLite, SQLAlchemy, Jinja2, APScheduler, openpyxl, pytest
* Server time is the official time for every clock and break action.
* All timestamps are stored in UTC and shown in each employee's assigned timezone
  (`Asia/Manila` or `America/Los_Angeles`, DST-aware).

See `IMPLEMENTATION_PLAN.md` for the architecture, data model and calculation rules.

---

## 1. Setup on Windows (admin PC)

1. Install **Python 3.11 or newer** from <https://www.python.org/downloads/windows/>.
   Tick **"Add python.exe to PATH"** in the installer.
2. Copy this folder somewhere permanent, e.g. `C:\AttendanceTracker\`.
3. Double-click **`run.bat`**. It is the only script you need: on every start it
   * finds Python and creates the `.venv\` folder the first time,
   * checks that every dependency is installed and that `requirements.txt` has not changed —
     installing or updating **only** when something is missing (otherwise it skips straight to launch),
   * creates `.env` from `.env.example` and the `data/`, `exports/`, `backups/`, `logs/` folders if missing,
   * stops any copy of the app that is already running (so you never end up with an old version still
     answering on the port), asking for administrator permission if Windows requires it,
   * starts the app and opens the admin page in your browser (`OPEN_BROWSER=false` in `.env` disables that).
   If any step fails, the window stays open and shows the exact error.
   `run.bat setup` (or the optional `setup.bat`) runs the install/verify part only and exits.
4. Leave the `run.bat` window open while people use the system (closing it stops the server).

**Run in the background (recommended for the server PC):** double-click `RTA-Control.bat` → *6 Install*
(asks for administrator permission once). This registers the Windows Task Scheduler task **RTA Server**:

* starts when the PC starts (30 s after boot), **before anyone signs in**, as SYSTEM, with **no window**;
* a supervisor (`service\rta-service.ps1`) starts the app again whenever it stops unexpectedly (5 s, then
  longer after repeated quick failures, up to 2 min); Task Scheduler restarts the supervisor itself if needed;
* logs: `logs\service-YYYY-MM.log` (service events + the app's console output of earlier runs),
  `logs\rta-console.log` / `.err` (current run), plus the app's own `system.log` and `error.log`.

`RTA-Control.bat` is the admin panel: **Status** (service, process, web check, Cloudflare connector, last
log lines), **Start**, **Stop** (stays stopped until Start), **Restart**, **Logs**, **Install/repair**,
**Remove**. Also usable directly: `RTA-Control.bat status|start|stop|restart|logs|install|uninstall`.
With the service installed, `run.bat` installs any updated packages and then **restarts the service**
instead of opening a second copy; `stop.bat` stops it through the service.

Linux/macOS: `./run.sh` (same behaviour; `./run.sh setup` installs only).

### First login

1. On the admin PC open **http://localhost:8000**.
2. You are taken to **First-time admin setup**. Enter a name, admin username, password
   (min 8 characters) and, optionally, the first/next payroll Friday. This page disables
   itself once an admin exists.
3. Add employees, either way:
   * **Invite link (recommended)** — Employees → *Create invite link*. Copy the link and send it
     to the employee (chat, SMS…). They open it on their phone or laptop on the same Wi-Fi and
     enter their full name, preferred username and password. Each link works **once** and
     **expires after 24 hours**; you can cancel it from *Invite history*. The new account is
     **Pending approval**: the person can log in but only sees a "pending" page and cannot
     clock in, clock out or use the dashboard.
   * **Directly** — Employees → *Add an employee directly* with a username and initial password.
4. **Approve pending accounts**: Employees → *Waiting for approval* → *Review & approve*. On
   that page you set the timezone (Philippines or Pacific), shift start/end, workdays,
   pay type (daily/hourly), currency (PHP or USD), rate and effective-from date, then click
   *Approve & activate*. Only the admin ever sees pay type, currency, rate and effective dates.
   *Reject* blocks the account from logging in.
5. Set the **payroll Friday** in **Settings** if you skipped it (needed for payroll periods).

Forgot the admin password? Run `.venv\Scripts\python.exe -m app.cli reset-admin-password admin`
from the project folder.

---

## 2. Accessing the app on the local network

| Who | URL |
|---|---|
| Admin on the admin PC | `http://localhost:8000` |
| Employees (phone/laptop on the same Wi-Fi) | **`http://attendance.local:8000`** (friendly name, no IP needed) |
| Employees, fallback by IP | `http://<admin PC LAN IP>:8000`, e.g. `http://192.168.1.20:8000` |

**Friendly name (`attendance.local`).** The app announces itself on the LAN with mDNS/Bonjour
(`zeroconf`), so the name keeps working even when the router hands the PC a new IP. It is
re-announced every minute if the IP changes. Admin → Settings shows the current *Employee link*
and whether it is being announced. Windows 10/11, macOS, iPhone/iPad, Linux and current Android
browsers resolve `.local` names; if a device cannot, use the IP link instead. Settings in `.env`:
`ENABLE_MDNS=true`, `MDNS_NAME=attendance`. If the name does not resolve, allow Python through
Windows Firewall for **UDP port 5353** (Private profile).

Find the admin PC's LAN IP: open Command Prompt → `ipconfig` → look for **IPv4 Address** under
your Wi-Fi/Ethernet adapter (usually `192.168.x.x` or `10.x.x.x`). `run.bat` prints both links.

Tips:

* Give the admin PC a **fixed/reserved IP** in your router so the IP link does not change
  (the `attendance.local` name works either way).
* Employees can bookmark the address or "Add to Home Screen" on their phone.
* Windows Firewall may ask to allow Python on **private networks** the first time — allow it.
  If employees cannot connect, add an inbound rule for TCP port 8000 (Private profile only).
* The app rejects any request that does not come from a private/LAN or localhost address
  (`PRIVATE_NETWORK_ONLY=true`). Do **not** port-forward it on your router.

### Changing the port or other settings

Edit `.env` (created from `.env.example`) and restart `run.bat`:

```
PORT=8000                 # change to e.g. 8080
HOST=0.0.0.0              # all interfaces of this PC; or one LAN IP to bind a single adapter
PRIVATE_NETWORK_ONLY=true
OPEN_BROWSER=true         # open the admin page automatically when run.bat starts
SERVER_TIMEZONE=Asia/Manila
RETENTION_DAYS=30
RETENTION_HOUR=2          # daily maintenance at 02:05 server time
ABSENCE_CHECK_MINUTES=10
```

---

## 3. Daily use

**Employees** (`/me`): one page with the current status (Not clocked in / Working /
On break / Clocked out), a live work timer, the four buttons, and a live break dashboard
(total, paid, unpaid, remaining, over-break, and whether a new break is allowed). *My history*
shows late minutes, early logouts, breaks and absences with a date filter. *Corrections* lets
them request a missed clock-in/out or break start/end with a reason.

**Global default shift schedule**: Settings → *Global default shift schedule* (timezone, start/end,
workdays, grace, paid minutes, break allowance). It applies automatically to every employee who has
no individual schedule — existing and new. An employee's own schedule version always takes priority.
When approving or adding an employee, tick *Follow the global default shift schedule* to leave them
on the default; add a schedule version on their settings page any time to override it.

**Custom-range payroll**: Exports → *Payroll report for any date range* lets you download an
Excel/CSV with full pay columns for any start/end dates (e.g. the pay cycle that is still
running), optionally for one employee. The Payroll page also has *Download Excel/CSV (current
data)* on every period. These reflect data at the moment of export; *Finalize* freezes a period.

**Admin** (`/admin`): dashboard (working / on break / late / absent today, late and unpaid
break minutes today, pending corrections, current pay-period summary), employee management,
per-employee schedule/workday/timezone/rate versions and one-day exceptions, attendance
review with reason-required edits, correction approval, biweekly payroll (preview →
finalize → Excel/CSV), monthly summaries, export center, audit log and system settings.

Rules in short (details in `IMPLEMENTATION_PLAN.md`):

* Late = clock-in after scheduled start (beyond the configurable grace). Early logout =
  clock-out before scheduled end. Working on a day off is recorded as extra/overtime minutes
  only; overtime is never paid.
* Paid work time counts only minutes **inside the scheduled shift**. Clocking in early (e.g.
  04:30 for a 05:00 shift) is recorded as an early clock-in but is never paid, never overtime
  and never payable — paid time starts at 05:00. Clocking in late starts paid time at the actual
  clock-in and the missed minutes are still recorded as late and deducted as before.
* Corrections: approving a request changes the attendance record itself, so every screen, payroll
  figure, export and payment report recalculates from it on the next load — only *finalized*
  payroll / payment-report snapshots stay frozen. The Corrections page previews what an approval
  would do (current → proposed, late/early minutes) and refuses changes that would make the
  record invalid (a clock-in inside or after a recorded break, a break ending after clock-out).
* Correction deadline (employees): an employee can submit a correction for a work date only until
  **11:59 PM (employee's timezone) on the second business day after the work date**, business days
  being the employee's assigned workdays minus day-off/holiday/leave exceptions (Monday → Wednesday,
  Friday → Tuesday). After that the employee sees "Correction period has ended. Attendance, late, and
  overbreak records for this work date are final." **Admins are not limited by the deadline**: they can
  approve/reject any pending request, create or edit a correction, and edit records under Attendance
  for any date whose records still exist, however old (checked on the server; raw records older than `RETENTION_DAYS` are removed by the nightly cleanup, so they can no longer be edited; every change still needs a reason and is audited).
* Edits after payroll is finalized: the finalized payroll snapshot, its Excel/CSV files and any
  finalized payment report are **never rewritten**. The change shows in the live figures, the flash
  message and audit entry say the period was already finalized, and the finalized payroll page lists
  each affected employee under **Changed after finalization** (finalized vs. now, difference) so it can
  be settled as an adjustment in a later payout.
* Correction list (Admin → Corrections): requests awaiting approval first, then processed ones; newest
  *submitted* first within each group (submission time, not the work date). Filter by employee
  (All Employees or one person) and by status; 50 per page, same order on every page. Approved or
  rejected requests have an **Edit** button: it opens the form pre-filled; saving creates a new
  correction that replaces the earlier approved one (marked *superseded*, audit shows old → new).
* Log additional work (Admin → Attendance → "Log additional work"): pick an employee and one day, a
  date range or a payroll cutoff; tick only the dates actually worked (nothing is pre-ticked); give
  clock-in/out (optional break) and a reason; **Review entries** shows each date with worked hours,
  payable hours per payroll, overtime and day pay, and flags conflicts. Dates that already have a record,
  overlap a neighbouring record, are in the future or are older than the retention window (`RETENTION_DAYS`, default 30 — the nightly cleanup deletes raw records that old) are skipped — existing records are never
  replaced. Day-off dates are flagged: the existing payroll rules record them as overtime only and pay
  nothing. Saving re-validates on the server, saves exactly what was reviewed, and a resubmitted form is
  ignored. Each record is audited with the admin, time, values and reason.
* Correction requests: an employee submits the date, the event (clock-in, clock-out, break start or
  break end), the correct time and a reason; an outage cause (power / server) is optional. The admin
  sees every pending request with Approve and Reject right next to it, plus a preview (current →
  proposed, late/early minutes) and a block only when the result would be invalid (clock-in inside a
  break, break ending after clock-out). When an outage cause is given, the request is tagged
  "server-recorded outage #n" if a server/admin outage record covers the shift start (clock-in) or
  the required break-return time (break end), otherwise "employee-reported outage"; the audit entry
  carries the same wording. Admins can also edit records directly under Attendance.
* Re-corrections: a newly approved correction for the same event (clock-in, clock-out, or the
  same break's start/end) replaces the earlier approved one — the break instance is adjusted,
  never duplicated. The earlier request is marked *superseded* and the audit log records
  "correction #old: value → correction #new: value" with the admin, time and reason.
* Device lock (optional, `DEVICE_LOCK_ENABLED=true` in `.env`, off by default): only devices an admin approved
  can sign in. The first time someone signs in on a browser, the correct password creates a *pending device*
  and nothing more ("waiting for admin approval"). Admin → Devices lists requests with Approve / Reject,
  approved devices with **Revoke now** (ends that device's sessions at its next click) and a device log of
  every registration, decision and allowed or blocked sign-in. Only admins can approve; each person can have
  `MAX_DEVICES_PER_USER` (default 2) approved devices; deactivating a person revokes all their devices.
  On HTTPS or `localhost` the browser holds a protected key that cannot be copied out; on plain-HTTP LAN
  addresses browsers disable those keys, so a weaker browser secret is used (`DEVICE_ALLOW_SECRET_FALLBACK`).
  This recognises an approved browser installation, not the hardware: clearing site data, another browser or
  a private window is a new device that needs approval. Each address (LAN IP, `attendance.local`, the future
  HTTPS name) is a separate device registration, because browsers keep data per address.
  First admin device / recovery: sign in on the device, then at the server PC run
  `python -m app.cli approve-device` (or `python -m app.cli devices` to list them).
* Accidental clock-out: only an **admin** can put an employee back to Clocked in / Working, from the
  Dashboard or Attendance page ("Reopen shift"), while that same scheduled shift is still running, and
  only with a reason. The same work session is reopened (no duplicate clock-in); the original clock-out
  and the override (admin, date/time, previous → new status, reason) are written to the audit log, and all
  break, late, early-logout, deduction and payroll rules keep applying. Employees cannot clock in again
  by themselves until their next scheduled shift.
* Breaks: 90 min per shift; first 30 paid, the rest unpaid; over 90 = over-break (flagged,
  but it is part of the unpaid minutes — never deducted twice). No new break in the final
  60 minutes of the shift.
* Absent = workday, shift ended, never clocked in, no exception. Checked automatically every
  10 minutes; no pay is deducted for absences in v1.
* Shift structure: a full shift is **9 hours** start → end = **8 paid hours + 60 min unpaid break**.
  The 30-min paid break is *inside* the 8 paid hours, never added on top
  (9 h − 60 min unpaid = 8 paid h). Those 60 unpaid minutes are already excluded from the
  pay, so a normal 90-min break (30 paid + 60 unpaid) costs nothing; only unpaid break
  *beyond* the shift's built-in allowance (shift length − 8 h, capped at 60) is deducted —
  e.g. a 100-min break deducts 10 min, and that is the over-break, not deducted twice.
* **Payroll → Generate Payment Report** (admin only): an email-ready Wise payout list for a pay
  period. Amounts are the payroll engine's final figures (paid hours inside the shift, after
  late / early-logout / unpaid-break deductions and approved corrections) — nothing is
  recomputed. Each employee gets an admin-only *Payment profile* (role, employment type,
  payout frequency, pay basis hourly / daily / fixed per period / fixed monthly, fixed amount,
  Wise email, payment route, include yes/no, notes); Mel's Wise email lives in System settings.
  Section A lists USD contractors paid directly; Sections B/C give one summary line for PHP
  contractors paid through Mel's Wise account plus their detailed distribution. The admin enters
  the Wise quote by hand (rate, time, fee in USD or PHP); the USD amount to send is computed
  with `Decimal` and rounded *up* to the cent, with a reconciliation check that warns when the
  PHP distribution would be short. Preview, copy, download (HTML; print → PDF), save draft,
  finalize (permanent snapshot), mark paid (whole report or per contractor — never automatic),
  and a list of previous reports. Employees never see any of it. USD contractors are listed in the
  admin-set display order (System settings → Payment report; until one is saved there, the default
  is `USD_DISPLAY_ORDER` in `.env` — anyone not listed follows alphabetically) on the payroll page and
  in the report.
* Employee pages are time-only: the Today page has a "This pay period" card (payable work
  minutes/hours, payable workdays, late minutes, over-break minutes, deduction minutes = late +
  early logout + unpaid break beyond allowance, absences, break used, extra work) and My history
  shows the same per range. No rates, currency, deduction amounts or net pay ever appear on an
  employee page, card, table, export or in `/api/me/*` (a test enforces this).
* Employees see their paid hours as a breakdown on Today and My history — *Regular paid work*
  + *Paid break* = *Total paid hours* (e.g. 7h 30m + 30m = 8h 00m for a full 9-hour shift with
  no deductions). Today's figures tick live inside the shift and always equal the payroll
  payable minutes at clock-out.
* Daily rate covers those 8 paid hours:
  `hourly = daily ÷ 8`, `minute = hourly ÷ 60`, e.g. ₱800 → ₱100/h → ₱1.6667/min, so 14
  late minutes = ₱23.33. `net = daily − (late + early + unpaid break beyond allowance) × minute rate`.
  Hourly rate: `minute = hourly ÷ 60`, `net = (480 − late − early − unpaid break beyond allowance) × minute rate`.
  Every payroll line carries the hourly rate, minute rate, currency and a plain-language
  *Deduction reasons* column (e.g. "Unpaid break 10 min beyond the 60 min already excluded from
  the 9-hour shift (100 total − 30 paid = 70 unpaid); includes 10 min over-break…, not deducted twice").
* Pay periods: 14 days Saturday→Friday, anchored on the payroll Friday set in Settings.
  Finalized reports are frozen snapshots; later changes never alter them.

---

## 4. Backups

* **Automatic**: before every daily cleanup a copy of the database is written to `backups\`.
* **Manual**: double-click `backup.bat` (or Settings → *Backup database now*), or run
  `.venv\Scripts\python.exe -m app.cli backup`.
* **What to copy off the PC** (e.g. to a USB drive or manually to Google Drive): the latest file
  in `backups\` (made by `backup.bat` or the Settings page), the whole `exports\` folder and
  `data\.secret_key` (keeps logins valid after a restore). Do **not** rely on copying
  `data\attendance.db` by hand while the app is running: SQLite keeps recent changes in the
  companion `attendance.db-wal` file, so a bare copy of the `.db` can be missing data. The
  backup files in `backups\` are always complete.
* **Restore**: stop the app, delete `data\attendance.db`, `attendance.db-wal` and
  `attendance.db-shm`, copy the backup file in as `data\attendance.db`, start again.

## 5. Data retention

Every day at `RETENTION_HOUR` the app: (1) writes a backup, (2) makes sure every biweekly
payroll report and monthly summary that covers the data about to be removed exists (it
finalizes/generates them if missing), (3) deletes raw clock and break records older than
`RETENTION_DAYS` (30). Payroll reports, monthly summaries, exported files, audit logs and
correction requests are never deleted. Monthly summaries are also created automatically on
the 1st of each month into `exports\monthly\` — upload them to Google Drive by hand.
Everything the cleanup does is written to the System log (Settings page) and `logs\system.log`.

---

## 5b. Power outage / unexpected shutdown recovery

The app is designed so that losing power never loses attendance:

* **Nothing lives in memory.** Every clock-in, clock-out, break start and break end is written to the
  SQLite database the moment the employee presses the button, with `synchronous=FULL` (the write is
  flushed to disk before the employee sees the confirmation). Status, timers, late/early minutes,
  paid/unpaid/over-break and pay are always recomputed from those stored timestamps.
* **On restart** the server compares the time with its last heartbeat (stored every 30 s). A gap
  longer than 3 minutes is recorded as an outage. Employees who were clocked in keep their session:
  their timer continues from the **original** clock-in, an open break keeps running, and all the usual
  rules apply as if nothing happened. Nothing is created, reset or duplicated.
* **No false absences.** The automatic absence check skips any employee whose scheduled shift
  overlapped the outage (they may simply have been unable to clock in). Those days are listed on the
  dashboard under *Needs review* and marked *server outage* on the Attendance page, where you can add
  a record, set an exception, or mark the absence yourself (reason required, audited).
* **Missed maintenance catches up**: if the nightly backup/monthly-summary/cleanup job was missed while
  the PC was off, it runs shortly after startup.
* The **dashboard shows a banner** with the outage window and who was clocked in at that moment;
  dismiss it once reviewed. Settings → *Power-outage recovery* keeps the history and the last heartbeat.
* **Employees' phones** show a "connection lost" notice while the server is unreachable and reconnect
  automatically; their logins survive the restart. Anyone who could not clock in/out during the outage
  uses a normal correction request.

**Bring the server back automatically:** install the background service (`RTA-Control.bat` → *Install*;
`install_autostart.bat` does the same). It starts with Windows before anyone signs in, so no automatic
sign-in is needed. In the PC's BIOS/UEFI, "Restore on AC power loss: Power On" makes the PC itself start
again after a power cut. `uninstall_autostart.bat` removes the service. Only a UPS can keep the app *running* during the outage
itself; this recovery makes sure nothing is lost while it is down.

## 6. Tests

```
.venv\Scripts\python.exe -m pytest
```

72 tests cover invite links (single use, 24-hour expiry, cancel), pending-approval gating,
the approval form, currency, the ₱800 / 14-minute example, deduction reasons, late/early calculation, daily and hourly pay, paid/unpaid/over-break with no
double deduction, the final-hour break rule, absences after shift end, weekends and
exceptions, Manila and Pacific (DST) timezones, biweekly Friday periods, 30-day cleanup
while preserving exports, role permissions and the audit log on corrections.

---

## 7. Troubleshooting

| Problem | What to do |
|---|---|
| `run.bat` says Python not found | Install Python 3.11+ and tick "Add to PATH"; reopen the folder and run again. |
| "Internal Server Error" or a 500 page right after updating files | The app reloads page templates automatically but Python code only at startup. Stop `run.bat` (Ctrl+C) and start it again. |
| `run.bat` shows an error and waits | Read the message: it names the failing step (Python missing, pip install failed — check internet, port in use — change `PORT` in `.env`, or a Python error from the app). Press a key to close, fix, and run again. |
| "only one usage of each socket address" / "Address already in use" (exit code 3) | An older copy of the app was still holding the port. `run.bat` now stops every running copy first (asking for administrator permission via UAC if the old copy runs as another user, e.g. a Task Scheduler task with highest privileges). `stop.bat` does the same on its own. If a *different* program owns the port, change `PORT` in `.env`. |
| Employees get "site can't be reached" | Same Wi-Fi? Correct IP (`ipconfig`)? Windows Firewall allowing Python on **Private** networks? Guest Wi-Fi networks often block device-to-device traffic. |
| "This system is only available on the local network" | The request came from a non-private IP. Use the LAN address; do not expose the app through the router. |
| Employee says they clocked in but it shows nothing | Every action needs a confirmation message. Ask them to submit a correction request; the admin can also add the record in Attendance review (reason required, logged). |
| Wrong times shown | Check the employee's timezone in their schedule version and that the admin PC clock is correct — the server clock is the official time. |
| Someone forgot to clock out yesterday | Their dashboard shows a warning and lets them clock out; then fix the time with a correction request or an admin edit. |
| Invite link shows the wrong address | The link uses this PC's LAN IP at the moment it is created. If the IP changed, create a new link (old ones stay valid but must be retyped with the new IP). |
| Employee sees "Pending approval" | Approve them under Employees → Waiting for approval. |
| Lost admin password | `.venv\Scripts\python.exe -m app.cli reset-admin-password <username>` |
| Wiped database by mistake | Stop the app, restore a file from `backups\` to `data\attendance.db`. |

Command line helpers: `python -m app.cli backup | cleanup | absences | reset-admin-password`.

## 8. Folder layout

```
app/          application code (routers, services, templates, static)
tests/        pytest suite
data/         attendance.db + .secret_key (created on first run)
exports/      payroll/, monthly/, attendance/  (Excel + CSV, never auto-deleted)
backups/      SQLite backups
logs/         system.log
run.bat (stop old copy + setup + launch) stop.bat backup.bat setup.bat (optional) stop_app.ps1
install_autostart.bat / uninstall_autostart.bat   (and .sh equivalents)
.env.example  copy to .env to change port/host/retention
```
