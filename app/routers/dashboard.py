"""Dashboard: KPI tiles + Chart.js charts (data passed as a JSON block, drawn by static/dashboard.js)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import auth
from app.db import get_db
from app.models import User
from app.routers._common import parse_year_month, period
from app.services import dash_data
from app.web import render

router = APIRouter()


@router.get("/dashboard")
def dashboard_page(request: Request, year: int | None = None, month: int | None = None,
                   db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_year_month(year, month)
    built = dash_data.build(db, y, m)
    return render(request, "dashboard.html", {
        "title": "Dashboard", "p": period(db, y, m), "kpis": built["kpis"], "data": built["data"],
        "warnings": built["warnings"],
    })
