"""ledger adapter: synthetic month -> month/quarter/year reports (all numbers are made up)."""
import datetime as dt

import pytest
from sqlalchemy import select

from app import db as appdb
from app.models import (Account, AccountKind, AccountTxn, BankTxn, CashCount, DailyIncome, DividendAdvance, LoyverseDaily,
                        OtEntry, Person, PtEntry, Salary, SurgeryEntry, TxnClass, UsEntry)
from app.services import ledger

B = 100  # satang per baht


def D(day, month=8, year=2026):
    return dt.date(year, month, day)


@pytest.fixture(autouse=True)
def _far_future_today(monkeypatch):
    """Salary is only charged up to the current month; pin 'today' so these synthetic months all count."""
    monkeypatch.setattr(ledger, "today_bkk", lambda: dt.date(2030, 1, 1))


@pytest.fixture
def s(admin_client):
    with appdb.SessionLocal() as session:
        yield session


def ids(s):
    return {p.display_name: p.id for p in s.scalars(select(Person))}


def accts(s):
    return {a.name: a for a in s.scalars(select(Account))}


def bank(s, scb, when, amount, bal, cls, attributed=None, code=None, category=None):
    row = BankTxn(account_id=scb.id, posted_at=when, amount_satang=amount * B, balance_satang=bal * B,
                  txn_class=cls, attributed_date=attributed or when.date(), code=code, category=category)
    s.add(row)
    s.flush()
    return row


def build_august(s):
    p, a = ids(s), accts(s)
    s.add_all([Salary(year_be=2569, person_id=p["แนท"], monthly_amount_satang=10000 * B),
               Salary(year_be=2569, person_id=p["โก้"], monthly_amount_satang=6000 * B)])
    s.add_all([DailyIncome(date=D(1), total_satang=10000 * B), DailyIncome(date=D(2), total_satang=5000 * B)])
    s.add_all([SurgeryEntry(date=D(1), operator_person_id=p["แนท"], amount_satang=3000 * B),
               SurgeryEntry(date=D(2), operator_person_id=p["บี"], amount_satang=2000 * B),
               UsEntry(date=D(1), amount_satang=1000 * B)])
    s.add_all([LoyverseDaily(date=D(1), cash_satang=4000 * B), LoyverseDaily(date=D(2), cash_satang=3000 * B)])
    s.add_all([OtEntry(date=D(1), person_id=p["โก้"], amount_satang=500 * B),
               OtEntry(date=D(2), person_id=p["โก้"], amount_satang=-200 * B),
               PtEntry(date=D(1), worker_name="ฟ้า", amount_satang=400 * B),
               PtEntry(date=D(2), worker_name="ฟ้า", amount_satang=800 * B)])
    t = dt.datetime
    scb = a["SCB"]
    bank(s, scb, t(2026, 8, 1, 20), 1000, 1000, TxnClass.customer_transfer)
    bank(s, scb, t(2026, 8, 2, 3), 5000, 6000, TxnClass.maemanee, attributed=D(1))
    bank(s, scb, t(2026, 8, 2, 10), 2000, 8000, TxnClass.internal, code="C1")
    bank(s, scb, t(2026, 8, 2, 12), -200, 7800, TxnClass.refund)
    bank(s, scb, t(2026, 8, 3, 9), -1500, 6300, TxnClass.expense, attributed=D(2), category="ค่ายา/เวชภัณฑ์")
    bank(s, scb, t(2026, 8, 3, 10), -1000, 5300, TxnClass.payroll)
    bank(s, scb, t(2026, 8, 3, 11), -100, 5200, TxnClass.unclassified)
    s.add_all([AccountTxn(account_id=a["เงินสด"].id, date=D(2), amount_satang=-300 * B,
                          txn_class=TxnClass.expense, category="ค่าเช่า"),
               AccountTxn(account_id=a["เงินสด"].id, date=D(2), amount_satang=-2000 * B,
                          txn_class=TxnClass.internal, counter_account_id=scb.id),
               CashCount(date=D(2), counted_satang=4700 * B)])
    s.commit()


def test_month_report_august(s):
    build_august(s)
    p = ids(s)
    r = ledger.month_report(s, 2026, 8)
    # keyed income & breakdown
    assert r.income == 15000 * B and r.surgery_total == 5000 * B and r.us_total == 1000 * B
    d1, d2, d3 = r.day(D(1)), r.day(D(2)), r.day(D(3))
    assert d1.treatment == 6000 * B and d1.surgery_by_doctor == {p["แนท"]: 3000 * B}
    # payroll (per person) — salary + surgery + US + OT + PT
    pl = r.payroll
    assert pl.line(p["แนท"]).total == 10950 * B   # 10000 + 600 + 250 + 100
    assert pl.line(p["บี"]).total == 1000 * B     # 400 + 600
    assert pl.line(p["โก้"]).total == 6850 * B    # 6000 + 300 + 150 + 100 + (500-200)
    assert pl.line("ฟ้า").pt_total == 1200 * B and pl.total == 20000 * B
    assert r.shop_surgery_share == 3500 * B
    # expenses: bank expense + manual expense; payroll/internal/refund/unclassified excluded
    assert r.expenses_by_category == {"ค่ายา/เวชภัณฑ์": 1500 * B, "ค่าเช่า": 300 * B}
    assert r.refunds == 200 * B
    assert r.profit.profit == (15000 - 200 - 1800 - 20000) * B
    # recon
    assert d1.recon.actual == 10000 * B and d1.diff == 0 and d1.status == "ok"
    assert d1.maemanee == 5000 * B and d1.transfers == 1000 * B
    assert d2.refunds == 200 * B and d2.diff == -2200 * B and d2.status == "ok"
    assert d3.status == "pending_statement" and d3.keyed is None
    assert r.recon_diff == -2200 * B
    assert r.unclassified_count == 1
    # balances
    cash, scb = r.balance("cash"), r.balance("scb")
    assert (cash.opening, cash.inflow, cash.outflow, cash.closing) == (0, 7000 * B, 2300 * B, 4700 * B)
    assert cash.last_count.counted == 4700 * B and cash.last_count.count_diff == 0
    assert scb.closing == 5200 * B == scb.statement_closing and not scb.statement_mismatch
    # roll-over into September
    sep = ledger.month_report(s, 2026, 9)
    assert sep.balance("cash").opening == 4700 * B and sep.balance("scb").opening == 5200 * B
    assert sep.payroll.total == 16000 * B and sep.profit.profit == -16000 * B
    # payroll drill-down sums to the line total
    det = ledger.payroll_details(r)
    for ln in pl.lines:
        assert sum(x.amount for x in det[ln.key]) == ln.total


def test_scb_mismatch_flag_and_missing_statement_not_pending(s):
    build_august(s)
    scb = accts(s)["SCB"]
    scb.opening_balance_satang = 100 * B
    s.commit()
    r = ledger.month_report(s, 2026, 8)
    assert r.balance("scb").statement_mismatch is True
    # without any SCB rows every empty-Mae-Manee day is pending
    s.query(BankTxn).delete()
    s.commit()
    assert ledger.month_report(s, 2026, 8).day(D(2)).status == "pending_statement"


def test_transfer_to_non_scb_counter_is_mirrored(s):
    a = accts(s)
    other = Account(name="ธนาคารอื่น", kind=AccountKind.bank, opening_balance_satang=0,
                    opening_date=D(1, 1))
    s.add(other)
    s.flush()
    s.add(AccountTxn(account_id=other.id, date=D(5), amount_satang=-500 * B, txn_class=TxnClass.internal,
                     counter_account_id=a["เงินสด"].id))
    s.commit()
    r = ledger.month_report(s, 2026, 8)
    assert r.balance("cash").closing == 500 * B
    assert [b for b in r.balances if b.name == "ธนาคารอื่น"][0].closing == -500 * B


def test_quarter_dividends_with_advances(s):
    p, a = ids(s), accts(s)
    s.add(DailyIncome(date=D(10, 1, 2027), total_satang=100000 * B))
    bt = BankTxn(account_id=a["SCB"].id, posted_at=dt.datetime(2027, 1, 10, 9), amount_satang=-5000 * B,
                              balance_satang=0, txn_class=TxnClass.advance_dividend, person_id=p["แนท"],
                              attributed_date=D(10, 1, 2027))
    s.add(bt)
    s.flush()
    s.add(DividendAdvance(date=D(10, 1, 2027), person_id=p["แนท"], amount_satang=5000 * B, bank_txn_id=bt.id))
    t = AccountTxn(account_id=a["เงินสด"].id, date=D(20, 2, 2027), amount_satang=-12000 * B,
                   txn_class=TxnClass.advance_dividend, person_id=p["บี"])
    s.add(t)
    s.flush()
    ledger.sync_dividend_advance(s, t)
    s.commit()
    adv = s.scalar(select(DividendAdvance).where(DividendAdvance.account_txn_id == t.id))
    assert adv.amount_satang == 12000 * B and adv.person_id == p["บี"]
    ledger.sync_dividend_advance(s, t)  # idempotent
    assert len(s.scalars(select(DividendAdvance)).all()) == 2

    q = ledger.quarter_report(s, 2027, 1)
    lines = {ln.person: ln for ln in q.dividends.lines}
    assert q.profit == 100000 * B and q.dividends.pool == 100000 * B
    assert lines[p["แนท"]].share == 70000 * B and lines[p["แนท"]].advance == 5000 * B
    assert lines[p["แนท"]].payable == 65000 * B and not lines[p["แนท"]].overdrawn
    assert lines[p["บี"]].payable == -2000 * B and lines[p["บี"]].overdrawn
    assert {x.source for x in q.advances} == {"bank", "manual"}
    # q2 is independent: no carry-forward of the overdraft
    q2 = ledger.quarter_report(s, 2027, 2)
    assert q2.dividends.pool == 0 and all(ln.advance == 0 for ln in q2.dividends.lines)

    # switching the class away removes the advance
    t.txn_class = TxnClass.expense
    ledger.sync_dividend_advance(s, t)
    s.commit()
    assert len(s.scalars(select(DividendAdvance)).all()) == 1


def test_year_report_totals(s):
    build_august(s)
    y = ledger.year_report(s, 2569)
    assert len(y.months) == 12 and len(y.quarters) == 4
    assert y.total("income") == 15000 * B
    assert y.total("profit") == (-7000 - 11 * 16000) * B
    assert y.quarters[2].profit == (-16000 - 7000 - 16000) * B and y.quarters[2].dividends.pool == 0
