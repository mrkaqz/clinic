"""QC round fixes: SCB manual-movement rules, editor/admin rules, closed-month re-runs, upload limits,
advance sign, param clamps, salary-in-future, PT name grouping."""
import datetime as dt

import pytest
from sqlalchemy import func, select

from app import db as appdb
from app.models import (Account, AccountKind, AccountTxn, BankTxn, ClassifyRule, DividendAdvance, MonthClose, Person,
                        PtEntry, Role, Salary, TxnClass, User)
from app.services import ledger
from app.services import statement_import as svc
from tests.conftest import csrf
from tests.test_statements import ctx, stmt, _user  # noqa: F401  (ctx fixture)

B = 100


def _acct(name):
    with appdb.SessionLocal() as s:
        return s.scalar(select(Account.id).where(Account.name == name))


def _post_expense(c, **kw):
    data = {"date": "2026-08-04", "amount": "2000", "txn_class": "internal", "csrf_token": csrf(c)}
    data.update({k: str(v) for k, v in kw.items()})
    return c.post("/expenses", data=data)


# ------------------------------------------------------------------ 1. no manual movements on SCB
def test_scb_account_rejected_and_hidden(admin_client):
    c = admin_client
    cash, scb = _acct("เงินสด"), _acct("SCB")
    r = _post_expense(c, account_id=scb, direction="out", txn_class="expense")
    assert r.status_code == 400 and "SCB" in r.text
    r = _post_expense(c, account_id=scb, direction="out", counter_account_id=cash)
    assert r.status_code == 400
    page = c.get("/expenses?ym=2569-08").text
    first_select = page.split('name="account_id"')[1].split("</select>")[0]
    assert "SCB" not in first_select and "เงินสด" in first_select
    with appdb.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(AccountTxn)) == 0


def test_cash_withdrawal_and_deposit_touch_cash_only(admin_client):
    c = admin_client
    cash, scb = _acct("เงินสด"), _acct("SCB")
    # withdrawal: cash +2000, SCB side comes from the statement only
    assert _post_expense(c, account_id=cash, direction="in", counter_account_id=scb).status_code == 303
    with appdb.SessionLocal() as s:
        r = ledger.month_report(s, 2026, 8)
        assert r.balance("cash").closing == 2000 * B and r.balance("scb").closing == 0
    # deposit: cash -500
    assert _post_expense(c, account_id=cash, direction="out", amount="500",
                         counter_account_id=scb).status_code == 303
    with appdb.SessionLocal() as s:
        r = ledger.month_report(s, 2026, 8)
        assert r.balance("cash").closing == 1500 * B and r.balance("scb").closing == 0
    # "in" with a non-SCB counter is still refused
    with appdb.SessionLocal() as s:
        other = Account(name="ธนาคารอื่น", kind=AccountKind.bank, opening_balance_satang=0,
                        opening_date=dt.date(2026, 1, 1))
        s.add(other)
        s.commit()
        oid = other.id
    assert _post_expense(c, account_id=cash, direction="in", counter_account_id=oid).status_code == 400
    # cash -> other bank keeps the mirror behaviour
    assert _post_expense(c, account_id=cash, direction="out", amount="300",
                         counter_account_id=oid).status_code == 303
    with appdb.SessionLocal() as s:
        r = ledger.month_report(s, 2026, 8)
        assert r.balance("cash").closing == 1200 * B
        assert [b for b in r.balances if b.name == "ธนาคารอื่น"][0].closing == 300 * B


def test_ledger_ignores_manual_rows_on_scb(admin_client):
    cash, scb = _acct("เงินสด"), _acct("SCB")
    with appdb.SessionLocal() as s:
        s.add(AccountTxn(account_id=scb, date=dt.date(2026, 8, 3), amount_satang=-700 * B,
                         txn_class=TxnClass.internal, counter_account_id=cash))
        s.commit()
        r = ledger.month_report(s, 2026, 8)
        assert r.balance("scb").closing == 0 and r.balance("cash").closing == 0


# ------------------------------------------------------------------ 2. rules: admin only
def test_editor_cannot_save_rule_but_admin_can_and_rerun_updates_matched(ctx, make_client):  # noqa: F811
    admin, acc = ctx
    with appdb.SessionLocal() as s:
        u = _user(s)
        svc.import_parsed(s, acc, stmt(), u)
        s.commit()
        odd = s.scalars(select(BankTxn).where(BankTxn.note == "ซื้อของแปลก").order_by(BankTxn.posted_at)).all()
        ids = [t.id for t in odd]
        n_rules = s.scalar(select(func.count()).select_from(ClassifyRule))
    editor = make_client(Role.editor)
    page = editor.get(f"/statements/txn/{ids[0]}/edit").text
    assert 'name="save_rule"' not in page
    assert 'name="save_rule"' in admin.get(f"/statements/txn/{ids[0]}/edit").text
    r = editor.post(f"/statements/txn/{ids[0]}", data={"txn_class": "expense", "category": "อื่นๆ",
                                                       "save_rule": "on", "csrf_token": csrf(editor)})
    assert r.status_code == 200
    with appdb.SessionLocal() as s:
        assert s.scalar(select(func.count()).select_from(ClassifyRule)) == n_rules
        assert s.get(BankTxn, ids[1]).txn_class == TxnClass.unclassified
    # admin creates the rule, then updates it: previously-matched row follows the update
    r = admin.post(f"/statements/txn/{ids[0]}", data={"txn_class": "expense", "category": "อื่นๆ",
                                                      "save_rule": "on", "csrf_token": csrf(admin)})
    assert r.status_code == 200
    with appdb.SessionLocal() as s:
        b = s.get(BankTxn, ids[1])
        assert b.category == "อื่นๆ" and b.rule_id
        rid = b.rule_id
    r = admin.post(f"/statements/txn/{ids[0]}", data={"txn_class": "expense", "category": "ค่าเช่า",
                                                      "save_rule": "on", "csrf_token": csrf(admin)})
    assert r.status_code == 200
    with appdb.SessionLocal() as s:
        b = s.get(BankTxn, ids[1])
        assert b.category == "ค่าเช่า" and b.rule_id == rid and not b.manually_set


# ------------------------------------------------------------------ 3. closed months on re-run
def _qr_row(s, acc, cls, attributed):
    t = BankTxn(account_id=acc, posted_at=dt.datetime(2026, 8, 1, 3, 10), code="X1", channel="MEWT",
                amount_satang=392000, balance_satang=392000, description="MaeManee*616 QR31/07",
                txn_class=cls, attributed_date=attributed, manually_set=False)
    s.add(t)
    s.flush()
    return t


@pytest.mark.parametrize("cls", [TxnClass.maemanee, TxnClass.unclassified])
def test_rerun_does_not_move_row_into_closed_month(ctx, cls):  # noqa: F811
    _, acc = ctx
    with appdb.SessionLocal() as s:
        t = _qr_row(s, acc, cls, dt.date(2026, 8, 1))
        s.add(MonthClose(year=2026, month=7))
        s.commit()
        tid = t.id
        assert svc.reapply_rules(s, _user(s)) == 0
        assert svc._apply_rules_to_unclassified(s) == 0
        s.commit()
        assert s.get(BankTxn, tid).attributed_date == dt.date(2026, 8, 1)
    # control: with July open the re-run does move it to 31/07
    with appdb.SessionLocal() as s:
        s.query(MonthClose).delete()
        s.commit()
        assert svc.reapply_rules(s, _user(s)) == 1
        s.commit()
        assert s.get(BankTxn, tid).attributed_date == dt.date(2026, 7, 31)


# ------------------------------------------------------------------ 4. upload body limit / csrf header
def test_upload_oversize_413_and_missing_length_411(ctx):  # noqa: F811
    c, acc = ctx
    tok = csrf(c)
    r = c.post("/statements/upload", content=b"x", headers={
        "content-type": "multipart/form-data; boundary=b", "content-length": str(11 * 1024 * 1024),
        "x-csrf-token": tok})
    assert r.status_code == 413

    def gen():  # no Content-Length (chunked)
        yield b"--b--\r\n"

    r = c.post("/statements/upload", content=gen(), headers={
        "content-type": "multipart/form-data; boundary=b", "x-csrf-token": tok})
    assert r.status_code == 411
    # limit runs before auth: even an anonymous oversize request is refused on size first
    from fastapi.testclient import TestClient
    anon = TestClient(c.app, follow_redirects=False)
    r = anon.post("/statements/upload", content=b"x", headers={
        "content-type": "multipart/form-data; boundary=b", "content-length": str(11 * 1024 * 1024)})
    assert r.status_code == 413


def test_upload_csrf_via_header_only(ctx):  # noqa: F811
    c, acc = ctx
    r = c.post("/statements/upload", data={"account_id": acc},
               files={"file": ("a.pdf", b"not a pdf", "application/pdf")}, headers={"x-csrf-token": csrf(c)})
    assert r.status_code == 400 and "PDF" in r.text
    r = c.post("/statements/upload", data={"account_id": acc},
               files={"file": ("a.pdf", b"not a pdf", "application/pdf")}, headers={"x-csrf-token": "bad"})
    assert r.status_code == 403
    page = c.get("/statements").text
    assert 'hx-post="/statements/upload"' in page and 'hx-encoding="multipart/form-data"' in page


# ------------------------------------------------------------------ 5. nits
def test_credit_row_never_creates_advance(ctx):  # noqa: F811
    _, acc = ctx
    with appdb.SessionLocal() as s:
        nat = s.scalar(select(Person.id).where(Person.display_name == "แนท"))
        t = BankTxn(account_id=acc, posted_at=dt.datetime(2026, 8, 2, 10), amount_satang=500000,
                    balance_satang=500000, txn_class=TxnClass.advance_dividend, person_id=nat,
                    attributed_date=dt.date(2026, 8, 2))
        d = BankTxn(account_id=acc, posted_at=dt.datetime(2026, 8, 3, 10), amount_satang=-700000,
                    balance_satang=-200000, txn_class=TxnClass.advance_dividend, person_id=nat,
                    attributed_date=dt.date(2026, 8, 3))
        s.add_all([t, d])
        s.flush()
        svc.sync_advance(s, t)
        svc.sync_advance(s, d)
        s.flush()
        advs = s.scalars(select(DividendAdvance)).all()
        assert [(a.bank_txn_id, a.amount_satang) for a in advs] == [(d.id, 700000)]
        d.amount_satang = 700000  # turned into a credit -> link removed
        svc.sync_advance(s, d)
        s.flush()
        assert s.scalar(select(func.count()).select_from(DividendAdvance)) == 0


@pytest.mark.parametrize("path", [
    "/today?date=0001-01-01", "/today?date=9999-12-31", "/expenses?ym=9999-01", "/payroll?ym=1000-05",
    "/summary?ym=2900-01", "/ot?ym=0100-01", "/today/month?ym=9999-12", "/dividends?year=99999",
    "/yearly?year=99999", "/yearly?year=100",
])
def test_out_of_range_params_are_400(admin_client, path):
    r = admin_client.get(path)
    assert r.status_code == 400, path
    assert "text/html" in r.headers["content-type"]


def test_garbage_params_still_fall_back(admin_client):
    for path in ("/expenses?ym=abc", "/today?date=oops", "/summary?year=2569&month=13"):
        assert admin_client.get(path).status_code == 200, path


def test_salary_not_charged_for_future_months(admin_client, monkeypatch):
    with appdb.SessionLocal() as s:
        nat = s.scalar(select(Person.id).where(Person.display_name == "แนท"))
        s.add(Salary(year_be=2569, person_id=nat, monthly_amount_satang=10000 * B))
        s.commit()
        monkeypatch.setattr(ledger, "today_bkk", lambda: dt.date(2026, 8, 15))
        assert ledger.month_report(s, 2026, 8).payroll.total == 10000 * B   # current month keeps salary
        assert ledger.month_report(s, 2026, 7).payroll.total == 10000 * B
        sep = ledger.month_report(s, 2026, 9)                               # starts after today
        assert sep.payroll.total == 0
        assert sum(x.amount for v in ledger.payroll_details(sep).values() for x in v) == 0


def test_pt_names_grouped_by_normalized_name(admin_client):
    with appdb.SessionLocal() as s:
        s.add_all([PtEntry(date=dt.date(2026, 8, 1), worker_name="Fah", amount_satang=100 * B),
                   PtEntry(date=dt.date(2026, 8, 5), worker_name="  fah ", amount_satang=200 * B),
                   PtEntry(date=dt.date(2026, 8, 9), worker_name="FAH  Lee", amount_satang=50 * B),
                   PtEntry(date=dt.date(2026, 8, 10), worker_name="fah   lee", amount_satang=50 * B)])
        s.commit()
        rep = ledger.month_report(s, 2026, 8)
        pts = {ln.key: ln.pt_total for ln in rep.payroll.lines if ln.key in ("fah", "fah lee", "Fah")}
        assert pts == {"fah": 300 * B, "fah lee": 100 * B}  # most recent spelling, whitespace collapsed
        det = ledger.payroll_details(rep)
        assert sum(x.amount for x in det["fah"]) == 300 * B
