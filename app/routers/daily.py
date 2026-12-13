"""Daily form (/today), month table (/today/month); includes ot / expenses / report routers."""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.formatting import baht_plain, parse_baht
from app.locks import assert_month_open
from app.models import DailyIncome, Person, SurgeryEntry, UsEntry, User
from app.routers import expenses, ot, reports
from app.routers._common import back, parse_date, parse_ym, period
from app.services import ledger
from app.timeutil import today_bkk
from app.web import render, templates

router = APIRouter()
router.include_router(ot.router)
router.include_router(expenses.router)
router.include_router(reports.router)


def _doctors(db: Session, extra_ids: list[int] = ()) -> list[Person]:
    return list(db.scalars(select(Person).where((Person.is_doctor.is_(True) & Person.active.is_(True))
                                                | Person.id.in_(list(extra_ids))).order_by(Person.id)))


def _snapshot(db: Session, d: date) -> dict | None:
    inc = db.scalar(select(DailyIncome).where(DailyIncome.date == d))
    sur = list(db.scalars(select(SurgeryEntry).where(SurgeryEntry.date == d).order_by(SurgeryEntry.id)))
    us = list(db.scalars(select(UsEntry).where(UsEntry.date == d)))
    if inc is None and not sur and not us:
        return None
    return {
        "date": d, "total_satang": inc.total_satang if inc else None, "note": inc.note if inc else None,
        "surgery": [{"operator": s.operator_person_id, "amount_satang": s.amount_satang} for s in sur],
        "us_satang": sum(u.amount_satang for u in us),
    }


def _day_page(request: Request, db: Session, d: date, errors: list[str] | None = None,
              posted: dict | None = None, status: int = 200):
    rep = ledger.month_report(db, d.year, d.month)
    day = rep.day(d)
    sur = list(db.scalars(select(SurgeryEntry).where(SurgeryEntry.date == d).order_by(SurgeryEntry.id)))
    lines = [(s.operator_person_id, baht_plain(s.amount_satang)) for s in sur]
    form = {"total": baht_plain(day.keyed) if day.keyed is not None else "", "us": baht_plain(day.us) if day.us else "",
            "note": day.note or ""}
    if posted is not None:
        lines = posted["lines"]
        form = posted["form"]
    doctors = _doctors(db, [pid for pid, _ in lines])
    return render(request, "daily/today.html", {
        "title": "วันนี้", "d": d, "prev": d - timedelta(days=1), "next": d + timedelta(days=1),
        "today": today_bkk(), "day": day, "rep": rep, "lines": lines, "form": form, "doctors": doctors,
        "errors": errors or [], "names": rep.names, "ym": f"{d.year + 543}-{d.month:02d}",
    }, status)


@router.get("/today")
def today_page(request: Request, date: str | None = None, db: Session = Depends(get_db),
               user: User = Depends(auth.require_user)):
    d = parse_date(date, today_bkk())
    return _day_page(request, db, d)


@router.get("/today/surgery-row", response_class=HTMLResponse)
def surgery_row(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    return templates.TemplateResponse(request, "daily/_surg_row.html",
                                      {"doctors": _doctors(db), "pid": None, "amount": ""})


@router.get("/today/empty", response_class=HTMLResponse)
def empty(user: User = Depends(auth.require_user)):
    return HTMLResponse("")


@router.post("/today/save")
async def today_save(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    form = await request.form()
    d = parse_date(str(form.get("date", "")))
    assert_month_open(db, d, user)
    errors: list[str] = []
    total_txt = str(form.get("total", "")).strip()
    note = str(form.get("note", "")).strip() or None
    total = us = None
    try:
        total = parse_baht(total_txt) if total_txt else None
    except ValueError as exc:
        errors.append(f"ยอดรวม: {exc}")
    try:
        us = parse_baht(str(form.get("us", "")))
    except ValueError as exc:
        errors.append(f"Ultrasound: {exc}")
    lines: list[tuple[int | None, str]] = []
    parsed: list[tuple[int, int]] = []
    cfg = ledger.load_year_config(db, d.year + 543)
    for pid_txt, amt_txt in zip(form.getlist("surg_person"), form.getlist("surg_amount")):
        amt_txt = str(amt_txt).strip()
        if not amt_txt:
            continue
        try:
            pid = int(pid_txt)
        except ValueError:
            errors.append("กรุณาเลือกแพทย์ผู้ผ่าตัด")
            continue
        lines.append((pid, amt_txt))
        try:
            amt = parse_baht(amt_txt)
        except ValueError as exc:
            errors.append(f"ค่าผ่าตัด: {exc}")
            continue
        person = db.get(Person, pid)
        if person is None or not person.is_doctor:
            errors.append("ผู้ผ่าตัดต้องเป็นแพทย์")
        elif not ledger.surgery_split_ok(cfg, pid):
            errors.append(f"ยังไม่ได้ตั้งสัดส่วนค่าผ่าตัดของ {person.display_name} ปี {d.year + 543} ใน Setup")
        elif amt > 0:
            parsed.append((pid, amt))
    if total is None and (parsed or us):
        errors.append("กรุณากรอกยอดรวมรายวัน")
    if errors:
        return _day_page(request, db, d, errors,
                         {"lines": lines, "form": {"total": total_txt, "us": str(form.get("us", "")), "note": note or ""}},
                         400)
    before = _snapshot(db, d)
    db.execute(delete(SurgeryEntry).where(SurgeryEntry.date == d))
    db.execute(delete(UsEntry).where(UsEntry.date == d))
    inc = db.scalar(select(DailyIncome).where(DailyIncome.date == d))
    if total is None:
        if inc is not None:
            db.delete(inc)
    else:
        if inc is None:
            db.add(DailyIncome(date=d, total_satang=total, note=note))
        else:
            inc.total_satang, inc.note = total, note
        for pid, amt in parsed:
            db.add(SurgeryEntry(date=d, operator_person_id=pid, amount_satang=amt))
        if us:
            db.add(UsEntry(date=d, amount_satang=us))
    db.flush()
    after = _snapshot(db, d)
    if before != after:
        action = "create" if before is None else ("delete" if after is None else "update")
        log_change(db, user, action, "daily", d.isoformat(), before, after)
    db.commit()
    msg = "บันทึกแล้ว"
    if total is not None and sum(a for _, a in parsed) + us > total:
        msg += " (คำเตือน: ผ่าตัด+Ultrasound มากกว่ายอดรวม รักษาติดลบ)"
    return back(db, request, f"/today?date={d.isoformat()}", msg)


@router.get("/today/month")
def month_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
               db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    rep = ledger.month_report(db, y, m)
    return render(request, "daily/month.html", {"title": "ตารางรายวัน", "rep": rep, "p": period(db, y, m)})
