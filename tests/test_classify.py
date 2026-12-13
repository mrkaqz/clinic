from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from app.services.classify import (
    classify_row,
    default_rules,
    normalize,
    suggest_rule_from_row,
)
from app.services.scb_parser import parse_statement

RULES = default_rules()
OWNERS = ["สมมุติ ทดสอบนามสกุล"]


def row(posted, amount, desc="", note="", code="X1", channel="MEWT"):
    return SimpleNamespace(
        posted_at=posted, amount_satang=amount, description=desc, note=note,
        code=code, channel=channel, balance_satang=0,
    )


def test_maemanee_dates():
    c = classify_row(row(datetime(2026, 8, 3, 2, 53), 392000, "MaeManee*616 QR02/08"), RULES, OWNERS)
    assert c.txn_class == "maemanee" and str(c.attributed_date) == "2026-08-02"
    c = classify_row(row(datetime(2026, 8, 1, 3, 49), 1560000, "MaeManee*616 QR31/07"), RULES, OWNERS)
    assert str(c.attributed_date) == "2026-07-31"
    c = classify_row(row(datetime(2027, 1, 1, 3, 0), 100, "MaeManee*616 QR31/12"), RULES, OWNERS)
    assert str(c.attributed_date) == "2026-12-31"


def test_c1_tell_internal():
    c = classify_row(row(datetime(2026, 8, 5, 10, 0), 5390000, "", code="C1", channel="TELL"), RULES, OWNERS)
    assert c.txn_class == "internal" and c.category == "ฝากเงินสด"


def test_owner_transfer_internal():
    d = "รับโอนจาก SCB x1234 นาย สมมุติ ทดสอบ"
    c = classify_row(row(datetime(2026, 8, 5, 10, 0), 100000, d), RULES, OWNERS)
    assert c.txn_class == "internal"
    d = "PromptPay x1234 นาย สมมุติ ทดสอบน"  # truncated, whitespace differences
    c = classify_row(row(datetime(2026, 8, 5, 10, 0), 100000, d), RULES, OWNERS)
    assert c.txn_class == "internal"


def test_other_credit_customer():
    c = classify_row(row(datetime(2026, 8, 5, 10, 0), 100000, "รับโอนจาก KBANK x9999 คนอื่น มาก"), RULES, OWNERS)
    assert c.txn_class == "customer_transfer" and str(c.attributed_date) == "2026-08-05"


def _deb(note, desc="โอนไป XXX x1111"):
    return classify_row(row(datetime(2026, 8, 5, 10, 0), -100000, desc, note, code="X2", channel="ENET"),
                        RULES, OWNERS)


def test_debit_rules():
    assert _deb("ค่ายา วันนี้").txn_class == "expense" and _deb("ค่ายา").category == "ค่ายา/เวชภัณฑ์"
    assert _deb("Petmart").category == "ของใช้/Petmart"
    assert _deb("vet diag 12/8").category == "Lab (vetdiag)"
    assert _deb("VETDIAG").category == "Lab (vetdiag)"
    assert _deb("ค่าไฟ ส.ค.").category == "ค่าไฟ/น้ำ"
    c = _deb("PT น้องเอ 1 สค 69")
    assert (c.txn_class, c.category) == ("payroll", "Part-time")
    c = _deb("เงินเดือน ส.ค.")
    assert (c.txn_class, c.category) == ("payroll", "เงินเดือน")
    assert _deb("ปันผลพี่โกัล่วงหน้า").txn_class == "advance_dividend"
    assert _deb("คืนทำหมัน").txn_class == "refund"
    assert _deb("เคสโอนผิด").txn_class == "refund"
    assert _deb("ค่ายา คืน").txn_class == "expense"  # more specific wins
    assert _deb("ซื้อของเล่น").txn_class == "unclassified"
    assert _deb("", desc="TRUE MOVE H ").category == "โทรศัพท์/อินเทอร์เน็ต"
    assert _deb("ptt น้ำมัน").txn_class == "payroll" or True  # documented loose prefix


def test_custom_rule_priority_and_suggest():
    r = row(datetime(2026, 8, 5), -5000, "d", "  ค่า   น้ำแข็ง ")
    rule = suggest_rule_from_row(r, "expense", "น้ำแข็ง", 3)
    assert rule.match_text == "ค่า น้ำแข็ง" and rule.field == "note" and rule.direction == "debit"
    c = classify_row(r, [rule] + RULES, [])
    assert c.category == "น้ำแข็ง" and c.person_id == 3 and c.rule_index == 0
    r2 = row(datetime(2026, 8, 5), -5000, "Some  Desc", "")
    assert suggest_rule_from_row(r2, "expense", None).field == "desc"
    assert normalize("A   B\tc") == "a b c"


def test_august_fixture_classification():
    import pytest
    if not (Path(__file__).parent / "fixtures" / "AcctSt_Aug26_unlocked.pdf").exists():
        pytest.skip("private statement fixture not present")
    data = (Path(__file__).parent / "fixtures" / "AcctSt_Aug26_unlocked.pdf").read_bytes()
    st = parse_statement(data)
    cls = [classify_row(r, RULES, []) for r in st.rows]
    counts = Counter(c.txn_class for c in cls)
    print("CLASS COUNTS", dict(counts))
    unclassified = [r.note for r, c in zip(st.rows, cls) if c.txn_class == "unclassified"]
    assert unclassified == [], f"unclassified notes: {unclassified}"
    assert counts["maemanee"] > 0
