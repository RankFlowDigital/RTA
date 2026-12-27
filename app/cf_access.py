"""Cloudflare Access guard for requests that arrive through Cloudflare (Tunnel).

Behind Cloudflare Tunnel every visitor reaches RTA from this PC itself (127.0.0.1), so the "local network
only" check cannot tell outsiders apart. This guard closes that gap:

* A request that came through Cloudflare (it carries Cloudflare's `Cf-Ray` / `Cf-Connecting-Ip` headers)
  must also carry a valid Cloudflare Access token (`Cf-Access-Jwt-Assertion`): signed by your team's keys,
  issued by your team domain, for this application's audience tag, and not expired.
* Fail-closed: if the Access settings below are missing, every request through Cloudflare is refused.
* Requests made directly on the office network (no Cloudflare headers) are unchanged.

Settings in .env:
  CF_ACCESS_TEAM_DOMAIN=yourteam.cloudflareaccess.com
  CF_ACCESS_AUD=<the Access application's Application Audience (AUD) tag>

No extra packages: RS256 signatures are checked with Python's own big-integer arithmetic.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request

log = logging.getLogger("lapt.cf_access")

_CF_HEADERS = ("cf-ray", "cf-connecting-ip", "cf-access-jwt-assertion", "cf-visitor")
_KEYS: dict[str, tuple[int, int]] = {}
_KEYS_AT = 0.0
_LOCK = threading.Lock()
KEYS_TTL = 3600          # refresh the team's public keys hourly
MIN_REFETCH = 60         # an unknown key id triggers at most one refetch a minute
LEEWAY = 60              # seconds of clock difference tolerated on exp / nbf
# DER prefix of the SHA-256 DigestInfo used in RSASSA-PKCS1-v1_5 signatures
_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def team_domain() -> str:
    return os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip().lower().removeprefix("https://").rstrip("/")


def audience() -> str:
    return os.getenv("CF_ACCESS_AUD", "").strip()


def configured() -> bool:
    return bool(team_domain() and audience())


def via_cloudflare(headers) -> bool:
    return any(headers.get(h) for h in _CF_HEADERS)


def _b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _fetch_keys() -> dict[str, tuple[int, int]]:
    url = f"https://{team_domain()}/cdn-cgi/access/certs"
    with urllib.request.urlopen(url, timeout=10) as resp:      # noqa: S310 (fixed https URL)
        data = json.load(resp)
    keys = {}
    for k in data.get("keys", []):
        if k.get("kty") == "RSA" and k.get("kid") and k.get("n") and k.get("e"):
            keys[k["kid"]] = (int.from_bytes(_b64url(k["n"]), "big"), int.from_bytes(_b64url(k["e"]), "big"))
    return keys


def _key(kid: str) -> tuple[int, int] | None:
    global _KEYS, _KEYS_AT
    with _LOCK:
        now = time.time()
        stale = now - _KEYS_AT > KEYS_TTL
        if stale or (kid not in _KEYS and now - _KEYS_AT > MIN_REFETCH):
            try:
                _KEYS, _KEYS_AT = _fetch_keys(), now
            except Exception as ex:  # network trouble: keep the keys we had, refuse unknown ones
                log.warning("Could not fetch Cloudflare Access keys: %s", ex)
        return _KEYS.get(kid)


def _rs256_ok(signed: bytes, sig: bytes, n: int, e: int) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k or k < 256:                      # 2048-bit keys or larger only
        return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    t = _SHA256_PREFIX + hashlib.sha256(signed).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def verify(token: str, now: float | None = None) -> tuple[bool, str]:
    """(True, email) for a valid Access token for this application; (False, reason) otherwise."""
    if not configured():
        return False, "Cloudflare Access is not configured on this server (CF_ACCESS_TEAM_DOMAIN / CF_ACCESS_AUD)."
    if not token or token.count(".") != 2:
        return False, "missing Access token"
    h64, p64, s64 = token.split(".")
    try:
        header, claims, sig = json.loads(_b64url(h64)), json.loads(_b64url(p64)), _b64url(s64)
    except (ValueError, json.JSONDecodeError):
        return False, "malformed Access token"
    if header.get("alg") != "RS256":
        return False, "unexpected token algorithm"
    key = _key(str(header.get("kid", "")))
    if key is None or not _rs256_ok(f"{h64}.{p64}".encode(), sig, *key):
        return False, "invalid Access token signature"
    now = time.time() if now is None else now
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if audience() not in auds:
        return False, "Access token is for another application"
    if claims.get("iss") != f"https://{team_domain()}":
        return False, "Access token from another team"
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - LEEWAY:
        return False, "Access token expired"
    if isinstance(claims.get("nbf"), (int, float)) and claims["nbf"] > now + LEEWAY:
        return False, "Access token not valid yet"
    return True, str(claims.get("email") or claims.get("common_name") or "")
