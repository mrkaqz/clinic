"""Display/parse helpers: baht, percents, Buddhist-era Thai dates."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

THAI_MONTHS_ABBR = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
THAI_MONTHS_FULL = [
    "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
    "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม",
]

BE_OFFSET = 543
MAX_SATANG = 10**12  # sanity bound (10 billion baht)


def to_be(year_ad: int) -> int:
    return year_ad + BE_OFFSET


def to_ad(year_be: int) -> int:
    return year_be - BE_OFFSET


def baht(satang: int | None) -> str:
    """Satang -> '1,234.50' (negative -> '-1,234.50'). None -> ''."""
    if satang is None:
        return ""
    sign = "-" if satang < 0 else ""
    whole, frac = divmod(abs(int(satang)), 100)
    return f"{sign}{whole:,}.{frac:02d}"


def baht_plain(satang: int | None) -> str:
    """Satang -> '1234.50' without grouping (for <input> values)."""
    if satang is None:
        return ""
    sign = "-" if satang < 0 else ""
    whole, frac = divmod(abs(int(satang)), 100)
    return f"{sign}{whole}.{frac:02d}"


def thaidate(value: date | datetime | None, full_month: bool = False) -> str:
    """date -> '1 ส.ค. 2569' (Buddhist year = AD + 543)."""
    if value is None:
        return ""
    months = THAI_MONTHS_FULL if full_month else THAI_MONTHS_ABBR
    return f"{value.day} {months[value.month - 1]} {to_be(value.year)}"


def thaidate_short(value: date | datetime | None) -> str:
    """date -> '1 ต.ค.' (no year)."""
    if value is None:
        return ""
    return f"{value.day} {THAI_MONTHS_ABBR[value.month - 1]}"


def thai_month_year(year_ad: int, month: int) -> str:
    return f"{THAI_MONTHS_FULL[month - 1]} {to_be(year_ad)}"


def parse_baht(text: str | None, *, allow_negative: bool = False) -> int:
    """'1,234.50' -> 123450 satang. Empty -> 0. Raises ValueError (Thai message)."""
    s = (text or "").replace(",", "").replace(" ", "").strip()
    if s == "":
        return 0
    if not re.fullmatch(r"-?\d+(\.\d{1,2})?", s):
        raise ValueError("จำนวนเงินไม่ถูกต้อง (ทศนิยมไม่เกิน 2 ตำแหน่ง)")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:  # pragma: no cover - regex guards this
        raise ValueError("จำนวนเงินไม่ถูกต้อง") from exc
    if d < 0 and not allow_negative:
        raise ValueError("จำนวนเงินต้องไม่ติดลบ")
    satang = int((d * 100).to_integral_value())
    if abs(satang) > MAX_SATANG:
        raise ValueError("จำนวนเงินมากเกินไป")
    return satang


def parse_percent_bp(text: str | None) -> int:
    """'70' -> 7000 bp, '12.5' -> 1250 bp. Empty -> 0. Raises ValueError."""
    s = (text or "").replace("%", "").replace(" ", "").strip()
    if s == "":
        return 0
    if not re.fullmatch(r"\d+(\.\d{1,2})?", s):
        raise ValueError("เปอร์เซ็นต์ไม่ถูกต้อง (ทศนิยมไม่เกิน 2 ตำแหน่ง)")
    bp = int((Decimal(s) * 100).to_integral_value())
    if bp > 10000:
        raise ValueError("เปอร์เซ็นต์ต้องไม่เกิน 100")
    return bp


def bp_to_pct(bp: int | None) -> str:
    """7000 -> '70', 1250 -> '12.5', 1205 -> '12.05'."""
    if not bp:
        return "0"
    whole, frac = divmod(int(bp), 100)
    return f"{whole}" if frac == 0 else f"{whole}.{frac:02d}".rstrip("0")


def register_filters(env) -> None:
    env.filters["baht"] = baht
    env.filters["baht_plain"] = baht_plain
    env.filters["thaidate"] = thaidate
    env.filters["thaidate_short"] = thaidate_short
    env.filters["pct"] = bp_to_pct
