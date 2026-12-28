"""Online access: employee emails for the Cloudflare sign-in, invite links on the online address, and the
optional automatic Cloudflare allow-list update. Payroll and attendance are not touched by any of this."""
import re

import pytest

from app.config import settings
from app.models import Invite, User
from app.services import invites, online_access
from tests.conftest import login, make_admin, make_employee


def _csrf(html):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', html).group(1)


def test_email_rules(db):
    make_admin(db)
    a = make_employee(db)
    b = make_employee(db, username="bob", full_name="Bob Reyes")
    assert online_access.normalize_email("  Alice@Example.COM ") == "alice@example.com"
    assert online_access.normalize_email("") == ""
    for bad in ("alice", "a@b", "a b@example.com", "@example.com"):
        with pytest.raises(online_access.EmailError):
            online_access.normalize_email(bad)
    assert online_access.set_user_email(db, a, "alice@example.com") is True
    assert online_access.set_user_email(db, a, "ALICE@example.com") is False          # unchanged
    with pytest.raises(online_access.EmailError, match="already used by Alice Cruz"):
        online_access.set_user_email(db, b, "alice@example.com")
    assert online_access.set_user_email(db, a, "") is True and a.email is None          # cleared


def test_allowed_list_follows_status_and_open_invites(db):
    admin = make_admin(db)
    admin.email = "boss@example.com"
    a = make_employee(db)
    b = make_employee(db, username="bob", full_name="Bob Reyes")
    c = make_employee(db, username="cara", full_name="Cara Lim")
    a.email, b.email = "alice@example.com", "bob@example.com"
    b.is_active = False                                         # deactivated: left out
    inv = invites.create_invite(db, admin, "new hire")
    inv.email = "newhire@example.com"
    used = invites.create_invite(db, admin, "used")
    used.email = "old@example.com"
    invites.revoke(db, used)                                    # cancelled: left out
    db.commit()
    assert online_access.allowed_emails(db) == ["alice@example.com", "boss@example.com", "newhire@example.com"]
    assert [u.full_name for u in online_access.missing_email(db)] == ["Cara Lim"]
    assert c.email is None


def test_admin_sets_email_on_profile_and_sees_it_on_employees_page(client, db, monkeypatch):
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    make_admin(db)
    e = make_employee(db)
    db.commit()
    tok = login(client, "admin", "adminpass123")
    r = client.post(f"/admin/employees/{e.id}/edit", data={"csrf_token": tok, "full_name": e.full_name,
                    "username": e.username, "email": "Alice@Example.com", "reason": ""}, follow_redirects=True)
    assert r.status_code == 200
    db.expire_all()
    assert db.get(User, e.id).email == "alice@example.com"
    page = client.get("/admin/employees").text
    assert "alice@example.com" in page and 'id="online-access"' in page
    # a bad address is refused and nothing changes
    client.post(f"/admin/employees/{e.id}/edit", data={"csrf_token": tok, "full_name": e.full_name,
                "username": e.username, "email": "not-an-email", "reason": ""}, follow_redirects=True)
    db.expire_all()
    assert db.get(User, e.id).email == "alice@example.com"
    # the older profile form without an email field leaves the email alone
    client.post(f"/admin/employees/{e.id}/edit", data={"csrf_token": tok, "full_name": "Alice C. Cruz",
                "username": e.username, "reason": ""}, follow_redirects=True)
    db.expire_all()
    assert db.get(User, e.id).email == "alice@example.com" and db.get(User, e.id).full_name == "Alice C. Cruz"


def test_invite_link_uses_online_address_and_carries_email(client, db, monkeypatch):
    monkeypatch.setattr(settings, "CF_API_TOKEN", "")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://track.example.com")
    make_admin(db)
    db.commit()
    tok = login(client, "admin", "adminpass123")
    r = client.post("/admin/invites/create", data={"csrf_token": tok, "note": "Maria", "email": "maria@example.com"},
                    follow_redirects=True)
    assert "https://track.example.com/join/" in r.text and "from anywhere" in r.text
    inv = db.query(Invite).one()
    assert inv.email == "maria@example.com"
    u = invites.accept_invite(db, inv, "Maria Santos", "maria", "password123")
    assert u.email == "maria@example.com" and u.approval_status == "pending"
    assert "maria@example.com" in online_access.allowed_emails(db)     # pending people can still come back


def test_invite_link_without_online_address_is_unchanged(client, db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "")
    make_admin(db)
    db.commit()
    tok = login(client, "admin", "adminpass123")
    r = client.post("/admin/invites/create", data={"csrf_token": tok, "note": "x"}, follow_redirects=True)
    assert "/join/" in r.text and "https://track" not in r.text and "same Wi-Fi" in r.text


class FakeCloudflare:
    def __init__(self, include=None):
        self.policy = {"id": "pol1", "name": "RTA allowed people", "decision": "allow", "reusable": True,
                       "include": include or [], "exclude": [], "require": [], "session_duration": "24h"}
        self.puts = []

    def __call__(self, method, url, body=None):
        assert url.endswith("/accounts/acct/access/policies/pol1")
        if method == "GET":
            return dict(self.policy)
        self.puts.append(body)
        self.policy.update(body)
        return self.policy


@pytest.fixture()
def cf(monkeypatch):
    monkeypatch.setattr(settings, "CF_API_TOKEN", "t")
    monkeypatch.setattr(settings, "CF_ACCOUNT_ID", "acct")
    monkeypatch.setattr(settings, "CF_ACCESS_POLICY_ID", "pol1")
    fake = FakeCloudflare(include=[{"email": {"email": "stale@example.com"}},
                                   {"email_domain": {"domain": "example.org"}}])
    monkeypatch.setattr(online_access, "_request", fake)
    return fake


def test_sync_replaces_only_email_rules(db, cf):
    admin = make_admin(db)
    admin.email = "boss@example.com"
    a = make_employee(db)
    a.email = "alice@example.com"
    db.commit()
    ok, msg = online_access.sync(db)
    assert ok, msg
    body = cf.puts[-1]
    assert {"email_domain": {"domain": "example.org"}} in body["include"]             # other rules kept
    emails = sorted(r["email"]["email"] for r in body["include"] if "email" in r)
    assert emails == ["alice@example.com", "boss@example.com"]                        # stale one removed
    assert "id" not in body and "reusable" not in body and body["decision"] == "allow"
    assert online_access.last_status(db)["ok"] is True


def test_sync_refuses_to_lock_out_the_admin(db, cf):
    make_admin(db)                                     # admin has no email saved
    a = make_employee(db)
    a.email = "alice@example.com"
    db.commit()
    ok, msg = online_access.sync(db)
    assert not ok and "lock the admin out" in msg and cf.puts == []


def test_deactivating_updates_cloudflare(client, db, cf):
    admin = make_admin(db)
    admin.email = "boss@example.com"
    a = make_employee(db)
    a.email = "alice@example.com"
    db.commit()
    tok = login(client, "admin", "adminpass123")
    client.post(f"/admin/employees/{a.id}/toggle", data={"csrf_token": tok}, follow_redirects=True)
    emails = [r["email"]["email"] for r in cf.puts[-1]["include"] if "email" in r]
    assert emails == ["boss@example.com"]


def test_sync_failure_never_blocks_the_change(client, db, monkeypatch, cf):
    def broken(method, url, body=None):
        raise RuntimeError("Could not reach Cloudflare: offline")
    monkeypatch.setattr(online_access, "_request", broken)
    admin = make_admin(db)
    admin.email = "boss@example.com"
    e = make_employee(db)
    db.commit()
    tok = login(client, "admin", "adminpass123")
    r = client.post(f"/admin/employees/{e.id}/edit", data={"csrf_token": tok, "full_name": e.full_name,
                    "username": e.username, "email": "alice@example.com", "reason": ""}, follow_redirects=True)
    assert "Online access list not updated" in r.text
    db.expire_all()
    assert db.get(User, e.id).email == "alice@example.com"
    assert online_access.last_status(db)["ok"] is False
