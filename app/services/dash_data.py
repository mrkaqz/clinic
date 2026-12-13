"""Chart/KPI payload for the dashboard, built once per request from the ledger reports."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.formatting import THAI_MONTHS_ABBR, baht
from app.models import MonthClose
from app.services import ledger


def _b(satang: int | None) -> float | None:
    return None if satang is None else round(satang / 100, 2)


def _prev_year_months(db: Session, year_ad: int) -> list[dict | None]:
    """Income/profit (satang) per month of ``year_ad``: frozen snapshot when the month is closed, else computed."""
    closed = {c.month: c.snapshot_json for c in db.scalars(select(MonthClose).where(MonthClose.year == year_ad))}
    out: list[dict | None] = []
    for m in range(1, 13):
        snap = None
        if closed.get(m):
            try:
                snap = json.loads(closed[m])
            except ValueError:
                snap = None
        if snap and "income" in snap and "profit" in snap:
            out.append({"income": snap["income"], "profit": snap["profit"]})
        else:
            r = ledger.month_report(db, year_ad, m)
            out.append({"income": r.income, "profit": r.profit.profit})
    return out


def build(db: Session, year_ad: int, month: int) -> dict:
    """Returns ``{"kpis": [...], "data": {...}, "warnings": [...]}``; ``data`` is the JSON for dashboard.js."""
    year_be = year_ad + 543
    yr = ledger.year_report(db, year_be)  # computed once; the selected month is reused from it
    rep = yr.months[month - 1]
    prev = _prev_year_months(db, year_ad - 1)
    ytd_diff = sum(m.recon_diff for m in yr.months[:month])

    kpis = [
        {"label": "รายได้", "value": baht(rep.income)},
        {"label": "รายจ่าย", "value": baht(rep.expenses_total)},
        {"label": "Payroll", "value": baht(rep.payroll.total)},
        {"label": "กำไร", "value": baht(rep.profit.profit), "neg": rep.profit.profit < 0},
        {"label": "Diff เดือนนี้", "value": baht(rep.recon_diff), "neg": rep.recon_diff < 0},
        {"label": f"Diff สะสมต้นปี–{THAI_MONTHS_ABBR[month - 1]}", "value": baht(ytd_diff), "neg": ytd_diff < 0},
    ]
    for b in rep.balances:
        kpis.append({"label": f"ยอดคงเหลือ {b.name}", "value": baht(b.closing), "neg": b.closing < 0})

    partners: dict[int, str] = {}
    for q in yr.quarters:
        if q.dividends:
            for ln in q.dividends.lines:
                partners[ln.person] = q.names.get(ln.person, str(ln.person))
    dividends = [
        {"name": name, "values": [
            _b(next((ln.share for ln in q.dividends.lines if ln.person == pid), 0)) if q.dividends else None
            for q in yr.quarters]}
        for pid, name in partners.items()
    ]

    data = {
        "year_be": year_be, "month": month,
        "daily": {
            "labels": [d.date.day for d in rep.days],
            "expected": [_b(d.keyed) for d in rep.days],
            "actual": [_b(d.recon.actual) for d in rep.days],
        },
        "mix": {"labels": ["รักษา", "ผ่าตัด", "Ultrasound"],
                "values": [_b(max(rep.treatment_total, 0)), _b(rep.surgery_total), _b(rep.us_total)]},
        "expenses": {"labels": list(rep.expenses_by_category), "values": [_b(v) for v in rep.expenses_by_category.values()]},
        "trend": {
            "labels": THAI_MONTHS_ABBR,
            "year_be": year_be,
            "income": [_b(m.income) for m in yr.months],
            "profit": [_b(m.profit.profit) for m in yr.months],
            "prev_income": [_b(p["income"]) for p in prev],
            "prev_profit": [_b(p["profit"]) for p in prev],
        },
        "dividends": {"labels": ["Q1", "Q2", "Q3", "Q4"], "datasets": dividends},
    }
    return {"kpis": kpis, "data": data, "warnings": rep.warnings, "rep": rep}
