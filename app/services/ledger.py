"""DB -> calc adapter: loads rows for a month/quarter/year and feeds the pure engine in ``calc``.

All money is satang; ``year_ad`` is Gregorian, ``year_be`` is Buddhist (พ.ศ.).  Report functions only
read; ``sync_dividend_advance`` is the single writer helper (keeps ``dividend_advance`` as the one
source of truth for advances keyed manually as ``account_txn``).
"""
from __future__ import annotations

import calendar
import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Account,
    AccountKind,
    AccountTxn,
    BalanceAdjustment,
    BankTxn,
    CashCount,
    DailyIncome,
    DividendAdvance,
    LoyverseDaily,
    OtEntry,
    PartnerShare,
    Person,
    PtEntry,
    Salary,
    SurgeryEntry,
    SurgerySplit,
    TxnClass,
    UsEntry,
    UsSplit,
)
from app.services import calc
from app.timeutil import today_bkk

UNCATEGORIZED = "ไม่ระบุหมวด"
SHOP = calc.SHOP


# ---------------------------------------------------------------------------- helpers
def month_range(year_ad: int, month: int) -> tuple[dt.date, dt.date]:
    return dt.date(year_ad, month, 1), dt.date(year_ad, month, calendar.monthrange(year_ad, month)[1])


def _dates(first: dt.date, last: dt.date) -> list[dt.date]:
    return [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]


# ---------------------------------------------------------------------------- year config
@dataclass
class YearCfg:
    year_be: int
    exists: bool = False
    salaries: dict[int, int] = field(default_factory=dict)
    partner_bp: dict[int, int] = field(default_factory=dict)
    surgery_splits: dict[int, dict] = field(default_factory=dict)  # operator -> {recipient|SHOP: bp}
    us_split: dict = field(default_factory=dict)  # recipient|SHOP -> bp


def load_year_config(db: Session, year_be: int) -> YearCfg:
    cfg = YearCfg(year_be)
    from app.models import YearConfig

    cfg.exists = db.scalar(select(YearConfig.id).where(YearConfig.year_be == year_be)) is not None
    for s in db.scalars(select(Salary).where(Salary.year_be == year_be)):
        cfg.salaries[s.person_id] = s.monthly_amount_satang
    for s in db.scalars(select(PartnerShare).where(PartnerShare.year_be == year_be).order_by(PartnerShare.id)):
        if s.percent_bp:
            cfg.partner_bp[s.person_id] = s.percent_bp
    for s in db.scalars(select(SurgerySplit).where(SurgerySplit.year_be == year_be).order_by(SurgerySplit.id)):
        if s.percent_bp:
            rec = SHOP if s.recipient_person_id is None else s.recipient_person_id
            cfg.surgery_splits.setdefault(s.operator_person_id, {})[rec] = s.percent_bp
    for s in db.scalars(select(UsSplit).where(UsSplit.year_be == year_be).order_by(UsSplit.id)):
        if s.percent_bp:
            cfg.us_split[SHOP if s.person_id is None else s.person_id] = s.percent_bp
    return cfg


def _valid_split(split: dict | None) -> bool:
    try:
        calc.validate_split(split or {})
        return True
    except ValueError:
        return False


def surgery_split_ok(cfg: YearCfg, operator_id: int) -> bool:
    return _valid_split(cfg.surgery_splits.get(operator_id))


# ---------------------------------------------------------------------------- report types
@dataclass
class DayRow:
    date: dt.date
    keyed: int | None
    surgery_by_doctor: dict[int, int]
    surgery_total: int
    us: int
    treatment: int | None
    treatment_negative: bool
    loyverse: int
    maemanee: int | None
    transfers: int
    refunds: int
    recon: calc.DailyRecon
    note: str | None = None

    @property
    def diff(self) -> int | None:
        return self.recon.diff

    @property
    def status(self) -> str:
        return self.recon.status


@dataclass
class AccountReport:
    account_id: int
    name: str
    kind: str
    opening: int
    inflow: int
    outflow: int
    closing: int
    days: tuple[calc.DayBalance, ...]
    statement_closing: int | None = None
    statement_mismatch: bool = False
    last_count: calc.DayBalance | None = None
    adjustments: int = 0  # balance adjustments dated in this month (signed; already included in closing)
    adjustment_rows: list = field(default_factory=list)  # BalanceAdjustment rows of this month


@dataclass
class DetailRow:
    date: dt.date | None
    kind: str  # salary | surgery | us | ot | pt
    label: str
    amount: int


@dataclass
class MonthReport:
    year_ad: int
    month: int
    cfg: YearCfg
    names: dict[int, str]
    days: list[DayRow]
    income: int
    surgery_total: int
    us_total: int
    treatment_total: int
    surgery_by_doctor: dict[int, int]
    surgery_shares: dict
    us_shares: dict
    shop_surgery_share: int
    shop_us_share: int
    refunds: int
    expenses_by_category: dict[str, int]
    expenses_total: int
    payroll: calc.PayrollResult
    profit: calc.MonthlyProfit
    recon_diff: int
    pending_days: int
    balances: list[AccountReport]
    unclassified_count: int
    warnings: list[str]
    splits_used: dict
    ot_entries: list[OtEntry]
    pt_entries: list[PtEntry]
    surgery_entries: list[SurgeryEntry]
    us_entries: list[UsEntry]

    @property
    def year_be(self) -> int:
        return self.year_ad + 543

    @property
    def profit_total(self) -> int:
        return self.profit.profit

    def day(self, d: dt.date) -> DayRow:
        return self.days[d.day - 1]

    def balance(self, kind: str) -> AccountReport | None:
        for b in self.balances:
            if b.kind == kind:
                return b
        return None


@dataclass
class AdvanceRow:
    date: dt.date
    person_id: int
    name: str
    amount: int
    note: str | None
    source: str  # bank | manual


@dataclass
class QuarterReport:
    year_ad: int
    quarter: int
    months: list[tuple[int, int]]  # (month, profit)
    dividends: calc.QuarterDividends | None
    advances: list[AdvanceRow]
    names: dict[int, str]
    warnings: list[str]

    @property
    def year_be(self) -> int:
        return self.year_ad + 543

    @property
    def profit(self) -> int:
        return sum(p for _, p in self.months)


@dataclass
class YearReport:
    year_be: int
    months: list[MonthReport]
    quarters: list[QuarterReport]

    @property
    def year_ad(self) -> int:
        return self.year_be - 543

    def total(self, attr: str) -> int:
        return sum(_month_metric(m, attr) for m in self.months)


def _month_metric(m: MonthReport, attr: str) -> int:
    return {
        "income": m.income,
        "refunds": m.refunds,
        "expenses": m.expenses_total,
        "payroll": m.payroll.total,
        "profit": m.profit.profit,
        "shop_surgery": m.shop_surgery_share,
    }[attr]


# ---------------------------------------------------------------------------- accounts
def _flows(db: Session, acct: Account, upto: dt.date) -> list[calc.DayMovement]:
    """Daily movements of one account from its opening date up to ``upto`` (inclusive).

    SCB: statement rows only. Cash/other: Loyverse cash + counts (cash), own manual rows, and the mirror of
    manual rows on other non-SCB accounts that name this one as counter account."""
    start = acct.opening_date or dt.date.min

    def mv(day: dt.date, amount: int) -> calc.DayMovement:
        return calc.DayMovement(day, amount if amount > 0 else 0, -amount if amount < 0 else 0)

    out: list[calc.DayMovement] = []
    # Balance adjustments (manual plug on any account) apply to every kind, before the kind-specific rows.
    for adj in db.scalars(select(BalanceAdjustment).where(
            BalanceAdjustment.account_id == acct.id,
            BalanceAdjustment.date >= start, BalanceAdjustment.date <= upto).order_by(BalanceAdjustment.id)):
        out.append(mv(adj.date, adj.amount_satang))
    if acct.kind == AccountKind.cash:
        for r in db.scalars(select(LoyverseDaily).where(LoyverseDaily.date >= start, LoyverseDaily.date <= upto)):
            if r.cash_satang:
                out.append(mv(r.date, r.cash_satang))
        counts: dict[dt.date, int] = {}
        for c in db.scalars(select(CashCount).where(CashCount.date >= start, CashCount.date <= upto)
                            .order_by(CashCount.id)):
            counts[c.date] = c.counted_satang
        out.extend(calc.DayMovement(d, 0, 0, v) for d, v in counts.items())
    if acct.kind == AccountKind.scb:
        # SCB moves come ONLY from the statement; manual account_txn rows on SCB (legacy/safety) are ignored.
        for r in db.scalars(select(BankTxn).where(
                BankTxn.account_id == acct.id,
                BankTxn.posted_at >= dt.datetime.combine(start, dt.time.min),
                BankTxn.posted_at < dt.datetime.combine(upto + dt.timedelta(days=1), dt.time.min))):
            out.append(mv(r.posted_at.date(), r.amount_satang))
        return out
    for t in db.scalars(select(AccountTxn).where(AccountTxn.account_id == acct.id,
                                                 AccountTxn.date >= start, AccountTxn.date <= upto)):
        out.append(mv(t.date, t.amount_satang))
    # counter side of a transfer (SCB side comes from the statement, so SCB-owned rows never mirror)
    scb_ids = select(Account.id).where(Account.kind == AccountKind.scb)
    for t in db.scalars(select(AccountTxn).where(AccountTxn.counter_account_id == acct.id,
                                                 AccountTxn.account_id.not_in(scb_ids),
                                                 AccountTxn.date >= start, AccountTxn.date <= upto)):
        out.append(mv(t.date, -t.amount_satang))
    return out


def _adjustment_rows(db: Session, acct: Account, first: dt.date, last: dt.date) -> list[BalanceAdjustment]:
    """Balance adjustments dated inside [first, last] (signed amounts; they are part of the closing)."""
    return list(db.scalars(select(BalanceAdjustment).where(
        BalanceAdjustment.account_id == acct.id,
        BalanceAdjustment.date >= first, BalanceAdjustment.date <= last,
    ).order_by(BalanceAdjustment.date, BalanceAdjustment.id)))


def _account_report(db: Session, acct: Account, first: dt.date, last: dt.date) -> AccountReport:
    moves = _flows(db, acct, last)
    before = calc.account_balances(acct.opening_balance_satang, [m for m in moves if m.day < first]).closing
    in_month = [m for m in moves if m.day >= first]
    res = calc.account_balances(before, in_month, _dates(first, last))
    inflow = sum(d.inflow for d in res.days)
    outflow = sum(d.outflow for d in res.days)
    adj_rows = _adjustment_rows(db, acct, first, last)
    adjustments = sum(a.amount_satang for a in adj_rows)
    rep = AccountReport(acct.id, acct.name, acct.kind.value, before, inflow, outflow, res.closing, res.days,
                        adjustments=adjustments, adjustment_rows=adj_rows)
    counted = [d for d in res.days if d.counted is not None]
    rep.last_count = counted[-1] if counted else None
    if acct.kind == AccountKind.scb:
        row = db.scalar(
            select(BankTxn).where(
                BankTxn.account_id == acct.id,
                BankTxn.posted_at >= dt.datetime.combine(first, dt.time.min),
                BankTxn.posted_at < dt.datetime.combine(last + dt.timedelta(days=1), dt.time.min),
            ).order_by(BankTxn.posted_at.desc(), BankTxn.id.desc()).limit(1)
        )
        if row is not None:
            rep.statement_closing = row.balance_satang
            # compare with the bank-derived closing (before manual adjustments) so a plugged month still flags
            rep.statement_mismatch = row.balance_satang != (res.closing - adjustments)
    return rep


# ---------------------------------------------------------------------------- month report
def pt_key(name: str) -> str:
    """Normalized PT worker name: stripped, inner whitespace collapsed, casefolded."""
    return " ".join((name or "").split()).casefold()


def pt_labels(entries: list[PtEntry]) -> dict[int, str]:
    """entry id -> display name. Entries are grouped by normalized name; the label is the most recent
    spelling (latest date, then highest id) of that group, whitespace-collapsed."""
    latest: dict[str, tuple] = {}
    for e in entries:
        k = pt_key(e.worker_name)
        cur = latest.get(k)
        if cur is None or (e.date, e.id) >= cur[0]:
            latest[k] = ((e.date, e.id), " ".join(e.worker_name.split()))
    return {e.id: latest[pt_key(e.worker_name)][1] for e in entries}


def month_report(db: Session, year_ad: int, month: int) -> MonthReport:
    """Full report for one month. Payroll salary is charged only for months up to the current month
    (Asia/Bangkok); a month starting after today shows no salary."""
    first, last = month_range(year_ad, month)
    year_be = year_ad + 543
    cfg = load_year_config(db, year_be)
    people = {p.id: p for p in db.scalars(select(Person).order_by(Person.id))}
    names = {pid: p.display_name for pid, p in people.items()}
    warnings: list[str] = []

    # --- keyed daily data
    daily = {r.date: r for r in db.scalars(select(DailyIncome).where(DailyIncome.date.between(first, last)))}
    surg_entries = list(db.scalars(select(SurgeryEntry).where(SurgeryEntry.date.between(first, last))
                                   .order_by(SurgeryEntry.date, SurgeryEntry.id)))
    us_entries = list(db.scalars(select(UsEntry).where(UsEntry.date.between(first, last))
                                 .order_by(UsEntry.date, UsEntry.id)))
    ot_entries = list(db.scalars(select(OtEntry).where(OtEntry.date.between(first, last))
                                 .order_by(OtEntry.date, OtEntry.id)))
    pt_entries = list(db.scalars(select(PtEntry).where(PtEntry.date.between(first, last))
                                 .order_by(PtEntry.date, PtEntry.id)))
    loy = {r.date: r.cash_satang for r in db.scalars(select(LoyverseDaily).where(LoyverseDaily.date.between(first, last)))}

    surg_by_day: dict[dt.date, dict[int, int]] = {}
    for e in surg_entries:
        d = surg_by_day.setdefault(e.date, {})
        d[e.operator_person_id] = d.get(e.operator_person_id, 0) + e.amount_satang
    us_by_day: dict[dt.date, int] = {}
    for e in us_entries:
        us_by_day[e.date] = us_by_day.get(e.date, 0) + e.amount_satang

    # --- bank / manual movements
    bank_rows = list(db.scalars(select(BankTxn).where(BankTxn.attributed_date.between(first, last))))
    acct_rows = list(db.scalars(select(AccountTxn).where(AccountTxn.date.between(first, last))
                                .order_by(AccountTxn.date, AccountTxn.id)))
    mae: dict[dt.date, int] = {}
    transfers: dict[dt.date, int] = {}
    refunds: dict[dt.date, int] = {}
    bank_exp: dict[str, int] = {}
    man_exp: dict[str, int] = {}
    unclassified = 0
    for r in bank_rows:
        c = r.txn_class
        if c == TxnClass.maemanee:
            mae[r.attributed_date] = mae.get(r.attributed_date, 0) + r.amount_satang
        elif c == TxnClass.customer_transfer:
            transfers[r.attributed_date] = transfers.get(r.attributed_date, 0) + r.amount_satang
        elif c == TxnClass.refund:
            refunds[r.attributed_date] = refunds.get(r.attributed_date, 0) - r.amount_satang
        elif c == TxnClass.expense:
            k = r.category or UNCATEGORIZED
            bank_exp[k] = bank_exp.get(k, 0) - r.amount_satang
        elif c == TxnClass.unclassified:
            unclassified += 1
    for t in acct_rows:
        if t.txn_class == TxnClass.refund:
            refunds[t.date] = refunds.get(t.date, 0) - t.amount_satang
        elif t.txn_class == TxnClass.expense:
            k = t.category or UNCATEGORIZED
            man_exp[k] = man_exp.get(k, 0) - t.amount_satang

    max_posted = db.scalar(
        select(func.max(BankTxn.posted_at)).join(Account, Account.id == BankTxn.account_id)
        .where(Account.kind == AccountKind.scb)
    )
    max_posted_date = max_posted.date() if max_posted else None

    # --- surgery / US / payroll
    splits: dict[int, dict] = {}
    for op in {e.operator_person_id for e in surg_entries}:
        if surgery_split_ok(cfg, op):
            splits[op] = cfg.surgery_splits[op]
        else:
            splits[op] = {SHOP: calc.BP_TOTAL}
            warnings.append(f"ยังไม่ได้ตั้งสัดส่วนค่าผ่าตัดของ {names.get(op, op)} (ปี {year_be}) — นับเป็นของร้านทั้งหมด")
    shares_s = calc.surgery_shares([(e.operator_person_id, e.amount_satang) for e in surg_entries], splits)
    us_amounts = [e.amount_satang for e in us_entries]
    if us_amounts and not _valid_split(cfg.us_split):
        warnings.append(f"ยังไม่ได้ตั้งสัดส่วน Ultrasound (ปี {year_be}) — นับเป็นของร้านทั้งหมด")
        shares_u = {SHOP: sum(us_amounts)}
    elif us_amounts:
        shares_u = calc.us_shares(us_amounts, cfg.us_split)
    else:
        shares_u = {}
    if not cfg.exists:
        warnings.append(f"ยังไม่มีการตั้งค่าปี {year_be} ใน Setup")

    ids: set[int] = set()
    for pid, p in people.items():
        if p.active and (p.is_doctor or p.is_staff):
            ids.add(pid)
    ids |= {pid for pid, v in cfg.salaries.items() if v}
    ids |= {k for k, v in {**shares_s, **shares_u}.items() if k != SHOP and v}
    ids |= {e.person_id for e in ot_entries}
    charge_salary = first <= today_bkk()  # months that start after today are not charged salary yet
    pay_people = [calc.PayrollPerson(pid, names.get(pid, f"#{pid}"), cfg.salaries.get(pid, 0) if charge_salary else 0)
                  for pid in sorted(ids)]
    pt_label = pt_labels(pt_entries)
    pt_names = sorted(set(pt_label.values()))
    pay_people += [calc.PayrollPerson(n, n, 0, True) for n in pt_names]
    payroll = calc.payroll(
        pay_people, shares_s, shares_u,
        [(e.person_id, e.amount_satang) for e in ot_entries],
        [(pt_label[e.id], e.amount_satang) for e in pt_entries],
    )

    # --- day rows
    rows: list[DayRow] = []
    recons: list[calc.DailyRecon] = []
    for d in _dates(first, last):
        keyed = daily[d].total_satang if d in daily else None
        sb = surg_by_day.get(d, {})
        st = sum(sb.values())
        us = us_by_day.get(d, 0)
        ti = calc.treatment_income(keyed, st, us) if keyed is not None else None
        covers = max_posted_date is not None and max_posted_date > d
        rec = calc.daily_recon(keyed, loy.get(d, 0), mae.get(d), transfers.get(d, 0), refunds.get(d, 0), covers)
        recons.append(rec)
        rows.append(DayRow(d, keyed, sb, st, us, ti.amount if ti else None, bool(ti and ti.negative),
                           loy.get(d, 0), mae.get(d), transfers.get(d, 0), refunds.get(d, 0), rec,
                           daily[d].note if d in daily else None))

    income = sum(r.keyed for r in rows if r.keyed is not None)
    refunds_total = sum(refunds.values())
    shop_surg = shares_s.get(SHOP, 0)
    profit = calc.monthly_profit([r.keyed for r in rows if r.keyed is not None], refunds_total,
                                 bank_exp, man_exp, payroll, shop_surg)
    sdoc: dict[int, int] = {}
    for e in surg_entries:
        sdoc[e.operator_person_id] = sdoc.get(e.operator_person_id, 0) + e.amount_satang

    balances = [
        _account_report(db, a, first, last)
        for a in db.scalars(select(Account).where(Account.active.is_(True)).order_by(Account.id))
    ]
    return MonthReport(
        year_ad=year_ad, month=month, cfg=cfg, names=names, days=rows, income=income,
        surgery_total=sum(r.surgery_total for r in rows), us_total=sum(r.us for r in rows),
        treatment_total=sum(r.treatment for r in rows if r.treatment is not None),
        surgery_by_doctor=sdoc, surgery_shares=shares_s, us_shares=shares_u,
        shop_surgery_share=shop_surg, shop_us_share=shares_u.get(SHOP, 0),
        refunds=refunds_total, expenses_by_category=dict(sorted(profit.expenses_by_category.items())),
        expenses_total=profit.expenses_total, payroll=payroll, profit=profit,
        recon_diff=calc.recon_month_diff(recons),
        pending_days=sum(1 for r in recons if calc.ReconFlag.PENDING_STATEMENT in r.flags),
        balances=balances, unclassified_count=unclassified, warnings=warnings, splits_used=splits,
        ot_entries=ot_entries, pt_entries=pt_entries, surgery_entries=surg_entries, us_entries=us_entries,
    )


def payroll_details(rep: MonthReport) -> dict:
    """payroll line key -> list[DetailRow] of contributing entries (salary, surgery/US shares, OT, PT).

    Salary is charged for months up to and including the current month (Asia/Bangkok); a month that
    starts after today carries no salary yet. PT workers are grouped by normalized name."""
    out: dict = {ln.key: [] for ln in rep.payroll.lines}
    for ln in rep.payroll.lines:
        if ln.salary:
            out[ln.key].append(DetailRow(None, "salary", "เงินเดือน", ln.salary))
    for e in rep.surgery_entries:
        for rec, share in calc.split_amount(e.amount_satang, rep.splits_used[e.operator_person_id]).items():
            if rec != SHOP and share and rec in out:
                out[rec].append(DetailRow(e.date, "surgery",
                                          f"ผ่าตัดโดย {rep.names.get(e.operator_person_id, '?')} "
                                          f"({e.amount_satang / 100:,.2f})", share))
    if rep.us_entries and rep.us_shares:
        for e in rep.us_entries:
            if _valid_split(rep.cfg.us_split):
                for rec, share in calc.split_amount(e.amount_satang, rep.cfg.us_split).items():
                    if rec != SHOP and share and rec in out:
                        out[rec].append(DetailRow(e.date, "us", f"Ultrasound ({e.amount_satang / 100:,.2f})", share))
    for e in rep.ot_entries:
        out[e.person_id].append(DetailRow(e.date, "ot", e.note or ("OT" if e.amount_satang >= 0 else "ลา/หัก"),
                                          e.amount_satang))
    pt_label = pt_labels(rep.pt_entries)
    for e in rep.pt_entries:
        out[pt_label[e.id]].append(DetailRow(e.date, "pt", e.note or "PT", e.amount_satang))
    for rows in out.values():
        rows.sort(key=lambda r: (r.date or dt.date.min, r.kind))
    return out


# ---------------------------------------------------------------------------- quarter / year
def _advance_rows(db: Session, first: dt.date, last: dt.date, names: dict[int, str]) -> list[AdvanceRow]:
    rows = db.scalars(select(DividendAdvance).where(DividendAdvance.date.between(first, last))
                      .order_by(DividendAdvance.date, DividendAdvance.id))
    return [AdvanceRow(a.date, a.person_id, names.get(a.person_id, f"#{a.person_id}"), a.amount_satang, a.note,
                       "bank" if a.bank_txn_id else "manual") for a in rows]


def quarter_report(db: Session, year_ad: int, quarter: int,
                   _months: dict[int, MonthReport] | None = None) -> QuarterReport:
    months = calc.quarter_months(quarter)
    reps = {m: (_months[m] if _months and m in _months else month_report(db, year_ad, m)) for m in months}
    cfg = reps[months[0]].cfg
    names = reps[months[0]].names
    first = month_range(year_ad, months[0])[0]
    last = month_range(year_ad, months[2])[1]
    advances = _advance_rows(db, first, last, names)
    warnings: list[str] = []
    by_person: dict[int, int] = {}
    for a in advances:
        if a.person_id in cfg.partner_bp:
            by_person[a.person_id] = by_person.get(a.person_id, 0) + a.amount
        else:
            warnings.append(f"เงินเบิกล่วงหน้าของ {a.name} ไม่นับ เพราะไม่ใช่หุ้นส่วนในปี {year_ad + 543}")
    profits = [reps[m].profit.profit for m in months]
    divs = None
    if _valid_split(cfg.partner_bp):
        divs = calc.quarter_dividends(year_ad, quarter, profits, cfg.partner_bp, by_person)
    else:
        warnings.append(f"สัดส่วนหุ้นส่วนปี {year_ad + 543} ยังไม่ครบ 100% — ตั้งค่าใน Setup")
    return QuarterReport(year_ad, quarter, list(zip(months, profits)), divs, advances, names, warnings)


def year_report(db: Session, year_be: int) -> YearReport:
    year_ad = year_be - 543
    reps = {m: month_report(db, year_ad, m) for m in range(1, 13)}
    quarters = [quarter_report(db, year_ad, q, reps) for q in range(1, 5)]
    return YearReport(year_be, [reps[m] for m in range(1, 13)], quarters)


# ---------------------------------------------------------------------------- writer helper
def sync_dividend_advance(db: Session, txn: AccountTxn) -> None:
    """Keep exactly one DividendAdvance for an advance_dividend account_txn (and none otherwise).
    Caller must have flushed ``txn`` (needs its id) and commits afterwards."""
    adv = db.scalar(select(DividendAdvance).where(DividendAdvance.account_txn_id == txn.id))
    wanted = txn.txn_class == TxnClass.advance_dividend and txn.person_id is not None and txn.amount_satang < 0
    if not wanted:
        if adv is not None:
            db.delete(adv)
        return
    if adv is None:
        adv = DividendAdvance(account_txn_id=txn.id, date=txn.date, person_id=txn.person_id,
                              amount_satang=-txn.amount_satang, note=txn.note)
        db.add(adv)
    else:
        adv.date, adv.person_id, adv.amount_satang, adv.note = txn.date, txn.person_id, -txn.amount_satang, txn.note
