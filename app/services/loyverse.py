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
from app.models import LoyverseDaily, LoyverseReceipt, MonthClose
from app.services import jobstatus
from app.timeutil import BKK, today_bkk, utcnow

log = logging.getLogger(__name__)

API_BASE = "https://api.loyverse.com/v1.0"
TOKEN_KEY = "loyverse_token"
CASH_IDS_KEY = "loyverse_cash_payment_type_ids"
JOB = "loyverse_sync"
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
def _closed_months(db: Session) -> set[tuple[int, int]]:
    return {(r.year, r.month) for r in db.scalars(select(MonthClose))}


def _local_window(first: date, last: date) -> tuple[datetime, datetime]:
    start = datetime(first.year, first.month, first.day, tzinfo=BKK).astimezone(timezone.utc)
    end = datetime(last.year, last.month, last.day, tzinfo=BKK).astimezone(timezone.utc) + timedelta(days=1)
    return start, end


def sync(db: Session, secret_key: str, days: int = 7, *, first: date | None = None,
         last: date | None = None) -> SyncResult:
    """Fetch receipts for ``[first, last]`` (default: the last ``days`` days) and upsert. Idempotent.

    Records last status in app_setting and commits. Raises ``LoyverseError`` (message is user-safe).
    """
    if not _sync_lock.acquire(blocking=False):
        raise LoyverseError("กำลังซิงค์อยู่ กรุณารอสักครู่")
    try:
        try:
            result = _sync(db, secret_key, days, first, last)
        except LoyverseError as exc:
            db.rollback()
            jobstatus.record(db, JOB, False, str(exc), secret_key)
            raise
        except Exception as exc:  # unexpected: log type only, never the token
            db.rollback()
            log.exception("loyverse sync failed")
            jobstatus.record(db, JOB, False, f"ข้อผิดพลาดภายใน ({type(exc).__name__})", secret_key)
            raise LoyverseError(f"ข้อผิดพลาดภายใน ({type(exc).__name__})") from None
        jobstatus.record(db, JOB, True, result.message(), secret_key)
        return result
    finally:
        _sync_lock.release()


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

    closed = _closed_months(db)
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
