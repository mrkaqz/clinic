"""Jinja2 environment, nav and the `render` helper shared by all routers."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import object_session

from app.formatting import register_filters
from app.models import Role

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
register_filters(templates.env)

# (label, path, admin_only)
NAV: list[tuple[str, str, bool]] = [
    ("วันนี้", "/today", False),
    ("รายจ่าย", "/expenses", False),
    ("OT/PT", "/ot", False),
    ("Statement", "/statements", False),
    ("Payroll", "/payroll", False),
    ("สรุปเดือน", "/summary", False),
    ("ปันผล", "/dividends", False),
    ("รายปี", "/yearly", False),
    ("Dashboard", "/dashboard", False),
    ("Setup", "/setup", False),
    ("Users", "/users", True),
]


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
        "current_path": request.url.path,
        "flash": pop_flash(request),
    }
    base.update(ctx or {})
    return templates.TemplateResponse(request, name, base, status_code=status_code)
