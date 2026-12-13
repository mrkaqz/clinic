"""Pure calculation engine (no DB / ORM imports).

Conventions
-----------
* Money is an integer number of **satang** (1 baht = 100 satang).
* Percentages are integer **basis points** (100 % = 10_000).
* Rounding: every share is ``amount * bp / 10_000`` rounded **half-up to a satang per entry**
  using integer arithmetic (``(amount*bp + 5000) // 10000`` for non-negative amounts; negatives are
  rounded symmetrically, i.e. half away from zero).  Shares are then summed per person.
* A split is ``Mapping[recipient, bp]`` whose values sum to 10_000.  The recipient is a person id or
  the :data:`SHOP` sentinel.  Per-entry rounding residual goes to SHOP when SHOP has a non-zero
  share, otherwise to the recipient with the largest bp (first one on ties), so the parts always sum
  exactly to the entry amount.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping, Optional, Sequence, Union

BP_TOTAL = 10_000
SHOP = "__SHOP__"  # sentinel recipient: the shop's own share

Recipient = Union[int, str]
Split = Mapping[Recipient, int]


# --------------------------------------------------------------------------- helpers
def round_div(numerator: int, denominator: int) -> int:
    """Integer ``numerator / denominator`` rounded half away from zero (half-up for positives)."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    sign = -1 if numerator < 0 else 1
    return sign * ((abs(numerator) * 2 + denominator) // (denominator * 2))


def apply_bp(amount: int, bp: int) -> int:
    """``amount * bp / 10000`` rounded half-up (symmetric for negatives)."""
    return round_div(amount * bp, BP_TOTAL)


def validate_split(split: Split) -> None:
    if not split:
        raise ValueError("split is empty")
    if any(bp < 0 for bp in split.values()):
        raise ValueError("split contains a negative percentage")
    if sum(split.values()) != BP_TOTAL:
        raise ValueError(f"split must sum to {BP_TOTAL} bp, got {sum(split.values())}")


def split_amount(amount: int, split: Split) -> dict[Recipient, int]:
    """Split one entry; parts always sum exactly to ``amount`` (residual -> SHOP or largest)."""
    validate_split(split)
    if split.get(SHOP, 0) > 0:
        residual_to: Recipient = SHOP
    else:
        residual_to = max(split, key=lambda r: split[r])  # max() keeps the first on ties
    parts: dict[Recipient, int] = {}
    for rec, bp in split.items():
        if rec != residual_to:
            parts[rec] = apply_bp(amount, bp)
    parts[residual_to] = amount - sum(parts.values())
    return {rec: parts[rec] for rec in split}  # keep the split's order


def _add(into: dict, parts: Mapping) -> None:
    for k, v in parts.items():
        into[k] = into.get(k, 0) + v


# --------------------------------------------------------------------------- 9. calendar helpers
def quarter_of(month: int) -> int:
    if not 1 <= month <= 12:
        raise ValueError("month must be 1..12")
    return (month - 1) // 3 + 1


def quarter_months(quarter: int) -> tuple[int, int, int]:
    if not 1 <= quarter <= 4:
        raise ValueError("quarter must be 1..4")
    first = (quarter - 1) * 3 + 1
    return (first, first + 1, first + 2)


def be_to_ad(year_be: int) -> int:
    return year_be - 543


def ad_to_be(year_ad: int) -> int:
    return year_ad + 543


# --------------------------------------------------------------------------- 1. surgery shares
@dataclass(frozen=True)
class SurgeryEntry:
    operator_id: Recipient
    amount: int  # satang


def surgery_shares(
    entries: Iterable[Union[SurgeryEntry, tuple[Recipient, int]]],
    splits_by_operator: Mapping[Recipient, Split],
) -> dict[Recipient, int]:
    """Sum of per-entry splits by recipient (SHOP included). Entry rounding residual goes to SHOP."""
    out: dict[Recipient, int] = {}
    for e in entries:
        op, amount = (e.operator_id, e.amount) if isinstance(e, SurgeryEntry) else e
        if op not in splits_by_operator:
            raise KeyError(f"no surgery split configured for operator {op!r}")
        _add(out, split_amount(amount, splits_by_operator[op]))
    return out


# --------------------------------------------------------------------------- 2. ultrasound shares
def us_shares(total_us: Union[int, Iterable[int]], us_split: Split) -> dict[Recipient, int]:
    """Split Ultrasound income. Pass one total or the list of daily/entry amounts (rounded per entry).
    Residual goes to SHOP if it has a share, else to the largest recipient."""
    amounts = [total_us] if isinstance(total_us, int) else list(total_us)
    out: dict[Recipient, int] = {rec: 0 for rec in us_split}
    for a in amounts:
        _add(out, split_amount(a, us_split))
    return out


# --------------------------------------------------------------------------- 3. treatment income
@dataclass(frozen=True)
class TreatmentIncome:
    amount: int  # satang, may be negative
    negative: bool  # flag: surgery + US exceed the keyed total


def treatment_income(daily_total: int, surgery_total: int, us_total: int) -> TreatmentIncome:
    amt = daily_total - surgery_total - us_total
    return TreatmentIncome(amt, amt < 0)


# --------------------------------------------------------------------------- 4. payroll
@dataclass(frozen=True)
class PayrollPerson:
    key: Recipient  # person id, or the worker name (str) for part-time workers
    name: str
    salary: int = 0  # monthly salary from year config
    part_time: bool = False


@dataclass(frozen=True)
class PayrollLine:
    key: Recipient
    name: str
    salary: int
    surgery_share: int
    us_share: int
    ot_total: int  # signed Σ OT / leave
    pt_total: int  # Σ part-time daily amounts
    total: int


@dataclass(frozen=True)
class PayrollResult:
    lines: tuple[PayrollLine, ...]
    total: int

    def line(self, key: Recipient) -> PayrollLine:
        for ln in self.lines:
            if ln.key == key:
                return ln
        raise KeyError(key)


def payroll(
    people: Sequence[PayrollPerson],
    surgery: Mapping[Recipient, int],
    us: Mapping[Recipient, int],
    ot_entries: Iterable[tuple[Recipient, int]] = (),
    pt_entries: Iterable[tuple[Recipient, int]] = (),
) -> PayrollResult:
    """Payroll per person: salary + surgery share + US share + Σ OT/leave (signed) + Σ PT.

    ``surgery``/``us`` are recipient->satang maps (the SHOP entry is ignored; any other recipient
    that is not in ``people`` raises).  ``ot_entries``/``pt_entries`` are (person key, signed amount);
    PT is aggregated per worker key (name).  Advance salary is out of scope.
    """
    keys = {p.key for p in people}
    for label, m in (("surgery", surgery), ("us", us)):
        for rec, amt in m.items():
            if rec != SHOP and amt and rec not in keys:
                raise KeyError(f"{label} share for unknown payroll person {rec!r}")
    ot: dict[Recipient, int] = {}
    pt: dict[Recipient, int] = {}
    for k, a in ot_entries:
        ot[k] = ot.get(k, 0) + a
    for k, a in pt_entries:
        pt[k] = pt.get(k, 0) + a
    for label, m in (("ot", ot), ("pt", pt)):
        for k in m:
            if k not in keys:
                raise KeyError(f"{label} entry for unknown payroll person {k!r}")
    lines = []
    for p in people:
        s, u, o, t = surgery.get(p.key, 0), us.get(p.key, 0), ot.get(p.key, 0), pt.get(p.key, 0)
        lines.append(PayrollLine(p.key, p.name, p.salary, s, u, o, t, p.salary + s + u + o + t))
    return PayrollResult(tuple(lines), sum(ln.total for ln in lines))


# --------------------------------------------------------------------------- 5. daily recon
class ReconFlag(str, Enum):
    PENDING_STATEMENT = "pending_statement"
    MISSING_TOTAL = "missing_total"


@dataclass(frozen=True)
class DailyRecon:
    expected: Optional[int]  # keyed daily total (None = not keyed)
    actual: int
    diff: Optional[int]  # actual - expected (None when expected is missing)
    flags: frozenset[ReconFlag]

    @property
    def status(self) -> str:
        """'ok' or the first flag value ('pending_statement' takes precedence)."""
        if ReconFlag.PENDING_STATEMENT in self.flags:
            return ReconFlag.PENDING_STATEMENT.value
        if ReconFlag.MISSING_TOTAL in self.flags:
            return ReconFlag.MISSING_TOTAL.value
        return "ok"


def daily_recon(
    expected: Optional[int],
    loyverse_cash: int = 0,
    maemanee: Optional[int] = None,
    customer_transfers: int = 0,
    customer_refunds: int = 0,
    statement_covers_next_day: bool = True,
) -> DailyRecon:
    """actual = loyverse cash + Mae Manee (QR date) + customer transfers - customer refunds.

    ``maemanee=None`` means no Mae Manee row for that QR date.  If the statement that covers the
    following day has not been imported yet the day is flagged ``pending_statement`` (the QR is
    posted ~03:00 next day); otherwise a missing row simply counts as 0.
    """
    flags: set[ReconFlag] = set()
    if maemanee is None and not statement_covers_next_day:
        flags.add(ReconFlag.PENDING_STATEMENT)
    if expected is None:
        flags.add(ReconFlag.MISSING_TOTAL)
    actual = loyverse_cash + (maemanee or 0) + customer_transfers - customer_refunds
    diff = None if expected is None else actual - expected
    return DailyRecon(expected, actual, diff, frozenset(flags))


def recon_month_diff(days: Iterable[DailyRecon]) -> int:
    """Month total of Diff over days that are comparable (keyed total, not pending the statement)."""
    return sum(
        d.diff for d in days
        if d.diff is not None and ReconFlag.PENDING_STATEMENT not in d.flags
    )


# --------------------------------------------------------------------------- 6. monthly profit
@dataclass(frozen=True)
class MonthlyProfit:
    income: int
    customer_refunds: int
    expenses_by_category: Mapping[str, int]
    expenses_total: int
    payroll_total: int
    shop_surgery_share: int  # display only (already inside income, not deducted)
    profit: int


def monthly_profit(
    daily_totals: Iterable[int],
    customer_refunds: int,
    bank_expenses: Mapping[str, int],
    manual_expenses: Mapping[str, int],
    payroll_total: Union[int, PayrollResult],
    shop_surgery_share: int = 0,
) -> MonthlyProfit:
    """profit = Σ daily totals - refunds - general expenses - payroll (salary+OT/leave+PT+doctor shares).

    ``bank_expenses`` are bank debits classed Expense, ``manual_expenses`` keyed ones; merged per
    category.  Payroll-tagged / refund / internal bank debits must NOT be passed as expenses.
    """
    income = sum(daily_totals)
    cats: dict[str, int] = {}
    _add(cats, bank_expenses)
    _add(cats, manual_expenses)
    exp_total = sum(cats.values())
    pay = payroll_total.total if isinstance(payroll_total, PayrollResult) else payroll_total
    profit = income - customer_refunds - exp_total - pay
    return MonthlyProfit(income, customer_refunds, dict(cats), exp_total, pay, shop_surgery_share, profit)


# --------------------------------------------------------------------------- 7. quarterly dividends
@dataclass(frozen=True)
class DividendLine:
    person: Recipient
    bp: int
    share: int  # pool * bp
    advance: int
    payable: int  # share - advance; negative = overdrawn
    overdrawn: bool  # "เบิกเกิน"


@dataclass(frozen=True)
class QuarterDividends:
    year: int
    quarter: int
    quarter_profit: int  # may be negative
    pool: int  # max(0, quarter_profit)
    lines: tuple[DividendLine, ...]


def quarter_dividends(
    year: int,
    quarter: int,
    monthly_profits: Sequence[int],
    partner_bp: Split,
    advances_by_person: Mapping[Recipient, int],
) -> QuarterDividends:
    """Quarter-independent dividends (NO carry-forward of losses or overdrafts).

    pool = max(0, Σ profits); share = pool*bp rounded per partner, residual to the largest partner;
    payable = share - advances (negative => ``overdrawn=True``).
    """
    if not 1 <= quarter <= 4:
        raise ValueError("quarter must be 1..4")
    if not 1 <= len(monthly_profits) <= 3:
        raise ValueError("monthly_profits must hold 1..3 months")
    validate_split(partner_bp)
    unknown = [p for p in advances_by_person if p not in partner_bp]
    if unknown:
        raise KeyError(f"advance for non-partner {unknown!r}")
    total = sum(monthly_profits)
    pool = max(0, total)
    shares = split_amount(pool, {k: v for k, v in partner_bp.items()})
    lines = []
    for person, bp in partner_bp.items():
        adv = advances_by_person.get(person, 0)
        payable = shares[person] - adv
        lines.append(DividendLine(person, bp, shares[person], adv, payable, payable < 0))
    return QuarterDividends(year, quarter, total, pool, tuple(lines))


# --------------------------------------------------------------------------- 8. account balances
@dataclass(frozen=True)
class DayMovement:
    day: dt.date
    inflow: int = 0
    outflow: int = 0
    counted: Optional[int] = None  # optional "นับเงินจริง" (cash drawer only)


@dataclass(frozen=True)
class DayBalance:
    day: dt.date
    opening: int
    inflow: int
    outflow: int
    closing: int
    counted: Optional[int]
    count_diff: Optional[int]  # counted - closing (system)


@dataclass(frozen=True)
class AccountMonth:
    opening: int
    days: tuple[DayBalance, ...]
    closing: int  # = next month's opening


def cash_movement(
    day: dt.date,
    loyverse_cash: int = 0,
    cash_expenses: int = 0,
    deposits_to_bank: int = 0,
    counted: Optional[int] = None,
) -> DayMovement:
    """Cash drawer: in = Loyverse cash; out = cash expenses + deposits to bank."""
    return DayMovement(day, loyverse_cash, cash_expenses + deposits_to_bank, counted)


def account_balances(
    opening: int,
    movements: Iterable[DayMovement],
    days: Optional[Iterable[dt.date]] = None,
) -> AccountMonth:
    """Running balance per day and the month closing.  Movements on the same date are merged.
    Pass ``days`` (e.g. every date of the month) to also emit days without movement."""
    merged: dict[dt.date, list] = {}
    for m in movements:
        cur = merged.setdefault(m.day, [0, 0, None])
        cur[0] += m.inflow
        cur[1] += m.outflow
        if m.counted is not None:
            cur[2] = m.counted
    for d in days or ():
        merged.setdefault(d, [0, 0, None])
    bal = opening
    out = []
    for d in sorted(merged):
        i, o, c = merged[d]
        closing = bal + i - o
        out.append(DayBalance(d, bal, i, o, closing, c, None if c is None else c - closing))
        bal = closing
    return AccountMonth(opening, tuple(out), bal)
