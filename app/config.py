"""Local settings loaded from .env (see .env.example)."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
load_dotenv(ENV_PATH)


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _secret_key() -> str:
    key = os.getenv("SECRET_KEY", "").strip()
    if key:
        return key
    # Generate once and persist so sessions survive restarts.
    key_file = BASE_DIR / "data" / ".secret_key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    if key_file.exists():
        return key_file.read_text().strip()
    key = secrets.token_hex(32)
    key_file.write_text(key)
    return key


DATA_ROOT = Path(os.getenv("DATA_ROOT", str(BASE_DIR)))


class Settings:
    APP_NAME = "Local Attendance & Payroll Tracker"
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8000"))
    PRIVATE_NETWORK_ONLY: bool = _bool("PRIVATE_NETWORK_ONLY", True)
    DATABASE_PATH: Path = Path(os.getenv("DATABASE_PATH", str(DATA_ROOT / "data" / "attendance.db")))
    SECRET_KEY: str = _secret_key()
    SESSION_MAX_AGE: int = int(os.getenv("SESSION_MAX_AGE_SECONDS", str(12 * 3600)))
    RETENTION_DAYS: int = int(os.getenv("RETENTION_DAYS", "30"))
    RETENTION_HOUR: int = int(os.getenv("RETENTION_HOUR", "2"))
    ABSENCE_CHECK_MINUTES: int = int(os.getenv("ABSENCE_CHECK_MINUTES", "10"))
    SERVER_TIMEZONE: str = os.getenv("SERVER_TIMEZONE", "Asia/Manila")
    EXPORT_DIR: Path = DATA_ROOT / "exports"
    BACKUP_DIR: Path = DATA_ROOT / "backups"
    LOG_DIR: Path = DATA_ROOT / "logs"
    ENABLE_SCHEDULER: bool = _bool("ENABLE_SCHEDULER", True)
    # Friendly LAN name announced over mDNS: http://<MDNS_NAME>.local:<PORT>
    ENABLE_MDNS: bool = _bool("ENABLE_MDNS", True)
    MDNS_NAME: str = os.getenv("MDNS_NAME", "attendance").strip().lower() or "attendance"
    # Default order for USD contractors in payroll and the payment report until an admin saves one in
    # System settings. Kept in .env so no real names live in the source code.
    USD_DISPLAY_ORDER: str = os.getenv("USD_DISPLAY_ORDER", "").strip()
    # Device lock: only admin-approved devices can sign in (see services/devices.py). OFF by default so an
    # update never locks anyone out; turn on per install in .env after approving the admin's own device.
    DEVICE_LOCK_ENABLED: bool = _bool("DEVICE_LOCK_ENABLED", False)
    MAX_DEVICES_PER_USER: int = int(os.getenv("MAX_DEVICES_PER_USER", "2"))           # admins
    EMPLOYEE_MAX_DEVICES: int = int(os.getenv("EMPLOYEE_MAX_DEVICES", "1"))            # employees: one at a time
    # Plain-HTTP pages cannot use the browser's crypto keys, so a random device secret is used there instead.
    # Set false once RTA is reached only over HTTPS (Cloudflare) or localhost.
    DEVICE_ALLOW_SECRET_FALLBACK: bool = _bool("DEVICE_ALLOW_SECRET_FALLBACK", True)

    # Online address employees use (e.g. https://track.example.com). When set, invite links use it so they
    # work from anywhere; when empty, invite links use this PC's office (LAN) address as before.
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    # true (default): every online request must carry a valid Cloudflare Access sign-in (email code).
    # false: the Cloudflare sign-in step is switched off and online visitors go straight to RTA's own login.
    CF_ACCESS_REQUIRED: bool = _bool("CF_ACCESS_REQUIRED", True)
    # Optional: keep the Cloudflare Access allow-list in step with employee emails (services/online_access.py).
    # The API token needs only "Access: Apps and Policies - Edit" on this account. All three must be set.
    CF_API_TOKEN: str = os.getenv("CF_API_TOKEN", "").strip()
    CF_ACCOUNT_ID: str = os.getenv("CF_ACCOUNT_ID", "").strip()
    CF_ACCESS_POLICY_ID: str = os.getenv("CF_ACCESS_POLICY_ID", "").strip()

    SUPPORTED_TIMEZONES = ["Asia/Manila", "America/Los_Angeles"]

    def ensure_dirs(self) -> None:
        for d in (self.DATABASE_PATH.parent, self.EXPORT_DIR / "payroll", self.EXPORT_DIR / "monthly",
                  self.BACKUP_DIR, self.LOG_DIR):
            d.mkdir(parents=True, exist_ok=True)


settings = Settings()
