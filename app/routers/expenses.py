"""รายการเงิน: manual account movements (account_txn) + cash count."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.formatting import parse_baht
from app.locks import assert_month_open, is_month_closed
from app.models import (Account, AccountKind, AccountTxn, BankTxn, CashCount, DividendAdvance, ExpenseCategory, Person, Role,
                        TxnClass, User)
from app.timeutil import today_bkk
from app.routers._common import back, parse_date, parse_ym, period
from app.services import ledger
from app.web import render

router = APIRouter()

CLASS_TH = {
    "maemanee": "Mae Manee", "customer_transfer": "ลูกค้าโอน", "internal": "โอนระหว่างบัญชี",
    "expense": "รายจ่าย", "payroll": "เงินเดือน/PT", "advance_dividend": "เบิกปันผล",
    "refund": "คืนเงินลูกค้า", "ignored": "ลบออก (ไม่นับ)", "unclassified": "รอจัดหมวด",
}

CLASS_CHOICES = [
    (TxnClass.expense, "รายจ่าย"),
    (TxnClass.refund, "คืนเงินลูกค้า"),
    (TxnClass.advance_dividend, "เบิกปันผลล่วงหน้า"),
    (TxnClass.internal, "โอนระหว่างบัญชี"),
    (TxnClass.payroll, "เงินเดือน (ป้ายกำกับ ไม่นับเป็นรายจ่าย)"),
    (TxnClass.unclassified, "อื่นๆ (ไม่นับในกำไร)"),
]


def _snap(t: AccountTxn) -> dict:
    return {
        "account_id": t.account_id, "date": t.date, "amount_satang": t.amount_satang, "class": t.txn_class,
        "category": t.category, "person_id": t.person_id, "counter_account_id": t.counter_account_id,
        "bank_txn_id": t.bank_txn_id, "note": t.note,
    }


def _ym(d: date) -> str:
    return f"{d.year + 543}-{d.month:02d}"


def _unmatched_c1(db: Session, first: date, last: date, keep_id: int | None = None) -> list[BankTxn]:
    used = set(db.scalars(select(AccountTxn.bank_txn_id).where(AccountTxn.bank_txn_id.is_not(None))))
    rows = db.scalars(select(BankTxn).where(
        BankTxn.code == "C1", BankTxn.amount_satang > 0, BankTxn.txn_class == TxnClass.internal,
        BankTxn.posted_at >= datetime.combine(first, time.min),
        BankTxn.posted_at < datetime.combine(last + timedelta(days=1), time.min),
    ).order_by(BankTxn.posted_at))
    return [r for r in rows if r.id not in used or r.id == keep_id]


@router.get("/expenses")
def expenses_page(request: Request, ym: str | None = None, year: int | None = None, month: int | None = None,
                  db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    y, m = parse_ym(ym, year, month)
    first, last = ledger.month_range(y, m)
    rep = ledger.month_report(db, y, m)
    rows = list(db.scalars(select(AccountTxn).where(AccountTxn.date.between(first, last))
                           .order_by(AccountTxn.date, AccountTxn.id)))
    accounts = list(db.scalars(select(Account).where(Account.active.is_(True)).order_by(Account.id)))
    src_accounts = [a for a in accounts if a.kind != AccountKind.scb]  # SCB rows come from statements only
    acc_names = {a.id: a.name for a in db.scalars(select(Account))}
    cats = [c.name for c in db.scalars(select(ExpenseCategory).order_by(ExpenseCategory.sort, ExpenseCategory.id))]
    partners = list(db.scalars(select(Person).where(Person.is_partner.is_(True), Person.active.is_(True))
                               .order_by(Person.id)))
    bank_rows = list(db.scalars(select(BankTxn).where(BankTxn.attributed_date.between(first, last),
                                                      BankTxn.amount_satang < 0)
                                .order_by(BankTxn.posted_at, BankTxn.id)))
    cash = rep.balance("cash")
    counts = list(db.scalars(select(CashCount).where(CashCount.date.between(first, last)).order_by(CashCount.date, CashCount.id)))
    sys_close = {d.day: d.closing for d in cash.days} if cash else {}
    cash_accts = [a for a in accounts if a.kind == AccountKind.cash]
    scb_accts = [a for a in accounts if a.kind == AccountKind.scb]
    deposit_locked = user.role != Role.admin and is_month_closed(db, first)
    return render(request, "daily/expenses.html", {
        "title": "รายการเงิน", "p": period(db, y, m), "rep": rep, "rows": rows, "accounts": accounts, "src_accounts": src_accounts,
        "acc_names": acc_names, "cats": cats, "partners": partners, "names": rep.names,
        "classes": CLASS_CHOICES, "c1": _unmatched_c1(db, first, last), "cash": cash, "counts": counts,
        "sys_close": sys_close, "default_date": first.isoformat(),
        "deposit_date": min(max(today_bkk(), first), last).isoformat(),
        "cash_accts": cash_accts, "scb_accts": scb_accts, "deposit_locked": deposit_locked,
        "bank_rows": bank_rows, "class_th": CLASS_TH,
        "bank_out": -sum(b.amount_satang for b in bank_rows if b.txn_class == TxnClass.expense),
        "total_in": sum(r.amount_satang for r in rows if r.amount_satang > 0),
        "total_out": -sum(r.amount_satang for r in rows if r.amount_satang < 0),
    })


def _parse(db: Session, form, keep_txn_id: int | None = None) -> dict:
    bad = lambda msg: HTTPException(400, msg)  # noqa: E731
    d = parse_date(str(form.get("date", "")))
    try:
        account_id = int(form.get("account_id", ""))
    except ValueError:
        raise bad("กรุณาเลือกบัญชี")
    acct = db.get(Account, account_id)
    if acct is None:
        raise bad("ไม่พบบัญชี")
    if acct.kind == AccountKind.scb:
        raise bad("รายการของบัญชี SCB มาจาก statement เท่านั้น")
    try:
        amount = parse_baht(str(form.get("amount", "")))
    except ValueError as exc:
        raise bad(str(exc))
    if amount <= 0:
        raise bad("จำนวนเงินต้องมากกว่า 0")
    try:
        cls = TxnClass(str(form.get("txn_class", "expense")))
    except ValueError:
        raise bad("ประเภทไม่ถูกต้อง")
    if cls not in {c for c, _ in CLASS_CHOICES}:
        raise bad("ประเภทไม่ถูกต้อง")
    direction = str(form.get("direction", "out"))
    if direction not in ("in", "out"):
        raise bad("ทิศทางไม่ถูกต้อง")
    if cls in (TxnClass.refund, TxnClass.advance_dividend) and direction != "out":
        raise bad("ประเภทนี้ต้องเป็นเงินออก")
    category = str(form.get("category", "")).strip() or None
    person_id = counter = bank_txn_id = None
    if cls == TxnClass.expense:
        if category and db.scalar(select(ExpenseCategory.id).where(ExpenseCategory.name == category)) is None:
            raise bad("ไม่พบหมวดรายจ่าย")
    else:
        category = None
    if cls == TxnClass.advance_dividend:
        try:
            person_id = int(form.get("person_id", ""))
        except ValueError:
            raise bad("กรุณาเลือกหุ้นส่วนที่เบิก")
        p = db.get(Person, person_id)
        if p is None or not p.is_partner:
            raise bad("ผู้เบิกต้องเป็นหุ้นส่วน")
    if cls == TxnClass.internal:
        try:
            counter = int(form.get("counter_account_id", ""))
        except ValueError:
            raise bad("กรุณาเลือกบัญชีปลายทาง")
        counter_acct = db.get(Account, counter)
        if counter == account_id or counter_acct is None:
            raise bad("บัญชีปลายทางไม่ถูกต้อง")
        if direction == "in" and counter_acct.kind != AccountKind.scb:
            # only a cash withdrawal from SCB may be keyed as money in (the SCB side comes from the statement)
            raise bad("ประเภทนี้ต้องเป็นเงินออก")
        bt = str(form.get("bank_txn_id", "")).strip()
        if bt and direction == "out":
            try:
                bank_txn_id = int(bt)
            except ValueError:
                raise bad("รายการ statement ไม่ถูกต้อง")
            b = db.get(BankTxn, bank_txn_id)
            if b is None or b.code != "C1":
                raise bad("รายการ statement ไม่ถูกต้อง")
            other = db.scalar(select(AccountTxn.id).where(AccountTxn.bank_txn_id == bank_txn_id))
            if other is not None and other != keep_txn_id:
                raise bad("รายการ statement นี้จับคู่แล้ว")
    return {
        "account_id": account_id, "date": d, "amount_satang": -amount if direction == "out" else amount,
        "txn_class": cls, "category": category, "person_id": person_id, "counter_account_id": counter,
        "bank_txn_id": bank_txn_id, "note": str(form.get("note", "")).strip() or None,
    }


def _create_txn(db: Session, user: User, form) -> AccountTxn:
    """Validate (via _parse), check the month lock, insert, audit and commit one account_txn."""
    v = _parse(db, form)
    assert_month_open(db, v["date"], user)
    t = AccountTxn(created_by=user.id, **v)
    try:
        with db.begin_nested():  # savepoint: a lost race must not expire the request's session/user objects
            db.add(t)
            db.flush()
    except IntegrityError:
        raise HTTPException(400, "รายการ statement นี้จับคู่แล้ว")
    ledger.sync_dividend_advance(db, t)
    log_change(db, user, "create", "account_txn", t.id, None, _snap(t))
    db.commit()
    return t


@router.post("/expenses")
async def txn_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    t = _create_txn(db, user, await request.form())
    return back(db, request, f"/expenses?ym={_ym(t.date)}", "บันทึกรายการแล้ว")


@router.post("/expenses/deposit")
async def deposit_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    """Shortcut: cash deposited into SCB = cash out / internal / counter SCB, optionally matched to a C1 row."""
    form = await request.form()

    def pick(kind: AccountKind, field: str) -> int:
        raw = str(form.get(field, "")).strip()
        if raw:
            try:
                a = db.get(Account, int(raw))
            except ValueError:
                a = None
            if a is None or a.kind != kind or not a.active:
                raise HTTPException(400, "บัญชีไม่ถูกต้อง")
            return a.id
        ids = list(db.scalars(select(Account.id).where(Account.kind == kind, Account.active.is_(True)).order_by(Account.id)))
        if len(ids) != 1:
            raise HTTPException(400, "กรุณาเลือกบัญชี")
        return ids[0]

    data = {"account_id": str(pick(AccountKind.cash, "cash_account_id")), "direction": "out", "txn_class": "internal",
            "counter_account_id": "",
            "date": str(form.get("date", "")), "amount": str(form.get("amount", "")),
            "bank_txn_id": str(form.get("bank_txn_id", "")).strip(), "note": ""}
    if data["bank_txn_id"]:
        try:
            b = db.get(BankTxn, int(data["bank_txn_id"]))
        except ValueError:
            b = None
        if b is None or b.code != "C1" or b.amount_satang <= 0 or b.txn_class != TxnClass.internal:
            raise HTTPException(400, "รายการ statement ไม่ถูกต้อง")
        scb_row = db.get(Account, b.account_id)
        if scb_row is None or scb_row.kind != AccountKind.scb:
            raise HTTPException(400, "รายการ statement ไม่ถูกต้อง")
        data["counter_account_id"] = str(scb_row.id)
        data["date"] = b.posted_at.date().isoformat()
        data["amount"] = f"{b.amount_satang // 100}.{b.amount_satang % 100:02d}"
    if not data["counter_account_id"]:
        data["counter_account_id"] = str(pick(AccountKind.scb, "scb_account_id"))
    t = _create_txn(db, user, data)
    return back(db, request, f"/expenses?ym={_ym(t.date)}", "บันทึกการฝากเงินสดแล้ว")


@router.post("/expenses/cash-count")
async def count_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    form = await request.form()
    d = parse_date(str(form.get("date", "")))
    try:
        amt = parse_baht(str(form.get("counted", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    assert_month_open(db, d, user)
    c = CashCount(date=d, counted_satang=amt, note=str(form.get("note", "")).strip() or None)
    db.add(c)
    db.flush()
    log_change(db, user, "create", "cash_count", c.id, None, {"date": d, "counted_satang": amt, "note": c.note})
    db.commit()
    return back(db, request, f"/expenses?ym={_ym(d)}", "บันทึกการนับเงินแล้ว")


@router.post("/expenses/cash-count/{count_id}/delete")
async def count_delete(count_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(auth.require_editor)):
    c = db.get(CashCount, count_id)
    if c is None:
        raise HTTPException(404, "ไม่พบรายการ")
    assert_month_open(db, c.date, user)
    log_change(db, user, "delete", "cash_count", c.id, {"date": c.date, "counted_satang": c.counted_satang}, None)
    d = c.date
    db.delete(c)
    db.commit()
    return back(db, request, f"/expenses?ym={_ym(d)}", "ลบแล้ว")


@router.post("/expenses/{txn_id}")
async def txn_update(txn_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(auth.require_editor)):
    t = db.get(AccountTxn, txn_id)
    if t is None:
        raise HTTPException(404, "ไม่พบรายการ")
    v = _parse(db, await request.form(), txn_id)
    assert_month_open(db, t.date, user)
    assert_month_open(db, v["date"], user)
    before = _snap(t)
    for k, val in v.items():
        setattr(t, k, val)
    db.flush()
    ledger.sync_dividend_advance(db, t)
    log_change(db, user, "update", "account_txn", t.id, before, _snap(t))
    db.commit()
    return back(db, request, f"/expenses?ym={_ym(t.date)}", "บันทึกแล้ว")


@router.post("/expenses/{txn_id}/delete")
async def txn_delete(txn_id: int, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(auth.require_editor)):
    t = db.get(AccountTxn, txn_id)
    if t is None:
        raise HTTPException(404, "ไม่พบรายการ")
    assert_month_open(db, t.date, user)
    log_change(db, user, "delete", "account_txn", t.id, _snap(t), None)
    d = t.date
    adv = db.scalar(select(DividendAdvance).where(DividendAdvance.account_txn_id == t.id))
    if adv is not None:
        db.delete(adv)
        db.flush()
    db.delete(t)
    db.commit()
    return back(db, request, f"/expenses?ym={_ym(d)}", "ลบแล้ว")
