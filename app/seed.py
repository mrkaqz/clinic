"""Default data created together with the first admin."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Account,
    AccountKind,
    ExpenseCategory,
    PartnerShare,
    Person,
    Salary,
    SurgerySplit,
    UsSplit,
    YearConfig,
)

DEFAULT_CATEGORIES = [
    "ค่ายา/เวชภัณฑ์",
    "Lab (vetdiag)",
    "ของใช้/Petmart",
    "ค่าไฟ/น้ำ",
    "ค่าเช่า",
    "โทรศัพท์/อินเทอร์เน็ต",
    "อื่นๆ",
]


def seed_defaults(db: Session) -> None:
    """Idempotent: only seeds tables that are still empty."""
    if db.scalar(select(Person.id).limit(1)) is None:
        nat = Person(name="แนท", display_name="แนท", is_partner=True, is_doctor=True)
        bee = Person(name="บี", display_name="บี", is_partner=True, is_doctor=True)
        go = Person(name="โก้", display_name="โก้", is_partner=True, is_staff=True)
        db.add_all([nat, bee, go])
        db.flush()
        for year in (2569, 2570):
            db.add(YearConfig(year_be=year))
            db.flush()
            db.add_all(
                [
                    PartnerShare(year_be=year, person_id=nat.id, percent_bp=7000),
                    PartnerShare(year_be=year, person_id=bee.id, percent_bp=1000),
                    PartnerShare(year_be=year, person_id=go.id, percent_bp=2000),
                    # surgery by แนท: shop 70 / แนท 20 / โก้ 10
                    SurgerySplit(year_be=year, operator_person_id=nat.id, recipient_person_id=None, percent_bp=7000),
                    SurgerySplit(year_be=year, operator_person_id=nat.id, recipient_person_id=nat.id, percent_bp=2000),
                    SurgerySplit(year_be=year, operator_person_id=nat.id, recipient_person_id=go.id, percent_bp=1000),
                    # surgery by บี: shop 70 / บี 20 / แนท 5 / โก้ 5
                    SurgerySplit(year_be=year, operator_person_id=bee.id, recipient_person_id=None, percent_bp=7000),
                    SurgerySplit(year_be=year, operator_person_id=bee.id, recipient_person_id=bee.id, percent_bp=2000),
                    SurgerySplit(year_be=year, operator_person_id=bee.id, recipient_person_id=nat.id, percent_bp=500),
                    SurgerySplit(year_be=year, operator_person_id=bee.id, recipient_person_id=go.id, percent_bp=500),
                    # ultrasound: แนท 25 / บี 60 / โก้ 15 (shop 0 -> not stored)
                    UsSplit(year_be=year, person_id=nat.id, percent_bp=2500),
                    UsSplit(year_be=year, person_id=bee.id, percent_bp=6000),
                    UsSplit(year_be=year, person_id=go.id, percent_bp=1500),
                    # salaries are not seeded (public repo) — enter them in Setup.
                ]
            )
    if db.scalar(select(Account.id).limit(1)) is None:
        db.add_all(
            [
                Account(name="เงินสด", kind=AccountKind.cash, opening_balance_satang=0, opening_date=date(2026, 1, 1)),
                Account(name="SCB", kind=AccountKind.scb, opening_balance_satang=0, opening_date=date(2026, 1, 1)),
            ]
        )
    if db.scalar(select(ExpenseCategory.id).limit(1)) is None:
        db.add_all([ExpenseCategory(name=n, sort=i) for i, n in enumerate(DEFAULT_CATEGORIES, start=1)])
    db.flush()
