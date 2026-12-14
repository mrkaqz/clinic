"""Jinja2 environment, nav and the `render` helper shared by all routers."""
from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from datetime import date

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import object_session

from app.formatting import register_filters
from app.models import Role

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
register_filters(templates.env)


@lru_cache(maxsize=None)
def _hash_for(name: str, mtime_ns: int) -> str:
    return hashlib.sha1((STATIC_DIR / name).read_bytes()).hexdigest()[:10]


def asset_hash(name: str) -> str | None:
    """Content hash of a static file (re-computed when its mtime changes); None if not a file."""
    try:
        path = (STATIC_DIR / name).resolve()
        path.relative_to(STATIC_DIR.resolve())
        if not path.is_file():
            return None
        return _hash_for(name, path.stat().st_mtime_ns)
    except (OSError, ValueError):
        return None


def asset_url(name: str) -> str:
    """/static URL with a content hash so a changed asset always gets a fresh URL."""
    return f"/static/{name}?v={asset_hash(name) or '0'}"


templates.env.globals["asset_url"] = asset_url

# (label, path, admin_only, group). Groups: daily = งานประจำ, report = รายงาน, system = ระบบ (dropdown).
NAV_GROUPS: list[tuple[str, str]] = [("daily", "งานประจำ"), ("report", "รายงาน"), ("system", "ระบบ")]
NAV: list[tuple[str, str, bool, str]] = [
    ("เดือนนี้", "/month", False, "daily"),
    ("รายจ่าย", "/expenses", False, "daily"),
    ("OT/PT", "/ot", False, "daily"),
    ("Statement", "/statements", False, "daily"),
    ("สรุปเดือน", "/summary", False, "report"),
    ("Payroll", "/payroll", False, "report"),
    ("ปันผล", "/dividends", False, "report"),
    ("รายปี", "/yearly", False, "report"),
    ("Dashboard", "/dashboard", False, "report"),
    ("Setup", "/setup", False, "system"),
    ("Users", "/users", True, "system"),
    ("ปิดเดือน", "/close", True, "system"),
    ("Audit", "/audit", True, "system"),
    ("Backup", "/ops/backup", True, "system"),
    ("OneDrive", "/ops/onedrive", True, "system"),
    ("Loyverse", "/ops/loyverse", True, "system"),
]


def _nav_active(path: str, current: str) -> bool:
    return current == path or current.startswith(path + "/") or (path == "/month" and current.startswith("/today"))


def nav_groups(is_admin: bool, current: str) -> list[dict[str, Any]]:
    """NAV filtered for the user and grouped for the topbar; each item/group carries its active flag."""
    out: list[dict[str, Any]] = []
    for key, label in NAV_GROUPS:
        items = [{"label": lb, "path": p, "active": _nav_active(p, current)}
                 for lb, p, admin_only, g in NAV if g == key and (is_admin or not admin_only)]
        if items:
            out.append({"key": key, "label": label, "links": items, "active": any(i["active"] for i in items)})
    return out


def pop_flash(request: Request) -> dict[str, str] | None:
    sess = getattr(request.state, "session", None)
    if sess is None or not sess.flash_json:
        return None
    try:
        data = json.loads(sess.flash_json)
    except ValueError:
        data = None
    sess.flash_json = None
    db = object_session(sess)
    if db is not None:
        db.commit()
    return data


def render(request: Request, name: str, ctx: dict[str, Any] | None = None, status_code: int = 200):
    user = getattr(request.state, "user", None)
    sess = getattr(request.state, "session", None)
    base: dict[str, Any] = {
        "user": user,
        "is_admin": bool(user and user.role == Role.admin),
        "can_edit": bool(user and user.role in (Role.admin, Role.editor)),
        "csrf_token": sess.csrf_token if sess else getattr(request.state, "pre_csrf", ""),
        "nav": NAV,
        "nav_groups": nav_groups(bool(user and user.role == Role.admin), request.url.path),
        "current_path": request.url.path,
        "flash": pop_flash(request),
    }
    base.update(ctx or {})
    return templates.TemplateResponse(request, name, base, status_code=status_code)


# ---------------------------------------------------------------- request guards / param clamps
UNSAFE_BODY_METHODS = {"POST", "PUT", "PATCH"}


def limit_body(max_bytes: int):
    """Route dependency: reject oversize/unsized request bodies from the headers alone, BEFORE any
    body parsing (auth's CSRF check may otherwise read the whole multipart form). Declare it first in
    ``dependencies=[...]`` so it runs ahead of ``require_editor``."""

    async def dep(request: Request) -> None:
        if request.method not in UNSAFE_BODY_METHODS:
            return
        raw = request.headers.get("content-length")
        if raw is None or not raw.strip():
            raise HTTPException(411, "ต้องระบุขนาดข้อมูล (Content-Length)")
        try:
            size = int(raw)
        except ValueError:
            raise HTTPException(400, "Content-Length ไม่ถูกต้อง") from None
        if size < 0:
            raise HTTPException(400, "Content-Length ไม่ถูกต้อง")
        if size > max_bytes:
            raise HTTPException(413, f"ไฟล์ใหญ่เกิน {max_bytes // (1024 * 1024)} MB")

    return dep


def check_date(d: date) -> date:
    """Dates outside 1900-2200 -> 400 (would overflow date arithmetic / break formatting)."""
    if not (1900 <= d.year <= 2200):
        raise HTTPException(400, "วันที่ไม่ถูกต้อง")
    return d


def year_be_param(year: int | None, default_be: int) -> int:
    """Year query param (พ.ศ., or ค.ศ. when < 2400) -> พ.ศ. 2400-2700, else 400. None -> ``default_be``."""
    if year is None or year == 0:
        return default_be
    y = year if year >= 2400 else year + 543
    if not (2400 <= y <= 2700):
        raise HTTPException(400, "ปีไม่ถูกต้อง")
    return y
