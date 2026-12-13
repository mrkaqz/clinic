"""SCB (Siam Commercial Bank) statement PDF parser.

Money is handled as integer satang. Dates are naive datetimes in Asia/Bangkok.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

PASSWORD_ERROR_MSG = "รหัสผ่าน PDF ไม่ถูกต้อง"


class StatementError(Exception):
    """Base class for statement import errors."""


class StatementPasswordError(StatementError):
    def __init__(self, message: str = PASSWORD_ERROR_MSG):
        super().__init__(message)


class StatementValidationError(StatementError):
    def __init__(self, message: str, row_index: int | None = None):
        super().__init__(message)
        self.row_index = row_index


@dataclass
class StatementRow:
    posted_at: datetime
    code: str
    channel: str
    amount_satang: int  # signed: + credit, - debit
    balance_satang: int
    description: str = ""
    note: str = ""


@dataclass
class ParsedStatement:
    account_no_masked: str
    period_start: date | None
    period_end: date | None
    opening_balance: int
    closing_balance: int
    total_debit: int
    total_credit: int
    count_debit: int
    count_credit: int
    rows: list[StatementRow] = field(default_factory=list)


def dedupe_key(account_id, row: StatementRow) -> tuple:
    return (account_id, row.posted_at, row.amount_satang, row.balance_satang)


# --------------------------------------------------------------------------
# PDF opening
# --------------------------------------------------------------------------
def open_pdf(data: bytes, password: str | None) -> bytes:
    """Return decrypted PDF bytes. Raise StatementPasswordError if needed."""
    import pikepdf

    try:
        pdf = pikepdf.open(io.BytesIO(data), password=password or "")
    except pikepdf.PasswordError as exc:
        raise StatementPasswordError() from exc
    except pikepdf.PdfError as exc:
        raise StatementError(f"ไม่สามารถเปิดไฟล์ PDF ได้: {exc}") from exc
    with pdf:
        if not pdf.is_encrypted:
            return data
        out = io.BytesIO()
        pdf.save(out)
        return out.getvalue()


def extract_text(pdf_bytes: bytes) -> str:
    import pdfplumber

    parts: list[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Text parsing
# --------------------------------------------------------------------------
_MONEY = r"-?[\d,]+\.\d{2}"
_TXN_RE = re.compile(
    rf"^(\d{{2}})/(\d{{2}})/(\d{{2,4}})\s+(\d{{2}}):(\d{{2}})\s+(\S+)\s+(\S+)\s+"
    rf"({_MONEY})\s+({_MONEY})\s*DESC\s*:(.*)$"
)
_NOTE_RE = re.compile(r"^NOTE\s*:(.*)$")
_BF_RE = re.compile(r"BALANCE BROUGHT FORWARD\)?\s*(" + _MONEY + ")")
_DEBIT_TOTAL_RE = re.compile(r"TOTAL AMOUNTS\s*\(Debit\)\s*(" + _MONEY + ")")
_CREDIT_TOTAL_RE = re.compile(r"TOTAL AMOUNTS\s*\(Credit\)\s*(" + _MONEY + ")")
_ITEMS_RE = re.compile(r"TOTAL ITEMS\s+(\d+)\s+(\d+)")
_PERIOD_RE = re.compile(r"(\d{2}/\d{2}/\d{4})\s*-\s*(\d{2}/\d{2}/\d{4})")
_ACCT_RE = re.compile(r"เลขที่บัญชี\s*([\d\-]+)")
# lines that must never be glued onto a wrapped DESC
_NOISE_PREFIXES = (
    "TOTAL AMOUNTS", "TOTAL ITEMS", "This document", "เอกสารฉบับนี้",
    "THE SIAM", "STATEMENT OF", "Date Time", "วันที่", "ยอดเงินคงเหลือยกมา",
    "Name", "Account No", "Address", "Date", "ธนาคาร", "สาขา", "ใบแจ้ง",
    "ชื่อ", "เลขที่บัญชี", "ที่อยู่",
)


def to_satang(text: str) -> int:
    return int((Decimal(text.replace(",", "")) * 100).to_integral_value())


def _parse_date(d: str) -> date:
    dd, mm, yy = d.split("/")
    y = int(yy)
    if y > 2400:
        y -= 543
    return date(y, int(mm), int(dd))


def mask_account(raw: str | None) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return ""
    return "xxx-xxx-" + digits[-4:]


def _is_noise(line: str) -> bool:
    return line.startswith(_NOISE_PREFIXES)


def parse_statement_text(text: str) -> ParsedStatement:
    """Parse extracted statement text into rows and validate it."""
    lines = [ln.strip() for ln in text.splitlines()]

    account_raw = None
    period: tuple[date, date] | None = None
    forwards: list[int] = []
    tot_debit = tot_credit = None
    cnt_debit = cnt_credit = None

    raw_rows: list[dict] = []
    current: dict | None = None
    in_note = False

    for ln in lines:
        if not ln:
            continue
        m = _TXN_RE.match(ln)
        if m:
            dd, mm, yy, hh, mi, code, channel, amt, bal, desc = m.groups()
            y = int(yy)
            if y > 2400:
                y -= 543
            elif y < 100:
                y += 2000
            current = {
                "posted_at": datetime(y, int(mm), int(dd), int(hh), int(mi)),
                "code": code,
                "channel": channel,
                "amount": to_satang(amt),
                "balance": to_satang(bal),
                "desc": [desc.strip()],
                "note": [],
            }
            raw_rows.append(current)
            in_note = False
            continue
        mn = _NOTE_RE.match(ln)
        if mn and current is not None and not current["note"]:
            current["note"].append(mn.group(1).strip())
            in_note = True
            continue
        mb = _BF_RE.search(ln)
        if mb:
            forwards.append(to_satang(mb.group(1)))
            continue
        if (m2 := _DEBIT_TOTAL_RE.search(ln)):
            tot_debit = to_satang(m2.group(1))
            continue
        if (m2 := _CREDIT_TOTAL_RE.search(ln)):
            tot_credit = to_satang(m2.group(1))
            continue
        if (m2 := _ITEMS_RE.search(ln)):
            cnt_debit, cnt_credit = int(m2.group(1)), int(m2.group(2))
            continue
        if period is None and (m2 := _PERIOD_RE.search(ln)) and ln.startswith("วันที่"):
            period = (_parse_date(m2.group(1)), _parse_date(m2.group(2)))
            continue
        if account_raw is None and (m2 := _ACCT_RE.search(ln)):
            account_raw = m2.group(1)
            continue
        # continuation of a wrapped DESC (before NOTE) or wrapped NOTE
        if current is not None and not _is_noise(ln):
            if not in_note:
                current["desc"].append(ln)
            else:
                current["note"].append(ln)

    if not forwards:
        raise StatementValidationError("ไม่พบยอดยกมา (BALANCE BROUGHT FORWARD)")
    if not raw_rows:
        raise StatementValidationError("ไม่พบรายการในสเตทเมนต์")

    opening = forwards[0]
    rows: list[StatementRow] = []
    prev = opening
    for i, r in enumerate(raw_rows):
        amt, bal = r["amount"], r["balance"]
        if prev + amt == bal:
            signed = amt
        elif prev - amt == bal:
            signed = -amt
        else:
            raise StatementValidationError(
                f"ยอดคงเหลือไม่ตรงที่รายการลำดับ {i + 1} (index {i})", row_index=i
            )
        note = " ".join(p for p in r["note"] if p).strip()
        if note == "-":
            note = ""
        rows.append(
            StatementRow(
                posted_at=r["posted_at"],
                code=r["code"],
                channel=r["channel"],
                amount_satang=signed,
                balance_satang=bal,
                description=" ".join(p for p in r["desc"] if p).strip(),
                note=note,
            )
        )
        prev = bal

    # page carry-forward balances must be real running balances
    valid_balances = {opening} | {r.balance_satang for r in rows}
    for bf in forwards:
        if bf not in valid_balances:
            raise StatementValidationError(
                "ยอดยกมาของหน้าไม่ตรงกับยอดคงเหลือในรายการ"
            )

    if period is not None:
        lo, hi = period[0] - timedelta(days=1), period[1] + timedelta(days=1)
        for i, r in enumerate(rows):
            if not lo <= r.posted_at.date() <= hi:
                raise StatementValidationError(
                    f"วันที่ของรายการลำดับ {i + 1} อยู่นอกช่วงของสเตทเมนต์ ({r.posted_at:%d/%m/%Y})", row_index=i
                )

    sum_debit = -sum(r.amount_satang for r in rows if r.amount_satang < 0)
    sum_credit = sum(r.amount_satang for r in rows if r.amount_satang > 0)
    n_debit = sum(1 for r in rows if r.amount_satang < 0)
    n_credit = len(rows) - n_debit

    if tot_debit is None or tot_credit is None or cnt_debit is None or cnt_credit is None:
        raise StatementValidationError("ไม่พบยอดรวม (TOTAL AMOUNTS / TOTAL ITEMS) ท้ายสเตทเมนต์")
    if tot_debit != sum_debit:
        raise StatementValidationError(
            f"ยอดรวมเดบิตไม่ตรง: footer {tot_debit} แต่รวมได้ {sum_debit} (satang)"
        )
    if tot_credit != sum_credit:
        raise StatementValidationError(
            f"ยอดรวมเครดิตไม่ตรง: footer {tot_credit} แต่รวมได้ {sum_credit} (satang)"
        )
    if (cnt_debit, cnt_credit) != (n_debit, n_credit):
        raise StatementValidationError(
            f"จำนวนรายการไม่ตรง: footer {cnt_debit}/{cnt_credit} แต่นับได้ {n_debit}/{n_credit}"
        )

    return ParsedStatement(
        account_no_masked=mask_account(account_raw),
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
        opening_balance=opening,
        closing_balance=rows[-1].balance_satang,
        total_debit=sum_debit,
        total_credit=sum_credit,
        count_debit=n_debit,
        count_credit=n_credit,
        rows=rows,
    )


def parse_statement(data: bytes, password: str | None = None) -> ParsedStatement:
    pdf_bytes = open_pdf(data, password)
    return parse_statement_text(extract_text(pdf_bytes))
