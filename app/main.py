"""FastAPI application factory."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import auth, db, maintenance, scheduler
from app.config import Settings, get_settings
from app.auth import request_is_https
from app.routers import auth as auth_router
from app.routers import daily, dashboard, exports, onedrive, ops, pages, setup, statements, users
from app.web import STATIC_DIR, asset_hash, render

ROOT = Path(__file__).resolve().parent.parent


def run_migrations(settings: Settings) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.db_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def create_app() -> FastAPI:
    settings = get_settings()
    db.configure(settings)
    run_migrations(settings)
    auth.ip_limiter.reset()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        scheduler.start(settings)  # no-op when DISABLE_SCHEDULER=1
        try:
            yield
        finally:
            scheduler.stop()

    app = FastAPI(title="Saimoon Finance", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def maintenance_gate(request: Request, call_next):
        # Restore swaps the database file: refuse everything else until it is done.
        if maintenance.maintenance_lock.locked() and not request.url.path.startswith("/static") \
                and request.url.path != "/healthz":
            return PlainTextResponse(maintenance.BUSY_MESSAGE, status_code=503, headers={"Retry-After": "30"})
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; frame-ancestors 'none'; form-action 'self'",
        )
        if settings.cookie_secure is True or (settings.cookie_secure is None and request_is_https(request)):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        path = request.url.path
        if path.startswith("/static"):
            if response.status_code == 304:
                pass
            elif response.status_code != 200:
                response.headers["Cache-Control"] = "no-store"
            elif path.startswith("/static/fonts/"):
                response.headers["Cache-Control"] = "public, max-age=2592000"
            elif request.query_params.get("v") and request.query_params.get("v") == asset_hash(path[len("/static/"):]):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        elif path != "/healthz":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(auth.LoginRequired)
    async def login_required(request: Request, exc: auth.LoginRequired):
        if request.headers.get("hx-request"):
            return PlainTextResponse("", status_code=401, headers={"HX-Redirect": "/login"})
        target = "/login" if exc.next_path in ("/", "") else f"/login?next={exc.next_path}"
        return RedirectResponse(target, status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/static"):
            return PlainTextResponse(str(exc.detail), status_code=exc.status_code)
        detail = exc.detail if isinstance(exc.detail, str) else "เกิดข้อผิดพลาด"
        if exc.status_code == 404:
            detail = "ไม่พบหน้าที่ต้องการ"
        if "text/html" not in request.headers.get("accept", "text/html") and "*/*" not in request.headers.get("accept", ""):
            return JSONResponse({"detail": detail}, status_code=exc.status_code)
        return render(request, "error.html", {"code": exc.status_code, "detail": detail}, exc.status_code)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return PlainTextResponse("ok")

    app.include_router(auth_router.router)
    app.include_router(users.router)
    app.include_router(setup.router)
    app.include_router(daily.router)
    app.include_router(statements.router)
    app.include_router(ops.router)
    app.include_router(dashboard.router)
    app.include_router(exports.router)
    app.include_router(onedrive.router)
    app.include_router(pages.router)
    return app
