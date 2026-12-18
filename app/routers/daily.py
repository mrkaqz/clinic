"""Daily form (/today), editable month grid (/month); includes ot / expenses / report routers."""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.formatting import baht_plain, parse_baht, thaidate
from app.locks import assert_month_open, is_month_closed
from app.models import Account, DailyIncome, Person, Role, SurgeryEntry, UsEntry, User
from app.routers import expenses, ot, reports
from app.routers._common import back, job_status, parse_date, parse_ym, period
from app.services import ledger, loyverse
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


def _check_day(db: Session, d: date, total: int | None, us: int | None,
               surgery: list[tuple[int, int]], cfg=None) -> list[str]:
    """Business validation shared by the day form and the month grid."""
    errors: list[str] = []
    cfg = cfg or ledger.load_year_config(db, d.year + 543)
    for pid, amt in surgery:
        person = db.get(Person, pid)
        if person is None or not person.is_doctor:
            errors.append("ผู้ผ่าตัดต้องเป็นแพทย์")
        elif not ledger.surgery_split_ok(cfg, pid):
            errors.append(f"ยังไม่ได้ตั้งสัดส่วนค่าผ่าตัดของ {person.display_name} ปี {d.year + 543} ใน Setup")
    if total is None and (any(a > 0 for _, a in surgery) or us):
        errors.append("กรุณากรอกยอดรวมรายวัน")
    return errors


def _write_day(db: Session, d: date, total: int | None, us: int | None,
               surgery: list[tuple[int, int]], note: str | None, user: User) -> None:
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
        for pid, amt in surgery:
            if amt > 0:
                db.add(SurgeryEntry(date=d, operator_person_id=pid, amount_satang=amt))
        if us:
            db.add(UsEntry(date=d, amount_satang=us))
    db.flush()
    after = _snapshot(db, d)
    if before != after:
        action = "create" if before is None else ("delete" if after is None else "update")
        log_change(db, user, action, "daily", d.isoformat(), before, after)


def _save_day(db: Session, d: date, total: int | None, us: int | None, surgery: list[tuple[int, int]],
              note: str | None, user: User) -> list[str]:
    """Validate and save one day (replaces its surgery/US rows). Returns errors; nothing is written if any."""
    errors = _check_day(db, d, total, us, surgery)
    if errors:
        return errors
    _write_day(db, d, total, us, surgery, note, user)
    return []


def _over_total(total: int | None, us: int | None, surgery: list[tuple[int, int]]) -> bool:
    return total is not None and sum(a for _, a in surgery if a > 0) + (us or 0) > total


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
        parsed.append((pid, amt))
    errors += _check_day(db, d, total, us, parsed)
    if errors:
        return _day_page(request, db, d, errors,
                         {"lines": lines, "form": {"total": total_txt, "us": str(form.get("us", "")), "note": note or ""}},
                         400)
    _write_day(db, d, total, us, parsed, note, user)
    db.commit()
    msg = "บันทึกแล้ว"
    if _over_total(total, us, parsed):
        msg += " (คำเตือน: ผ่าตัด+Ultrasound มากกว่ายอดรวม รักษาติดลบ)"
    return back(db, request, f"/today?date={d.isoformat()}", msg)


# ---------------------------------------------------------------- editable month grid
def _month_page(request: Request, db: Session, user: User, y: int, m: int, errors: list[str] | None = None,
                posted: dict | None = None, status: int = 200):
    rep = ledger.month_report(db, y, m)
    doctors = _doctors(db, list(rep.surgery_by_doctor))
    closed = is_month_closed(db, date(y, m, 1))
    can_edit = user.role in (Role.admin, Role.editor)
    locked = closed and user.role != Role.admin
    editable = can_edit and not locked
    lv = job_status(db, request, loyverse.JOB)
    return render(request, "daily/month_edit.html", {
        "loyverse_fail": lv if lv and not lv.get("ok") else None,
        "title": "เดือนนี้", "rep": rep, "p": period(db, y, m), "doctors": doctors, "names": rep.names,
        "editable": editable, "can_edit": can_edit, "closed": closed, "locked": can_edit and locked, "errors": errors or [],
        "posted": posted or {}, "today": today_bkk(),
    }, status)


@router.get("/month")
def month_edit_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
                    db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    return _month_page(request, db, user, y, m)


def _parse_state(total_txt: str, us_txt: str, surg_txt: dict[int, str]):
    """Typed strings -> (total|None, us, {pid: amt>0}, [(pid, amt)]). Raises ValueError with a Thai message."""
    total = parse_baht(total_txt) if total_txt else None
    us = parse_baht(us_txt)
    surgery = [(pid, parse_baht(t)) for pid, t in surg_txt.items() if t]
    by: dict[int, int] = {}
    for pid, a in surgery:
        if a > 0:
            by[pid] = by.get(pid, 0) + a
    return total, us or 0, by, surgery


@router.post("/month/save")
async def month_save(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    form = await request.form()
    y, m = parse_ym(str(form.get("ym", "")))
    assert_month_open(db, date(y, m, 1), user)
    rep = ledger.month_report(db, y, m)
    doc_ids: list[int] = []
    for v in form.getlist("doc"):
        try:
            doc_ids.append(int(v))
        except ValueError:
            raise HTTPException(400, "ข้อมูลไม่ถูกต้อง")
    cfg = ledger.load_year_config(db, y + 543)

    errors: list[str] = []
    posted: dict[str, dict] = {}   # iso -> typed values + the originals the page was rendered with
    todo: list[tuple[date, int | None, int, list[tuple[int, int]], str | None]] = []
    deleted = 0
    for day in rep.days:
        iso = day.date.isoformat()
        if f"total_{iso}" not in form:
            continue
        total_txt = str(form.get(f"total_{iso}", "")).strip()
        us_txt = str(form.get(f"us_{iso}", "")).strip()
        surg_txt = {pid: str(form.get(f"surg_{pid}_{iso}", "")).strip() for pid in doc_ids}
        cur_surg = {pid: a for pid, a in day.surgery_by_doctor.items() if a > 0}
        cur = (day.keyed, day.us or 0, cur_surg)
        # originals as rendered (fall back to the current DB values for clients that do not send them)
        if f"orig_total_{iso}" in form:
            o_total = str(form.get(f"orig_total_{iso}", "")).strip()
            o_us = str(form.get(f"orig_us_{iso}", "")).strip()
            o_surg = {pid: str(form.get(f"orig_surg_{pid}_{iso}", "")).strip() for pid in doc_ids}
        else:
            o_total = baht_plain(day.keyed) if day.keyed is not None else ""
            o_us = baht_plain(day.us) if day.us else ""
            o_surg = {pid: baht_plain(cur_surg[pid]) if pid in cur_surg else "" for pid in doc_ids}
        posted[iso] = {"total": total_txt, "us": us_txt, "surg": surg_txt,
                       "o_total": o_total, "o_us": o_us, "o_surg": o_surg}
        day_errors: list[str] = []
        try:
            total, us, new_surg, surgery = _parse_state(total_txt, us_txt, surg_txt)
        except ValueError as exc:
            day_errors.append(str(exc))
        try:
            orig = _parse_state(o_total, o_us, o_surg)[:3]
        except ValueError:
            raise HTTPException(400, "ข้อมูลไม่ถูกต้อง")
        if not day_errors:
            if (total, us, new_surg) == orig:
                continue  # unchanged: keep note and multi-line entries as they are
            if cur != orig:
                day_errors.append("มีคนแก้ไขวันนี้ไปแล้ว กรุณาโหลดหน้าใหม่")
            elif total is None and day.note:
                day_errors.append("วันนี้มีหมายเหตุ ลบได้ที่หน้ารายวัน")
            else:
                day_errors += _check_day(db, day.date, total, us, surgery, cfg)
        if day_errors:
            errors += [f"{thaidate(day.date)}: {e}" for e in day_errors]
        else:
            todo.append((day.date, total, us, surgery, day.note))
            if total is None:
                deleted += 1
    if errors:
        return _month_page(request, db, user, y, m, errors, posted, 400)
    warn = 0
    for d, total, us, surgery, note in todo:
        _write_day(db, d, total, us, surgery, note, user)
        if _over_total(total, us, surgery):
            warn += 1
    db.commit()
    msg = f"บันทึกแล้ว {len(todo) - deleted} วัน" + (f" (ลบ {deleted} วัน)" if deleted else "")
    if warn:
        msg += f" (คำเตือน: {warn} วัน ผ่าตัด+Ultrasound มากกว่ายอดรวม รักษาติดลบ)"
    return back(db, request, f"/month?ym={y + 543}-{m:02d}", msg)


@router.get("/today/month")
def month_page(request: Request, user: User = Depends(auth.require_user)):
    q = request.url.query
    return RedirectResponse("/month" + (f"?{q}" if q else ""), status_code=303)


# ---------------------------------------------------------------------------- balance adjustments
def _summary_url(d: date) -> str:
    return f"/summary?ym={d.year + 543}-{d.month:02d}"


@router.post("/balance-adjust")
async def balance_adjust_create(request: Request, db: Session = Depends(get_db),
                                user: User = Depends(auth.require_editor)):
    from app.models import BalanceAdjustment
    form = await request.form()
    try:
        d = parse_date(str(form.get("date", "")))
        amt = parse_baht(str(form.get("amount", "")), allow_negative=True)
    except (HTTPException, ValueError) as exc:
        raise HTTPException(400, getattr(exc, "detail", str(exc)))
    try:
        account_id = int(str(form.get("account", "")))
    except ValueError:
        raise HTTPException(400, "ไม่พบบัญชี")
    if db.get(Account, account_id) is None:
        raise HTTPException(400, "ไม่พบบัญชี")
    note = str(form.get("note", "")).strip()
    if not note:
        raise HTTPException(400, "กรุณาระบุหมายเหตุ")
    if amt == 0:
        raise HTTPException(400, "ยอดต้องไม่ใช่ 0")
    assert_month_open(db, d, user)
    adj = BalanceAdjustment(account_id=account_id, date=d, amount_satang=amt, note=note, created_by=user.id)
    db.add(adj)
    db.flush()
    log_change(db, user, "create", "balance_adjustment", adj.id, None,
               {"account": account_id, "date": d.isoformat(), "amount_satang": amt, "note": note})
    db.commit()
    return back(db, request, _summary_url(d), "บันทึกปรับยอดแล้ว")


@router.post("/balance-adjust/{adj_id}/delete")
async def balance_adjust_delete(adj_id: int, request: Request, db: Session = Depends(get_db),
                                user: User = Depends(auth.require_editor)):
    from app.models import BalanceAdjustment
    adj = db.get(BalanceAdjustment, adj_id)
    if adj is None:
        raise HTTPException(404, "ไม่พบรายการ")
    assert_month_open(db, adj.date, user)
    d = adj.date
    log_change(db, user, "delete", "balance_adjustment", adj.id,
               {"account": adj.account_id, "date": adj.date.isoformat(), "amount_satang": adj.amount_satang,
                "note": adj.note}, None)
    db.delete(adj)
    db.commit()
    return back(db, request, _summary_url(d), "ลบปรับยอดแล้ว")
