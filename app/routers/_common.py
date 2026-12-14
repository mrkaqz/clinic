"""Shared helpers for the daily/ot/expenses/report routers."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.formatting import THAI_MONTHS_FULL
from app.models import YearConfig
from app.services import jobstatus
from app.timeutil import today_bkk
from app.web import check_date


def parse_ym(ym: str | None, year: int | None = None, month: int | None = None) -> tuple[int, int]:
    """Return (year_ad, month). ``ym`` = 'YYYY-MM' (year >= 2400 means พ.ศ.); or year(พ.ศ.)+month."""
    y = m = None
    if ym:
        mt = re.fullmatch(r"(\d{4})-(\d{1,2})", ym.strip())
        if mt:
            y, m = int(mt.group(1)), int(mt.group(2))
            if y >= 2400:
                y -= 543
    elif year and month:
        y, m = (year - 543 if year >= 2400 else year), month
    if y is not None and not (1900 <= y <= 2200):
        raise HTTPException(400, "ปี/เดือนไม่ถูกต้อง")
    if y is None or m is None or not (1 <= m <= 12):
        t = today_bkk()
        return t.year, t.month
    return y, m


def parse_date(text: str | None, default: date | None = None) -> date:
    try:
        return check_date(date.fromisoformat((text or "").strip()))
    except ValueError:
        if default is not None:
            return default
        raise HTTPException(400, "วันที่ไม่ถูกต้อง")


def ym_str(year_ad: int, month: int) -> str:
    return f"{year_ad + 543}-{month:02d}"


def shift_month(year_ad: int, month: int, delta: int) -> tuple[int, int]:
    idx = year_ad * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def year_choices(db: Session, around_be: int) -> list[int]:
    ys = set(db.scalars(select(YearConfig.year_be)))
    cur = today_bkk().year + 543
    ys |= {cur - 1, cur, cur + 1, around_be}
    return sorted(ys)


def period(db: Session, year_ad: int, month: int) -> dict:
    py, pm = shift_month(year_ad, month, -1)
    ny, nm = shift_month(year_ad, month, 1)
    return {
        "year_ad": year_ad, "year_be": year_ad + 543, "month": month,
        "ym": ym_str(year_ad, month), "prev": ym_str(py, pm), "next": ym_str(ny, nm),
        "years": year_choices(db, year_ad + 543), "months": THAI_MONTHS_FULL,
        "month_name": THAI_MONTHS_FULL[month - 1],
    }


def back(db: Session, request: Request, url: str, message: str, kind: str = "ok"):
    auth.set_flash(db, request.state.session, message, kind)
    return RedirectResponse(url, status_code=303)


def parse_year_month(year: int | None, month: int | None) -> tuple[int, int]:
    """Strict (year พ.ศ./ค.ศ., month) query params -> (year_ad, month); out of range -> 400. Missing -> today."""
    from app.web import year_be_param

    t = today_bkk()
    year_be = year_be_param(year, t.year + 543)
    if month is None:
        month = t.month
    if not 1 <= month <= 12:
        raise HTTPException(400, "เดือนไม่ถูกต้อง")
    return year_be - 543, month


def local_time(value: str | None) -> str:
    """ISO UTC string -> 'dd/mm/yyyy(พ.ศ.) HH:MM' in Bangkok time."""
    if not value:
        return "-"
    try:
        dt = datetime.fromisoformat(value).replace(tzinfo=None) + timedelta(hours=7)
    except ValueError:
        return value
    return f"{dt.day:02d}/{dt.month:02d}/{dt.year + 543} {dt:%H:%M}"


def job_status(db: Session, request: Request, job: str) -> dict | None:
    """Last-run status of a background job (with a local-time string), or None."""
    st = jobstatus.get(db, job, request.app.state.settings.secret_key)
    if st:
        st = {**st, "at_local": local_time(st.get("at"))}
    return st
