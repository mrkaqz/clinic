"""Read-only report pages: payroll, month summary, dividends, yearly."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app import auth
from app.db import get_db
from app.locks import is_month_closed
from app.models import Role, User
from app.routers._common import parse_ym, period, year_choices
from app.services import calc, ledger
from app.timeutil import today_bkk
from app.web import render, year_be_param

router = APIRouter()


@router.get("/payroll")
def payroll_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
                 db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    rep = ledger.month_report(db, y, m)
    return render(request, "daily/payroll.html", {
        "title": "Payroll", "p": period(db, y, m), "rep": rep, "details": ledger.payroll_details(rep),
    })


@router.get("/summary")
def summary_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
                 db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    rep = ledger.month_report(db, y, m)
    first, last = ledger.month_range(y, m)
    today = today_bkk()
    # adjustments are dated inside the month being viewed; a closed month is read-only except for admin
    locked = is_month_closed(db, first) and user.role != Role.admin
    return render(request, "daily/summary.html", {
        "title": "สรุปเดือน", "p": period(db, y, m), "rep": rep,
        "adj_min": first, "adj_max": last,
        "adj_default": today if first <= today <= last else first,
        "adj_locked": locked,
    })


@router.get("/dividends")
def dividends_page(request: Request, year: int | None = None, q: int | None = None,
                   db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    t = today_bkk()
    year_be = year_be_param(year, t.year + 543)
    q = q if q in (1, 2, 3, 4) else calc.quarter_of(t.month) if year is None else 1
    qr = ledger.quarter_report(db, year_be - 543, q)
    return render(request, "daily/dividends.html", {
        "title": "ปันผล", "qr": qr, "year_be": year_be, "q": q, "years": year_choices(db, year_be),
        "month_names": ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."],
    })


@router.get("/yearly")
def yearly_page(request: Request, year: int | None = None, db: Session = Depends(get_db),
                user: User = Depends(auth.require_user)):
    year_be = year_be_param(year, today_bkk().year + 543)
    yr = ledger.year_report(db, year_be)
    return render(request, "daily/yearly.html", {
        "title": "รายปี", "yr": yr, "year_be": year_be, "years": year_choices(db, year_be),
    })
