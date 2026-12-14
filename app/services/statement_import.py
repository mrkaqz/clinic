"""SCB statement import: store file, dedupe + insert bank_txn, classify, reclassify, rules.

Callers commit (like the rest of the app); functions here only flush. The PDF password is used in memory
by the parser and is never stored or logged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.audit import log_change
from app.config import get_data_dir
from app.formatting import baht
from app.locks import assert_month_open, is_month_closed
from app.models import (
    Account,
    AccountKind,
    BankTxn,
    ClassifyRule,
    DividendAdvance,
    Person,
    RuleDirection,
    RuleField,
    StatementImport,
    TxnClass,
    User,
)
from app.services import classify
from app.services.scb_parser import ParsedStatement, StatementError, parse_statement


@dataclass
class ImportResult:
    rows_added: int
    rows_skipped: int
    period: tuple[date | None, date | None]
    warnings: list[str] = field(default_factory=list)
    import_id: int | None = None


# ---------------------------------------------------------------- rules


def ensure_default_rules(db: Session) -> bool:
    """Seed classify_rule from classify.default_rules() when the table is empty. Returns True if seeded."""
    if db.scalar(select(ClassifyRule.id).limit(1)) is not None:
        return False
    for r in classify.default_rules():
        db.add(
            ClassifyRule(
                priority=r.priority, match_text=r.match_text, field=RuleField(r.field),
                direction=RuleDirection(r.direction), txn_class=TxnClass(r.txn_class),
                category=r.category, person_id=r.person_id, active=True,
            )
        )
    db.flush()
    return True


def load_rules(db: Session) -> tuple[list[classify.Rule], list[ClassifyRule]]:
    """Active DB rules -> (pure rules, parallel list of DB rows)."""
    rows = list(db.scalars(select(ClassifyRule).where(ClassifyRule.active.is_(True)).order_by(ClassifyRule.priority, ClassifyRule.id)))
    pure = [
        classify.Rule(
            priority=r.priority, match_text=r.match_text, field=r.field.value, direction=r.direction.value,
            txn_class=r.txn_class.value, category=r.category, person_id=r.person_id,
        )
        for r in rows
    ]
    return pure, rows


def owner_names(account: Account | None) -> list[str]:
    raw = (account.owner_name_for_internal_transfers if account else None) or ""
    return [n.strip() for n in raw.split(",") if n.strip()]


# ---------------------------------------------------------------- helpers


def _snap(t: BankTxn) -> dict:
    return {
        "txn_class": t.txn_class, "category": t.category, "person_id": t.person_id,
        "attributed_date": t.attributed_date, "rule_id": t.rule_id, "manually_set": t.manually_set,
    }


def sync_advance(db: Session, txn: BankTxn) -> None:
    """Keep exactly one DividendAdvance in step with an advance_dividend bank_txn.

    An advance is money taken out, so only a debit (amount < 0) can be one; a credit never creates an
    advance (and removes any existing link).

    dividend_advance.person_id is NOT NULL, so the advance row only exists once a person is known; until then
    the txn shows up in the review queue (see `needs_review_filter`).
    """
    existing = db.scalar(select(DividendAdvance).where(DividendAdvance.bank_txn_id == txn.id))
    if txn.txn_class == TxnClass.advance_dividend and txn.person_id is not None and txn.amount_satang < 0:
        if existing is None:
            db.add(
                DividendAdvance(
                    date=txn.attributed_date, person_id=txn.person_id,
                    amount_satang=-txn.amount_satang, bank_txn_id=txn.id,
                )
            )
        else:
            existing.date = txn.attributed_date
            existing.person_id = txn.person_id
            existing.amount_satang = -txn.amount_satang
    elif existing is not None:
        db.delete(existing)


PERSON_CLASSES = (TxnClass.advance_dividend, TxnClass.payroll)


def guess_person(db: Session, txn_class: TxnClass, note: str | None, description: str | None) -> int | None:
    """For advance/payroll rows with no person: the one active person whose nickname appears in the NOTE
    (then the description). None when no name or more than one name matches."""
    if txn_class not in PERSON_CLASSES:
        return None
    q = select(Person).where(Person.active.is_(True))
    if txn_class == TxnClass.advance_dividend:
        q = q.where(Person.is_partner.is_(True))
    people = list(db.scalars(q))
    for text in (note, description):
        if not text:
            continue
        hits = {p.id for p in people for n in {p.display_name, p.name} if n and n.strip() and n.strip() in text}
        if len(hits) == 1:
            return hits.pop()
    return None


def _classify(db: Session, row, rules, owners) -> classify.Classification:
    c = classify.classify_row(row, rules, owners)
    if c.person_id is None:
        pid = guess_person(db, TxnClass(c.txn_class), row.note, row.description)
        if pid is not None:
            c = replace(c, person_id=pid)
    return c


def _apply(txn: BankTxn, c: classify.Classification, rule_rows: list[ClassifyRule]) -> None:
    txn.txn_class = TxnClass(c.txn_class)
    txn.category = c.category
    txn.person_id = c.person_id
    txn.attributed_date = c.attributed_date
    txn.rule_id = rule_rows[c.rule_index].id if c.rule_index is not None else None


def _safe_filename(name: str) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._") or "statement"
    if not base.lower().endswith(".pdf"):
        base += ".pdf"
    return base[:120]


def _store_file(imp: StatementImport, data: bytes) -> str:
    folder = get_data_dir() / "statements"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{imp.id}_{_safe_filename(imp.filename)}"
    path.write_bytes(data)  # original (possibly encrypted) bytes
    return str(path)


# ---------------------------------------------------------------- import


def import_statement(
    db: Session, account_id: int, filename: str, data: bytes, password: str | None, user: User
) -> ImportResult:
    """Parse the PDF (password in memory only) and import it. Raises StatementError subclasses."""
    parsed = parse_statement(data, password)
    return import_parsed(db, account_id, parsed, user, filename=filename, data=data)


def import_parsed(
    db: Session,
    account_id: int,
    parsed: ParsedStatement,
    user: User,
    filename: str = "statement.pdf",
    data: bytes | None = None,
) -> ImportResult:
    account = db.get(Account, account_id)
    if account is None or account.kind != AccountKind.scb:
        raise StatementError("ต้องเลือกบัญชี SCB เท่านั้น")

    ensure_default_rules(db)
    rules, rule_rows = load_rules(db)
    owners = owner_names(account)

    existing = {
        (r.posted_at, r.amount_satang, r.balance_satang)
        for r in db.execute(
            select(BankTxn.posted_at, BankTxn.amount_satang, BankTxn.balance_satang).where(
                BankTxn.account_id == account_id
            )
        )
    }

    new: list[tuple[object, classify.Classification]] = []
    skipped = 0
    for row in parsed.rows:
        key = (row.posted_at, row.amount_satang, row.balance_satang)
        if key in existing:
            skipped += 1
            continue
        existing.add(key)
        new.append((row, _classify(db, row, rules, owners)))

    # closed months: non-admin may not add rows to them
    for row, c in new:
        assert_month_open(db, row.posted_at, user)
        assert_month_open(db, c.attributed_date, user)

    warnings: list[str] = []
    start = parsed.period_start or (parsed.rows[0].posted_at.date() if parsed.rows else None)
    if start is not None:
        prior = db.scalar(
            select(BankTxn)
            .where(BankTxn.account_id == account_id, BankTxn.posted_at < datetime.combine(start, time.min))
            .order_by(BankTxn.posted_at.desc(), BankTxn.id.desc())
            .limit(1)
        )
        if prior is not None and prior.balance_satang != parsed.opening_balance:
            warnings.append(
                f"ยอดยกมาของสเตทเมนต์ ({baht(parsed.opening_balance)}) ไม่ตรงกับยอดคงเหลือล่าสุดในระบบ "
                f"({baht(prior.balance_satang)}) — อาจมีสเตทเมนต์ช่วงก่อนหน้าที่ยังไม่ได้นำเข้า"
            )

    imp = StatementImport(
        account_id=account_id, filename=(filename or "statement.pdf")[:255],
        period_start=parsed.period_start, period_end=parsed.period_end,
        uploaded_by=user.id if user else None, rows_added=len(new), rows_skipped=skipped,
    )
    db.add(imp)
    db.flush()
    if data is not None:
        imp.stored_path = _store_file(imp, data)

    for row, c in new:
        txn = BankTxn(
            account_id=account_id, posted_at=row.posted_at, code=row.code, channel=row.channel,
            amount_satang=row.amount_satang, balance_satang=row.balance_satang,
            description=row.description, note=row.note, import_id=imp.id,
            txn_class=TxnClass(c.txn_class), category=c.category, person_id=c.person_id,
            attributed_date=c.attributed_date,
            rule_id=rule_rows[c.rule_index].id if c.rule_index is not None else None,
            manually_set=False,
        )
        db.add(txn)
        db.flush()
        sync_advance(db, txn)

    log_change(
        db, user, "import", "statement_import", imp.id, None,
        {"account_id": account_id, "filename": imp.filename, "rows_added": len(new), "rows_skipped": skipped,
         "period_start": parsed.period_start, "period_end": parsed.period_end},
    )
    db.flush()
    return ImportResult(len(new), skipped, (parsed.period_start, parsed.period_end), warnings, imp.id)


# ---------------------------------------------------------------- reclassify


def _owners_cache(db: Session):
    cache: dict[int, list[str]] = {}

    def get(account_id: int) -> list[str]:
        if account_id not in cache:
            cache[account_id] = owner_names(db.get(Account, account_id))
        return cache[account_id]

    return get


def _closed(db: Session, *days: date | datetime) -> bool:
    return any(is_month_closed(db, d) for d in days)


def _apply_rules_to_unclassified(db: Session, exclude_id: int | None = None, rule_id: int | None = None) -> int:
    """Classify non-manual `unclassified` rows with the current rules, plus (when `rule_id` is given)
    non-manual rows previously matched by that rule. Rows are skipped when their current dates or the
    new attributed date fall in a closed month. Returns rows changed."""
    rules, rule_rows = load_rules(db)
    owners = _owners_cache(db)
    changed = 0
    cond = BankTxn.txn_class == TxnClass.unclassified
    if rule_id is not None:
        cond = or_(cond, BankTxn.rule_id == rule_id)
    q = select(BankTxn).where(BankTxn.manually_set.is_(False), cond)
    for t in db.scalars(q).all():
        if t.id == exclude_id or _closed(db, t.attributed_date, t.posted_at):
            continue
        c = _classify(db, t, rules, owners(t.account_id))
        if c.txn_class == "unclassified" and t.txn_class == TxnClass.unclassified:
            continue
        if _closed(db, c.attributed_date):
            continue
        new_rule_id = rule_rows[c.rule_index].id if c.rule_index is not None else None
        if (TxnClass(c.txn_class), c.category, c.person_id, c.attributed_date, new_rule_id) == (
            t.txn_class, t.category, t.person_id, t.attributed_date, t.rule_id,
        ):
            continue
        _apply(t, c, rule_rows)
        sync_advance(db, t)
        changed += 1
    db.flush()
    return changed


def reclassify(
    db: Session,
    bank_txn_id: int,
    txn_class: str | TxnClass,
    category: str | None,
    person_id: int | None,
    attributed_date: date | None,
    user: User,
    save_rule: bool = False,
) -> int:
    """Manual override. Returns the number of OTHER rows classified by the saved rule (0 if none)."""
    txn = db.get(BankTxn, bank_txn_id)
    if txn is None:
        raise LookupError("ไม่พบรายการ")
    cls = TxnClass(txn_class)  # ValueError on bad value
    category = (category or "").strip() or None
    if cls == TxnClass.unclassified and category and txn.amount_satang < 0:
        cls = TxnClass.expense  # a category was picked but the type left at "รอจัดหมวด": it is an expense
    if person_id is None:
        person_id = guess_person(db, cls, txn.note, txn.description)
    if cls not in PERSON_CLASSES:
        person_id = None
    new_date = attributed_date or txn.attributed_date

    assert_month_open(db, txn.attributed_date, user)
    assert_month_open(db, new_date, user)

    before = _snap(txn)
    txn.txn_class, txn.category, txn.person_id = cls, category, person_id
    txn.attributed_date = new_date
    txn.manually_set = True
    sync_advance(db, txn)
    log_change(db, user, "reclassify", "bank_txn", txn.id, before, _snap(txn))
    db.flush()

    applied = 0
    if save_rule:
        s = classify.suggest_rule_from_row(txn, cls.value, category, person_id)
        if s.match_text:
            rule = db.scalar(
                select(ClassifyRule).where(
                    ClassifyRule.match_text == s.match_text,
                    ClassifyRule.field == RuleField(s.field),
                    ClassifyRule.direction == RuleDirection(s.direction),
                )
            )
            if rule is None:
                top = db.scalar(select(ClassifyRule.priority).order_by(ClassifyRule.priority.desc()).limit(1))
                rule = ClassifyRule(
                    priority=max(s.priority, (top or 0) + 10), match_text=s.match_text,
                    field=RuleField(s.field), direction=RuleDirection(s.direction),
                    txn_class=cls, category=category, person_id=person_id, active=True,
                )
                db.add(rule)
                action = "create"
                before_rule = None
            else:
                before_rule = {"txn_class": rule.txn_class, "category": rule.category, "person_id": rule.person_id}
                rule.txn_class, rule.category, rule.person_id, rule.active = cls, category, person_id, True
                action = "update"
            db.flush()
            log_change(db, user, action, "classify_rule", rule.id, before_rule,
                       {"match_text": rule.match_text, "txn_class": cls, "category": category, "person_id": person_id})
            applied = _apply_rules_to_unclassified(db, exclude_id=txn.id, rule_id=rule.id)
    return applied


def reapply_rules(db: Session, user: User | None = None) -> int:
    """Re-run classification for every non-manual row (closed months are left alone). Returns rows changed."""
    ensure_default_rules(db)
    rules, rule_rows = load_rules(db)
    owners = _owners_cache(db)
    changed = 0
    for t in db.scalars(select(BankTxn).where(BankTxn.manually_set.is_(False))).all():
        if _closed(db, t.attributed_date, t.posted_at):
            continue
        c = _classify(db, t, rules, owners(t.account_id))
        if _closed(db, c.attributed_date):  # a re-run must never move a row into/out of a closed month
            continue
        new_rule_id = rule_rows[c.rule_index].id if c.rule_index is not None else None
        if (TxnClass(c.txn_class), c.category, c.person_id, c.attributed_date, new_rule_id) != (
            t.txn_class, t.category, t.person_id, t.attributed_date, t.rule_id,
        ):
            _apply(t, c, rule_rows)
            changed += 1
        sync_advance(db, t)
    log_change(db, user, "reapply_rules", "classify_rule", None, None, {"rows_changed": changed})
    db.flush()
    return changed
