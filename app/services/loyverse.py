"""Loyverse receipts -> loyverse_receipt / loyverse_daily (cash sales per Asia/Bangkok business day)."""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import settings_store
from app.formatting import THAI_MONTHS_ABBR
from app.models import LoyverseDaily, LoyverseReceipt, MonthClose
from app.services import jobstatus
from app.timeutil import BKK, today_bkk, utcnow

log = logging.getLogger(__name__)

API_BASE = "https://api.loyverse.com/v1.0"
TOKEN_KEY = "loyverse_token"
CASH_IDS_KEY = "loyverse_cash_payment_type_ids"
JOB = "loyverse_sync"
START_MONTH_KEY = "loyverse_start_month"
SYNCED_MONTHS_KEY = "loyverse_synced_months"
MAX_MONTHS_PER_RUN = 3
SETTLE_DAYS = 7  # a month is "done" once it ended at least this many days ago
MAX_ATTEMPTS = 4
_sync_lock = threading.Lock()


class LoyverseError(Exception):
    """Error with a user-facing (Thai) message. Never contains the token."""


@dataclass
class SyncResult:
    receipts: int = 0
    cancelled: int = 0
    dates: list[date] = field(default_factory=list)
    skipped_closed: list[date] = field(default_factory=list)

    def message(self) -> str:
        msg = f"ซิงค์ {self.receipts} ใบเสร็จ ({len(self.dates)} วัน)"
        if self.cancelled:
            msg += f", ข้ามใบที่ยกเลิก {self.cancelled}"
        if self.skipped_closed:
            msg += f", ไม่แก้ {len(self.skipped_closed)} วันที่อยู่ในเดือนที่ปิดงวดแล้ว"
        return msg


# ------------------------------------------------------------------ http
def _sleep(seconds: float) -> None:  # separate function so tests can patch it
    time.sleep(seconds)


def _get(client: httpx.Client, token: str, path: str, params: dict | None = None) -> dict:
    last: str = ""
    for attempt in range(MAX_ATTEMPTS):
        try:
            resp = client.get(f"{API_BASE}{path}", params=params, headers={"Authorization": f"Bearer {token}"})
        except httpx.TransportError as exc:
            last = f"เชื่อมต่อ Loyverse ไม่ได้ ({type(exc).__name__})"
        else:
            if resp.status_code in (401, 403):
                raise LoyverseError("Token ของ Loyverse ไม่ถูกต้องหรือหมดอายุ กรุณาตรวจสอบที่หน้าตั้งค่า Loyverse")
            if resp.status_code == 429 or resp.status_code >= 500:
                last = f"Loyverse ตอบกลับ {resp.status_code}"
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit() and attempt < MAX_ATTEMPTS - 1:
                    _sleep(min(int(retry_after), 30))
                    continue
            elif resp.status_code >= 400:
                raise LoyverseError(f"Loyverse ตอบกลับข้อผิดพลาด {resp.status_code}")
            else:
                try:
                    return resp.json()
                except ValueError:
                    raise LoyverseError("Loyverse ตอบกลับข้อมูลที่อ่านไม่ได้") from None
        if attempt < MAX_ATTEMPTS - 1:
            _sleep(2 ** attempt)
    raise LoyverseError(f"{last} (ลองซ้ำแล้ว {MAX_ATTEMPTS} ครั้ง)")


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0))


def fetch_payment_types(token: str) -> list[dict]:
    with _client() as c:
        data = _get(c, token, "/payment_types")
    return list(data.get("payment_types") or [])


def fetch_receipts(token: str, start_utc: datetime, end_utc: datetime) -> list[dict]:
    out: list[dict] = []
    params: dict = {
        "created_at_min": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "created_at_max": end_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "limit": 250,
    }
    with _client() as c:
        for _ in range(1000):  # hard stop against cursor loops
            data = _get(c, token, "/receipts", params)
            out.extend(data.get("receipts") or [])
            cursor = data.get("cursor")
            if not cursor:
                return out
            params = {**params, "cursor": cursor}
    raise LoyverseError("ข้อมูลใบเสร็จมากผิดปกติ หยุดการซิงค์")


# ------------------------------------------------------------------ parsing
def _to_satang(value) -> int:
    return int((Decimal(str(value or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_dt(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def business_date(receipt: dict) -> date | None:
    text = receipt.get("receipt_date") or receipt.get("created_at")
    if not text:
        return None
    return _parse_dt(text).astimezone(BKK).date()


def cash_satang(receipt: dict, cash_ids: set[str]) -> int:
    """Σ payments in cash types (all ``type == CASH`` payments when no types were selected)."""
    total = 0
    for p in receipt.get("payments") or []:
        if cash_ids:
            ok = str(p.get("payment_type_id") or "").lower() in cash_ids or \
                str(p.get("name") or "").strip().lower() in cash_ids
        else:
            ok = str(p.get("type") or "").upper() == "CASH"
        if ok:
            total += _to_satang(p.get("money_amount"))
    if str(receipt.get("receipt_type") or "SALE").upper() == "REFUND":
        return -abs(total)
    return total


def parse_cash_ids(raw: str | None) -> set[str]:
    return {x.strip().lower() for x in (raw or "").replace("\n", ",").split(",") if x.strip()}


def selected_cash_ids(db: Session, secret_key: str) -> list[str]:
    raw = settings_store.get_setting(db, CASH_IDS_KEY, secret_key) or ""
    return [x.strip() for x in raw.split(",") if x.strip()]


# ------------------------------------------------------------------ sync
def closed_months(db: Session) -> set[tuple[int, int]]:
    return {(r.year, r.month) for r in db.scalars(select(MonthClose))}


def _local_window(first: date, last: date) -> tuple[datetime, datetime]:
    start = datetime(first.year, first.month, first.day, tzinfo=BKK).astimezone(timezone.utc)
    end = datetime(last.year, last.month, last.day, tzinfo=BKK).astimezone(timezone.utc) + timedelta(days=1)
    return start, end


def _guarded(db: Session, secret_key: str, days: int, first: date | None, last: date | None) -> SyncResult:
    """Run ``_sync`` translating unexpected errors; rolls back on failure. Never records status."""
    try:
        return _sync(db, secret_key, days, first, last)
    except LoyverseError:
        db.rollback()
        raise
    except Exception as exc:  # unexpected: log type only, never the token
        db.rollback()
        log.exception("loyverse sync failed")
        raise LoyverseError(f"ข้อผิดพลาดภายใน ({type(exc).__name__})") from None


def sync(db: Session, secret_key: str, days: int = 7, *, first: date | None = None,
         last: date | None = None) -> SyncResult:
    """Fetch receipts for ``[first, last]`` (default: the last ``days`` days) and upsert. Idempotent.

    Records last status in app_setting and commits. Raises ``LoyverseError`` (message is user-safe).
    """
    if not _sync_lock.acquire(blocking=False):
        raise LoyverseError("กำลังซิงค์อยู่ กรุณารอสักครู่")
    try:
        try:
            result = _guarded(db, secret_key, days, first, last)
        except LoyverseError as exc:
            jobstatus.record(db, JOB, False, str(exc), secret_key)
            raise
        jobstatus.record(db, JOB, True, result.message(), secret_key)
        return result
    finally:
        _sync_lock.release()


# ------------------------------------------------------------------ month-based sync
def month_label(year: int, month: int) -> str:
    return f"{THAI_MONTHS_ABBR[month - 1]} {year + 543}"


def _ym(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def parse_month(text: str | None) -> tuple[int, int] | None:
    try:
        y_s, m_s = (text or "").strip().split("-")
        y, m = int(y_s), int(m_s)
    except ValueError:
        return None
    return (y, m) if 1900 <= y <= 2200 and 1 <= m <= 12 else None


def _shift(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def default_start_month() -> tuple[int, int]:
    return today_bkk().year, 1


def get_start_month(db: Session, secret_key: str) -> tuple[int, int]:
    parsed = parse_month(settings_store.get_setting(db, START_MONTH_KEY, secret_key))
    return parsed or default_start_month()


def synced_months(db: Session, secret_key: str) -> set[tuple[int, int]]:
    raw = settings_store.get_setting(db, SYNCED_MONTHS_KEY, secret_key) or ""
    out = set()
    for part in raw.split(","):
        p = parse_month(part)
        if p:
            out.add(p)
    return out


def _save_synced(db: Session, secret_key: str, months: set[tuple[int, int]]) -> None:
    settings_store.set_setting(db, SYNCED_MONTHS_KEY, ",".join(_ym(y, m) for y, m in sorted(months)), secret_key)


def _month_range(year: int, month: int, today: date) -> tuple[date, date, date]:
    first = date(year, month, 1)
    ny, nm = _shift(year, month, 1)
    month_last = date(ny, nm, 1) - timedelta(days=1)
    return first, month_last, min(month_last, today)


def _sync_month_unlocked(db: Session, secret_key: str, year: int, month: int) -> SyncResult:
    """Sync one month and (when settled) mark it synced; commits. No status recorded."""
    today = today_bkk()
    first, month_last, last = _month_range(year, month, today)
    if first > today:
        raise LoyverseError("ยังไม่ถึงเดือนนี้")
    result = _guarded(db, secret_key, 0, first, last)
    if month_last <= today - timedelta(days=SETTLE_DAYS):
        done = synced_months(db, secret_key)
        done.add((year, month))
        _save_synced(db, secret_key, done)
    db.commit()
    return result


def sync_month(db: Session, secret_key: str, year: int, month: int) -> SyncResult:
    """Sync ``[1st of month, min(month end, today)]``; mark the month synced if it ended >= 7 days ago."""
    if not _sync_lock.acquire(blocking=False):
        raise LoyverseError("กำลังซิงค์อยู่ กรุณารอสักครู่")
    try:
        try:
            result = _sync_month_unlocked(db, secret_key, year, month)
        except LoyverseError as exc:
            jobstatus.record(db, JOB, False, f"ซิงค์ {month_label(year, month)} ไม่สำเร็จ: {exc}", secret_key)
            raise
        jobstatus.record(db, JOB, True, f"{month_label(year, month)}: {result.message()}", secret_key)
        return result
    finally:
        _sync_lock.release()


def pending_months(db: Session, secret_key: str, today: date | None = None) -> list[tuple[int, int]]:
    """Past months (start month .. previous month) not yet synced and not closed, oldest first."""
    today = today or today_bkk()
    start = get_start_month(db, secret_key)
    prev = _shift(today.year, today.month, -1)
    done, closed = synced_months(db, secret_key), closed_months(db)
    out, cur = [], start
    while cur <= prev:
        if cur not in done and cur not in closed:
            out.append(cur)
        cur = _shift(*cur, 1)
    return out


def auto_sync(db: Session, secret_key: str, *, backlog: bool = True) -> str:
    """Hourly job / "sync now": current month, early-month recheck of the previous month, then up to
    ``MAX_MONTHS_PER_RUN`` pending past months (oldest first; skipped when ``backlog`` is False).
    A closed current month is skipped. Records one overall status; returns it."""
    if not settings_store.is_set(db, TOKEN_KEY):
        raise LoyverseError("ยังไม่ได้ตั้งค่า Loyverse token")
    if not _sync_lock.acquire(blocking=False):
        raise LoyverseError("กำลังซิงค์อยู่ กรุณารอสักครู่")
    try:
        today = today_bkk()
        cur = (today.year, today.month)
        prev = _shift(*cur, -1)
        closed = closed_months(db)
        step = cur
        try:
            main = None if cur in closed else _sync_month_unlocked(db, secret_key, *cur)
            handled = {cur}
            back: list[tuple[int, int]] = []
            if today.day <= SETTLE_DAYS and prev not in synced_months(db, secret_key) and prev not in closed:
                step = prev
                _sync_month_unlocked(db, secret_key, *prev)
                handled.add(prev)
                back.append(prev)
            pending = [m for m in pending_months(db, secret_key, today) if m not in handled]
            todo = pending[:MAX_MONTHS_PER_RUN] if backlog else []
            for ym in todo:
                step = ym
                _sync_month_unlocked(db, secret_key, *ym)
                back.append(ym)
        except LoyverseError as exc:
            msg = f"ซิงค์ {month_label(*step)} ไม่สำเร็จ: {exc}"
            jobstatus.record(db, JOB, False, msg, secret_key)
            raise LoyverseError(msg) from None
        msg = (f"ซิงค์ {month_label(*cur)} ({main.receipts} ใบเสร็จ)" if main is not None
               else f"เดือน {month_label(*cur)} ปิดงวดแล้ว ไม่ซิงค์")
        if back:
            msg += " · ย้อนหลัง " + ", ".join(month_label(*m) for m in back)
        left = len(pending) - len(todo)
        if left > 0 and backlog:
            msg += f" · เหลือรอ {left} เดือน"
        jobstatus.record(db, JOB, True, msg, secret_key)
        return msg
    finally:
        _sync_lock.release()


def month_statuses(db: Session, secret_key: str) -> list[dict]:
    """One row per month from the start month to the current month, for the admin page."""
    today = today_bkk()
    cur = (today.year, today.month)
    prev = _shift(*cur, -1)
    done, closed = synced_months(db, secret_key), closed_months(db)
    out, ym = [], get_start_month(db, secret_key)
    while ym <= cur:
        first = date(ym[0], ym[1], 1)
        ny, nm = _shift(*ym, 1)
        days, total = db.execute(
            select(func.count(), func.coalesce(func.sum(LoyverseDaily.cash_satang), 0))
            .where(LoyverseDaily.date >= first, LoyverseDaily.date < date(ny, nm, 1))).one()
        if ym in closed:
            state = "ปิดงวดแล้ว"
        elif ym == cur:
            state = "เดือนปัจจุบัน (ซิงค์ทุกชั่วโมง)"
        elif ym in done:
            state = "ซิงค์ครบแล้ว"
        elif ym == prev and today.day <= SETTLE_DAYS:
            state = "รอครบ 7 วัน (ซิงค์ทุกชั่วโมง)"
        else:
            state = "รอซิงค์"
        rcount = db.scalar(select(func.count()).select_from(LoyverseReceipt)
                           .where(LoyverseReceipt.date >= first, LoyverseReceipt.date < date(ny, nm, 1))) or 0
        out.append({"year": ym[0], "month": ym[1], "receipts": int(rcount), "label": month_label(*ym), "state": state,
                    "closed": ym in closed, "synced": ym in done, "current": ym == cur,
                    "days": int(days), "cash_satang": int(total)})
        ym = (ny, nm)
    return out


def _sync(db: Session, secret_key: str, days: int, first: date | None, last: date | None) -> SyncResult:
    token = settings_store.get_setting(db, TOKEN_KEY, secret_key)
    if not token:
        raise LoyverseError("ยังไม่ได้ตั้งค่า Loyverse token")
    if last is None:
        last = today_bkk()
    if first is None:
        first = last - timedelta(days=max(days, 1) - 1)
    if first > last:
        raise LoyverseError("ช่วงวันที่ไม่ถูกต้อง")
    if (last - first).days > 400:
        raise LoyverseError("ช่วงวันที่กว้างเกินไป (สูงสุด 400 วัน)")
    cash_ids = parse_cash_ids(settings_store.get_setting(db, CASH_IDS_KEY, secret_key))
    start_utc, end_utc = _local_window(first, last)
    receipts = fetch_receipts(token, start_utc, end_utc)

    closed = closed_months(db)
    result = SyncResult()
    affected: set[date] = set()
    skipped: set[date] = set()
    now = utcnow()
    for r in receipts:
        rid = str(r.get("receipt_number") or "").strip()
        d = business_date(r)
        if not rid or d is None:
            continue
        existing = db.scalar(select(LoyverseReceipt).where(LoyverseReceipt.receipt_id == rid))
        if existing is not None:
            affected.add(existing.date)
        if (d.year, d.month) in closed or (existing is not None and (existing.date.year, existing.date.month) in closed):
            skipped.add(d)
            continue
        if r.get("cancelled_at"):
            result.cancelled += 1
            if existing is not None:
                db.delete(existing)
                affected.add(existing.date)
            continue
        amount = cash_satang(r, cash_ids)
        is_refund = str(r.get("receipt_type") or "SALE").upper() == "REFUND"
        raw = json.dumps({
            "receipt_number": rid, "type": r.get("receipt_type"), "created_at": r.get("created_at"),
            "payments": [{"payment_type_id": p.get("payment_type_id"), "type": p.get("type"),
                          "money_amount": p.get("money_amount")} for p in r.get("payments") or []],
        }, ensure_ascii=False)
        if existing is None:
            db.add(LoyverseReceipt(receipt_id=rid, date=d, cash_satang=amount, is_refund=is_refund, raw_json=raw))
        else:
            existing.date, existing.cash_satang, existing.is_refund, existing.raw_json = d, amount, is_refund, raw
        affected.add(d)
        result.receipts += 1
    db.flush()

    for d in sorted(affected):
        if (d.year, d.month) in closed:
            skipped.add(d)
            continue
        total = db.scalar(select(func.coalesce(func.sum(LoyverseReceipt.cash_satang), 0))
                          .where(LoyverseReceipt.date == d)) or 0
        row = db.scalar(select(LoyverseDaily).where(LoyverseDaily.date == d))
        if row is None:
            db.add(LoyverseDaily(date=d, cash_satang=int(total), synced_at=now))
        else:
            row.cash_satang, row.synced_at = int(total), now
    db.flush()
    result.dates = sorted(affected - skipped)
    result.skipped_closed = sorted(skipped)
    return result
