from __future__ import annotations

from pathlib import Path

import time

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import ChainableUndefined

from .auth import csrf_token
from .config import BASE_DIR, settings
from .services.timeutil import hm

templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))
# Templates reload on their own but Python code only loads at startup. If a template is newer than the running
# code, a missing variable must render as empty rather than crash the page with a 500.
templates.env.undefined = ChainableUndefined
templates.env.filters["hm"] = hm
templates.env.filters["basename"] = lambda p: Path(str(p)).name
templates.env.globals["app_name"] = settings.APP_NAME


def _static_version(name: str) -> str:
    """Cache-busting stamp: changes whenever the static file changes, so browsers never use a stale copy."""
    try:
        return str(int((BASE_DIR / "app" / "static" / name).stat().st_mtime))
    except OSError:
        return "0"


templates.env.globals["static_v"] = _static_version
templates.env.globals["timezones"] = settings.SUPPORTED_TIMEZONES


_CODE_DIR = BASE_DIR / "app"
_STARTED_AT = time.time()
_code_check = {"at": 0.0, "pending": False}


def code_update_pending() -> bool:
    """True when any .py file under app/ changed after this process started (an update is waiting for a
    restart of run.bat). Checked at most every 30 s."""
    now = time.time()
    if now - _code_check["at"] < 30:
        return _code_check["pending"]
    pending = False
    try:
        for f in _CODE_DIR.rglob("*.py"):
            if f.stat().st_mtime > _STARTED_AT + 1:
                pending = True
                break
    except OSError:
        pass
    _code_check.update(at=now, pending=pending)
    return pending


def render(request: Request, name: str, ctx: dict | None = None, status_code: int = 200):
    ctx = dict(ctx or {})
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx["csrf_token"] = csrf_token(request)
    u = ctx.get("user")
    if u is not None and getattr(u, "role", "") == "admin":
        ctx["code_update_pending"] = code_update_pending()
    flash = request.session.pop("flash", None)
    if flash:
        ctx["flash"] = flash
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}
