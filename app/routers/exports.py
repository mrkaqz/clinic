"""Excel/PDF downloads (all logged-in roles). Closed months serve the stored file when one exists."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_db
from app.models import AuditLog, MonthClose, User
from app.routers._common import parse_year_month
from app.services import calc, export, ledger
from app.timeutil import today_bkk
from app.web import year_be_param

router = APIRouter(prefix="/export")

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF = "application/pdf"


def _download(content: bytes, name: str, media: str) -> Response:
    return Response(content, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _require_pdf() -> None:
    if not export.pdf_available():
        raise HTTPException(503, "ไม่สามารถสร้าง PDF ได้ในขณะนี้ (WeasyPrint ไม่พร้อมใช้งาน) — ใช้ไฟล์ Excel แทน")


def _pdf_bytes(html: str) -> bytes:
    try:
        return export.html_to_pdf(html)
    except RuntimeError:
        raise HTTPException(503, "ไม่สามารถสร้าง PDF ได้ในขณะนี้ (WeasyPrint ไม่พร้อมใช้งาน) — ใช้ไฟล์ Excel แทน") from None


def _stored(request: Request, db: Session, year_ad: int, month: int, ext: str) -> Path | None:
    """Stored export of a closed month, unless data was changed (audited) after the file was written."""
    closed_at = db.scalar(select(MonthClose.closed_at).where(MonthClose.year == year_ad, MonthClose.month == month))
    if closed_at is None:
        return None
    path = export.exports_dir(request.app.state.settings.data_dir, year_ad + 543) / export.month_filename(
        year_ad + 543, month, ext)
    if not path.is_file():
        return None
    file_time = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).replace(tzinfo=None)
    # audit rows are naive UTC (like file_time); the close's own audit row is written before the file
    latest = db.scalar(select(func.max(AuditLog.at)).where(AuditLog.action.notin_(("close", "reopen", "backup"))))
    if latest is not None and latest > file_time:
        return None  # edited after the file was written: regenerate on the fly (stored file is not overwritten)
    return path


def _month(request: Request, year: int | None, month: int | None, db: Session, ext: str):
    y, m = parse_year_month(year, month)
    name = export.month_filename(y + 543, m, ext)
    media = XLSX if ext == "xlsx" else PDF
    if ext == "pdf":
        _require_pdf()
    stored = _stored(request, db, y, m, ext)
    if stored is not None:
        return FileResponse(stored, media_type=media, filename=name)
    rep = ledger.month_report(db, y, m)
    if ext == "xlsx":
        return _download(export.month_xlsx(db, rep), name, media)
    return _download(_pdf_bytes(export.month_html(rep)), name, media)


def _quarter_args(year: int | None, q: int | None) -> tuple[int, int]:
    t = today_bkk()
    year_be = year_be_param(year, t.year + 543)
    if q is None:
        q = calc.quarter_of(t.month) if year is None else 1
    if q not in (1, 2, 3, 4):
        raise HTTPException(400, "ไตรมาสไม่ถูกต้อง")
    return year_be, q


@router.get("/month.xlsx")
def month_xlsx(request: Request, year: int | None = None, month: int | None = None,
               db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    return _month(request, year, month, db, "xlsx")


@router.get("/month.pdf")
def month_pdf(request: Request, year: int | None = None, month: int | None = None,
              db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    return _month(request, year, month, db, "pdf")


@router.get("/quarter.xlsx")
def quarter_xlsx(year: int | None = None, q: int | None = None, db: Session = Depends(get_db),
                 user: User = Depends(auth.require_user)):
    year_be, q = _quarter_args(year, q)
    return _download(export.quarter_xlsx(ledger.quarter_report(db, year_be - 543, q)),
                     export.quarter_filename(year_be, q, "xlsx"), XLSX)


@router.get("/quarter.pdf")
def quarter_pdf(year: int | None = None, q: int | None = None, db: Session = Depends(get_db),
                user: User = Depends(auth.require_user)):
    year_be, q = _quarter_args(year, q)
    _require_pdf()
    html = export.quarter_html(ledger.quarter_report(db, year_be - 543, q))
    return _download(_pdf_bytes(html), export.quarter_filename(year_be, q, "pdf"), PDF)


@router.get("/year.xlsx")
def year_xlsx(year: int | None = None, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    year_be = year_be_param(year, today_bkk().year + 543)
    return _download(export.year_xlsx(ledger.year_report(db, year_be)), export.year_filename(year_be, "xlsx"), XLSX)


@router.get("/year.pdf")
def year_pdf(year: int | None = None, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    year_be = year_be_param(year, today_bkk().year + 543)
    _require_pdf()
    return _download(_pdf_bytes(export.year_html(ledger.year_report(db, year_be))),
                     export.year_filename(year_be, "pdf"), PDF)
