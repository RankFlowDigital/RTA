"""Five admin improvements (2026-11): correction list order + employee filter, admin edits of old
corrections, logging additional work (single / bulk), and email-copy spacing."""
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.models import AuditLog, CorrectionRequest, WorkSession
from app.services import additional_work, attendance, corrections, deadline, payment_report, payroll
from app.services import schedule as sched_svc
from app.services.timeutil import to_db
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
UTC = ZoneInfo("UTC")


def mnl(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=MNL)


def worked(db, e, d, cin=(5, 0), cout=(14, 0)):
    attendance.clock_in(db, e, now=mnl(d.year, d.month, d.day, *cin))
    attendance.clock_out(db, e, now=mnl(d.year, d.month, d.day, *cout))


# ---------------------------------------------------------------- 1 + 2: order, filter, paging

def _req(db, e, admin, work_date, submitted, status="pending"):
    cr = corrections.create_request(db, e, work_date, "clock_out", datetime.combine(work_date, time(14, 0)), "x", e)
    cr.created_at = to_db(submitted)
    if status != "pending":
        cr.status, cr.reviewed_by_id, cr.reviewed_at = status, admin.id, to_db(submitted + timedelta(hours=1))
    db.flush()
    return cr


def _setup_requests(db):
    admin = make_admin(db)
    a = make_employee(db, username="alice", full_name="Alice A")
    b = make_employee(db, username="bob", full_name="Bob B")
    d1, d2 = date(2026, 9, 21), date(2026, 9, 18)       # work dates deliberately NOT in submission order
    base = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)
    r = {}
    r["a_p_old"] = _req(db, a, admin, d1, base)                               # pending, oldest
    r["b_p_new"] = _req(db, b, admin, d2, base + timedelta(hours=5))          # pending, newest (older work date)
    r["a_p_mid"] = _req(db, a, admin, d2, base + timedelta(hours=2))          # pending, middle
    r["a_ok_new"] = _req(db, a, admin, d1, base + timedelta(hours=6), "approved")   # processed, newest overall
    r["b_rej"] = _req(db, b, admin, d1, base + timedelta(hours=3), "rejected")
    r["a_sup_old"] = _req(db, a, admin, d2, base - timedelta(hours=1), "superseded")
    db.commit()
    return admin, a, b, r


def test_pending_first_then_processed_newest_submission_first(db):
    admin, a, b, r = _setup_requests(db)
    rows, total = corrections.list_requests(db)
    assert total == 6
    assert [x.id for x in rows] == [r[k].id for k in ("b_p_new", "a_p_mid", "a_p_old", "a_ok_new", "b_rej", "a_sup_old")]
    # paging keeps exactly the same order, no row twice or missing
    paged = []
    for p in (1, 2, 3):
        chunk, t = corrections.list_requests(db, page=p, per_page=2)
        assert t == 6
        paged += [x.id for x in chunk]
    assert paged == [x.id for x in rows]


def test_employee_and_status_filters_combine_with_order_and_paging(db):
    admin, a, b, r = _setup_requests(db)
    rows, total = corrections.list_requests(db, employee_id=a.id)
    assert total == 4 and [x.id for x in rows] == [r[k].id for k in ("a_p_mid", "a_p_old", "a_ok_new", "a_sup_old")]
    rows, total = corrections.list_requests(db, employee_id=a.id, status="pending", per_page=1, page=2)
    assert total == 2 and [x.id for x in rows] == [r["a_p_old"].id]
    rows, total = corrections.list_requests(db, employee_id=b.id, status="processed")
    assert [x.id for x in rows] == [r["b_rej"].id]


def test_corrections_page_employee_filter(client, db):
    admin, a, b, r = _setup_requests(db)
    login(client, "admin", "adminpass123")
    page = client.get("/admin/corrections").text
    assert "All Employees" in page
    rows = re.findall(r"<tr>\s*<td>(\d+)</td><td>([^<]+)</td>", page)
    assert [n for _, n in rows][:3] == ["Bob B", "Alice A", "Alice A"]                 # newest pending (Bob) on top
    page = client.get(f"/admin/corrections?employee_id={a.id}").text
    rows = re.findall(r"<tr>\s*<td>(\d+)</td><td>([^<]+)</td>", page)
    assert rows and {n for _, n in rows} == {"Alice A"}
    assert [int(i) for i, _ in rows] == [r[k].id for k in ("a_p_mid", "a_p_old", "a_ok_new", "a_sup_old")]
    page = client.get(f"/admin/corrections?employee_id={b.id}&status=pending").text
    rows = re.findall(r"<tr>\s*<td>(\d+)</td><td>([^<]+)</td>", page)
    assert [int(i) for i, _ in rows] == [r["b_p_new"].id]
    # an employee cannot open the admin list
    client.cookies.clear()
    login(client, "alice", "password123")
    assert client.get("/admin/corrections", follow_redirects=False).status_code in (302, 303, 403)


# ---------------------------------------------------------------- 3: admin edits historical corrections

def test_admin_edits_old_approved_correction_and_finalized_payroll_is_untouched(client, db, monkeypatch):
    admin = make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    e = make_employee(db, start=time(5, 0), end=time(14, 0))
    d = date(2026, 10, 5)
    worked(db, e, d, cin=(5, 30))                     # 30 min late
    db.commit()
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 10, 6, 9))
    cr = corrections.create_request(db, e, d, "clock_in", datetime(2026, 10, 5, 5, 20), "traffic", e)
    corrections.approve(db, cr, admin, "ok")                 # late 20
    rep = payroll.finalize_period(db, date(2026, 9, 26), date(2026, 10, 9), by="Admin One")
    db.commit()
    frozen = rep.totals_json
    assert payroll.changes_since_final(db, rep) == []

    # weeks later, past the employee deadline, the admin edits that approved correction to 05:00
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 11, 20, 9))
    tok = login(client, "admin", "adminpass123")
    r = client.get(f"/admin/corrections?edit={cr.id}")
    assert r.status_code == 200 and f"Edit correction #{cr.id}" in r.text and 'value="05:20"' in r.text
    r = client.post("/admin/corrections/create", data={"csrf_token": tok, "employee_id": str(e.id), "work_date": str(d),
                                                       "kind": "clock_in", "proposed_time": "05:00", "reason": "badge log",
                                                       "approve_now": "1", "edit_of": str(cr.id)}, follow_redirects=True)
    assert r.status_code == 200 and "already finalized" in r.text
    db.expire_all()
    assert attendance.compute_day(db, e, d, now=mnl(2026, 11, 20, 9)).late_minutes == 0
    assert db.get(CorrectionRequest, cr.id).status == "superseded"           # explicit, audited replacement
    new = db.execute(select(CorrectionRequest).where(CorrectionRequest.id != cr.id)).scalar_one()
    assert new.status == "approved" and new.reason.startswith(f"Admin edit of correction #{cr.id}")
    logs = db.execute(select(AuditLog).where(AuditLog.correction_request_id == new.id)).scalars().all()
    fields = {l.field: l for l in logs}
    assert fields["clock_in"].old_value.endswith("05:20") and fields["clock_in"].new_value.endswith("05:00")
    assert fields["clock_in"].admin_name == "Admin One" and "finalized" in fields["clock_in"].reason
    assert "clock_in_superseded" in fields
    # finalized snapshot unchanged; the difference is shown, not applied
    assert db.get(type(rep), rep.id).totals_json == frozen
    diff = payroll.changes_since_final(db, db.get(type(rep), rep.id))
    assert len(diff) == 1 and diff[0]["final_late"] == 20 and diff[0]["live_late"] == 0
    assert Decimal(diff[0]["difference"]) == Decimal("33.33")                 # 20 min x 1.6667
    page = client.get("/admin/payroll?start=2026-09-26&end=2026-10-09").text
    assert "Changed after finalization" in page and "33.33" in page


def test_admin_can_reject_old_pending_request(db, monkeypatch):
    admin = make_admin(db)
    e = make_employee(db)
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 9, 22, 9))
    cr = corrections.create_request(db, e, date(2026, 9, 21), "clock_out", datetime(2026, 9, 21, 17, 0), "x", e)
    monkeypatch.setattr(deadline, "now_utc", lambda: mnl(2026, 11, 20, 9))
    corrections.reject(db, cr, admin, "no evidence")
    assert cr.status == "rejected"


# ---------------------------------------------------------------- 4: additional work

def _aw_setup(db):
    admin = make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    e = make_employee(db, start=time(5, 0), end=time(14, 0))      # Mon–Fri, PHP 800/day
    worked(db, e, date(2026, 9, 29))                                 # Tue already has a record
    db.commit()
    return admin, e


def test_bulk_plan_lists_exact_dates_hours_and_conflicts(db):
    admin, e = _aw_setup(db)
    dates = [date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 3)]   # Mon, Tue(dup), Wed, Sat
    plan = additional_work.plan(db, e, dates, time(5, 0), time(14, 0), time(9, 0), time(10, 30),
                                now=mnl(2026, 10, 10, 9))
    by = {x.date: x for x in plan}
    assert [x.date for x in plan] == dates                            # only the ticked dates, nothing assumed
    assert by[date(2026, 9, 29)].ok is False and "already exists" in by[date(2026, 9, 29)].conflict
    mon = by[date(2026, 9, 28)]
    assert mon.ok and mon.work_minutes == 450 and mon.break_minutes == 90 and mon.payable_minutes == 480
    assert mon.net_pay == "800.00" and not mon.flags
    sat = by[date(2026, 10, 3)]
    assert sat.ok and sat.payable_minutes == 0 and sat.overtime_minutes == 450 and "day-off" in sat.flags[0]
    # the preview never touched the database
    assert db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalars().all().__len__() == 1


def test_bulk_save_skips_conflicts_blocks_duplicates_and_counts_once(db):
    admin, e = _aw_setup(db)
    before = db.execute(select(WorkSession).where(WorkSession.work_date == date(2026, 9, 29))).scalar_one()
    before_in = before.clock_in_utc
    dates = [date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30)]
    tok = additional_work.new_token()
    saved, skipped = additional_work.save(db, admin, e, dates, time(5, 0), time(14, 0), None, None,
                                          "worked offline, confirmed by supervisor", tok, now=mnl(2026, 10, 10, 9))
    db.commit()
    assert [x.date for x in saved] == [date(2026, 9, 28), date(2026, 9, 30)] and [x.date for x in skipped] == [date(2026, 9, 29)]
    assert db.get(WorkSession, before.id).clock_in_utc == before_in          # existing record kept as is
    # resubmitting the same reviewed form is refused, and a fresh token still cannot double count
    with pytest.raises(ValueError, match="already saved"):
        additional_work.save(db, admin, e, dates, time(5, 0), time(14, 0), None, None, "again", tok, now=mnl(2026, 10, 10, 9))
    saved2, skipped2 = additional_work.save(db, admin, e, dates, time(5, 0), time(14, 0), None, None, "again",
                                            additional_work.new_token(), now=mnl(2026, 10, 10, 9))
    assert saved2 == [] and len(skipped2) == 3
    sessions = db.execute(select(WorkSession).where(WorkSession.user_id == e.id)).scalars().all()
    assert sorted(s.work_date for s in sessions) == [date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30)]
    _, totals = payroll.compute_period(db, date(2026, 9, 26), date(2026, 10, 9), now=mnl(2026, 10, 10, 9))
    assert totals[str(e.id)]["days_worked"] == 3 and totals[str(e.id)]["net_pay"] == "2400.00"
    logs = db.execute(select(AuditLog).where(AuditLog.entity == "work_session", AuditLog.field == "create")).scalars().all()
    assert len(logs) == 2 and all(l.admin_name == "Admin One" and "confirmed by supervisor" in l.reason for l in logs)


def test_future_and_invalid_times_are_refused(db):
    admin, e = _aw_setup(db)
    plan = additional_work.plan(db, e, [date(2026, 10, 12)], time(5, 0), time(14, 0), now=mnl(2026, 10, 10, 9))
    assert plan[0].ok is False and "future" in plan[0].conflict
    old = additional_work.plan(db, e, [date(2026, 9, 28)], time(5, 0), time(14, 0), now=mnl(2026, 11, 20, 9))
    assert old[0].ok is False and "retention window" in old[0].conflict
    with pytest.raises(ValueError):
        additional_work.plan(db, e, [date(2026, 9, 28)], time(14, 0), time(5, 0))
    with pytest.raises(ValueError):
        additional_work.plan(db, e, [date(2026, 9, 28)], time(5, 0), time(14, 0), time(4, 0), time(4, 30))


def test_additional_work_routes_admin_only_with_review_and_single_day(client, db, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "RETENTION_DAYS", 3650)       # route uses the real clock; keep Sept 2026 in range
    admin, e = _aw_setup(db)
    tok = login(client, "admin", "adminpass123")
    r = client.get(f"/admin/attendance/additional?employee_id={e.id}&start=2026-09-28&end=2026-10-04")
    assert r.status_code == 200 and r.text.count('name="dates"') == 7 and "checked" not in r.text.split('id="aw"')[1].split("Clock in")[0]
    form = {"csrf_token": tok, "employee_id": str(e.id), "start": "2026-09-28", "end": "2026-09-28", "dates": ["2026-09-28"],
            "clock_in": "05:00", "clock_out": "14:00", "break_start": "", "break_end": "", "reason": "single day"}
    r = client.post("/admin/attendance/additional", data={**form, "action": "review"})
    assert r.status_code == 200 and "will be added" in r.text and "Save 1 entry" in r.text
    token = re.search(r'name="token" value="([0-9a-f]+)"', r.text).group(1)
    reviewed = re.search(r'name="reviewed" value="([^"]+)"', r.text).group(1)
    # changing the times after the review is refused
    r = client.post("/admin/attendance/additional", data={**form, "clock_out": "15:00", "action": "save",
                                                          "token": token, "reviewed": reviewed}, follow_redirects=True)
    assert "changed after the review" in r.text
    r = client.post("/admin/attendance/additional", data={**form, "action": "save", "token": token, "reviewed": reviewed},
                    follow_redirects=True)
    assert r.status_code == 200 and "Additional work saved" in r.text
    assert db.execute(select(WorkSession).where(WorkSession.work_date == date(2026, 9, 28))).scalar_one().source == "admin"
    # employees cannot reach it
    client.cookies.clear()
    etok = login(client, "alice", "password123")
    assert client.get("/admin/attendance/additional", follow_redirects=False).status_code in (302, 303, 403)
    r = client.post("/admin/attendance/additional", data={**form, "csrf_token": etok, "dates": ["2026-09-30"],
                                                          "action": "save", "token": "abc", "reviewed": "x"},
                    follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    assert db.execute(select(WorkSession).where(WorkSession.work_date == date(2026, 9, 30))).first() is None


# ---------------------------------------------------------------- 5: email copy spacing

def _blocks_ok(text):
    lines = text.rstrip("\n").split("\n")
    for i, ln in enumerate(lines):
        if not ln.strip():
            assert i + 1 < len(lines) and lines[i + 1].strip(), "two blank lines in a row"
            assert not lines[i + 1].startswith("   "), f"blank line inside a block before: {lines[i + 1]!r}"
            assert not lines[i + 1].startswith("- "), "blank line inside the conversion note"
    return lines


def test_email_text_spacing(db):
    from tests.test_payment_report import WORKDAYS, START, END, full_day, setup_team
    usd, php_a, php_b = setup_team(db)
    usd2 = make_employee(db, username="usd2", full_name="Vic Dollar", start=time(5, 0), end=time(14, 0),
                         pay_type="hourly", rate="10", currency="USD")
    payment_report.save_profile(db, usd2.id, dict(role="Dev", employment_type="contractor", payout_frequency="biweekly",
                                                  pay_basis="hourly", fixed_amount="", wise_email="v@example.com",
                                                  payment_route="direct", include_in_report="yes"))
    full_day(db, usd, WORKDAYS[0], late=17); full_day(db, usd2, WORKDAYS[0]); full_day(db, php_a, WORKDAYS[0], late=5)
    db.commit()
    data = payment_report.build(db, START, END, wise={"rate": "62.4804", "fee": "20.22", "fee_currency": "USD"})
    text = data["text"]
    lines = _blocks_ok(text)
    # each contractor block is contiguous: header, then indented fields, then exactly one blank line
    for m in re.finditer(r"^\d+\. Contractor: .*$", text, re.M):
        start = text[:m.start()].count("\n")
        j = start + 1
        while j < len(lines) and lines[j].startswith("   "):
            j += 1
        assert j == len(lines) or lines[j] == "", lines[start]
        assert j + 1 < len(lines) and lines[j + 1].strip()
    assert "   Amount: $" in text and "\n   Role: " in text and "\n\n   " not in text
    assert "1. Contractor: Uma Dollar\n   Role: Video Editor\n   Pay Rate:" in text
    assert re.search(r"   Amount: \$[\d.,]+ \([\d.]+ paid hours\)\n   Deductions applied.*late 17 min.*\n\n2\. Contractor:", text)
    assert "\n\nPHP CONTRACTORS — PAYMENT THROUGH MEL’S WISE ACCOUNT\n\n3. Contractor: People with PHP Pay\n   Wise: To Mel’s" in text
    assert "\n\nPeople with PHP Pay (Detailed Distribution)\n\n1. Contractor:" in text
    assert "Conversion Note:\n- Total in PHP:" in text
    assert text.startswith("Hi Boss,\n\nHere’s the list of everyone we’re going to pay for the pay period")
    # html: one container with <br> line breaks, no per-line paragraphs/divs, same number of lines
    h = data["html"]
    assert h.count("<div") == 1 and "<p" not in h
    assert h.count("<br>") == len(lines) - 1
    assert "<strong>Amount: $" in h and 'href="mailto:usd1@example.com"' in h
    assert payment_report.tidy_text(text) == text                                # idempotent


def test_legacy_snapshot_text_is_tidied_for_copy_without_changing_words():
    legacy = ("Hi Boss,\n\nHere’s the list of everyone we’re going to pay for the pay period 2026-11-07 to 2026-11-20.\n\n"
              "USD CONTRACTORS — DIRECT PAYMENT\n\n"
              "1. Contractor: A One\n\n   Role: Dev\n\n   Pay Rate: $40.00 per day\n\n   Type: Full-time\n\n"
              "   Payout Frequency: Bi-weekly\n\n   Wise: a@example.com\n\n   Amount: $398.58 (79.72 paid hours)\n\n"
              "   Deductions applied (RTA payroll): late 17 min = $1.42\n\n\n"
              "2. Contractor: B Two\n\n   Role: Senior Developer\n\n   Amount: $360.00 (36 paid hours)\n\n\n"
              "PHP CONTRACTORS — PAYMENT THROUGH MEL’S WISE ACCOUNT\n\n"
              "3. Contractor: People with PHP Pay\n\n   Wise: To Mel’s Wise account for distribution (m@example.com)\n\n"
              "   Amount (USD Total): $3,717.46 for 17 contractors\n\n   Note: See below.\n\n"
              "________________________________________________________________\n\n"
              "People with PHP Pay (Detailed Distribution)\n\n"
              "1. Contractor: C Three\n\n   Role: Editor\n\n   Amount: PHP 15,000.00 (80.00 paid hours)\n\n"
              "   Absent 1 day(s) (no pay deducted)\n\n\nConversion Note:\n\n- Total in PHP: PHP 15,000.00 (1 Contractors)\n")
    clip = payment_report.clipboard(legacy)
    t = clip["text"]
    _blocks_ok(t)
    assert [l for l in t.split("\n") if l.strip()] == [l for l in legacy.split("\n") if l.strip()]   # same lines, same order
    assert "1. Contractor: A One\n   Role: Dev\n   Pay Rate: $40.00 per day" in t
    assert "late 17 min = $1.42\n\n2. Contractor: B Two\n   Role:" in t
    assert "   Absent 1 day(s) (no pay deducted)\n\nConversion Note:\n- Total in PHP:" in t
    assert clip["html"].count("<br>") == len(t.rstrip("\n").split("\n")) - 1
