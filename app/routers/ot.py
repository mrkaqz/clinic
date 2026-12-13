"""OT/leave (per person) and part-time (PT) entries."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.formatting import parse_baht
from app.locks import assert_month_open
from app.models import OtEntry, Person, PtEntry, User
from app.routers._common import back, parse_date, parse_ym, period
from app.services import ledger
from app.web import render

router = APIRouter()


def _ot_snap(e: OtEntry) -> dict:
    return {"date": e.date, "person_id": e.person_id, "amount_satang": e.amount_satang, "note": e.note}


def _pt_snap(e: PtEntry) -> dict:
    return {"date": e.date, "worker_name": e.worker_name, "amount_satang": e.amount_satang, "note": e.note}


@router.get("/ot")
def ot_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
            db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    rep = ledger.month_report(db, y, m)
    staff = list(db.scalars(select(Person).where(Person.active.is_(True),
                                                 Person.is_staff.is_(True) | Person.is_doctor.is_(True))
                            .order_by(Person.id)))
    staff_ids = {p.id for p in staff}
    for e in rep.ot_entries:  # keep inactive people visible in selects
        if e.person_id not in staff_ids:
            p = db.get(Person, e.person_id)
            if p:
                staff.append(p)
                staff_ids.add(p.id)
    pt_names = sorted(set(db.scalars(select(PtEntry.worker_name).distinct()))
                      | {p.display_name for p in db.scalars(select(Person).where(Person.is_parttime.is_(True)))})
    ot_tot: dict[int, int] = {}
    for e in rep.ot_entries:
        ot_tot[e.person_id] = ot_tot.get(e.person_id, 0) + e.amount_satang
    pt_tot: dict[str, int] = {}
    for e in rep.pt_entries:
        pt_tot[e.worker_name] = pt_tot.get(e.worker_name, 0) + e.amount_satang
    first = date(y, m, 1)
    return render(request, "daily/ot.html", {
        "title": "OT/PT", "p": period(db, y, m), "rep": rep, "staff": staff, "pt_names": pt_names,
        "ot_tot": ot_tot, "pt_tot": pt_tot, "default_date": first.isoformat(), "names": rep.names,
    })


def _ym(d: date) -> str:
    return f"{d.year + 543}-{d.month:02d}"


def _parse_ot(db: Session, form) -> tuple[date, int, int, str | None]:
    d = parse_date(str(form.get("date", "")))
    try:
        pid = int(form.get("person_id", ""))
    except ValueError:
        raise HTTPException(400, "กรุณาเลือกพนักงาน")
    if db.get(Person, pid) is None:
        raise HTTPException(400, "ไม่พบพนักงาน")
    try:
        amt = parse_baht(str(form.get("amount", "")), allow_negative=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if amt == 0:
        raise HTTPException(400, "จำนวนเงินต้องไม่เป็น 0")
    return d, pid, amt, (str(form.get("note", "")).strip() or None)


def _parse_pt(form) -> tuple[date, str, int, str | None]:
    d = parse_date(str(form.get("date", "")))
    name = str(form.get("worker_name", "")).strip()
    if not name or len(name) > 100:
        raise HTTPException(400, "กรุณากรอกชื่อ PT (ไม่เกิน 100 ตัวอักษร)")
    try:
        amt = parse_baht(str(form.get("amount", "")), allow_negative=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if amt == 0:
        raise HTTPException(400, "จำนวนเงินต้องไม่เป็น 0")
    return d, name, amt, (str(form.get("note", "")).strip() or None)


@router.post("/ot/entry")
async def ot_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    d, pid, amt, note = _parse_ot(db, await request.form())
    assert_month_open(db, d, user)
    e = OtEntry(date=d, person_id=pid, amount_satang=amt, note=note)
    db.add(e)
    db.flush()
    log_change(db, user, "create", "ot_entry", e.id, None, _ot_snap(e))
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "เพิ่มรายการ OT/ลา แล้ว")


@router.post("/ot/entry/{entry_id}")
async def ot_update(entry_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_editor)):
    e = db.get(OtEntry, entry_id)
    if e is None:
        raise HTTPException(404, "ไม่พบรายการ")
    d, pid, amt, note = _parse_ot(db, await request.form())
    assert_month_open(db, e.date, user)
    assert_month_open(db, d, user)
    before = _ot_snap(e)
    e.date, e.person_id, e.amount_satang, e.note = d, pid, amt, note
    log_change(db, user, "update", "ot_entry", e.id, before, _ot_snap(e))
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "บันทึกแล้ว")


@router.post("/ot/entry/{entry_id}/delete")
async def ot_delete(entry_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_editor)):
    e = db.get(OtEntry, entry_id)
    if e is None:
        raise HTTPException(404, "ไม่พบรายการ")
    assert_month_open(db, e.date, user)
    log_change(db, user, "delete", "ot_entry", e.id, _ot_snap(e), None)
    d = e.date
    db.delete(e)
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "ลบแล้ว")


@router.post("/ot/pt")
async def pt_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    d, name, amt, note = _parse_pt(await request.form())
    assert_month_open(db, d, user)
    e = PtEntry(date=d, worker_name=name, amount_satang=amt, note=note)
    db.add(e)
    db.flush()
    log_change(db, user, "create", "pt_entry", e.id, None, _pt_snap(e))
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "เพิ่มรายการ PT แล้ว")


@router.post("/ot/pt/{entry_id}")
async def pt_update(entry_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_editor)):
    e = db.get(PtEntry, entry_id)
    if e is None:
        raise HTTPException(404, "ไม่พบรายการ")
    d, name, amt, note = _parse_pt(await request.form())
    assert_month_open(db, e.date, user)
    assert_month_open(db, d, user)
    before = _pt_snap(e)
    e.date, e.worker_name, e.amount_satang, e.note = d, name, amt, note
    log_change(db, user, "update", "pt_entry", e.id, before, _pt_snap(e))
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "บันทึกแล้ว")


@router.post("/ot/pt/{entry_id}/delete")
async def pt_delete(entry_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_editor)):
    e = db.get(PtEntry, entry_id)
    if e is None:
        raise HTTPException(404, "ไม่พบรายการ")
    assert_month_open(db, e.date, user)
    log_change(db, user, "delete", "pt_entry", e.id, _pt_snap(e), None)
    d = e.date
    db.delete(e)
    db.commit()
    return back(db, request, f"/ot?ym={_ym(d)}", "ลบแล้ว")
