"""All core tables. Money is ALWAYS integer satang.

Conventions
- Manual money movements (cash expenses, payroll paid in cash, cash->SCB deposits, ...) live in
  ``account_txn`` (signed: + in, - out). The old ``expense`` table is gone; nothing else is used for them.
  A transfer between accounts is one row on the source account with ``counter_account_id`` set;
  ``bank_txn_id`` pairs a cash deposit with the SCB C1/TELL row it matches.
- Dividend advances are ALWAYS ``dividend_advance`` rows (single source of truth). A bank_txn classified
  ``advance_dividend`` creates/links exactly one row (``dividend_advance.bank_txn_id`` is UNIQUE).
- ``month_close.snapshot_json`` freezes the computed results of a month when it is closed.
- Year config (salary / splits) edits for a year that has closed months need explicit admin confirmation.
"""
from __future__ import annotations

import enum
import datetime as dt
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.timeutil import utcnow


class Base(DeclarativeBase):
    pass


def _enum(cls: type[enum.Enum]) -> Enum:
    return Enum(
        cls,
        native_enum=False,
        length=32,
        validate_strings=True,
        values_callable=lambda e: [m.value for m in e],
    )


class Role(str, enum.Enum):
    admin = "admin"
    editor = "editor"
    viewer = "viewer"


class AccountKind(str, enum.Enum):
    cash = "cash"
    scb = "scb"
    bank = "bank"


class TxnClass(str, enum.Enum):
    maemanee = "maemanee"
    customer_transfer = "customer_transfer"
    internal = "internal"
    expense = "expense"
    payroll = "payroll"
    advance_dividend = "advance_dividend"
    refund = "refund"
    ignored = "ignored"  # removed by the user: kept only so the bank balance and re-import dedupe stay right
    unclassified = "unclassified"


class RuleField(str, enum.Enum):
    note = "note"
    desc = "desc"
    any = "any"


class RuleDirection(str, enum.Enum):
    debit = "debit"
    credit = "credit"
    any = "any"


# ---------------------------------------------------------------- auth


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role), default=Role.viewer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserSession(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    flash_json: Mapped[str | None] = mapped_column(Text, nullable=True)


# ---------------------------------------------------------------- people / yearly config


class Person(Base):
    __tablename__ = "people"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    display_name: Mapped[str] = mapped_column(String(100))
    is_partner: Mapped[bool] = mapped_column(Boolean, default=False)
    is_doctor: Mapped[bool] = mapped_column(Boolean, default=False)
    is_staff: Mapped[bool] = mapped_column(Boolean, default=False)
    is_parttime: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class YearConfig(Base):
    __tablename__ = "year_config"

    id: Mapped[int] = mapped_column(primary_key=True)
    year_be: Mapped[int] = mapped_column(Integer, unique=True)


class Salary(Base):
    __tablename__ = "salary"
    __table_args__ = (UniqueConstraint("year_be", "person_id", name="uq_salary_year_person"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    year_be: Mapped[int] = mapped_column(ForeignKey("year_config.year_be", ondelete="CASCADE"))
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    monthly_amount_satang: Mapped[int] = mapped_column(Integer, default=0)


class PartnerShare(Base):
    __tablename__ = "partner_share"
    __table_args__ = (UniqueConstraint("year_be", "person_id", name="uq_partner_share"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    year_be: Mapped[int] = mapped_column(ForeignKey("year_config.year_be", ondelete="CASCADE"))
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    percent_bp: Mapped[int] = mapped_column(Integer)  # basis points, group sums to 10000


class SurgerySplit(Base):
    """recipient_person_id NULL means the SHOP."""

    __tablename__ = "surgery_split"
    __table_args__ = (
        UniqueConstraint("year_be", "operator_person_id", "recipient_person_id", name="uq_surgery_split"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    year_be: Mapped[int] = mapped_column(ForeignKey("year_config.year_be", ondelete="CASCADE"))
    operator_person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    recipient_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    percent_bp: Mapped[int] = mapped_column(Integer)


class UsSplit(Base):
    """person_id NULL means the SHOP."""

    __tablename__ = "us_split"
    __table_args__ = (UniqueConstraint("year_be", "person_id", name="uq_us_split"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    year_be: Mapped[int] = mapped_column(ForeignKey("year_config.year_be", ondelete="CASCADE"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    percent_bp: Mapped[int] = mapped_column(Integer)


# ---------------------------------------------------------------- accounts


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[AccountKind] = mapped_column(_enum(AccountKind))
    opening_balance_satang: Mapped[int] = mapped_column(Integer, default=0)
    opening_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    owner_name_for_internal_transfers: Mapped[str | None] = mapped_column(String(200), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# ---------------------------------------------------------------- daily entries


class DailyIncome(Base):
    __tablename__ = "daily_income"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, unique=True)
    total_satang: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class SurgeryEntry(Base):
    __tablename__ = "surgery_entry"
    __table_args__ = (Index("ix_surgery_entry_date", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    operator_person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    amount_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class UsEntry(Base):
    __tablename__ = "us_entry"
    __table_args__ = (Index("ix_us_entry_date", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    amount_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class OtEntry(Base):
    __tablename__ = "ot_entry"
    __table_args__ = (Index("ix_ot_entry_date", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    amount_satang: Mapped[int] = mapped_column(Integer)  # signed: OT +, leave -
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class PtEntry(Base):
    __tablename__ = "pt_entry"
    __table_args__ = (Index("ix_pt_entry_date", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    worker_name: Mapped[str] = mapped_column(String(100))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    amount_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


# ---------------------------------------------------------------- bank statements


class StatementImport(Base):
    __tablename__ = "statement_import"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    filename: Mapped[str] = mapped_column(String(255))
    period_start: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    period_end: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    rows_added: Mapped[int] = mapped_column(Integer, default=0)
    rows_skipped: Mapped[int] = mapped_column(Integer, default=0)
    stored_path: Mapped[str | None] = mapped_column(String(500), nullable=True)


class BankTxn(Base):
    __tablename__ = "bank_txn"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "posted_at", "amount_satang", "balance_satang", name="uq_bank_txn_dedupe"
        ),
        Index("ix_bank_txn_attributed_date", "attributed_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    posted_at: Mapped[datetime] = mapped_column(DateTime)
    code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    channel: Mapped[str | None] = mapped_column(String(50), nullable=True)
    amount_satang: Mapped[int] = mapped_column(Integer)  # +credit / -debit
    balance_satang: Mapped[int] = mapped_column(Integer)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    import_id: Mapped[int | None] = mapped_column(ForeignKey("statement_import.id"), nullable=True)
    txn_class: Mapped[TxnClass] = mapped_column(_enum(TxnClass), default=TxnClass.unclassified)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    attributed_date: Mapped[dt.date] = mapped_column(Date)
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("classify_rule.id"), nullable=True)
    manually_set: Mapped[bool] = mapped_column(Boolean, default=False)


class ClassifyRule(Base):
    __tablename__ = "classify_rule"

    id: Mapped[int] = mapped_column(primary_key=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    match_text: Mapped[str] = mapped_column(String(200))
    field: Mapped[RuleField] = mapped_column(_enum(RuleField), default=RuleField.any)
    direction: Mapped[RuleDirection] = mapped_column(_enum(RuleDirection), default=RuleDirection.any)
    txn_class: Mapped[TxnClass] = mapped_column(_enum(TxnClass))
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# ---------------------------------------------------------------- money movements


class AccountTxn(Base):
    """Manual money movement on an account. amount_satang signed: + in, - out."""

    __tablename__ = "account_txn"
    __table_args__ = (
        Index("ix_account_txn_account_date", "account_id", "date"),
        Index("uq_account_txn_bank_txn", "bank_txn_id", unique=True, sqlite_where=text("bank_txn_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    date: Mapped[dt.date] = mapped_column(Date)
    amount_satang: Mapped[int] = mapped_column(Integer)
    txn_class: Mapped[TxnClass] = mapped_column(_enum(TxnClass), default=TxnClass.expense)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    counter_account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    bank_txn_id: Mapped[int | None] = mapped_column(ForeignKey("bank_txn.id"), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)



class CashCount(Base):
    __tablename__ = "cash_count"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    counted_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class BalanceAdjustment(Base):
    __tablename__ = "balance_adjustment"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    date: Mapped[dt.date] = mapped_column(Date)
    amount_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LoyverseDaily(Base):
    __tablename__ = "loyverse_daily"

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, unique=True)
    cash_satang: Mapped[int] = mapped_column(Integer, default=0)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LoyverseReceipt(Base):
    __tablename__ = "loyverse_receipt"

    id: Mapped[int] = mapped_column(primary_key=True)
    receipt_id: Mapped[str] = mapped_column(String(100), unique=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    cash_satang: Mapped[int] = mapped_column(Integer, default=0)
    is_refund: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class DividendAdvance(Base):
    __tablename__ = "dividend_advance"
    __table_args__ = (
        UniqueConstraint("bank_txn_id", name="uq_dividend_advance_bank_txn"),
        UniqueConstraint("account_txn_id", name="uq_dividend_advance_account_txn"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    amount_satang: Mapped[int] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    bank_txn_id: Mapped[int | None] = mapped_column(ForeignKey("bank_txn.id"), nullable=True)
    # manual advance keyed in รายการเงิน (account_txn class advance_dividend); at most one of the two links is set
    account_txn_id: Mapped[int | None] = mapped_column(ForeignKey("account_txn.id"), nullable=True)


# ---------------------------------------------------------------- admin


class MonthClose(Base):
    __tablename__ = "month_close"
    __table_args__ = (UniqueConstraint("year", "month", name="uq_month_close"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    year: Mapped[int] = mapped_column(Integer)  # Gregorian year
    month: Mapped[int] = mapped_column(Integer)
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    closed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    snapshot_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # results frozen at close


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    action: Mapped[str] = mapped_column(String(50))
    entity: Mapped[str] = mapped_column(String(100))
    entity_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    before_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class AppSetting(Base):
    __tablename__ = "app_setting"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)


class ExpenseCategory(Base):
    __tablename__ = "expense_category"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)
