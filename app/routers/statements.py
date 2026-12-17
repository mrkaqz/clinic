"""SCB statement import, bank transaction review/edit, classification rules."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.formatting import THAI_MONTHS_FULL, to_be
from app.models import (
    Account,
    AccountKind,
    BankTxn,
    ClassifyRule,
    ExpenseCategory,
    Person,
    Role,
    RuleDirection,
    RuleField,
    StatementImport,
    TxnClass,
    User,
    UserSession,
)
from app.services import statement_import as svc
from app.services.scb_parser import StatementError, StatementPasswordError
from app.web import limit_body, render

router = APIRouter(prefix="/statements")

MAX_UPLOAD = 10 * 1024 * 1024

CLASS_LABELS = {
    "maemanee": "Mae Manee",
    "customer_transfer": "ลูกค้าโอน",
    "internal": "โอนภายใน",
    "expense": "รายจ่าย",
    "payroll": "เงินเดือน/PT",
    "advance_dividend": "เบิกปันผล",
    "refund": "คืนเงินลูกค้า",
    "ignored": "ลบออก (ไม่นับ)",
    "unclassified": "รอจัดหมวด",
}
CLASS_ORDER = list(CLASS_LABELS)
DIRECTION_LABELS = {"debit": "รายจ่าย (ออก)", "credit": "รายรับ (เข้า)", "any": "ทั้งหมด"}
FIELD_LABELS = {"note": "NOTE", "desc": "DESC", "any": "ทั้ง NOTE+DESC"}


def needs_review_filter():
    """Unclassified rows, plus advance_dividend rows still lacking a person (no DividendAdvance can exist)."""
    return or_(
        BankTxn.txn_class == TxnClass.unclassified,
        and_(BankTxn.txn_class == TxnClass.advance_dividend, BankTxn.person_id.is_(None)),
    )


def _flash_redirect(db: Session, request: Request, url: str, message: str, kind: str = "ok"):
    auth.set_flash(db, request.state.session, message, kind)
    return RedirectResponse(url, status_code=303)


def _scb_accounts(db: Session) -> list[Account]:
    return list(db.scalars(select(Account).where(Account.kind == AccountKind.scb).order_by(Account.id)))


def _lookups(db: Session) -> dict:
    people = list(db.scalars(select(Person).where(Person.active.is_(True)).order_by(Person.id)))
    return {
        "people": people,
        "people_by_id": {p.id: p for p in people},
        "categories": [c.name for c in db.scalars(select(ExpenseCategory).order_by(ExpenseCategory.sort, ExpenseCategory.id))],
        "class_labels": CLASS_LABELS,
        "class_order": CLASS_ORDER,
    }


def _review_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(BankTxn).where(needs_review_filter())) or 0


def _opt_int(v) -> int | None:
    s = str(v or "").strip()
    return int(s) if s else None


def _opt_date(v) -> date | None:
    s = str(v or "").strip()
    if not s:
        return None
    d = date.fromisoformat(s)
    if not (1900 <= d.year <= 2200):
        raise ValueError("date out of range")
    return d


# ====================================================================== index / upload


def _index(request: Request, db: Session, status: int = 200, error: str | None = None):
    imports = db.execute(
        select(StatementImport, Account.name, User.username)
        .join(Account, Account.id == StatementImport.account_id)
        .outerjoin(User, User.id == StatementImport.uploaded_by)
        .order_by(StatementImport.id.desc())
        .limit(100)
    ).all()
    ctx = {
        "imports": imports,
        "accounts": _scb_accounts(db),
        "review_count": _review_count(db),
        "error": error,
        "max_mb": MAX_UPLOAD // (1024 * 1024),
    }
    return render(request, "statements/index.html", ctx, status)


@router.get("")
def index(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    return _index(request, db)


@router.post("/upload", dependencies=[Depends(limit_body(MAX_UPLOAD + 64 * 1024))])
async def upload(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_editor)):
    # limit_body runs first (Content-Length checked before the body is parsed); the envelope allowance
    # is 64 KB on top of the 10 MB file limit enforced below.
    htmx = bool(request.headers.get("hx-request"))

    def fail(status: int, msg: str):  # htmx does not swap 4xx bodies, so answer 200 to HX requests
        return _index(request, db, 200 if htmx else status, msg)

    form = await request.form()
    password = str(form.get("password") or "") or None
    upload_file = form.get("file")
    try:
        account_id = int(str(form.get("account_id") or ""))
    except ValueError:
        return fail(400, "กรุณาเลือกบัญชี SCB")
    if upload_file is None or not hasattr(upload_file, "read"):
        return fail(400, "กรุณาเลือกไฟล์ PDF")
    data = await upload_file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return fail(400, f"ไฟล์ใหญ่เกิน {MAX_UPLOAD // (1024 * 1024)} MB")
    if not data.startswith(b"%PDF-"):
        return fail(400, "ไฟล์ต้องเป็น PDF เท่านั้น")

    try:
        result = svc.import_statement(db, account_id, upload_file.filename or "statement.pdf", data, password, user)
        db.commit()
    except StatementPasswordError as exc:
        db.rollback()
        return fail(400, str(exc))
    except StatementError as exc:
        db.rollback()
        return fail(400, f"นำเข้าไม่สำเร็จ: {exc}")
    except HTTPException as exc:  # closed month
        db.rollback()
        return fail(403, f"นำเข้าไม่สำเร็จ: {exc.detail}")
    finally:
        password = None

    msg = f"นำเข้าแล้ว: เพิ่ม {result.rows_added} รายการ, ข้าม (ซ้ำ) {result.rows_skipped} รายการ"
    if result.warnings:
        msg += " | คำเตือน: " + " ".join(result.warnings)
    return _flash_redirect(db, request, "/statements", msg, "error" if result.warnings else "ok")


@router.get("/{import_id:int}/download")
def download(import_id: int, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    imp = db.get(StatementImport, import_id)
    if imp is None or not imp.stored_path or not Path(imp.stored_path).is_file():
        raise HTTPException(404, "ไม่พบไฟล์ที่เก็บไว้")
    return FileResponse(imp.stored_path, media_type="application/pdf", filename=Path(imp.stored_path).name)


# ====================================================================== transactions


def _ym_parse(ym: str | None) -> tuple[int, int] | None:
    try:
        y, m = (ym or "").split("-")
        y, m = int(y), int(m)
        if 1 <= m <= 12 and 1900 < y < 2200:
            return y, m
    except ValueError:
        pass
    return None


def _month_options(db: Session, account_id: int) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    for (d,) in db.execute(select(BankTxn.posted_at).where(BankTxn.account_id == account_id).order_by(BankTxn.posted_at.desc())):
        key = f"{d.year:04d}-{d.month:02d}"
        seen.setdefault(key, f"{THAI_MONTHS_FULL[d.month - 1]} {to_be(d.year)}")
    return list(seen.items())


@router.get("/txns")
def txns(request: Request, account: int | None = None, ym: str | None = None,
         cls: str | None = None, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    # `class` is a Python keyword; accept it from the query string manually
    cls = request.query_params.get("class") or cls or None
    accounts = _scb_accounts(db)
    if account is None and accounts:
        account = accounts[0].id
    months = _month_options(db, account) if account else []
    parsed = _ym_parse(ym) or (_ym_parse(months[0][0]) if months else None)
    rows: list[BankTxn] = []
    if account and parsed:
        y, m = parsed
        start = date(y, m, 1)
        end = date(y + (m == 12), (m % 12) + 1, 1)
        q = select(BankTxn).where(
            BankTxn.account_id == account, BankTxn.posted_at >= start, BankTxn.posted_at < end
        )
        if cls in CLASS_LABELS:
            q = q.where(BankTxn.txn_class == TxnClass(cls))
        rows = list(db.scalars(q.order_by(BankTxn.posted_at, BankTxn.id)))
    ctx = {
        "accounts": accounts, "account_id": account, "months": months,
        "ym": f"{parsed[0]:04d}-{parsed[1]:02d}" if parsed else "",
        "cls": cls if cls in CLASS_LABELS else "", "rows": rows,
        "review_count": _review_count(db), "mode": "txns", **_lookups(db),
    }
    return render(request, "statements/txns.html", ctx)


@router.get("/pdfview")
def pdfview(request: Request, account: int | None = None, ym: str | None = None,
            db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    """Read-only view laid out like the SCB statement PDF, for eyeballing against the original."""
    accounts = _scb_accounts(db)
    if account is None and accounts:
        account = accounts[0].id
    months = _month_options(db, account) if account else []
    parsed = _ym_parse(ym) or (_ym_parse(months[0][0]) if months else None)
    rows: list[BankTxn] = []
    if account and parsed:
        y, m = parsed
        start = date(y, m, 1)
        end = date(y + (m == 12), (m % 12) + 1, 1)
        rows = list(db.scalars(
            select(BankTxn).where(BankTxn.account_id == account, BankTxn.posted_at >= start, BankTxn.posted_at < end)
            .order_by(BankTxn.posted_at, BankTxn.id)
        ))
    opening = rows[0].balance_satang - rows[0].amount_satang if rows else None
    closing = rows[-1].balance_satang if rows else None
    total_debit = -sum(t.amount_satang for t in rows if t.amount_satang < 0)
    total_credit = sum(t.amount_satang for t in rows if t.amount_satang > 0)
    ctx = {
        "accounts": accounts, "account_id": account, "months": months,
        "ym": f"{parsed[0]:04d}-{parsed[1]:02d}" if parsed else "",
        "rows": rows, "opening": opening, "closing": closing,
        "total_debit": total_debit, "total_credit": total_credit,
        "count_debit": sum(1 for t in rows if t.amount_satang < 0),
        "count_credit": sum(1 for t in rows if t.amount_satang > 0),
        "balance_ok": opening is None or opening + total_credit - total_debit == closing,
        "review_count": _review_count(db), "mode": "pdfview", **_lookups(db),
    }
    return render(request, "statements/pdfview.html", ctx)


@router.get("/review")
def review(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    rows = list(db.scalars(select(BankTxn).where(needs_review_filter()).order_by(BankTxn.posted_at, BankTxn.id).limit(500)))
    return render(request, "statements/review.html", {"rows": rows, "mode": "review", **_lookups(db)})


def _row_response(request: Request, txn: BankTxn, db: Session, mode: str, edit: bool, error: str | None = None,
                  status: int = 200):
    ctx = {"t": txn, "mode": mode, "error": error, **_lookups(db)}
    return render(request, "statements/_edit_row.html" if edit else "statements/_row.html", ctx, status)


@router.get("/txn/{txn_id}")
def txn_row(txn_id: int, request: Request, mode: str = "txns", db: Session = Depends(get_db),
            user: User = Depends(auth.require_user)):
    txn = db.get(BankTxn, txn_id)
    if txn is None:
        raise HTTPException(404, "ไม่พบรายการ")
    return _row_response(request, txn, db, mode, edit=False)


@router.get("/txn/{txn_id}/edit")
def txn_edit(txn_id: int, request: Request, mode: str = "txns", db: Session = Depends(get_db),
             user: User = Depends(auth.require_editor)):
    txn = db.get(BankTxn, txn_id)
    if txn is None:
        raise HTTPException(404, "ไม่พบรายการ")
    return _row_response(request, txn, db, mode, edit=True)


@router.post("/txn/{txn_id}")
async def txn_save(txn_id: int, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(auth.require_editor)):
    txn = db.get(BankTxn, txn_id)
    if txn is None:
        raise HTTPException(404, "ไม่พบรายการ")
    form = await request.form()
    mode = str(form.get("mode") or "txns")
    try:
        applied = svc.reclassify(
            db, txn_id, str(form.get("txn_class") or ""), str(form.get("category") or ""),
            _opt_int(form.get("person_id")), _opt_date(form.get("attributed_date")), user,
            save_rule=form.get("save_rule") == "on" and user.role == Role.admin,
        )
        db.commit()
    except HTTPException as exc:
        db.rollback()
        return _row_response(request, db.get(BankTxn, txn_id), db, mode, True, str(exc.detail), 403)
    except ValueError:
        db.rollback()
        return _row_response(request, db.get(BankTxn, txn_id), db, mode, True, "ข้อมูลไม่ถูกต้อง", 400)
    txn = db.get(BankTxn, txn_id)
    headers = {"HX-Refresh": "true"} if applied else {}
    if mode == "review":
        still = txn.txn_class == TxnClass.unclassified or (
            txn.txn_class == TxnClass.advance_dividend and txn.person_id is None)
        if not still:
            return HTMLResponse("", headers=headers)
    resp = _row_response(request, txn, db, mode, edit=False)
    resp.headers.update(headers)
    return resp


@router.post("/txn/{txn_id}/remove")
def txn_remove(txn_id: int, request: Request, mode: str = "review", db: Session = Depends(get_db),
               user: User = Depends(auth.require_editor)):
    """'Delete' an unwanted statement row: mark it ignored. The row is kept so the SCB balance still matches
    the bank and a re-import of the same statement does not bring it back; it counts nowhere else."""
    txn = db.get(BankTxn, txn_id)
    if txn is None:
        raise HTTPException(404, "ไม่พบรายการ")
    try:
        svc.reclassify(db, txn_id, TxnClass.ignored, None, None, None, user)
        db.commit()
    except HTTPException as exc:
        db.rollback()
        return _row_response(request, db.get(BankTxn, txn_id), db, mode, True, str(exc.detail), 403)
    if mode == "review":
        return HTMLResponse("")
    return _row_response(request, db.get(BankTxn, txn_id), db, mode, edit=False)


# ====================================================================== rules


def _rule_form(form) -> dict:
    match_text = str(form.get("match_text") or "").strip()
    if not match_text or len(match_text) > 200:
        raise ValueError("กรุณากรอกข้อความที่ใช้จับคู่ (ไม่เกิน 200 ตัวอักษร)")
    category = str(form.get("category") or "").strip() or None
    if category and len(category) > 100:
        raise ValueError("ชื่อหมวดยาวเกินไป")
    try:
        priority = int(str(form.get("priority") or "100").strip() or "100")
        return {
            "match_text": match_text, "category": category, "priority": priority,
            "field": RuleField(str(form.get("field") or "note")),
            "direction": RuleDirection(str(form.get("direction") or "debit")),
            "txn_class": TxnClass(str(form.get("txn_class") or "")),
            "person_id": _opt_int(form.get("person_id")),
            "active": form.get("active") == "on",
        }
    except ValueError:
        raise ValueError("ข้อมูลกฎไม่ถูกต้อง") from None


def _rule_snap(r: ClassifyRule) -> dict:
    return {"priority": r.priority, "match_text": r.match_text, "field": r.field, "direction": r.direction,
            "txn_class": r.txn_class, "category": r.category, "person_id": r.person_id, "active": r.active}


@router.get("/rules")
def rules_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    if user.role.value == "admin" and svc.ensure_default_rules(db):
        db.commit()
    rules = list(db.scalars(select(ClassifyRule).order_by(ClassifyRule.priority, ClassifyRule.id)))
    ctx = {"rules": rules, "mode": "rules", "direction_labels": DIRECTION_LABELS, "field_labels": FIELD_LABELS,
           "review_count": _review_count(db), **_lookups(db)}
    return render(request, "statements/rules.html", ctx)


@router.post("/rules")
async def rule_create(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    try:
        vals = _rule_form(form)
    except ValueError as exc:
        return _flash_redirect(db, request, "/statements/rules", str(exc), "error")
    vals["active"] = True
    r = ClassifyRule(**vals)
    db.add(r)
    db.flush()
    log_change(db, user, "create", "classify_rule", r.id, None, _rule_snap(r))
    db.commit()
    return _flash_redirect(db, request, "/statements/rules", "เพิ่มกฎแล้ว")


@router.post("/rules/reapply")
def rules_reapply(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    n = svc.reapply_rules(db, user)
    db.commit()
    return _flash_redirect(db, request, "/statements/rules", f"ใช้กฎกับรายการเดิมแล้ว เปลี่ยน {n} รายการ")


@router.post("/rules/{rule_id:int}")
async def rule_update(rule_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(auth.require_admin)):
    r = db.get(ClassifyRule, rule_id)
    if r is None:
        raise HTTPException(404, "ไม่พบกฎ")
    form = await request.form()
    try:
        vals = _rule_form(form)
    except ValueError as exc:
        return _flash_redirect(db, request, "/statements/rules", str(exc), "error")
    before = _rule_snap(r)
    for k, v in vals.items():
        setattr(r, k, v)
    log_change(db, user, "update", "classify_rule", r.id, before, _rule_snap(r))
    db.commit()
    return _flash_redirect(db, request, "/statements/rules", "บันทึกกฎแล้ว")


@router.post("/rules/{rule_id:int}/delete")
def rule_delete(rule_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(auth.require_admin)):
    r = db.get(ClassifyRule, rule_id)
    if r is None:
        raise HTTPException(404, "ไม่พบกฎ")
    for t in db.scalars(select(BankTxn).where(BankTxn.rule_id == r.id)):
        t.rule_id = None
    log_change(db, user, "delete", "classify_rule", r.id, _rule_snap(r), None)
    db.delete(r)
    db.commit()
    return _flash_redirect(db, request, "/statements/rules", "ลบกฎแล้ว")


@router.post("/rules/{rule_id:int}/move")
async def rule_move(rule_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(auth.require_admin)):
    form = await request.form()
    direction = str(form.get("dir") or "")
    rules = list(db.scalars(select(ClassifyRule).order_by(ClassifyRule.priority, ClassifyRule.id)))
    idx = next((i for i, r in enumerate(rules) if r.id == rule_id), None)
    if idx is None or direction not in ("up", "down"):
        raise HTTPException(404, "ไม่พบกฎ")
    j = idx - 1 if direction == "up" else idx + 1
    if 0 <= j < len(rules):
        rules[idx], rules[j] = rules[j], rules[idx]
        for n, r in enumerate(rules, 1):  # renumber so ties never block a swap
            r.priority = n * 10
        log_change(db, user, "reorder", "classify_rule", rule_id, None, {"dir": direction})
        db.commit()
    return RedirectResponse("/statements/rules", status_code=303)
