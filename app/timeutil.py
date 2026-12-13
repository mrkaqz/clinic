"""Time helpers. Thailand has no DST, so a fixed UTC+7 offset is exact."""
from datetime import date, datetime, timedelta, timezone

BKK = timezone(timedelta(hours=7), "Asia/Bangkok")


def utcnow() -> datetime:
    """Naive UTC timestamp (what we store in technical columns)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def now_bkk() -> datetime:
    return datetime.now(BKK)


def today_bkk() -> date:
    return now_bkk().date()
