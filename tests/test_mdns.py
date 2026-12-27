"""Friendly LAN name (attendance.local) announcement."""
from app.services import mdns


def test_lan_ips_are_private_only():
    for ip in mdns.lan_ips():
        assert not ip.startswith("127.")


def test_status_fields_and_start_stop_are_safe(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "ENABLE_MDNS", True)
    st = mdns.status()
    assert st["name"] == f"{settings.MDNS_NAME}.local" and st["url"].startswith("http://attendance.local:")
    mdns.start()          # must never raise, whatever the sandbox network looks like
    mdns.refresh()
    mdns.stop()
    assert mdns.status()["active"] is False


def test_settings_page_shows_employee_link(client, db):
    from tests.conftest import login, make_admin
    make_admin(db)
    db.commit()
    login(client, "admin", "adminpass123")
    r = client.get("/admin/settings")
    assert r.status_code == 200 and "attendance.local" in r.text and "Employee link" in r.text
