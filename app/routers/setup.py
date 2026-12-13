"""Setup: people, yearly config, accounts, expense categories, app settings."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app import auth, settings_store
from app.audit import log_change
from app.db import get_db
from app.formatting import baht_plain, bp_to_pct, parse_baht, parse_percent_bp
from app.models import (
    Account,
    AccountKind,
    ExpenseCategory,
    MonthClose,
    PartnerShare,
    Person,
    Salary,
    SurgerySplit,
    UsSplit,
    User,
    YearConfig,
)
from app.web import render

router = APIRouter(prefix="/setup")

TABS = [
    ("people", "บุคลากร", "/setup/people", False),
    ("year", "ตั้งค่ารายปี", "/setup/year", False),
    ("accounts", "บัญชีเงิน", "/setup/accounts", False),
    ("categories", "หมวดรายจ่าย", "/setup/categories", False),
    ("settings", "เชื่อมต่อ (Loyverse/OneDrive)", "/setup/settings", True),
]


def _page(request: Request, tab: str, template: str, ctx: dict, status: int = 200):
    base = {"tab": tab, "tabs": TABS}
    base.update(ctx)
    return render(request, template, base, status)


def _redirect(db: Session, request: Request, url: str, message: str, kind: str = "ok"):
    auth.set_flash(db, request.state.session, message, kind)
    return RedirectResponse(url, status_code=303)


def _flag(form, name: str) -> bool:
    return form.get(name) == "on"


@router.get("")
def setup_index(user: User = Depends(auth.require_user)):
    return RedirectResponse("/setup/people", status_code=303)


# ====================================================================== people


def _person_snap(p: Person) -> dict:
    return {
        "name": p.name, "display_name": p.display_name, "is_partner": p.is_partner,
        "is_doctor": p.is_doctor, "is_staff": p.is_staff, "is_parttime": p.is_parttime, "active": p.active,
    }


@router.get("/people")
def people_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    people = db.scalars(select(Person).order_by(Person.id)).all()
    return _page(request, "people", "setup/people.html", {"people": people})


@router.post("/people")
async def people_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    name = str(form.get("name", "")).strip()
    display = str(form.get("display_name", "")).strip() or name
    if not name or len(name) > 100 or len(display) > 100:
        return _redirect(db, request, "/setup/people", "กรุณากรอกชื่อ (ไม่เกิน 100 ตัวอักษร)", "error")
    p = Person(
        name=name, display_name=display, is_partner=_flag(form, "is_partner"), is_doctor=_flag(form, "is_doctor"),
        is_staff=_flag(form, "is_staff"), is_parttime=_flag(form, "is_parttime"), active=True,
    )
    db.add(p)
    db.flush()
    log_change(db, user, "create", "person", p.id, None, _person_snap(p))
    db.commit()
    return _redirect(db, request, "/setup/people", f"เพิ่ม {display} แล้ว")


@router.post("/people/{person_id}")
async def people_update(person_id: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(auth.require_admin)):
    p = db.get(Person, person_id)
    if p is None:
        raise HTTPException(404, "ไม่พบบุคลากร")
    form = await request.form()
    name = str(form.get("name", "")).strip()
    display = str(form.get("display_name", "")).strip() or name
    if not name or len(name) > 100 or len(display) > 100:
        return _redirect(db, request, "/setup/people", "กรุณากรอกชื่อ (ไม่เกิน 100 ตัวอักษร)", "error")
    before = _person_snap(p)
    p.name, p.display_name = name, display
    p.is_partner, p.is_doctor = _flag(form, "is_partner"), _flag(form, "is_doctor")
    p.is_staff, p.is_parttime = _flag(form, "is_staff"), _flag(form, "is_parttime")
    p.active = _flag(form, "active")
    log_change(db, user, "update", "person", p.id, before, _person_snap(p))
    db.commit()
    return _redirect(db, request, "/setup/people", f"บันทึก {display} แล้ว")


# ====================================================================== yearly config


def _eligible_people(people: list[Person]) -> list[Person]:
    return [p for p in people if p.active and (p.is_partner or p.is_doctor or p.is_staff)]


def _years(db: Session) -> list[int]:
    return list(db.scalars(select(YearConfig.year_be).order_by(YearConfig.year_be)).all())


def _year_values(db: Session, year: int, people: list[Person]) -> dict[str, str]:
    """Current DB values -> form field name -> display string."""
    vals: dict[str, str] = {}
    eligible = _eligible_people(people)
    doctors = [p for p in people if p.active and p.is_doctor]
    sal = {s.person_id: s.monthly_amount_satang for s in db.scalars(select(Salary).where(Salary.year_be == year))}
    par = {s.person_id: s.percent_bp for s in db.scalars(select(PartnerShare).where(PartnerShare.year_be == year))}
    us = {s.person_id: s.percent_bp for s in db.scalars(select(UsSplit).where(UsSplit.year_be == year))}
    surg = {
        (s.operator_person_id, s.recipient_person_id): s.percent_bp
        for s in db.scalars(select(SurgerySplit).where(SurgerySplit.year_be == year))
    }
    for p in eligible:
        vals[f"salary_{p.id}"] = baht_plain(sal.get(p.id, 0))
        vals[f"us_{p.id}"] = bp_to_pct(us.get(p.id, 0))
        for op in doctors:
            vals[f"surg_{op.id}_{p.id}"] = bp_to_pct(surg.get((op.id, p.id), 0))
    for p in people:
        if p.is_partner and p.active:
            vals[f"partner_{p.id}"] = bp_to_pct(par.get(p.id, 0))
    vals["us_shop"] = bp_to_pct(us.get(None, 0))
    for op in doctors:
        vals[f"surg_{op.id}_shop"] = bp_to_pct(surg.get((op.id, None), 0))
    return vals


def _sum_pct(vals: dict[str, str], names: list[str], extra_bp: int = 0) -> str:
    total = extra_bp
    try:
        for n in names:
            total += parse_percent_bp(vals.get(n, "0"))
    except ValueError:
        return "?"
    return bp_to_pct(total)


def _person_label(by_id: dict[int, Person], pid: int | None) -> str:
    if pid is None:
        return "ร้าน"
    p = by_id.get(pid)
    if p is None:
        return f"#{pid}"
    return p.display_name if p.active else f"{p.display_name} (ไม่ใช้งาน)"


def _untouched(db: Session, year: int, people: list[Person]) -> dict:
    """Existing rows for people NOT present in the editable forms (inactive / no longer eligible).

    Saves only replace rows for people on the form; these rows are kept, shown read-only and
    counted in the 100% split validation.
    """
    eligible_ids = {p.id for p in _eligible_people(people)}
    partner_ids = {p.id for p in people if p.active and p.is_partner}
    doctor_ids = {p.id for p in people if p.active and p.is_doctor}
    sal = [(s.person_id, s.monthly_amount_satang)
           for s in db.scalars(select(Salary).where(Salary.year_be == year)) if s.person_id not in eligible_ids]
    par = [(s.person_id, s.percent_bp)
           for s in db.scalars(select(PartnerShare).where(PartnerShare.year_be == year))
           if s.person_id not in partner_ids]
    us = [(s.person_id, s.percent_bp)
          for s in db.scalars(select(UsSplit).where(UsSplit.year_be == year))
          if s.person_id is not None and s.person_id not in eligible_ids]
    surg_rec: dict[int, list[tuple[int | None, int]]] = {}   # active operator, recipient not on form
    surg_ops: dict[int, list[tuple[int | None, int]]] = {}   # operator not on form at all
    for s in db.scalars(select(SurgerySplit).where(SurgerySplit.year_be == year)):
        if s.operator_person_id not in doctor_ids:
            surg_ops.setdefault(s.operator_person_id, []).append((s.recipient_person_id, s.percent_bp))
        elif s.recipient_person_id is not None and s.recipient_person_id not in eligible_ids:
            surg_rec.setdefault(s.operator_person_id, []).append((s.recipient_person_id, s.percent_bp))
    return {"sal": sal, "par": par, "us": us, "surg_rec": surg_rec, "surg_ops": surg_ops}


def _bp_total(rows) -> int:
    return sum(bp for _pid, bp in rows)


def _display_untouched(u: dict, people: list[Person]) -> dict:
    by_id = {p.id: p for p in people}
    return {
        "sal": [(_person_label(by_id, pid), baht_plain(v)) for pid, v in u["sal"]],
        "par": [(_person_label(by_id, pid), bp_to_pct(v)) for pid, v in u["par"]],
        "us": [(_person_label(by_id, pid), bp_to_pct(v)) for pid, v in u["us"]],
        "surg_rec": {op: [(_person_label(by_id, pid), bp_to_pct(v)) for pid, v in rows]
                     for op, rows in u["surg_rec"].items()},
        "surg_ops": [(_person_label(by_id, op), [(_person_label(by_id, pid), bp_to_pct(v)) for pid, v in rows])
                     for op, rows in u["surg_ops"].items()],
    }


def _closed_months(db: Session, year_be: int) -> list[int]:
    greg = year_be - 543
    return list(db.scalars(select(MonthClose.month).where(MonthClose.year == greg).order_by(MonthClose.month)))


async def _year_page(request: Request, db: Session, year: int | None, overrides: dict[str, str] | None = None,
                     errors: list[str] | None = None, status: int = 200):
    years = _years(db)
    people = list(db.scalars(select(Person).order_by(Person.id)).all())
    ctx: dict = {"years": years, "year": year, "errors": errors or [],
                 "next_year": (max(years) + 1) if years else 2569}
    if year is not None:
        eligible = _eligible_people(people)
        doctors = [p for p in people if p.active and p.is_doctor]
        partners = [p for p in people if p.active and p.is_partner]
        vals = _year_values(db, year, people)
        vals.update(overrides or {})
        u = _untouched(db, year, people)
        sums = {
            "partner": _sum_pct(vals, [f"partner_{p.id}" for p in partners], _bp_total(u["par"])),
            "us": _sum_pct(vals, ["us_shop"] + [f"us_{p.id}" for p in eligible], _bp_total(u["us"])),
        }
        for op in doctors:
            sums[f"surg_{op.id}"] = _sum_pct(vals, [f"surg_{op.id}_shop"] + [f"surg_{op.id}_{p.id}" for p in eligible],
                                             _bp_total(u["surg_rec"].get(op.id, [])))
        closed = _closed_months(db, year)
        ctx.update(eligible=eligible, doctors=doctors, partners=partners, vals=vals, sums=sums,
                   hidden=_display_untouched(u, people), closed_months=closed)
    return _page(request, "year", "setup/year.html", ctx, status)


def _require_year(db: Session, year: int) -> None:
    if db.scalar(select(YearConfig.id).where(YearConfig.year_be == year)) is None:
        raise HTTPException(404, "ไม่พบปีที่เลือก")


@router.get("/year")
async def year_page(request: Request, year: int | None = None, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_user)):
    years = _years(db)
    if year is None and years:
        year = years[-1]
    if year is not None and year not in years:
        year = None
    return await _year_page(request, db, year)


def _group_bp(form, names: list[str], errors: list[str], label: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for n in names:
        try:
            out[n] = parse_percent_bp(str(form.get(n, "")))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
    return out


def _form_strings(form) -> dict[str, str]:
    return {k: str(v) for k, v in form.items() if k != "csrf_token"}


async def _year_form(request: Request, db: Session, year: int):
    """Common start of a year-config save. Returns (form, people, blocked_response_or_None)."""
    _require_year(db, year)
    form = await request.form()
    people = list(db.scalars(select(Person).order_by(Person.id)).all())
    closed = _closed_months(db, year)
    if closed and str(form.get("confirm_closed", "")) != "1":
        months = ", ".join(str(m) for m in closed)
        msg = (f"ปี {year} มีเดือนที่ปิดงวดแล้ว (เดือน {months}) — การแก้ไขจะกระทบตัวเลขที่ปิดไว้ "
               "ติ๊ก \"ยืนยันแก้ไขทั้งที่ปิดงวดแล้ว\" แล้วบันทึกอีกครั้ง")
        return form, people, await _year_page(request, db, year, _form_strings(form), [msg], 409)
    return form, people, None


def _log_closed_edit(db: Session, user: User, year: int) -> None:
    closed = _closed_months(db, year)
    if closed:
        log_change(db, user, "edit_closed_year", "year_config", year, None, {"closed_months": closed})


@router.post("/year/{year}/salaries")
async def save_salaries(year: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(auth.require_admin)):
    form, people, blocked = await _year_form(request, db, year)
    if blocked is not None:
        return blocked
    errors: list[str] = []
    amounts: dict[int, int] = {}
    for p in _eligible_people(people):
        try:
            amounts[p.id] = parse_baht(str(form.get(f"salary_{p.id}", "")))
        except ValueError as exc:
            errors.append(f"เงินเดือน {p.display_name}: {exc}")
    if errors:
        return await _year_page(request, db, year, _form_strings(form), errors, 400)
    before = {s.person_id: s.monthly_amount_satang for s in db.scalars(select(Salary).where(Salary.year_be == year))}
    # only people on the form are replaced; rows of inactive people stay untouched
    db.execute(delete(Salary).where(Salary.year_be == year, Salary.person_id.in_(list(amounts))))
    for pid, amt in amounts.items():
        if amt:
            db.add(Salary(year_be=year, person_id=pid, monthly_amount_satang=amt))
    _log_closed_edit(db, user, year)
    log_change(db, user, "update", "salary", year, before, {k: v for k, v in amounts.items() if v})
    db.commit()
    return _redirect(db, request, f"/setup/year?year={year}", "บันทึกเงินเดือนแล้ว")


@router.post("/year/{year}/partners")
async def save_partners(year: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(auth.require_admin)):
    form, people, blocked = await _year_form(request, db, year)
    if blocked is not None:
        return blocked
    partners = [p for p in people if p.active and p.is_partner]
    errors: list[str] = []
    bps = _group_bp(form, [f"partner_{p.id}" for p in partners], errors, "สัดส่วนหุ้นส่วน")
    kept = _bp_total(_untouched(db, year, people)["par"])
    total = sum(bps.values()) + kept
    if not errors and total != 10000:
        errors.append(f"สัดส่วนหุ้นส่วนรวม {bp_to_pct(total)}% ต้องเท่ากับ 100%")
    if errors:
        return await _year_page(request, db, year, _form_strings(form), errors, 400)
    before = {s.person_id: s.percent_bp for s in db.scalars(select(PartnerShare).where(PartnerShare.year_be == year))}
    db.execute(delete(PartnerShare).where(PartnerShare.year_be == year,
                                          PartnerShare.person_id.in_([p.id for p in partners])))
    after = {}
    for p in partners:
        bp = bps[f"partner_{p.id}"]
        if bp:
            db.add(PartnerShare(year_be=year, person_id=p.id, percent_bp=bp))
            after[p.id] = bp
    _log_closed_edit(db, user, year)
    log_change(db, user, "update", "partner_share", year, before, after)
    db.commit()
    return _redirect(db, request, f"/setup/year?year={year}", "บันทึกสัดส่วนหุ้นส่วนแล้ว")


@router.post("/year/{year}/surgery")
async def save_surgery(year: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(auth.require_admin)):
    form, people, blocked = await _year_form(request, db, year)
    if blocked is not None:
        return blocked
    eligible = _eligible_people(people)
    doctors = [p for p in people if p.active and p.is_doctor]
    kept = _untouched(db, year, people)["surg_rec"]
    errors: list[str] = []
    new_rows: list[tuple[int, int | None, int]] = []
    for op in doctors:
        names = {"shop": f"surg_{op.id}_shop", **{p.id: f"surg_{op.id}_{p.id}" for p in eligible}}
        bps = _group_bp(form, list(names.values()), errors, f"ส่วนแบ่งผ่าตัด ({op.display_name} ผ่า)")
        total = sum(bps.values()) + _bp_total(kept.get(op.id, []))
        if bps and total != 10000 and len(bps) == len(names):
            errors.append(f"ส่วนแบ่งผ่าตัด ({op.display_name} ผ่า) รวม {bp_to_pct(total)}% ต้องเท่ากับ 100%")
        for key, field in names.items():
            if bps.get(field):
                new_rows.append((op.id, None if key == "shop" else key, bps[field]))
    if errors:
        return await _year_page(request, db, year, _form_strings(form), errors, 400)
    before = [(s.operator_person_id, s.recipient_person_id, s.percent_bp)
              for s in db.scalars(select(SurgerySplit).where(SurgerySplit.year_be == year))]
    # replace only (operator on form) x (recipient on form or shop); everything else is kept
    recipient_ids = [p.id for p in eligible]
    for op in doctors:
        db.execute(delete(SurgerySplit).where(
            SurgerySplit.year_be == year, SurgerySplit.operator_person_id == op.id,
            or_(SurgerySplit.recipient_person_id.is_(None), SurgerySplit.recipient_person_id.in_(recipient_ids))))
    for op_id, rec_id, bp in new_rows:
        db.add(SurgerySplit(year_be=year, operator_person_id=op_id, recipient_person_id=rec_id, percent_bp=bp))
    _log_closed_edit(db, user, year)
    log_change(db, user, "update", "surgery_split", year, before, new_rows)
    db.commit()
    return _redirect(db, request, f"/setup/year?year={year}", "บันทึกส่วนแบ่งผ่าตัดแล้ว")


@router.post("/year/{year}/us")
async def save_us(year: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(auth.require_admin)):
    form, people, blocked = await _year_form(request, db, year)
    if blocked is not None:
        return blocked
    eligible = _eligible_people(people)
    names = {"shop": "us_shop", **{p.id: f"us_{p.id}" for p in eligible}}
    errors: list[str] = []
    bps = _group_bp(form, list(names.values()), errors, "ส่วนแบ่ง Ultrasound")
    total = sum(bps.values()) + _bp_total(_untouched(db, year, people)["us"])
    if not errors and total != 10000:
        errors.append(f"ส่วนแบ่ง Ultrasound รวม {bp_to_pct(total)}% ต้องเท่ากับ 100%")
    if errors:
        return await _year_page(request, db, year, _form_strings(form), errors, 400)
    before = {s.person_id: s.percent_bp for s in db.scalars(select(UsSplit).where(UsSplit.year_be == year))}
    db.execute(delete(UsSplit).where(UsSplit.year_be == year,
                                     or_(UsSplit.person_id.is_(None), UsSplit.person_id.in_([p.id for p in eligible]))))
    after = {}
    for key, field in names.items():
        if bps[field]:
            pid = None if key == "shop" else key
            db.add(UsSplit(year_be=year, person_id=pid, percent_bp=bps[field]))
            after[pid] = bps[field]
    _log_closed_edit(db, user, year)
    log_change(db, user, "update", "us_split", year, before, after)
    db.commit()
    return _redirect(db, request, f"/setup/year?year={year}", "บันทึกส่วนแบ่ง Ultrasound แล้ว")


@router.post("/year/new")
async def new_year(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    try:
        target = int(str(form.get("year_be", "")).strip())
    except ValueError:
        target = 0
    if not 2500 <= target <= 2700:
        return _redirect(db, request, "/setup/year", "ปี พ.ศ. ไม่ถูกต้อง", "error")
    years = _years(db)
    if target in years:
        return _redirect(db, request, f"/setup/year?year={target}", "มีปีนี้อยู่แล้ว", "error")
    earlier = [y for y in years if y < target]
    source = max(earlier) if earlier else None
    db.add(YearConfig(year_be=target))
    db.flush()
    if source is not None:
        for s in db.scalars(select(Salary).where(Salary.year_be == source)).all():
            db.add(Salary(year_be=target, person_id=s.person_id, monthly_amount_satang=s.monthly_amount_satang))
        for s in db.scalars(select(PartnerShare).where(PartnerShare.year_be == source)).all():
            db.add(PartnerShare(year_be=target, person_id=s.person_id, percent_bp=s.percent_bp))
        for s in db.scalars(select(SurgerySplit).where(SurgerySplit.year_be == source)).all():
            db.add(SurgerySplit(year_be=target, operator_person_id=s.operator_person_id,
                                recipient_person_id=s.recipient_person_id, percent_bp=s.percent_bp))
        for s in db.scalars(select(UsSplit).where(UsSplit.year_be == source)).all():
            db.add(UsSplit(year_be=target, person_id=s.person_id, percent_bp=s.percent_bp))
    log_change(db, user, "create", "year_config", target, None, {"year_be": target, "copied_from": source})
    db.commit()
    msg = f"สร้างปี {target} จากปี {source}" if source else f"สร้างปี {target} (ว่าง)"
    return _redirect(db, request, f"/setup/year?year={target}", msg)


# ====================================================================== accounts


def _acct_snap(a: Account) -> dict:
    return {
        "name": a.name, "kind": a.kind.value, "opening_balance_satang": a.opening_balance_satang,
        "opening_date": a.opening_date, "owner": a.owner_name_for_internal_transfers, "active": a.active,
    }


def _apply_account_form(a: Account, form) -> str | None:
    name = str(form.get("name", "")).strip()
    if not name or len(name) > 100:
        return "กรุณากรอกชื่อบัญชี (ไม่เกิน 100 ตัวอักษร)"
    kind = str(form.get("kind", ""))
    if kind not in {k.value for k in AccountKind}:
        return "ประเภทบัญชีไม่ถูกต้อง"
    try:
        opening = parse_baht(str(form.get("opening_balance", "")), allow_negative=True)
    except ValueError as exc:
        return f"ยอดยกมา: {exc}"
    raw_date = str(form.get("opening_date", "")).strip()
    try:
        opening_date = date.fromisoformat(raw_date) if raw_date else None
    except ValueError:
        return "วันที่ยกมาไม่ถูกต้อง"
    owner = str(form.get("owner_name", "")).strip()[:200] or None
    a.name, a.kind, a.opening_balance_satang = name, AccountKind(kind), opening
    a.opening_date, a.owner_name_for_internal_transfers = opening_date, owner
    return None


@router.get("/accounts")
def accounts_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    accounts = db.scalars(select(Account).order_by(Account.id)).all()
    return _page(request, "accounts", "setup/accounts.html", {"accounts": accounts, "kinds": list(AccountKind)})


@router.post("/accounts")
async def accounts_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    a = Account(name="", kind=AccountKind.bank, active=True)
    error = _apply_account_form(a, form)
    if error:
        return _redirect(db, request, "/setup/accounts", error, "error")
    db.add(a)
    db.flush()
    log_change(db, user, "create", "account", a.id, None, _acct_snap(a))
    db.commit()
    return _redirect(db, request, "/setup/accounts", f"เพิ่มบัญชี {a.name} แล้ว")


@router.post("/accounts/{account_id}")
async def accounts_update(account_id: int, request: Request, db: Session = Depends(get_db),
                          user: User = Depends(auth.require_admin)):
    a = db.get(Account, account_id)
    if a is None:
        raise HTTPException(404, "ไม่พบบัญชี")
    form = await request.form()
    before = _acct_snap(a)
    error = _apply_account_form(a, form)
    if error:
        db.rollback()
        return _redirect(db, request, "/setup/accounts", error, "error")
    a.active = _flag(form, "active")
    log_change(db, user, "update", "account", a.id, before, _acct_snap(a))
    db.commit()
    return _redirect(db, request, "/setup/accounts", f"บันทึกบัญชี {a.name} แล้ว")


# ====================================================================== expense categories


@router.get("/categories")
def categories_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    cats = db.scalars(select(ExpenseCategory).order_by(ExpenseCategory.sort, ExpenseCategory.id)).all()
    return _page(request, "categories", "setup/categories.html", {"categories": cats})


def _sort_value(raw: str, default: int) -> int:
    try:
        return int(raw)
    except ValueError:
        return default


@router.post("/categories")
async def categories_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name or len(name) > 100:
        return _redirect(db, request, "/setup/categories", "กรุณากรอกชื่อหมวด (ไม่เกิน 100 ตัวอักษร)", "error")
    if db.scalar(select(ExpenseCategory.id).where(ExpenseCategory.name == name)):
        return _redirect(db, request, "/setup/categories", "มีหมวดนี้อยู่แล้ว", "error")
    last = db.scalars(select(ExpenseCategory.sort).order_by(ExpenseCategory.sort.desc()).limit(1)).first() or 0
    c = ExpenseCategory(name=name, sort=_sort_value(str(form.get("sort", "")), last + 1))
    db.add(c)
    db.flush()
    log_change(db, user, "create", "expense_category", c.id, None, {"name": c.name, "sort": c.sort})
    db.commit()
    return _redirect(db, request, "/setup/categories", f"เพิ่มหมวด {name} แล้ว")


@router.post("/categories/{cat_id}")
async def categories_update(cat_id: int, request: Request, db: Session = Depends(get_db),
                            user: User = Depends(auth.require_admin)):
    c = db.get(ExpenseCategory, cat_id)
    if c is None:
        raise HTTPException(404, "ไม่พบหมวด")
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name or len(name) > 100:
        return _redirect(db, request, "/setup/categories", "กรุณากรอกชื่อหมวด", "error")
    dup = db.scalar(select(ExpenseCategory.id).where(ExpenseCategory.name == name, ExpenseCategory.id != c.id))
    if dup:
        return _redirect(db, request, "/setup/categories", "มีหมวดนี้อยู่แล้ว", "error")
    before = {"name": c.name, "sort": c.sort}
    c.name, c.sort = name, _sort_value(str(form.get("sort", "")), c.sort)
    log_change(db, user, "update", "expense_category", c.id, before, {"name": c.name, "sort": c.sort})
    db.commit()
    return _redirect(db, request, "/setup/categories", "บันทึกแล้ว")


@router.post("/categories/{cat_id}/delete")
def categories_delete(cat_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(auth.require_admin)):
    c = db.get(ExpenseCategory, cat_id)
    if c is None:
        raise HTTPException(404, "ไม่พบหมวด")
    log_change(db, user, "delete", "expense_category", c.id, {"name": c.name, "sort": c.sort}, None)
    db.delete(c)
    db.commit()
    return _redirect(db, request, "/setup/categories", "ลบหมวดแล้ว (รายการเดิมยังคงชื่อหมวดไว้)")


# ====================================================================== app settings (admin only)


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    rows = []
    for key, label, is_secret, help_text in settings_store.SETTING_DEFS:
        if is_secret:
            value, configured = "", settings_store.is_set(db, key)
        else:
            value = settings_store.get_setting(db, key, secret) or ""
            configured = bool(value)
        rows.append({"key": key, "label": label, "secret": is_secret, "help": help_text,
                     "value": value, "configured": configured})
    return _page(request, "settings", "setup/settings.html", {"rows": rows})


@router.post("/settings")
async def settings_save(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    secret = request.app.state.settings.secret_key
    changed: dict[str, str] = {}
    for key, _label, is_secret, _help in settings_store.SETTING_DEFS:
        value = str(form.get(key, "")).strip()
        clear = form.get(f"clear_{key}") == "on"
        if clear:
            settings_store.set_setting(db, key, None, secret)
            changed[key] = "(ล้างค่า)"
        elif is_secret:
            if value:
                settings_store.set_setting(db, key, value, secret)
                changed[key] = "(ตั้งค่าใหม่)"
        elif value != (settings_store.get_setting(db, key, secret) or ""):
            settings_store.set_setting(db, key, value, secret)
            changed[key] = value
    log_change(db, user, "update", "app_setting", None, None, changed)  # secret values never logged
    db.commit()
    return _redirect(db, request, "/setup/settings", "บันทึกการตั้งค่าแล้ว")
