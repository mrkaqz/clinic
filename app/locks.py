"""Month-close guard."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import MonthClose, Role, User


def is_month_closed(db: Session, d: date | datetime) -> bool:
    return (
        db.scalar(select(MonthClose.id).where(MonthClose.year == d.year, MonthClose.month == d.month))
        is not None
    )


def assert_month_open(db: Session, d: date | datetime, user: User) -> None:
    """Raise 403 if the month of `d` is closed, unless `user` is an admin."""
    if user.role == Role.admin:
        return
    if is_month_closed(db, d):
        raise HTTPException(status_code=403, detail="เดือนนี้ปิดงวดแล้ว แก้ไขไม่ได้ (ติดต่อ Admin)")
