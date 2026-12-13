from datetime import date, datetime
from pathlib import Path

import pytest

from app.services.scb_parser import (
    StatementPasswordError,
    StatementValidationError,
    dedupe_key,
    open_pdf,
    parse_statement,
    parse_statement_text,
)

FIX = Path(__file__).parent / "fixtures"
UNLOCKED = FIX / "AcctSt_Aug26_unlocked.pdf"
LOCKED = FIX / "AcctSt_Aug26.pdf"
needs_pdf = pytest.mark.skipif(
    not (UNLOCKED.exists() and LOCKED.exists()), reason="private statement fixtures not present"
)


@pytest.fixture(scope="module")
def stmt():
    if not UNLOCKED.exists():
        pytest.skip("private statement fixture not present")
    return parse_statement(UNLOCKED.read_bytes())


def test_totals(stmt):
    assert len(stmt.rows) == 77
    assert (stmt.count_debit, stmt.count_credit) == (26, 51)
    assert stmt.total_debit == 39025005
    assert stmt.total_credit == 39946464
    assert stmt.opening_balance == 99227039
    assert stmt.closing_balance == 100148498
    assert stmt.period_start == date(2026, 8, 1)
    assert stmt.period_end == date(2026, 8, 31)
    assert stmt.account_no_masked.startswith("xxx-xxx-") and len(stmt.account_no_masked) == 12


def test_rows_balance_chain(stmt):
    prev = stmt.opening_balance
    for r in stmt.rows:
        assert prev + r.amount_satang == r.balance_satang
        prev = r.balance_satang
    assert sum(1 for r in stmt.rows if r.amount_satang < 0) == 26
    assert all(r.amount_satang != 0 for r in stmt.rows)


def test_specific_rows(stmt):
    r = next(r for r in stmt.rows if r.posted_at == datetime(2026, 8, 3, 2, 53))
    assert r.amount_satang == 392000 and r.code == "X1"
    c1 = [r for r in stmt.rows if abs(r.amount_satang) == 5390000]
    assert len(c1) == 1 and c1[0].code == "C1" and c1[0].channel == "TELL"
    big = [r for r in stmt.rows if abs(r.amount_satang) == 22467780]
    assert len(big) == 1 and big[0].amount_satang < 0


def test_note_dash_is_empty(stmt):
    first = stmt.rows[0]
    assert first.note == ""
    assert first.description.startswith("MaeManee")


def test_dedupe_key(stmt):
    r = stmt.rows[0]
    assert dedupe_key(7, r) == (7, r.posted_at, r.amount_satang, r.balance_satang)


@needs_pdf
def test_encrypted_requires_password():
    data = LOCKED.read_bytes()
    with pytest.raises(StatementPasswordError) as ei:
        open_pdf(data, None)
    assert "รหัสผ่าน PDF ไม่ถูกต้อง" in str(ei.value)
    with pytest.raises(StatementPasswordError):
        open_pdf(data, "wrong")
    with pytest.raises(StatementPasswordError):
        parse_statement(data, "wrong")


@needs_pdf
def test_unencrypted_passthrough():
    data = UNLOCKED.read_bytes()
    assert open_pdf(data, None) == data


SYNTH = """เลขที่บัญชี 111-222222-3
วันที่ 01/08/2026 - 31/08/2026
ยอดเงินคงเหลือยกมา (BALANCE BROUGHT FORWARD) 1,000.00
TOTAL AMOUNTS (Debit) 100.00
TOTAL AMOUNTS (Credit) 250.00
TOTAL ITEMS 1 1
01/08/26 03:49 X1 MEWT 250.00 1,250.00DESC :MaeManee*616 QR31/07
NOTE :-
02/08/26 10:00 X2 ENET 100.00 1,150.00DESC :โอนไป XXX x1234 ชื่อยาวมาก
ต่อบรรทัด
NOTE :ค่ายา
"""


def test_text_parse_ok_and_wrapped_desc():
    s = parse_statement_text(SYNTH)
    assert [r.amount_satang for r in s.rows] == [25000, -10000]
    assert s.rows[1].description.endswith("ต่อบรรทัด")
    assert s.rows[1].note == "ค่ายา"
    assert s.account_no_masked.endswith("2223"[-4:]) or s.account_no_masked.endswith("2")
    assert "111" not in s.account_no_masked


def test_tampered_balance():
    bad = SYNTH.replace("1,250.00DESC", "1,260.00DESC")
    with pytest.raises(StatementValidationError) as ei:
        parse_statement_text(bad)
    assert ei.value.row_index == 0


def test_tampered_footer():
    bad = SYNTH.replace("TOTAL AMOUNTS (Debit) 100.00", "TOTAL AMOUNTS (Debit) 101.00")
    with pytest.raises(StatementValidationError):
        parse_statement_text(bad)
    bad = SYNTH.replace("TOTAL ITEMS 1 1", "TOTAL ITEMS 2 1")
    with pytest.raises(StatementValidationError):
        parse_statement_text(bad)


def test_missing_footer_totals_rejected():
    no_totals = "\n".join(l for l in SYNTH.splitlines() if not l.startswith("TOTAL"))
    with pytest.raises(StatementValidationError):
        parse_statement_text(no_totals)
    no_items = SYNTH.replace("TOTAL ITEMS 1 1\n", "")
    with pytest.raises(StatementValidationError):
        parse_statement_text(no_items)


def test_row_date_outside_period_rejected():
    bad = SYNTH.replace("02/08/26 10:00", "05/09/26 10:00")
    with pytest.raises(StatementValidationError) as ei:
        parse_statement_text(bad)
    assert ei.value.row_index == 1
    # one day of slack on each side is allowed
    ok = SYNTH.replace("01/08/26 03:49", "31/07/26 23:59")
    assert len(parse_statement_text(ok).rows) == 2
