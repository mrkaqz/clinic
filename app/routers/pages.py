"""Placeholder pages for features built in later steps."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app import auth
from app.models import User
from app.web import render

router = APIRouter()

PLACEHOLDERS = {
    "/statements": "Statement",
    "/dashboard": "Dashboard",
}


def _make(title: str):
    def page(request: Request, user: User = Depends(auth.require_user)):
        return render(request, "placeholder.html", {"title": title})

    return page


for _path, _title in PLACEHOLDERS.items():
    router.add_api_route(_path, _make(_title), methods=["GET"], name=f"page_{_path.strip('/')}")
