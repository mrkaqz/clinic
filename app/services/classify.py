"""Pure transaction classification (no DB)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Sequence

MAEMANEE_RE = re.compile(r"MaeManee\*\d+\s*QR(\d{2})/(\d{2})", re.IGNORECASE)
MIN_OWNER_KEY_LEN = 6
_TITLES = ("นางสาว", "น.ส.", "นาย", "นาง", "mrs.", "mrs", "mr.", "mr", "ms.", "ms", "miss")


@dataclass(frozen=True)
class Rule:
    priority: int
    match_text: str
    field: str = "note"        # 'note' | 'desc' | 'any'
    direction: str = "debit"   # 'debit' | 'credit' | 'any'
    txn_class: str = "expense"
    category: str | None = None
    person_id: int | None = None


@dataclass(frozen=True)
class Classification:
    txn_class: str
    category: str | None
    person_id: int | None
    attributed_date: date
    rule_index: int | None = None


def normalize(text: str | None) -> str:
    """NFC, casefold, collapse whitespace."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text).casefold()
    return re.sub(r"\s+", " ", t).strip()


def _nospace(text: str | None) -> str:
    return re.sub(r"\s+", "", normalize(text))


def _strip_titles(s: str) -> str:
    for t in _TITLES:
        if s.startswith(t):
            return s[len(t):]
    return s


def _text_matches(match_text: str, haystack: str) -> bool:
    """match_text is already normalized.

    '^foo' = starts with, as a whole leading word when the term ends in an ASCII letter/digit
    ('^pt' matches "pt x" but not "ptt"; Thai has no word breaks so a Thai-ending term is a plain
    prefix); short pure-ASCII words match on word boundaries; otherwise plain substring.
    """
    if not match_text:
        return False
    if match_text.startswith("^"):
        term = match_text[1:]
        if not term:
            return False
        if term[-1].isascii() and term[-1].isalnum():
            return re.match(rf"{re.escape(term)}(?![a-z0-9])", haystack) is not None
        return haystack.startswith(term)
    stripped = match_text.strip()
    if stripped.isascii() and stripped.isalnum() and len(stripped) <= 4:
        return re.search(rf"(?<![a-z0-9]){re.escape(stripped)}(?![a-z0-9])", haystack) is not None
    return match_text in haystack


def _field_text(row, field: str) -> str:
    note = normalize(getattr(row, "note", ""))
    desc = normalize(getattr(row, "description", ""))
    if field == "note":
        return note
    if field == "desc":
        return desc
    return f"{note} {desc}".strip()


def _is_owner_transfer(desc: str, owner_names: Sequence[str]) -> bool:
    d = _nospace(desc)
    if not (("รับโอนจาก" in d) or d.startswith("promptpay")):
        return False
    d = d.replace("รับโอนจาก", "")
    for name in owner_names:
        key = _strip_titles(_nospace(name))
        if len(key) < MIN_OWNER_KEY_LEN:
            continue
        head = key[:10]
        if head in d:
            return True
        # DESC truncated: its trailing fragment may be a prefix of the name
        for n in range(min(len(key), 12), 3, -1):
            if d.endswith(key[:n]):
                return True
    return False


def _qr_date(desc: str, posted: date) -> date | None:
    m = MAEMANEE_RE.search(desc or "")
    if not m:
        return None
    day, month = int(m.group(1)), int(m.group(2))
    year = posted.year - 1 if month > posted.month else posted.year
    try:
        return date(year, month, day)
    except ValueError:
        return None


def classify_row(row, rules: Sequence[Rule], owner_names: Sequence[str] = ()) -> Classification:
    posted = row.posted_at.date()
    desc = getattr(row, "description", "") or ""
    amount = row.amount_satang

    direction = "credit" if amount > 0 else "debit"

    if amount > 0:
        qr = _qr_date(desc, posted)
        if qr is not None or MAEMANEE_RE.search(desc):
            return Classification("maemanee", None, None, qr or posted)

    order = sorted(range(len(rules)), key=lambda i: (rules[i].priority, i))
    for i in order:
        r = rules[i]
        if r.direction not in (direction, "any"):
            continue
        if _text_matches(normalize(r.match_text), _field_text(row, r.field)):
            return Classification(r.txn_class, r.category, r.person_id, posted, i)

    if amount > 0:
        if (getattr(row, "code", "") or "").upper() == "C1" or \
                (getattr(row, "channel", "") or "").upper() == "TELL":
            return Classification("internal", "ฝากเงินสด", None, posted)
        if _is_owner_transfer(desc, owner_names):
            return Classification("internal", None, None, posted)
        return Classification("customer_transfer", None, None, posted)
    return Classification("unclassified", None, None, posted)


def classify_rows(rows: Iterable, rules: Sequence[Rule], owner_names: Sequence[str] = ()) -> list[Classification]:
    return [classify_row(r, rules, owner_names) for r in rows]


def default_rules() -> list[Rule]:
    spec = [
        # (match_text, field, txn_class, category)
        ("ค่ายา", "note", "expense", "ค่ายา/เวชภัณฑ์"),
        ("petmart", "any", "expense", "ของใช้/Petmart"),
        ("ทิชชู่", "note", "expense", "ของใช้/Petmart"),
        ("vetdiag", "any", "expense", "Lab (vetdiag)"),
        ("vet diag", "any", "expense", "Lab (vetdiag)"),
        ("ค่าไฟ", "note", "expense", "ค่าไฟ/น้ำ"),
        ("ค่าเช่า", "note", "expense", "ค่าเช่า"),
        ("ais", "any", "expense", "โทรศัพท์/อินเทอร์เน็ต"),
        ("true", "any", "expense", "โทรศัพท์/อินเทอร์เน็ต"),
        ("เงินเดือน", "note", "payroll", "เงินเดือน"),
        ("^pt", "note", "payroll", "Part-time"),
        ("ปันผล", "note", "advance_dividend", None),
        ("โอนผิด", "note", "refund", None),
        ("^คืน", "note", "refund", None),
        ("ถุง", "note", "expense", "ของใช้"),
    ]
    return [
        Rule(priority=(i + 1) * 10, match_text=t, field=f, direction="debit",
             txn_class=c, category=cat, person_id=None)
        for i, (t, f, c, cat) in enumerate(spec)
    ]


def suggest_rule_from_row(row, txn_class: str, category: str | None,
                          person_id: int | None = None, priority: int = 1000) -> Rule:
    note = normalize(getattr(row, "note", ""))
    if note:
        text, fld = note, "note"
    else:
        text, fld = normalize(getattr(row, "description", "")), "desc"
    return Rule(
        priority=priority,
        match_text=text,
        field=fld,
        direction="debit" if row.amount_satang < 0 else "credit",
        txn_class=txn_class,
        category=category,
        person_id=person_id,
    )
