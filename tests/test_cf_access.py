"""Cloudflare Access guard: requests that come through Cloudflare must carry a valid Access token; office
network requests are unchanged. The test key pair is generated here with plain Python (no extra packages)."""
import base64
import hashlib
import json
import random
import time

import pytest

from app import cf_access
from tests.conftest import login, make_admin, make_employee

TEAM = "exampleteam.cloudflareaccess.com"
AUD = "a" * 64


def _is_probable_prime(n, rng):
    if n % 2 == 0:
        return False
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(24):
        x = pow(rng.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits, rng):
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(c, rng):
            return c


@pytest.fixture(scope="module")
def keypair():
    rng = random.Random(20261228)
    e = 65537
    while True:
        p, q = _prime(1024, rng), _prime(1024, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            return p * q, e, pow(e, -1, phi)


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_token(keypair, kid="k1", **claims):
    n, e, d = keypair
    body = {"aud": [AUD], "iss": f"https://{TEAM}", "email": "boss@example.com",
            "exp": time.time() + 600, "nbf": time.time() - 5, **claims}
    h, p = _b64(json.dumps({"alg": "RS256", "kid": kid}).encode()), _b64(json.dumps(body).encode())
    k = (n.bit_length() + 7) // 8
    t = cf_access._SHA256_PREFIX + hashlib.sha256(f"{h}.{p}".encode()).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{h}.{p}.{_b64(sig)}"


@pytest.fixture()
def configured(monkeypatch, keypair):
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setattr(cf_access, "_fetch_keys", lambda: {"k1": (keypair[0], keypair[1])})
    monkeypatch.setattr(cf_access, "_KEYS", {})
    monkeypatch.setattr(cf_access, "_KEYS_AT", 0.0)


def test_valid_token_accepted_and_bad_tokens_refused(configured, keypair):
    ok, email = cf_access.verify(make_token(keypair))
    assert ok and email == "boss@example.com"
    good = make_token(keypair)
    tampered = good.rsplit(".", 1)[0][:-2] + "xx." + good.rsplit(".", 1)[1]
    cases = {
        "tampered": tampered,
        "other app": make_token(keypair, aud=["b" * 64]),
        "other team": make_token(keypair, iss="https://evil.cloudflareaccess.com"),
        "expired": make_token(keypair, exp=time.time() - 3600),
        "not yet": make_token(keypair, nbf=time.time() + 3600),
        "unknown key": make_token(keypair, kid="nope"),
        "garbage": "abc",
        "empty": "",
    }
    for name, tok in cases.items():
        assert cf_access.verify(tok)[0] is False, name


def test_fail_closed_when_not_configured(monkeypatch, keypair):
    monkeypatch.delenv("CF_ACCESS_TEAM_DOMAIN", raising=False)
    monkeypatch.delenv("CF_ACCESS_AUD", raising=False)
    ok, why = cf_access.verify(make_token(keypair))
    assert not ok and "not configured" in why


def test_middleware_blocks_cloudflare_requests_without_valid_token(client, db, configured, keypair):
    make_admin(db)
    make_employee(db)
    db.commit()
    cf = {"cf-ray": "8f00000000000000-SIN", "cf-connecting-ip": "203.0.113.9"}
    # through Cloudflare without a token, or with a bad one: refused before any page logic
    assert client.get("/login", headers=cf).status_code == 403
    assert client.get("/api/me/status", headers=cf).status_code == 403
    bad = {**cf, "cf-access-jwt-assertion": make_token(keypair, aud=["x"])}
    assert client.get("/login", headers=bad).status_code == 403
    # with a valid token the app works normally
    good = {**cf, "cf-access-jwt-assertion": make_token(keypair)}
    r = client.get("/login", headers=good)
    assert r.status_code == 200 and "Sign in" in r.text


def test_office_network_unchanged(client, db, monkeypatch):
    monkeypatch.delenv("CF_ACCESS_TEAM_DOMAIN", raising=False)
    make_admin(db)
    make_employee(db)
    db.commit()
    login(client, "alice", "password123")              # no Cloudflare headers: works exactly as before
    assert client.get("/me").status_code == 200


def test_online_visitors_with_public_address(db, configured, keypair):
    """Through the tunnel uvicorn reports the visitor's real (public) address. A valid Access token lets them in;
    without Cloudflare headers a public address is still refused exactly as before."""
    from fastapi.testclient import TestClient
    from app.main import app
    make_admin(db)
    db.commit()
    outside = TestClient(app, client=("93.184.216.34", 40000))
    cf = {"cf-ray": "8f00000000000000-SIN", "cf-connecting-ip": "203.0.113.9"}
    r = outside.get("/login", headers={**cf, "cf-access-jwt-assertion": make_token(keypair)})
    assert r.status_code == 200 and "Sign in" in r.text
    assert outside.get("/login", headers=cf).status_code == 403
    assert outside.get("/login", headers={**cf, "cf-access-jwt-assertion": make_token(keypair, aud=["x"])}).status_code == 403
    r = outside.get("/login")
    assert r.status_code == 403 and "local network" in r.text


def test_cloudflare_sign_in_can_be_switched_off(db, monkeypatch):
    """CF_ACCESS_REQUIRED=false: online visitors reach RTA's own login without the Cloudflare email code, and every
    page still needs an RTA login. Visitors from the internet without Cloudflare headers are still refused."""
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "CF_ACCESS_REQUIRED", False)
    make_admin(db)
    make_employee(db)
    db.commit()
    outside = TestClient(app, client=("93.184.216.34", 40000))
    cf = {"cf-ray": "8f00000000000000-SIN", "cf-connecting-ip": "93.184.216.34"}
    assert outside.get("/login", headers=cf).status_code == 200
    assert outside.get("/admin", headers=cf, follow_redirects=False).status_code in (302, 303)   # RTA login required
    assert outside.get("/me", headers=cf, follow_redirects=False).status_code in (302, 303)
    assert outside.get("/login").status_code == 403                                           # no Cloudflare: refused
