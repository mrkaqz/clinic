from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app import db as appdb
from app.models import (Account, AccountKind, BankTxn, ClassifyRule, DividendAdvance, MonthClose, Person, Role,
                        StatementImport, TxnClass, User)
from app.services import statement_import as svc
from app.services.scb_parser import parse_statement_text
from tests.conftest import csrf

FIX = Path(__file__).parent / "fixtures"
UNLOCKED = FIX / "AcctSt_Aug26_unlocked.pdf"
LOCKED = FIX / "AcctSt_Aug26.pdf"


def money(n: int) -> str:
    return f"{abs(n) / 100:,.2f}"


def build_text(opening: int, rows: list, period=("01/08/2026", "31/08/2026")) -> str:
    """rows: (datetime, code, channel, signed_amount_satang, desc, note)."""
    lines = ["เลขที่บัญชี 111-222222-3", f"วันที่ {period[0]} - {period[1]}",
             f"ยอดเงินคงเหลือยกมา (BALANCE BROUGHT FORWARD) {money(opening)}"]
    bal = opening
    body = []
    deb = cred = nd = nc = 0
    for at, code, chan, amt, desc, note in rows:
        bal += amt
        if amt < 0:
            deb, nd = deb - amt, nd + 1
        else:
            cred, nc = cred + amt, nc + 1
        body.append(f"{at:%d/%m/%y %H:%M} {code} {chan} {money(amt)} {money(bal)}DESC :{desc}")
        body.append(f"NOTE :{note or '-'}")
    lines += [f"TOTAL AMOUNTS (Debit) {money(deb)}", f"TOTAL AMOUNTS (Credit) {money(cred)}",
              f"TOTAL ITEMS {nd} {nc}"] + body
    return "\n".join(lines)


def stmt(opening=1_000_000, rows=None, period=("01/08/2026", "31/08/2026")):
    rows = rows if rows is not None else [
        (datetime(2026, 8, 1, 3, 10), "X1", "MEWT", 392000, "MaeManee*616 QR31/07", ""),
        (datetime(2026, 8, 2, 10, 0), "X2", "ENET", -50000, "โอนไป XXX x1234", "ค่ายา"),
        (datetime(2026, 8, 3, 11, 0), "X2", "ENET", -30000, "โอนไป YYY x9999", "ซื้อของแปลก"),
        (datetime(2026, 8, 4, 11, 0), "X2", "ENET", -70000, "โอนไป ZZZ x8888", "ซื้อของแปลก"),
        (datetime(2026, 8, 5, 12, 0), "X1", "ENET", 150000, "รับโอนจาก ลูกค้า", ""),
    ]
    return parse_statement_text(build_text(opening, rows, period))


@pytest.fixture
def ctx(admin_client):
    with appdb.SessionLocal() as s:
        acc = s.scalar(select(Account).where(Account.kind == AccountKind.scb)).id
    return admin_client, acc


def _user(s, role=Role.admin):
    return s.scalar(select(User).where(User.role == role))


def _person(s, name="แนท"):
    return s.scalar(select(Person).where(Person.display_name == name)).id


def test_import_dedupe_maemanee_and_rules(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        r = svc.import_parsed(s, acc, stmt(), u, filename="x.pdf", data=b"%PDF-fake")
        s.commit()
        assert (r.rows_added, r.rows_skipped) == (5, 0)
        assert s.scalar(select(func.count()).select_from(ClassifyRule)) > 0  # seeded on first use
        rows = {t.note or t.description: t for t in s.scalars(select(BankTxn).order_by(BankTxn.posted_at))}
        mm = rows["MaeManee*616 QR31/07"]
        assert mm.txn_class == TxnClass.maemanee and mm.attributed_date == date(2026, 7, 31)
        assert rows["ค่ายา"].txn_class == TxnClass.expense and rows["ค่ายา"].rule_id is not None
        assert rows["ค่ายา"].category == "ค่ายา/เวชภัณฑ์"
        assert rows["ซื้อของแปลก"].txn_class == TxnClass.unclassified
        assert rows["รับโอนจาก ลูกค้า"].txn_class == TxnClass.customer_transfer
        imp = s.get(StatementImport, r.import_id)
        assert imp.stored_path and Path(imp.stored_path).read_bytes() == b"%PDF-fake"
        # re-import: nothing added
        r2 = svc.import_parsed(s, acc, stmt(), u)
        s.commit()
        assert (r2.rows_added, r2.rows_skipped) == (0, 5)
        assert s.scalar(select(func.count()).select_from(BankTxn)) == 5


def test_continuity_warning(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        svc.import_parsed(s, acc, stmt(), u)
        # next month, opening does not match stored closing
        later = stmt(opening=999, rows=[(datetime(2026, 9, 2, 9, 0), "X1", "ENET", 1000, "รับโอนจาก ก", "")],
                     period=("01/09/2026", "30/09/2026"))
        r = svc.import_parsed(s, acc, later, u)
        assert r.rows_added == 1 and len(r.warnings) == 1
        ok = stmt(opening=1999,  # closing of the previous import (999 + 1000)
                  rows=[(datetime(2026, 10, 3, 9, 0), "X1", "ENET", 500, "รับโอนจาก ข", "")],
                  period=("01/10/2026", "31/10/2026"))
        assert svc.import_parsed(s, acc, ok, u).warnings == []


def test_reclassify_save_rule_applies_to_similar(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        svc.import_parsed(s, acc, stmt(), u)
        s.commit()
        odd = s.scalars(select(BankTxn).where(BankTxn.note == "ซื้อของแปลก").order_by(BankTxn.posted_at)).all()
        assert len(odd) == 2
        n = svc.reclassify(s, odd[0].id, "expense", "อื่นๆ", None, None, u, save_rule=True)
        s.commit()
        assert n == 1
        a, b = [s.get(BankTxn, t.id) for t in odd]
        assert a.manually_set and a.txn_class == TxnClass.expense
        assert not b.manually_set and b.txn_class == TxnClass.expense and b.category == "อื่นๆ" and b.rule_id
        assert s.scalar(select(func.count()).select_from(BankTxn).where(BankTxn.txn_class == TxnClass.unclassified)) == 0


def test_advance_dividend_lifecycle(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        nat, bee = _person(s, "แนท"), _person(s, "บี")
        p = stmt(rows=[(datetime(2026, 8, 2, 10, 0), "X2", "ENET", -500000, "โอนไป XXX", "ปันผล")])
        svc.import_parsed(s, acc, p, u)
        s.commit()
        t = s.scalar(select(BankTxn))
        assert t.txn_class == TxnClass.advance_dividend and t.person_id is None
        assert s.scalar(select(func.count()).select_from(DividendAdvance)) == 0  # person unknown yet
        svc.reclassify(s, t.id, "advance_dividend", None, nat, None, u)
        s.commit()
        adv = s.scalar(select(DividendAdvance))
        assert (adv.person_id, adv.amount_satang, adv.bank_txn_id, adv.date) == (nat, 500000, t.id, date(2026, 8, 2))
        svc.reclassify(s, t.id, "advance_dividend", None, bee, None, u)
        s.commit()
        assert s.scalar(select(func.count()).select_from(DividendAdvance)) == 1
        assert s.scalar(select(DividendAdvance.person_id)) == bee
        svc.reclassify(s, t.id, "expense", "อื่นๆ", None, None, u)
        s.commit()
        assert s.scalar(select(func.count()).select_from(DividendAdvance)) == 0


def test_closed_month_blocks_editor_import(ctx, make_client):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        s.add(MonthClose(year=2026, month=8))
        s.commit()
        editor = make_client(Role.editor)  # creates the user
        ed = _user(s, Role.editor)
        with pytest.raises(HTTPException) as ei:
            svc.import_parsed(s, acc, stmt(), ed)
        assert ei.value.status_code == 403
        s.rollback()
        assert s.scalar(select(func.count()).select_from(BankTxn)) == 0
        assert svc.import_parsed(s, acc, stmt(), _user(s)).rows_added == 5  # admin may


def test_reapply_rules_skips_manual(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        svc.import_parsed(s, acc, stmt(), u)
        s.commit()
        odd = s.scalars(select(BankTxn).where(BankTxn.note == "ซื้อของแปลก").order_by(BankTxn.posted_at)).all()
        svc.reclassify(s, odd[0].id, "refund", None, None, None, u)  # manual, no rule
        s.add(ClassifyRule(priority=5, match_text="ซื้อของแปลก", txn_class=TxnClass.expense, category="อื่นๆ"))
        s.commit()
        assert svc.reapply_rules(s, u) == 1
        s.commit()
        assert s.get(BankTxn, odd[0].id).txn_class == TxnClass.refund
        assert s.get(BankTxn, odd[1].id).txn_class == TxnClass.expense


def test_pages_and_inline_edit(ctx):
    c, acc = ctx
    with appdb.SessionLocal() as s:
        svc.import_parsed(s, acc, stmt(), _user(s))
        s.commit()
        tid = s.scalar(select(BankTxn.id).where(BankTxn.note == "ซื้อของแปลก"))
    assert "รอจัดหมวด" in c.get("/statements").text
    r = c.get(f"/statements/txns?account={acc}&ym=2026-08")
    assert r.status_code == 200 and "QR 31/07" in r.text
    assert "ซื้อของแปลก" in c.get("/statements/review").text
    assert c.get(f"/statements/txn/{tid}/edit?mode=review").status_code == 200
    r = c.post(f"/statements/txn/{tid}", data={"txn_class": "expense", "category": "อื่นๆ", "person_id": "",
                                              "attributed_date": "2026-08-03", "mode": "review",
                                              "csrf_token": csrf(c)})
    assert r.status_code == 200 and r.text.strip() == ""  # resolved row leaves the review queue
    r = c.post(f"/statements/txn/{tid}", data={"txn_class": "bogus", "csrf_token": csrf(c)})
    assert r.status_code == 400


def test_permissions(ctx, make_client):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        svc.import_parsed(s, acc, stmt(), _user(s), data=b"%PDF-x")
        s.commit()
        tid, imp = s.scalar(select(BankTxn.id)), s.scalar(select(StatementImport.id))
    viewer, editor = make_client(Role.viewer), make_client(Role.editor)
    for c in (viewer, editor):
        assert c.get("/statements/rules").status_code == 200
        assert c.get(f"/statements/{imp}/download").status_code == 403
        assert c.post("/statements/rules", data={"match_text": "x", "txn_class": "expense",
                                                 "csrf_token": csrf(c)}).status_code == 403
        assert c.post("/statements/rules/reapply", data={"csrf_token": csrf(c)}).status_code == 403
    assert viewer.post("/statements/upload", data={"account_id": acc, "csrf_token": csrf(viewer)},
                       files={"file": ("a.pdf", b"%PDF-1", "application/pdf")}).status_code == 403
    assert viewer.post(f"/statements/txn/{tid}", data={"txn_class": "expense",
                                                       "csrf_token": csrf(viewer)}).status_code == 403
    assert editor.post(f"/statements/txn/{tid}", data={"txn_class": "expense", "csrf_token": csrf(editor)}
                       ).status_code == 200
    admin = ctx[0]
    assert admin.get(f"/statements/{imp}/download").content == b"%PDF-x"


def test_rules_crud_admin(ctx):
    c, _ = ctx
    assert "ค่ายา" in c.get("/statements/rules").text  # seeds defaults for admin
    r = c.post("/statements/rules", data={"match_text": "ทดสอบกฎ", "field": "note", "direction": "debit",
                                          "txn_class": "expense", "category": "อื่นๆ", "priority": "5",
                                          "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        rule = s.scalar(select(ClassifyRule).where(ClassifyRule.match_text == "ทดสอบกฎ"))
        rid = rule.id
        assert rule.priority == 5
    r = c.post(f"/statements/rules/{rid}", data={"match_text": "ทดสอบกฎ2", "field": "any", "direction": "any",
                                                 "txn_class": "refund", "priority": "7", "active": "on",
                                                 "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        rule = s.get(ClassifyRule, rid)
        assert (rule.match_text, rule.txn_class, rule.priority) == ("ทดสอบกฎ2", TxnClass.refund, 7)
    assert c.post(f"/statements/rules/{rid}/move", data={"dir": "down", "csrf_token": csrf(c)}).status_code == 303
    with appdb.SessionLocal() as s:
        assert s.get(ClassifyRule, rid).priority != 7
    bad = c.post("/statements/rules", data={"match_text": "", "txn_class": "expense", "csrf_token": csrf(c)})
    assert bad.status_code == 303
    assert c.post(f"/statements/rules/{rid}/delete", data={"csrf_token": csrf(c)}).status_code == 303
    with appdb.SessionLocal() as s:
        assert s.get(ClassifyRule, rid) is None
    assert c.post("/statements/rules/reapply", data={"csrf_token": csrf(c)}).status_code == 303


def test_upload_rejects_non_pdf(ctx):
    c, acc = ctx
    r = c.post("/statements/upload", data={"account_id": acc, "csrf_token": csrf(c)},
               files={"file": ("a.pdf", b"not a pdf", "application/pdf")})
    assert r.status_code == 400 and "PDF" in r.text


needs_pdf = pytest.mark.skipif(not (UNLOCKED.exists() and LOCKED.exists()), reason="private fixtures missing")


@needs_pdf
def test_upload_fixture_pdf_and_reupload(ctx):
    c, acc = ctx
    data = UNLOCKED.read_bytes()

    def up():
        return c.post("/statements/upload", data={"account_id": acc, "csrf_token": csrf(c)},
                      files={"file": ("AcctSt_Aug26.pdf", data, "application/pdf")})

    assert up().status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(BankTxn)) == 77
        imp = s.scalar(select(StatementImport))
        assert imp.rows_added == 77 and Path(imp.stored_path).exists()
    assert up().status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(BankTxn)) == 77
        assert [i.rows_added for i in s.scalars(select(StatementImport).order_by(StatementImport.id))] == [77, 0]
    assert "ข้าม (ซ้ำ) 77" in c.get("/statements").text


@needs_pdf
def test_upload_wrong_password_stores_nothing(ctx):
    c, acc = ctx
    r = c.post("/statements/upload", data={"account_id": acc, "password": "definitely-wrong", "csrf_token": csrf(c)},
               files={"file": ("l.pdf", LOCKED.read_bytes(), "application/pdf")})
    assert r.status_code == 400 and "รหัสผ่าน PDF ไม่ถูกต้อง" in r.text
    assert "definitely-wrong" not in r.text
    with appdb.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(StatementImport)) == 0
        assert s.scalar(select(func.count()).select_from(BankTxn)) == 0


def test_remove_unwanted_row_keeps_balance_and_survives_reimport(ctx, make_client):
    c, acc = ctx
    with appdb.SessionLocal() as s:
        svc.import_parsed(s, acc, stmt(), _user(s))
        s.commit()
        tid = s.scalar(select(BankTxn.id).where(BankTxn.note == "ซื้อของแปลก").order_by(BankTxn.posted_at))
    assert "/remove" in c.get("/statements/review").text
    viewer = make_client(Role.viewer)
    assert viewer.post(f"/statements/txn/{tid}/remove", data={"csrf_token": csrf(viewer)}).status_code == 403
    r = c.post(f"/statements/txn/{tid}/remove?mode=review", data={"csrf_token": csrf(c)})
    assert r.status_code == 200 and r.text.strip() == ""  # gone from the review queue
    with appdb.SessionLocal() as s:
        t = s.get(BankTxn, tid)
        assert t.txn_class == TxnClass.ignored and t.manually_set
        n = s.scalar(select(func.count()).select_from(BankTxn))
        # re-importing the same statement neither duplicates rows nor brings the removed row back
        res = svc.import_parsed(s, acc, stmt(), _user(s))
        s.commit()
        assert res.rows_added == 0 and s.scalar(select(func.count()).select_from(BankTxn)) == n
        assert s.get(BankTxn, tid).txn_class == TxnClass.ignored
    assert f'id="txn-{tid}"' not in c.get("/statements/review").text
    # still listed (and fixable) on the all-transactions tab
    assert "ลบออก (ไม่นับ)" in c.get(f"/statements/txns?account={acc}&ym=2026-08&class=ignored").text


def test_expenses_page_lists_statement_debits(ctx):
    c, acc = ctx
    with appdb.SessionLocal() as s:
        svc.import_parsed(s, acc, stmt(), _user(s))
        s.commit()
    r = c.get("/expenses?ym=2026-08")
    assert r.status_code == 200
    assert "เงินออกจาก statement SCB" in r.text and "ซื้อของแปลก" in r.text
    assert c.get("/statements/txns?ym=2026-08").status_code == 200


def test_person_guessed_from_note_and_category_implies_expense(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        go = _person(s, "โก้")
        p = stmt(opening=50_000_000, rows=[
            (datetime(2026, 8, 2, 10, 0), "X2", "ENET", -1000000, "โอนไป BAY x0719", "ปันผลล่วงหน้าพี่โก้ กย 69"),
            (datetime(2026, 8, 3, 10, 0), "X2", "ENET", -13800, "โอนไป BAY x0719", "ของแปลกมาก"),
        ])
        svc.import_parsed(s, acc, p, u)
        s.commit()
        adv_txn, odd = s.scalars(select(BankTxn).order_by(BankTxn.posted_at)).all()
        assert adv_txn.txn_class == TxnClass.advance_dividend and adv_txn.person_id == go
        assert s.scalar(select(DividendAdvance.person_id)) == go
        assert odd.txn_class == TxnClass.unclassified
        # category chosen but type left at "รอจัดหมวด" -> becomes an expense and leaves the queue
        svc.reclassify(s, odd.id, "unclassified", "ของใช้", None, None, u)
        s.commit()
        assert s.get(BankTxn, odd.id).txn_class == TxnClass.expense


def test_reclassify_clears_person_for_non_person_class(ctx):
    _, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        nat = _person(s, "แนท")
        svc.import_parsed(s, acc, stmt(), u)
        s.commit()
        t = s.scalars(select(BankTxn).where(BankTxn.note == "ซื้อของแปลก")).first()
        svc.reclassify(s, t.id, "expense", "อื่นๆ", nat, None, u)
        s.commit()
        assert s.get(BankTxn, t.id).person_id is None
        svc.reclassify(s, t.id, "advance_dividend", None, nat, None, u)
        s.commit()
        assert s.get(BankTxn, t.id).person_id == nat


def test_pdfview_matches_scb_layout(ctx):
    c, acc = ctx
    parsed = stmt()
    with appdb.SessionLocal() as s:
        svc.import_parsed(s, acc, parsed, _user(s))
        s.commit()
    r = c.get(f"/statements/pdfview?account={acc}&ym=2026-08")
    assert r.status_code == 200
    t = r.text
    assert "BALANCE BROUGHT FORWARD" in t and "DESC :" in t and "NOTE :ค่ายา" in t
    assert f"{parsed.opening_balance / 100:,.2f}" in t
    assert f"{parsed.total_debit / 100:,.2f}" in t and f"{parsed.total_credit / 100:,.2f}" in t
    assert f"{parsed.count_debit} / {parsed.count_credit}" in t
    assert "✓" in t and "01/08/26" in t


def test_pdfview_empty(ctx):
    c, acc = ctx
    r = c.get(f"/statements/pdfview?account={acc}")
    assert r.status_code == 200 and "ไม่มีรายการ" in r.text
