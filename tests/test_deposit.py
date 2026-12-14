"""Cash-deposit-into-SCB shortcut on the expenses page (synthetic data)."""
import datetime as dt

from sqlalchemy import select

from app import db as appdb
from app.models import Account, AccountKind, AccountTxn, BankTxn, MonthClose, Role, TxnClass
from app.routers.expenses import _unmatched_c1
from app.services import ledger
from tests.conftest import csrf


def _c1(amount=500000, day=5):
    with appdb.SessionLocal() as s:
        scb = s.scalar(select(Account).where(Account.kind == AccountKind.scb))
        b = BankTxn(account_id=scb.id, posted_at=dt.datetime(2026, 8, day, 10, 0), code="C1", amount_satang=amount,
                    balance_satang=amount, txn_class=TxnClass.internal, attributed_date=dt.date(2026, 8, day))
        s.add(b)
        s.commit()
        return b.id


def _report():
    with appdb.SessionLocal() as s:
        rep = ledger.month_report(s, 2026, 8)
        return rep.profit.profit, rep.balance("cash").closing


def _post(c, **kw):
    return c.post("/expenses/deposit", data={"csrf_token": csrf(c), **kw})


def test_deposit_from_c1_row(make_client):
    c = make_client(Role.editor)
    bid = _c1()
    before_profit, before_cash = _report()
    assert f'name="bank_txn_id" value="{bid}"' in c.get("/expenses?ym=2569-08").text
    assert _post(c, bank_txn_id=str(bid)).status_code == 303
    with appdb.SessionLocal() as s:
        t = s.scalar(select(AccountTxn))
        cash = s.scalar(select(Account).where(Account.kind == AccountKind.cash))
        scb = s.scalar(select(Account).where(Account.kind == AccountKind.scb))
        assert (t.account_id, t.amount_satang, t.txn_class, t.counter_account_id, t.bank_txn_id, t.date) == (
            cash.id, -500000, TxnClass.internal, scb.id, bid, dt.date(2026, 8, 5))
        assert _unmatched_c1(s, dt.date(2026, 8, 1), dt.date(2026, 8, 31)) == []
    profit, cash_close = _report()
    assert profit == before_profit and cash_close == before_cash - 500000
    assert f'name="bank_txn_id" value="{bid}"' not in c.get("/expenses?ym=2569-08").text
    # second click on the same row is refused
    assert _post(c, bank_txn_id=str(bid)).status_code == 400
    with appdb.SessionLocal() as s:
        assert len(list(s.scalars(select(AccountTxn)))) == 1


def test_manual_deposit_then_match_via_edit(make_client):
    c = make_client(Role.editor)
    assert _post(c, date="2026-08-07", amount="1,200.50").status_code == 303
    with appdb.SessionLocal() as s:
        t = s.scalar(select(AccountTxn))
        assert t.amount_satang == -120050 and t.bank_txn_id is None and t.txn_class == TxnClass.internal
        tid, cash_id, scb_id = t.id, t.account_id, t.counter_account_id
    bid = _c1(120050, 7)
    r = c.post(f"/expenses/{tid}", data={
        "csrf_token": csrf(c), "account_id": str(cash_id), "date": "2026-08-07", "direction": "out", "amount": "1200.50",
        "txn_class": "internal", "counter_account_id": str(scb_id), "bank_txn_id": str(bid)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        assert s.get(AccountTxn, tid).bank_txn_id == bid
    assert _post(c, date="2026-08-07", amount="0").status_code == 400


def test_deposit_permissions(admin_client, make_client):
    v = make_client(Role.viewer)
    assert _post(v, date="2026-08-07", amount="100").status_code == 403
    with appdb.SessionLocal() as s:
        s.add(MonthClose(year=2026, month=8))
        s.commit()
    bid = _c1()
    ed = make_client(Role.editor)
    assert _post(ed, bank_txn_id=str(bid)).status_code == 403
    assert "/expenses/deposit" not in ed.get("/expenses?ym=2569-08").text
    assert "/expenses/deposit" in admin_client.get("/expenses?ym=2569-08").text
    assert _post(admin_client, bank_txn_id=str(bid)).status_code == 303


def _acct(**kw):
    with appdb.SessionLocal() as s:
        a = Account(**kw)
        s.add(a)
        s.commit()
        return a.id


def test_deposit_bad_inputs(make_client, monkeypatch):
    c = make_client(Role.editor)
    with appdb.SessionLocal() as s:
        scb = s.scalar(select(Account).where(Account.kind == AccountKind.scb)).id
    ok = {"date": "2026-08-07", "amount": "100"}
    assert _post(c, cash_account_id=str(scb), **ok).status_code == 400  # SCB as cash
    dead = _acct(name="old", kind=AccountKind.cash, active=False)
    assert _post(c, cash_account_id=str(dead), **ok).status_code == 400
    with appdb.SessionLocal() as s:
        cash = s.scalar(select(Account).where(Account.kind == AccountKind.cash, Account.active.is_(True))).id
        b_other = BankTxn(account_id=scb, posted_at=dt.datetime(2026, 8, 6, 9), code="X1", amount_satang=100,
                          balance_satang=100, txn_class=TxnClass.internal, attributed_date=dt.date(2026, 8, 6))
        b_cls = BankTxn(account_id=scb, posted_at=dt.datetime(2026, 8, 6, 10), code="C1", amount_satang=100,
                        balance_satang=200, txn_class=TxnClass.unclassified, attributed_date=dt.date(2026, 8, 6))
        s.add_all([b_other, b_cls])
        s.commit()
        ids = [b_other.id, b_cls.id]
    for bad in [str(ids[0]), str(ids[1]), "abc", "99999"]:
        assert _post(c, bank_txn_id=bad).status_code == 400, bad
    # row on a non-SCB account is refused
    other = _acct(name="bank2", kind=AccountKind.bank)
    with appdb.SessionLocal() as s:
        row = BankTxn(account_id=other, posted_at=dt.datetime(2026, 8, 8, 9), code="C1", amount_satang=100,
                      balance_satang=100, txn_class=TxnClass.internal, attributed_date=dt.date(2026, 8, 8))
        s.add(row)
        s.commit()
        rid = row.id
    assert _post(c, bank_txn_id=str(rid)).status_code == 400
    # two active cash accounts, no choice -> 400; with a choice -> ok
    _acct(name="cash2", kind=AccountKind.cash)
    assert _post(c, **ok).status_code == 400
    assert _post(c, cash_account_id=str(cash), **ok).status_code == 303
    with appdb.SessionLocal() as s:
        assert len(list(s.scalars(select(AccountTxn)))) == 1


def test_unique_index_and_integrity_error(make_client, monkeypatch):
    c = make_client(Role.editor)
    bid = _c1()
    assert _post(c, bank_txn_id=str(bid)).status_code == 303
    from app.routers import expenses
    monkeypatch.setattr(expenses, "_parse", lambda db, form, keep=None: {
        "account_id": 1, "date": dt.date(2026, 8, 5), "amount_satang": -1, "txn_class": TxnClass.internal,
        "category": None, "person_id": None, "counter_account_id": 2, "bank_txn_id": bid, "note": None})
    assert _post(c, bank_txn_id=str(bid)).status_code == 400  # DB rejects the duplicate match
    with appdb.SessionLocal() as s:
        assert len(list(s.scalars(select(AccountTxn)))) == 1
