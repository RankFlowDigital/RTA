"""New hires sign up from anywhere: the invite page opens through Cloudflare without an Access sign-in, the
person enters their own email, and the device they use is registered for approval together with the account."""
import base64
import re

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import settings
from app.models import Device, User
from app.services import invites, online_access
from tests.conftest import login, make_admin

CF = {"cf-ray": "8f00000000000000-SIN", "cf-connecting-ip": "93.184.216.34"}
SECRET = "s" * 44


def _csrf(html):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', html).group(1)


def _invite(db, email=""):
    admin = db.execute(select(User).where(User.role == "admin")).scalar_one_or_none() or make_admin(db)
    inv = invites.create_invite(db, admin, "new hire")
    inv.email = email
    db.commit()
    return inv


def _outside():
    from app.main import app
    return TestClient(app, client=("93.184.216.34", 40000))


def _join(c, token, headers=None, **fields):
    page = c.get(f"/join/{token}", headers=headers or {})
    data = {"csrf_token": _csrf(page.text), "full_name": "Maria Santos", "username": "maria",
            "password": "password123", "password2": "password123", "email": "Maria@Example.com",
            "device_secret": SECRET, "device_name": "Maria's phone"}
    data.update(fields)
    return c.post(f"/join/{token}", data=data, headers=headers or {}, follow_redirects=False)


def test_invite_page_opens_through_cloudflare_without_access_sign_in(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://track.example.com")
    monkeypatch.delenv("CF_ACCESS_TEAM_DOMAIN", raising=False)
    inv = _invite(db)
    c = _outside()
    r = c.get(f"/join/{inv.token}", headers=CF)
    assert r.status_code == 200 and 'name="email"' in r.text and "join-form" in r.text
    assert c.get("/static/device.js", headers=CF).status_code == 200
    # everything else through Cloudflare still needs the Access sign-in
    for path in ("/login", "/pending", "/me", "/admin", f"/join/{inv.token}/../../admin"):
        assert c.get(path, headers=CF).status_code in (403, 404), path
    assert c.get("/login", headers=CF).status_code == 403


def test_new_hire_enters_email_and_device_then_admin_approves_both(client, db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://track.example.com")
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    inv = _invite(db)
    r = _join(_outside(), inv.token, headers=CF)
    assert r.status_code == 303
    maria = db.execute(select(User).where(User.username == "maria")).scalar_one()
    assert maria.email == "maria@example.com" and maria.approval_status == "pending"
    dev = db.execute(select(Device).where(Device.user_id == maria.id)).scalar_one()
    assert dev.status == "pending" and dev.name == "Maria's phone" and dev.kind == "secret"
    assert "maria@example.com" in online_access.allowed_emails(db)          # can come back online
    tok = login(client, "admin", "adminpass123")
    page = client.get("/admin/employees").text
    assert "maria@example.com" in page and "Maria&#39;s phone" in page
    r = client.post(f"/admin/employees/{maria.id}/approve", data={
        "csrf_token": tok, "timezone": "Asia/Manila", "start_time": "05:00", "end_time": "14:00",
        "grace_minutes": "0", "workdays": ["0", "1", "2", "3", "4"], "pay_type": "daily", "currency": "PHP",
        "rate": "1500", "effective_from": "2026-12-28"}, follow_redirects=True)
    assert "1 device(s) approved with the account" in r.text
    db.expire_all()
    assert db.get(Device, dev.id).status == "approved"


def test_rejecting_the_account_rejects_its_device(client, db, monkeypatch):
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    inv = _invite(db)
    _join(_outside(), inv.token, headers=CF)
    maria = db.execute(select(User).where(User.username == "maria")).scalar_one()
    tok = login(client, "admin", "adminpass123")
    client.post(f"/admin/employees/{maria.id}/reject", data={"csrf_token": tok}, follow_redirects=True)
    db.expire_all()
    assert db.execute(select(Device.status).where(Device.user_id == maria.id)).scalar_one() == "rejected"
    assert "maria@example.com" not in online_access.allowed_emails(db)


def test_device_key_registered_on_https_join(db, monkeypatch):
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    inv = _invite(db)
    c = _outside()
    page = c.get(f"/join/{inv.token}", headers=CF)
    nonce = c.get(f"/join/{inv.token}/challenge", headers=CF).json()["nonce"]
    key = ec.generate_private_key(ec.SECP256R1())
    der = key.sign(f"rta-login:{nonce}:maria".encode(), ec.ECDSA(hashes.SHA256()))
    r_, s_ = utils.decode_dss_signature(der)
    pub = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    r = c.post(f"/join/{inv.token}", headers=CF, follow_redirects=False, data={
        "csrf_token": _csrf(page.text), "full_name": "Maria Santos", "username": "maria", "password": "password123",
        "password2": "password123", "email": "maria@example.com",
        "device_pub": base64.b64encode(pub).decode(),
        "device_sig": base64.b64encode(r_.to_bytes(32, "big") + s_.to_bytes(32, "big")).decode()})
    assert r.status_code == 303
    dev = db.execute(select(Device)).scalar_one()
    assert dev.kind == "key" and dev.status == "pending"


def test_email_required_online_and_checked(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://track.example.com")
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    inv = _invite(db)
    c = _outside()
    r = _join(c, inv.token, headers=CF, email="")
    assert r.status_code == 400 and "enter your email" in r.text
    r = _join(c, inv.token, headers=CF, email="not-an-email")
    assert r.status_code == 400 and "not a valid email" in r.text
    assert db.execute(select(User).where(User.username == "maria")).first() is None
    assert invites.invite_status(inv) == "valid"                       # a mistake does not burn the link


def test_invalid_invite_gives_no_challenge(db):
    c = _outside()
    assert c.get("/join/nope/challenge", headers=CF).status_code == 404


def test_join_updates_cloudflare_when_configured(db, monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "CF_API_TOKEN", "t")
    monkeypatch.setattr(settings, "CF_ACCOUNT_ID", "a")
    monkeypatch.setattr(settings, "CF_ACCESS_POLICY_ID", "p")
    monkeypatch.setattr(online_access, "sync", lambda db: calls.append(online_access.allowed_emails(db)) or (True, "ok"))
    admin = make_admin(db)
    admin.email = "boss@example.com"
    inv = _invite(db)
    _join(_outside(), inv.token, headers=CF)
    assert calls and "maria@example.com" in calls[-1]


def test_device_lock_on_requires_a_device_at_join(db, monkeypatch):
    monkeypatch.setattr(settings, "DEVICE_LOCK_ENABLED", True)
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    inv = _invite(db)
    r = _join(_outside(), inv.token, headers=CF, device_secret="")
    assert r.status_code == 400 and "could not identify the device" in r.text
    r = _join(_outside(), inv.token, headers=CF)
    assert r.status_code == 303 and r.headers["location"] == "/login"
