"""Device lock proof of concept: an approved device gets in, an unapproved one does not (even with the right
password), and a revoked device loses access on its very next request."""
import base64
import re

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from sqlalchemy import func, select

from app.config import settings
from app.models import AuditLog, Device, DeviceEvent, UserSession
from app.services import devices
from tests.conftest import make_admin, make_employee


class BrowserKey:
    """What device.js does in the browser: a P-256 key pair; signatures in WebCrypto's raw r||s form."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.pub = base64.b64encode(self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()

    def sign(self, message: bytes) -> str:
        r, s = utils.decode_dss_signature(self.key.sign(message, ec.ECDSA(hashes.SHA256())))
        return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


@pytest.fixture()
def lock_on(monkeypatch):
    monkeypatch.setattr(settings, "DEVICE_LOCK_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_DEVICES_PER_USER", 2)
    monkeypatch.setattr(settings, "DEVICE_ALLOW_SECRET_FALLBACK", True)


def csrf(client, path="/login"):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', client.get(path).text).group(1)


def device_login(client, username, password, key: BrowserKey | None = None, secret: str = "", name="",
                 tamper=False, reuse_nonce=None):
    tok = csrf(client)
    data = {"csrf_token": tok, "username": username, "password": password, "device_name": name}
    nonce = reuse_nonce
    if key is not None:
        if nonce is None:
            nonce = client.get("/login/challenge").json()["nonce"]
        msg = devices.signed_message(nonce, username)
        data.update(device_pub=key.pub, device_sig=key.sign(msg + (b"x" if tamper else b"")))
    if secret:
        data["device_secret"] = secret
    r = client.post("/login", data=data, follow_redirects=False)
    return r, nonce


def approve_via_db(db, device_id):
    devices.approve(db, db.get(Device, device_id), "test admin")
    db.commit()


def events(db, user_id):
    return [e.event for e in db.execute(select(DeviceEvent).where(DeviceEvent.user_id == user_id)
                                        .order_by(DeviceEvent.id)).scalars()]


# ---------------------------------------------------------------- the three proof-of-concept checks

def test_unapproved_device_with_correct_password_gets_no_session(client, db, lock_on):
    make_admin(db)
    e = make_employee(db)
    k = BrowserKey()
    r, _ = device_login(client, "alice", "password123", key=k, name="Alice's phone")
    assert r.status_code == 403 and "Waiting for approval" in r.text
    assert client.get("/me", follow_redirects=False).status_code in (302, 303)          # no session
    assert client.get("/api/me/status").status_code == 401
    db.expire_all()
    dev = db.execute(select(Device).where(Device.user_id == e.id)).scalar_one()
    assert dev.status == "pending" and dev.name == "Alice's phone" and dev.kind == "key"
    assert db.execute(select(UserSession)).first() is None
    # signing in again from the same device does not create a second request
    device_login(client, "alice", "password123", key=k)
    db.expire_all()
    assert len(db.execute(select(Device).where(Device.user_id == e.id)).scalars().all()) == 1
    assert events(db, e.id) == ["registration_requested", "login_blocked_pending"]


def test_approved_device_gets_in_and_revoked_device_is_cut_off_immediately(client, db, lock_on):
    admin = make_admin(db)
    e = make_employee(db)
    k = BrowserKey()
    device_login(client, "alice", "password123", key=k)
    dev = db.execute(select(Device).where(Device.user_id == e.id)).scalar_one()
    approve_via_db(db, dev.id)
    r, _ = device_login(client, "alice", "password123", key=k)
    assert r.status_code == 303 and r.headers["location"] == "/me"
    assert client.get("/me").status_code == 200 and client.get("/api/me/status").status_code == 200

    # admin, on a separate approved device, revokes Alice's device
    admin_client = type(client)(client.app, client=("127.0.0.1", 23456))
    ak = BrowserKey()
    device_login(admin_client, "admin", "adminpass123", key=ak)
    approve_via_db(db, db.execute(select(Device).where(Device.user_id == admin.id)).scalar_one().id)
    device_login(admin_client, "admin", "adminpass123", key=ak)
    page = admin_client.get("/admin/devices")
    assert page.status_code == 200 and "Device lock is ON" in page.text
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', page.text).group(1)
    r = admin_client.post(f"/admin/devices/{dev.id}/revoke", data={"csrf_token": tok, "reason": "phone lost"},
                          follow_redirects=True)
    assert "1 open session(s) ended" in r.text

    # Alice's very next requests are refused: pages, API, and a fresh sign-in with the right password
    assert client.get("/me", follow_redirects=False).status_code in (302, 303)
    assert client.get("/api/me/status").status_code == 401
    r, _ = device_login(client, "alice", "password123", key=k)
    assert r.status_code == 403 and "not allowed to sign in" in r.text
    db.expire_all()
    assert db.get(Device, dev.id).status == "revoked"
    assert all(s.revoked_at is not None for s in db.execute(select(UserSession).where(UserSession.device_id == dev.id)).scalars())
    log = db.execute(select(AuditLog).where(AuditLog.entity == "device", AuditLog.entity_id == dev.id)).scalar_one()
    assert log.new_value == "revoked" and log.reason == "phone lost" and log.admin_name == admin.full_name
    assert events(db, e.id)[-2:] == ["revoked", "login_blocked_revoked"]


def test_password_alone_is_not_enough(client, db, lock_on):
    make_admin(db)
    make_employee(db)
    r, _ = device_login(client, "alice", "password123")                      # no device proof at all
    assert r.status_code == 403 and "could not identify the device" in r.text
    assert client.get("/me", follow_redirects=False).status_code in (302, 303)


# ---------------------------------------------------------------- proof checks

def test_forged_or_replayed_signatures_are_refused(client, db, lock_on):
    make_admin(db)
    e = make_employee(db)
    k = BrowserKey()
    device_login(client, "alice", "password123", key=k)
    approve_via_db(db, db.execute(select(Device).where(Device.user_id == e.id)).scalar_one().id)
    r, _ = device_login(client, "alice", "password123", key=k, tamper=True)
    assert r.status_code == 403 and "could not prove" in r.text
    r, nonce = device_login(client, "alice", "password123", key=k)
    assert r.status_code == 303
    client.post("/logout", data={"csrf_token": csrf(client, "/me")})
    r, _ = device_login(client, "alice", "password123", key=k, reuse_nonce=nonce)   # same challenge again
    assert r.status_code == 403
    # another person's approved key cannot be used for this account
    other = make_employee(db, username="bob", full_name="Bob Reyes")
    r, _ = device_login(client, "bob", "password123", key=k)
    assert r.status_code == 403 and "Waiting for approval" in r.text                      # becomes Bob's own pending request
    db.expire_all()
    assert db.execute(select(Device).where(Device.user_id == other.id)).scalar_one().status == "pending"


def test_http_fallback_secret_and_switch(client, db, lock_on, monkeypatch):
    make_admin(db)
    e = make_employee(db)
    secret = base64.b64encode(b"s" * 32).decode()
    device_login(client, "alice", "password123", secret=secret)
    dev = db.execute(select(Device).where(Device.user_id == e.id)).scalar_one()
    assert dev.kind == "secret"
    approve_via_db(db, dev.id)
    assert device_login(client, "alice", "password123", secret=secret)[0].status_code == 303
    client.cookies.clear()
    r, _ = device_login(client, "alice", "password123", secret=base64.b64encode(b"t" * 32).decode())
    assert r.status_code == 403 and "already linked to a registered device" in r.text     # a different secret = other device
    monkeypatch.setattr(settings, "DEVICE_ALLOW_SECRET_FALLBACK", False)
    client.cookies.clear()
    r, _ = device_login(client, "alice", "password123", secret=secret)
    assert r.status_code == 403 and "not secure enough" in r.text


# ---------------------------------------------------------------- admin-only control

def test_only_admins_can_approve_and_limit_applies(client, db, lock_on):
    admin = make_admin(db)
    e = make_employee(db)
    keys = [BrowserKey() for _ in range(3)]
    for k in keys:
        device_login(client, "alice", "password123", key=k)
    devs = db.execute(select(Device).where(Device.user_id == e.id).order_by(Device.id)).scalars().all()
    devices.approve(db, devs[0], "test admin")             # the other two requests are closed automatically
    db.commit()
    assert [d.status for d in db.execute(select(Device).where(Device.user_id == e.id).order_by(Device.id)).scalars()] \
        == ["approved", "rejected", "rejected"]
    devs[1].status = "pending"                              # pretend one is still waiting, to test the controls
    db.commit()
    device_login(client, "alice", "password123", key=keys[0])
    # Alice, signed in on her approved device, cannot reach or use the admin device controls
    assert client.get("/admin/devices", follow_redirects=False).status_code in (302, 303, 403)
    r = client.post(f"/admin/devices/{devs[1].id}/approve", data={"csrf_token": csrf(client, "/me")},
                    follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    db.expire_all()
    assert db.get(Device, devs[1].id).status == "pending"
    # an employee has one registered device: a second cannot be approved until the first is removed
    with pytest.raises(devices.DeviceError, match="Remove it first"):
        devices.approve(db, db.get(Device, devs[1].id), "test admin")
    devices.revoke(db, db.get(Device, devs[0].id), "test admin", "new phone")
    devices.approve(db, db.get(Device, devs[1].id), "test admin")
    db.commit()
    assert db.get(Device, devs[1].id).status == "approved"


def test_deactivating_a_user_revokes_devices(client, db, lock_on):
    admin = make_admin(db)
    e = make_employee(db)
    ak, k = BrowserKey(), BrowserKey()
    admin_client = type(client)(client.app, client=("127.0.0.1", 23456))
    device_login(admin_client, "admin", "adminpass123", key=ak)
    approve_via_db(db, db.execute(select(Device).where(Device.user_id == admin.id)).scalar_one().id)
    device_login(admin_client, "admin", "adminpass123", key=ak)
    device_login(client, "alice", "password123", key=k)
    dev = db.execute(select(Device).where(Device.user_id == e.id)).scalar_one()
    approve_via_db(db, dev.id)
    device_login(client, "alice", "password123", key=k)
    assert client.get("/me").status_code == 200
    tok = csrf(admin_client, "/admin/employees")
    admin_client.post(f"/admin/employees/{e.id}/toggle", data={"csrf_token": tok, "reason": "left the company"})
    db.expire_all()
    assert db.get(Device, dev.id).status == "revoked"
    assert client.get("/me", follow_redirects=False).status_code in (302, 303)


def test_server_console_approves_first_admin_device(db, lock_on, monkeypatch, capsys):
    from app import cli
    admin = make_admin(db)
    dev = Device(user_id=admin.id, name="Office PC", kind="key", public_key="x", fingerprint="f" * 64,
                 status="pending", created_at=devices.to_db(devices.now_utc()), created_ip="127.0.0.1")
    db.add(dev); db.commit()
    assert not devices.admin_has_approved_device(db)
    monkeypatch.setattr("builtins.input", lambda *_: "yes")
    monkeypatch.setattr(cli, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    assert cli.main(["cli", "approve-device", str(dev.id)]) == 0
    db.expire_all()
    assert db.get(Device, dev.id).status == "approved" and db.get(Device, dev.id).decided_by == "server console"
    assert devices.admin_has_approved_device(db)


def test_lock_off_keeps_todays_login(client, db):
    make_admin(db)
    make_employee(db)
    from tests.conftest import login
    login(client, "alice", "password123")                                   # unchanged behaviour
    assert client.get("/me").status_code == 200
    assert db.execute(select(Device)).first() is None


def test_employee_one_device_message_remove_and_replace(client, db, lock_on):
    admin = make_admin(db)
    e = make_employee(db)
    old, new = BrowserKey(), BrowserKey()
    device_login(client, "alice", "password123", key=old)
    approve_via_db(db, db.execute(select(Device).where(Device.user_id == e.id)).scalar_one().id)
    assert device_login(client, "alice", "password123", key=old)[0].status_code == 303
    assert client.get("/me").status_code == 200
    # another device: the exact message, and no request is created
    other = type(client)(client.app, client=("127.0.0.1", 34567))
    r, _ = device_login(other, "alice", "password123", key=new)
    assert r.status_code == 403
    assert "Your account is already linked to a registered device. Please log in using that device." in r.text
    assert "Waiting for approval" not in r.text
    assert db.execute(select(func.count()).select_from(Device).where(Device.user_id == e.id)).scalar_one() == 1
    # the admin removes the old device: its session ends at once
    dev = db.execute(select(Device).where(Device.user_id == e.id)).scalar_one()
    devices.revoke(db, dev, "admin", "new phone")
    db.commit()
    assert client.get("/me", follow_redirects=False).status_code in (302, 303)
    # the new device can now ask, waits for approval, and gets in once approved
    r, _ = device_login(other, "alice", "password123", key=new)
    assert r.status_code == 403 and "Waiting for approval" in r.text
    newdev = db.execute(select(Device).where(Device.user_id == e.id, Device.status == "pending")).scalar_one()
    approve_via_db(db, newdev.id)
    assert device_login(other, "alice", "password123", key=new)[0].status_code == 303
    # and the removed device stays out
    r, _ = device_login(client, "alice", "password123", key=old)
    assert r.status_code == 403 and "not allowed" in r.text


def test_admin_keeps_two_devices_and_devices_page_overview(client, db, lock_on):
    admin = make_admin(db)
    e = make_employee(db)
    a1, a2, k = BrowserKey(), BrowserKey(), BrowserKey()
    for key in (a1, a2):
        device_login(client, "admin", "adminpass123", key=key)
    ids = [d.id for d in db.execute(select(Device).where(Device.user_id == admin.id).order_by(Device.id)).scalars()]
    approve_via_db(db, ids[0])
    approve_via_db(db, ids[1])                                    # admins: up to MAX_DEVICES_PER_USER (2)
    other = type(client)(client.app, client=("127.0.0.1", 45678))
    device_login(other, "alice", "password123", key=k)            # Alice's first device waits
    assert device_login(client, "admin", "adminpass123", key=a1)[0].status_code == 303
    page = client.get("/admin/devices").text
    assert "Employees and their devices" in page and "1 waiting for approval" in page and "Remove device" in page
