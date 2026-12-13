"""Tests for app.services.calc (pure engine). Golden: workbook sheet 'ส.ค.' (Aug 2569)."""
import datetime as dt
import json
from fractions import Fraction as F
from pathlib import Path

import pytest

from app.services import calc
from app.services.calc import SHOP

FIXTURE = Path(__file__).parent / "fixtures" / "aug2569.json"
NAT, BEE, KO = 1, 2, 3
SURGERY_SPLITS = {
    NAT: {SHOP: 7000, NAT: 2000, KO: 1000},
    BEE: {SHOP: 7000, BEE: 2000, NAT: 500, KO: 500},
}
US_SPLIT = {NAT: 2500, BEE: 6000, KO: 1500, SHOP: 0}
PARTNERS = {NAT: 7000, BEE: 1000, KO: 2000}


# ------------------------------------------------------------------ golden (Excel formulas in plain Python)
@pytest.fixture(scope="module")
def aug():
    if not FIXTURE.exists():
        pytest.skip("private golden fixture aug2569.json not present")
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def excel_expected(aug):
    """Evaluate the workbook's formulas exactly (Fractions, satang) from the raw inputs."""
    days = aug["days"]
    s = lambda k: sum(d[k] for d in days)  # noqa: E731
    D, E, K = s("surgery_nat"), s("surgery_bee"), s("us")
    exp = {
        "F": F(7, 10) * D + F(7, 10) * E,           # ร้าน
        "G": F(2, 10) * D + F(5, 100) * E,          # หมอแนท
        "H": F(2, 10) * E,                          # หมอบี
        "I": F(1, 10) * D + F(5, 100) * E,          # พี่โก้
        "L": F(25, 100) * K, "M": F(6, 10) * K, "N": F(15, 100) * K,
        "BA": s("ot_nat"), "BB": s("ot_ko"), "BC": s("pt"),
        "Q36": s("total"), "P36": s("offsite"), "O36": s("petshop"),
    }
    exp["Q37"] = exp["Q36"] - exp["P36"]
    exp["V60"] = sum(e["amount"] for e in aug["expenses"])
    sal = aug["salaries"]
    exp["AG4"] = sal["nat"] + exp["G"] + exp["L"] + exp["BA"]   # หมอแนท
    exp["AG5"] = sal["bee"] + exp["H"] + exp["M"]               # หมอบี
    exp["AG6"] = exp["BC"]                                      # PT
    exp["AG7"] = sal["ko"] + exp["I"] + exp["N"] + exp["BB"]    # พี่โก้
    exp["AG8"] = exp["AG4"] + exp["AG5"] + exp["AG6"] + exp["AG7"]
    exp["AA17"] = exp["Q37"] - exp["V60"] - exp["AG8"]
    for k, v in exp.items():
        assert F(v).denominator == 1, f"{k} not whole satang"
        exp[k] = int(v)
    return exp


def test_golden_aug_2569(aug):
    x = excel_expected(aug)
    days = aug["days"]

    entries = [(NAT, d["surgery_nat"]) for d in days if d["surgery_nat"]] + \
              [(BEE, d["surgery_bee"]) for d in days if d["surgery_bee"]]
    surg = calc.surgery_shares(entries, SURGERY_SPLITS)
    assert surg[SHOP] == x["F"]
    assert surg.get(NAT, 0) == x["G"] and surg.get(BEE, 0) == x["H"] and surg.get(KO, 0) == x["I"]
    assert sum(surg.values()) == sum(a for _, a in entries)

    us = calc.us_shares([d["us"] for d in days if d["us"]], US_SPLIT)
    assert (us[NAT], us[BEE], us[KO]) == (x["L"], x["M"], x["N"])
    assert us[SHOP] == 0

    ot = [(NAT, d["ot_nat"]) for d in days if d["ot_nat"]] + [(KO, d["ot_ko"]) for d in days if d["ot_ko"]]
    pt = [("PT", d["pt"]) for d in days if d["pt"]]
    assert sum(a for k, a in ot if k == NAT) == x["BA"]
    assert sum(a for k, a in ot if k == KO) == x["BB"]
    assert sum(a for _, a in pt) == x["BC"]

    sal = aug["salaries"]
    people = [
        calc.PayrollPerson(NAT, "หมอแนท", sal["nat"]),
        calc.PayrollPerson(BEE, "หมอบี", sal["bee"]),
        calc.PayrollPerson("PT", "PT", 0, part_time=True),
        calc.PayrollPerson(KO, "พี่โก้", sal["ko"]),
    ]
    pay = calc.payroll(people, surg, us, ot, pt)
    assert pay.line(NAT).total == x["AG4"]
    assert pay.line(BEE).total == x["AG5"]
    assert pay.line("PT").total == x["AG6"] and pay.line("PT").pt_total == x["BC"]
    assert pay.line(KO).total == x["AG7"]
    assert pay.total == x["AG8"]
    assert pay.line(KO).ot_total == x["BB"] and pay.line(KO).ot_total < 0  # leave deductions

    # income: Q37 = Q36 - P36 (off-site excluded, Petshop stays in Q); refunds ("คืน...") split out of V60
    daily = [d["total"] - d["offsite"] for d in days]
    refunds = sum(e["amount"] for e in aug["expenses"] if (e["note"] or "").startswith("คืน"))
    expenses = {"ค่ายา": 0, "อื่นๆ": 0}
    for e in aug["expenses"]:
        if (e["note"] or "").startswith("คืน"):
            continue
        expenses["ค่ายา" if "ค่ายา" in (e["note"] or "") else "อื่นๆ"] += e["amount"]
    mp = calc.monthly_profit(daily, refunds, {}, expenses, pay, shop_surgery_share=surg[SHOP])
    assert mp.income == x["Q37"]
    assert refunds == 115000 + 50000
    assert mp.expenses_total + mp.customer_refunds == x["V60"]
    assert mp.payroll_total == x["AG8"]
    assert mp.profit == x["AA17"]
    assert mp.shop_surgery_share == x["F"]

    # รักษา column: C36 = Q - J - K - O - P  (J = F+G+H+I = surgery total)
    treat = sum(
        calc.treatment_income(d["total"], d["surgery_nat"] + d["surgery_bee"], d["us"]).amount
        - d["petshop"] - d["offsite"] for d in days)
    j = x["F"] + x["G"] + x["H"] + x["I"]
    assert treat == x["Q36"] - j - sum(d["us"] for d in days) - x["O36"] - x["P36"]


# ------------------------------------------------------------------ rounding & splits
def test_round_div_half_up_and_symmetric():
    assert calc.round_div(5, 10) == 1 and calc.round_div(4, 10) == 0 and calc.round_div(15, 10) == 2
    assert calc.round_div(-5, 10) == -1 and calc.round_div(-4, 10) == 0 and calc.round_div(-15, 10) == -2
    assert calc.apply_bp(1, 5000) == 1       # 0.5 satang -> 1
    assert calc.apply_bp(-1, 5000) == -1


def test_split_residual_goes_to_shop_and_sums_exactly():
    # 101 satang: nat 20% = 20.2 -> 20, ko 10% = 10.1 -> 10, shop gets the residual (71, not 70.7->71 by luck)
    parts = calc.split_amount(101, SURGERY_SPLITS[NAT])
    assert parts == {SHOP: 71, NAT: 20, KO: 10}
    for amount in range(0, 400):
        for split in SURGERY_SPLITS.values():
            assert sum(calc.split_amount(amount, split).values()) == amount


def test_split_odd_satang_bee():
    # 1 satang: 20%->0, 5%->0, 5%->0 => all residual to SHOP
    assert calc.split_amount(1, SURGERY_SPLITS[BEE]) == {SHOP: 1, BEE: 0, NAT: 0, KO: 0}
    # 10 satang: bee 2, nat 0.5->1, ko 0.5->1, shop = 6 (not 7)
    assert calc.split_amount(10, SURGERY_SPLITS[BEE]) == {SHOP: 6, BEE: 2, NAT: 1, KO: 1}


def test_surgery_shares_rounds_per_entry_then_sums():
    # two 10-satang entries by bee: per-entry rounding (nat 1+1) differs from rounding the total (1)
    out = calc.surgery_shares([(BEE, 10), (BEE, 10)], SURGERY_SPLITS)
    assert out[NAT] == 2 and out[KO] == 2 and out[BEE] == 4 and out[SHOP] == 12
    assert calc.surgery_shares([calc.SurgeryEntry(NAT, 1000)], SURGERY_SPLITS) == {SHOP: 700, NAT: 200, KO: 100}
    with pytest.raises(KeyError):
        calc.surgery_shares([(99, 1)], SURGERY_SPLITS)


def test_split_must_sum_to_100():
    with pytest.raises(ValueError):
        calc.split_amount(100, {SHOP: 7000, NAT: 2000})


def test_us_residual_to_largest_when_shop_zero():
    # 3 satang: nat .75->1, ko .45->0, bee (largest) gets residual 2 (not 1.8->2 by luck)
    out = calc.us_shares(3, US_SPLIT)
    assert sum(out.values()) == 3 and out[SHOP] == 0
    assert out == {NAT: 1, BEE: 2, KO: 0, SHOP: 0}
    # 1 satang: everything rounds to 0 except residual -> bee (largest)
    assert calc.us_shares(1, US_SPLIT) == {NAT: 0, BEE: 1, KO: 0, SHOP: 0}
    assert calc.us_shares(10000, US_SPLIT) == {NAT: 2500, BEE: 6000, KO: 1500, SHOP: 0}


def test_us_residual_to_shop_when_shop_has_share():
    out = calc.us_shares(101, {NAT: 5000, SHOP: 5000})
    assert out == {NAT: 51, SHOP: 50} and sum(out.values()) == 101


def test_treatment_income_flag():
    t = calc.treatment_income(10000, 3000, 1000)
    assert t.amount == 6000 and not t.negative
    t = calc.treatment_income(2000, 3000, 1000)
    assert t.amount == -2000 and t.negative


# ------------------------------------------------------------------ payroll
def test_payroll_basic_and_pt_aggregation():
    people = [calc.PayrollPerson(NAT, "แนท", 3000000), calc.PayrollPerson("A", "A", 0, True),
              calc.PayrollPerson("B", "B", 0, True)]
    res = calc.payroll(people, {SHOP: 5, NAT: 100}, {NAT: 50}, [(NAT, 80000), (NAT, -33200)],
                       [("A", 190000), ("A", 100000), ("B", 50000)])
    assert res.line(NAT).total == 3000000 + 100 + 50 + 46800
    assert res.line("A").pt_total == 290000 and res.line("B").total == 50000
    assert res.total == sum(l.total for l in res.lines)
    with pytest.raises(KeyError):
        calc.payroll(people, {99: 1}, {})
    with pytest.raises(KeyError):
        calc.payroll(people, {}, {}, [("ghost", 1)])


# ------------------------------------------------------------------ daily recon
def test_daily_recon_ok_and_diff():
    r = calc.daily_recon(10000, loyverse_cash=4000, maemanee=5000, customer_transfers=1500, customer_refunds=500)
    assert r.actual == 10000 and r.diff == 0 and r.status == "ok" and not r.flags
    r = calc.daily_recon(10000, loyverse_cash=3000, maemanee=5000)
    assert r.diff == -2000


def test_daily_recon_pending_statement_and_missing_total():
    r = calc.daily_recon(10000, loyverse_cash=4000, maemanee=None, statement_covers_next_day=False)
    assert calc.ReconFlag.PENDING_STATEMENT in r.flags and r.status == "pending_statement"
    # statement covering next day imported and no QR row -> just 0, no flag
    r = calc.daily_recon(4000, loyverse_cash=4000, maemanee=None, statement_covers_next_day=True)
    assert r.status == "ok" and r.diff == 0
    r = calc.daily_recon(None, loyverse_cash=4000, maemanee=100)
    assert r.status == "missing_total" and r.diff is None and r.actual == 4100


def test_recon_month_diff_skips_pending_and_missing():
    days = [calc.daily_recon(100, 90, 0), calc.daily_recon(100, 120, 0),
            calc.daily_recon(100, 0, None, statement_covers_next_day=False), calc.daily_recon(None, 5, 0)]
    assert calc.recon_month_diff(days) == -10 + 20


# ------------------------------------------------------------------ monthly profit
def test_monthly_profit_breakdown():
    mp = calc.monthly_profit([100000, 200000], 5000, {"ค่ายา": 30000}, {"ค่ายา": 10000, "เช่า": 20000}, 100000,
                             70000)
    assert mp.income == 300000 and mp.expenses_by_category == {"ค่ายา": 40000, "เช่า": 20000}
    assert mp.expenses_total == 60000 and mp.profit == 300000 - 5000 - 60000 - 100000
    assert mp.shop_surgery_share == 70000


# ------------------------------------------------------------------ dividends
def test_dividends_profit_quarter_and_rounding_residual():
    q = calc.quarter_dividends(2569, 3, [100001, 0, 0], PARTNERS, {})
    shares = {l.person: l.share for l in q.lines}
    assert sum(shares.values()) == 100001 and q.pool == 100001
    # residual goes to the largest partner (NAT)
    assert shares[BEE] == 10000 and shares[KO] == 20000 and shares[NAT] == 70001


def test_dividends_loss_quarter_pool_zero():
    q = calc.quarter_dividends(2569, 1, [-500000, 100000, 50000], PARTNERS, {})
    assert q.quarter_profit == -350000 and q.pool == 0
    assert all(l.share == 0 and l.payable == 0 and not l.overdrawn for l in q.lines)


def test_dividends_overdrawn_and_no_carry_forward():
    q = calc.quarter_dividends(2569, 3, [1000000, 0, 0], PARTNERS, {BEE: 150000, NAT: 100000})
    by = {l.person: l for l in q.lines}
    assert by[BEE].share == 100000 and by[BEE].payable == -50000 and by[BEE].overdrawn
    assert by[NAT].payable == 600000 and not by[NAT].overdrawn
    # next quarter is independent: no carry of BEE's overdraft nor of a prior loss
    q2 = calc.quarter_dividends(2569, 4, [1000000, 0, 0], PARTNERS, {})
    assert {l.person: l.payable for l in q2.lines} == {NAT: 700000, BEE: 100000, KO: 200000}
    with pytest.raises(KeyError):
        calc.quarter_dividends(2569, 3, [1, 1, 1], PARTNERS, {99: 5})
    with pytest.raises(ValueError):
        calc.quarter_dividends(2569, 3, [1, 1, 1], {NAT: 9000}, {})


# ------------------------------------------------------------------ balances
def d(n):
    return dt.date(2026, 8, n)


def test_account_balances_roll_over_and_count_diff():
    m = [calc.cash_movement(d(1), loyverse_cash=10000, cash_expenses=2000, deposits_to_bank=3000, counted=5000),
         calc.cash_movement(d(3), loyverse_cash=1000, counted=6100),
         calc.DayMovement(d(3), inflow=500)]
    month = calc.account_balances(20000, m, days=[d(1), d(2), d(3)])
    assert [b.closing for b in month.days] == [25000, 25000, 26500]
    assert month.days[0].opening == 20000 and month.days[1].opening == 25000
    assert month.days[0].count_diff == 5000 - 25000
    assert month.days[1].count_diff is None
    assert month.days[2].inflow == 1500 and month.days[2].count_diff == 6100 - 26500
    assert month.closing == 26500
    # roll over: next month's opening == this closing
    nxt = calc.account_balances(month.closing, [calc.DayMovement(dt.date(2026, 9, 1), outflow=500)])
    assert nxt.closing == 26000


# ------------------------------------------------------------------ calendar helpers
def test_buddhist_and_quarter_helpers():
    assert calc.be_to_ad(2569) == 2026 and calc.ad_to_be(2026) == 2569
    assert [calc.quarter_of(m) for m in range(1, 13)] == [1, 1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4]
    assert calc.quarter_months(3) == (7, 8, 9)
    with pytest.raises(ValueError):
        calc.quarter_of(13)
