"""Admin-only Payroll Payment Report: acceptance tests from the spec."""
import json
import re
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.models import PaymentReport
from app.services import attendance, payment_report, payroll
from app.services import schedule as sched_svc
from tests.conftest import login, make_admin, make_employee

MNL = ZoneInfo("Asia/Manila")
START, END = date(2026, 9, 26), date(2026, 10, 9)   # Sat -> Fri
WORKDAYS = [date(2026, 9, 28), date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1)]


def full_day(db, e, d, late=0):
    attendance.clock_in(db, e, now=datetime(d.year, d.month, d.day, 5, late, tzinfo=MNL))
    attendance.start_break(db, e, now=datetime(d.year, d.month, d.day, 9, 0, tzinfo=MNL))
    attendance.end_break(db, e, now=datetime(d.year, d.month, d.day, 10, 30, tzinfo=MNL))   # 90 min: 30 paid + 60 unpaid
    attendance.clock_out(db, e, now=datetime(d.year, d.month, d.day, 14, 0, tzinfo=MNL))


def profile(db, e, **kw):
    form = dict(role="Video Editor", employment_type="contractor", payout_frequency="biweekly", pay_basis="hourly",
                fixed_amount="", wise_email=f"{e.username}@example.com", payment_route="direct", include_in_report="yes")
    form.update(kw)
    return payment_report.save_profile(db, e.id, form)


def setup_team(db):
    make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    sched_svc.set_setting(db, payment_report.MEL_WISE_KEY, "mel@example.com")
    usd = make_employee(db, username="usd1", full_name="Uma Dollar", start=time(5, 0), end=time(14, 0),
                        pay_type="hourly", rate="10", currency="USD")
    profile(db, usd)
    php_a = make_employee(db, username="php1", full_name="Pia Peso", start=time(5, 0), end=time(14, 0),
                          pay_type="daily", rate="800", currency="PHP")
    profile(db, php_a, pay_basis="daily", payment_route="mel_wise", role="Designer")
    php_b = make_employee(db, username="php2", full_name="Fidel Fixed", start=time(5, 0), end=time(14, 0),
                          pay_type="daily", rate="1000", currency="PHP")
    profile(db, php_b, pay_basis="fixed_monthly", fixed_amount="15000", payment_route="mel_wise", role="VA",
            payout_frequency="monthly")
    db.commit()
    return usd, php_a, php_b


def test_usd_hourly_contractor_amount_and_hours(db):
    usd, _, _ = setup_team(db)
    for d in WORKDAYS:
        full_day(db, usd, d)           # 4 x 8 paid hours = 32.00 h at $10/h
    data = payment_report.build(db, START, END)
    line = data["usd"][0]
    assert line.paid_hours == "32.00" and line.amount == "320.00"
    assert "Amount: $320.00 (32.00 paid hours)" in data["text"]


def test_sections_separate_usd_and_php(db):
    usd, php_a, php_b = setup_team(db)
    full_day(db, usd, WORKDAYS[0])
    full_day(db, php_a, WORKDAYS[0])
    data = payment_report.build(db, START, END)
    assert [l.name for l in data["usd"]] == ["Uma Dollar"]
    assert sorted(l.name for l in data["php"]) == ["Fidel Fixed", "Pia Peso"]
    text = data["text"]
    usd_sec = text.split("PHP CONTRACTORS")[0]
    php_sec = text.split("\nPeople with PHP Pay (Detailed Distribution)\n")[1]
    assert "Uma Dollar" in usd_sec and "Uma Dollar" not in php_sec
    assert "Pia Peso" in php_sec and "Pia Peso" not in usd_sec
    assert "usd1@example.com" in usd_sec and "usd1@example.com" not in php_sec   # no Wise emails in PHP detail


def test_wise_conversion_example():
    c = payment_report.compute_conversion(Decimal("155000"), {"rate": "62.4804", "fee": "20.22", "fee_currency": "USD"})
    assert c["converted_before_fee"] == "2480.78"
    assert c["final_usd"] == "2501.00" and c["reconciled"] is True
    # PHP fee variant and override with reason
    c2 = payment_report.compute_conversion(Decimal("155000"), {"rate": "62.4804", "fee": "1200", "fee_currency": "PHP"})
    assert Decimal(c2["final_usd"]) == (Decimal("156200") / Decimal("62.4804")).quantize(Decimal("0.01"), rounding="ROUND_CEILING")
    with pytest.raises(ValueError):
        payment_report.compute_conversion(Decimal("155000"), {"rate": "62.4804", "fee": "20.22", "fee_currency": "USD",
                                                             "override": "2400"})   # override needs a reason


def test_short_quote_warning(db):
    usd, php_a, php_b = setup_team(db)
    full_day(db, php_a, WORKDAYS[0])
    data = payment_report.build(db, START, END, wise={"rate": "62.4804", "fee": "20.22", "fee_currency": "USD",
                                                       "override": "100", "override_reason": "testing a short amount"})
    assert data["conversion"]["reconciled"] is False
    assert any("SHORT" in w for w in data["summary"]["warnings"])


def test_amounts_come_from_payroll_engine_after_deductions(db):
    usd, php_a, php_b = setup_team(db)
    full_day(db, php_a, WORKDAYS[0], late=14)          # PHP 800/day, 14 min late -> 776.67
    full_day(db, php_b, WORKDAYS[0], late=30)          # fixed 15000 - 30 min x (1000/8/60) = 15000 - 62.50
    data = payment_report.build(db, START, END)
    by = {l.name: l for l in data["php"]}
    _, totals = payroll.compute_period(db, START, END)
    assert by["Pia Peso"].amount == totals[str(php_a.id)]["net_pay"] == "776.67"
    assert "late 14 min" in by["Pia Peso"].deduction_note and by["Pia Peso"].paid_hours == "7.77"
    assert by["Fidel Fixed"].amount == "14937.50" and by["Fidel Fixed"].paid_hours is None
    assert "Amount: PHP 14,937.50\n" in data["text"]      # fixed basis: no hours shown
    assert data["summary"]["php_total"] == str(Decimal("776.67") + Decimal("14937.50"))


def test_finalize_snapshot_is_frozen_and_paid_is_manual(db):
    usd, php_a, php_b = setup_team(db)
    full_day(db, usd, WORKDAYS[0]); full_day(db, php_a, WORKDAYS[0])
    admin = sched_svc.all_employees(db)  # noqa  (admin is fetched below)
    from sqlalchemy import select
    from app.models import User
    admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
    wise = {"rate": "62.4804", "fee": "20.22", "fee_currency": "USD", "rate_at": "2026-10-09 09:00 Asia/Manila"}
    data = payment_report.build(db, START, END, wise=wise)
    rep = payment_report.save(db, data, admin, finalize=True)
    db.commit()
    assert rep.status == "finalized" and rep.paid_at is None       # finalizing never marks anyone paid
    frozen_text = rep.content_text
    # later changes must not alter the snapshot
    profile(db, usd, wise_email="changed@example.com")
    full_day(db, usd, WORKDAYS[1])
    db.commit()
    rep2 = db.get(PaymentReport, rep.id)
    assert rep2.content_text == frozen_text and "usd1@example.com" in rep2.content_text
    payment_report.mark_paid(db, rep2, admin, employee_id=usd.id)
    lines = json.loads(rep2.lines_json)
    assert {l["name"]: bool(l["paid_at"]) for l in lines if l["section"] != "excluded"} == \
           {"Uma Dollar": True, "Pia Peso": False, "Fidel Fixed": False}
    assert rep2.paid_at is None                                     # whole report not yet paid
    payment_report.mark_paid(db, rep2, admin)
    assert rep2.paid_at is not None


def test_employee_cannot_reach_payment_pages(client, db):
    usd, php_a, php_b = setup_team(db)
    login(client, "usd1", "password123")
    for url in ["/admin/payroll/payment-report", "/admin/payroll/payment-reports", "/admin/employees/%d/settings" % usd.id]:
        r = client.get(url, follow_redirects=False)
        assert r.status_code in (302, 303, 403)
    # employee pages and API never contain payout data
    r = client.get("/me"); assert "wise" not in r.text.lower() and "example.com" not in r.text
    r = client.get("/api/me/status"); assert "wise" not in r.text.lower() and "rate" not in json.dumps(r.json()).lower().replace("rate_", "")


def test_admin_flow_preview_and_finalize(client, db):
    usd, php_a, php_b = setup_team(db)
    full_day(db, usd, WORKDAYS[0]); full_day(db, php_a, WORKDAYS[0]); db.commit()
    tok = login(client, "admin", "adminpass123")
    r = client.get(f"/admin/payroll/payment-report?start={START}&end={END}")
    assert r.status_code == 200 and "Uma Dollar" in r.text and "Hi Boss," in r.text
    r = client.post("/admin/payroll/payment-report", data={"csrf_token": tok, "start": str(START), "end": str(END),
                                                            "wise_rate": "62.4804", "wise_fee": "20.22",
                                                            "wise_fee_currency": "USD", "action": "preview"})
    assert r.status_code == 200 and "Wise Conversion Rate: $1 = PHP 62.4804" in r.text
    r = client.post("/admin/payroll/payment-report", data={"csrf_token": tok, "start": str(START), "end": str(END),
                                                            "wise_rate": "62.4804", "wise_fee": "20.22",
                                                            "wise_fee_currency": "USD", "action": "finalize"},
                    follow_redirects=False)
    assert r.status_code == 303 and "/admin/payroll/payment-reports/" in r.headers["location"]
    r = client.get(r.headers["location"])
    assert r.status_code == 200 and "finalized snapshot" in r.text and "Mark whole report as paid" in r.text
    r = client.get("/admin/payroll/payment-reports"); assert r.status_code == 200 and "finalized" in r.text


def test_usd_contractors_follow_admin_display_order(db, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "USD_DISPLAY_ORDER", "Kai, Lena, Milo, Nora, Owen")   # default from .env
    make_admin(db)
    payroll.set_anchor(db, date(2026, 10, 9))
    names = ["Owen Test Five", "Nora Test Four", "Milo Test Three", "Lena Test Two",
             "Kai Test One", "Aaron Extra", "Zed Extra"]
    for i, n in enumerate(names):
        e = make_employee(db, username=f"u{i}", full_name=n, start=time(5, 0), end=time(14, 0),
                          pay_type="hourly", rate="10", currency="USD")
        profile(db, e)
    db.commit()
    data = payment_report.build(db, START, END)
    first = [l.name.split()[0] for l in data["usd"]]
    # the configured order first, then anyone not listed alphabetically
    assert first == ["Kai", "Lena", "Milo", "Nora", "Owen", "Aaron", "Zed"]
    # removing someone keeps the rest in order (Lena excluded)
    lena = [e for e in sched_svc.all_employees(db) if e.full_name.startswith("Lena")][0]
    profile(db, lena, include_in_report="no"); db.commit()
    data = payment_report.build(db, START, END)
    assert [l.name.split()[0] for l in data["usd"]] == ["Kai", "Milo", "Nora", "Owen", "Aaron", "Zed"]
    # numbering in the email follows the same order
    assert re.search(r"1\. Contractor: Kai.*2\. Contractor: Milo.*3\. Contractor: Nora", data["text"], re.S)
    # an order saved in System settings wins over the .env default
    sched_svc.set_setting(db, payment_report.USD_ORDER_KEY, "Zed, Aaron")
    assert [l.name.split()[0] for l in payment_report.build(db, START, END)["usd"]][:2] == ["Zed", "Aaron"]
