"""Local Attendance & Payroll Tracker — FastAPI application."""
from __future__ import annotations

import ipaddress
import logging

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException  # base class: also catches router 404s
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from . import cf_access
from .auth import NotLoggedIn, PendingApproval
from .config import BASE_DIR, settings
from .database import SessionLocal, init_db
from .routers import admin, api, auth, employee
from .templating import templates

log = logging.getLogger("lapt")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# The scheduler logs every 30-second heartbeat at INFO; keep only its warnings and errors (the app's own
# events still go to logs/system.log).
logging.getLogger("apscheduler").setLevel(logging.WARNING)


def _is_private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return addr.is_private or addr.is_loopback or addr.is_link_local


# Paths reachable through Cloudflare without an Access sign-in (see docs/CLOUDFLARE.md, "Invite links").
PUBLIC_PATHS = ("/join/", "/static/")


def create_app() -> FastAPI:
    settings.ensure_dirs()
    init_db()
    app = FastAPI(title=settings.APP_NAME, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def private_network_only(request: Request, call_next):
        path = request.url.path
        if cf_access.via_cloudflare(request.headers) and path.startswith(PUBLIC_PATHS):
            # Invite pages and static files: a new hire has no Cloudflare sign-in yet. Cloudflare lets these
            # paths through (Bypass policy); the private, single-use invite token protects the page itself.
            pass
        elif cf_access.via_cloudflare(request.headers) and not settings.CF_ACCESS_REQUIRED:
            # Cloudflare sign-in switched off (CF_ACCESS_REQUIRED=false): RTA's own login protects every page.
            pass
        elif cf_access.via_cloudflare(request.headers):
            # Came in through Cloudflare (Tunnel). The visitor's address is a public one (uvicorn applies the
            # tunnel's X-Forwarded-For), so the office-network check cannot apply: a valid Cloudflare Access
            # token is required instead. Without one (or when Access is not configured) it is refused.
            ok, info = await run_in_threadpool(cf_access.verify, request.headers.get("cf-access-jwt-assertion", ""))
            if not ok:
                log.warning("Refused a request through Cloudflare: %s", info)
                return HTMLResponse("Access denied. Sign in through the company login page first.", status_code=403)
            request.state.cf_access_email = info
        elif settings.PRIVATE_NETWORK_ONLY and request.client and not _is_private(request.client.host):
            return HTMLResponse("This system is only available on the local network.", status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, max_age=settings.SESSION_MAX_AGE,
                       same_site="lax", https_only=False, session_cookie="lapt_session")

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")
    app.include_router(auth.router)
    app.include_router(employee.router)
    app.include_router(admin.router)
    app.include_router(api.router)

    @app.exception_handler(NotLoggedIn)
    async def _not_logged_in(request: Request, exc: NotLoggedIn):
        if request.url.path.startswith("/api/"):
            return HTMLResponse('{"error":"not logged in"}', status_code=401, media_type="application/json")
        return RedirectResponse(url="/login?next=" + request.url.path, status_code=303)

    @app.exception_handler(PendingApproval)
    async def _pending(request: Request, exc: PendingApproval):
        if request.url.path.startswith("/api/"):
            return HTMLResponse('{"error":"account pending approval"}', status_code=403,
                                media_type="application/json")
        return RedirectResponse(url="/pending", status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_exc(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return HTMLResponse('{"error":"%s"}' % str(exc.detail).replace('"', "'"), status_code=exc.status_code,
                                media_type="application/json")
        from .templating import render
        try:
            return render(request, "error.html", {"status": exc.status_code, "detail": exc.detail},
                          status_code=exc.status_code)
        except Exception:  # e.g. no session available on a bare static 404
            return templates.TemplateResponse(request, "error.html",
                                              {"status": exc.status_code, "detail": exc.detail},
                                              status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        """Friendly 500 page. The full traceback goes to the console AND logs/error.log; admins see a summary."""
        import traceback
        from datetime import datetime, timezone

        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        tb = traceback.format_exc()
        try:
            settings.LOG_DIR.mkdir(parents=True, exist_ok=True)
            with (settings.LOG_DIR / "error.log").open("a", encoding="utf-8") as f:
                f.write(f"\n=== {datetime.now(timezone.utc).isoformat()} {request.method} {request.url.path}\n{tb}")
        except Exception:
            pass
        if request.url.path.startswith("/api/"):
            return HTMLResponse('{"error":"server error"}', status_code=500, media_type="application/json")
        detail = ("Something went wrong on the server. If the app's files were just updated, stop run.bat with "
                  "Ctrl+C and start it again so the new code loads. The full details were saved to logs\\error.log.")
        is_admin = False
        try:
            is_admin = request.session.get("role") == "admin"
        except Exception:
            pass
        try:
            from .templating import code_update_pending
            if code_update_pending():
                detail = ("The app's program files were updated after it was started, so this page is running old code. "
                          "Close the app window and run run.bat again to load the update. Nothing was lost. "
                          "(Details saved to logs\\error.log.)")
        except Exception:
            pass
        ctx = {"status": 500, "detail": detail}
        if is_admin:
            ctx["trace"] = f"{type(exc).__name__}: {exc}\n\n" + "".join(traceback.format_exception(exc)[-6:])
        try:
            from .templating import render
            return render(request, "error.html", ctx, status_code=500)
        except Exception:
            return HTMLResponse(detail + "\n\n" + (ctx.get("trace") or ""), status_code=500, media_type="text/plain")

    @app.on_event("startup")
    def _startup():
        from .scheduler import start_scheduler
        from .services import mdns
        if settings.ENABLE_SCHEDULER:
            start_scheduler(app)
        mdns.start()

    @app.on_event("shutdown")
    def _shutdown():
        from .services import mdns
        mdns.stop()
        sched = getattr(app.state, "scheduler", None)
        if sched:
            sched.shutdown(wait=False)

    return app


app = create_app()
