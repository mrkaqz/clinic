"""Freeze the key figures of a ``MonthReport`` as JSON (stored in ``month_close.snapshot_json``).

All money values are integer satang. Dataclasses are converted to plain dicts by ``to_plain``.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import json
from typing import Any

from app.services.ledger import MonthReport

SNAPSHOT_VERSION = 1


def to_plain(obj: Any) -> Any:
    """dataclass / dict / sequence / enum / date -> JSON-safe plain structure (dict keys become str)."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_plain(v) for v in obj]
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, (dt.date, dt.datetime)):
        return obj.isoformat()
    return obj


def snapshot_month(rep: MonthReport) -> dict:
    p = rep.profit
    return {
        "version": SNAPSHOT_VERSION,
        "year_ad": rep.year_ad,
        "year_be": rep.year_be,
        "month": rep.month,
        "income": rep.income,
        "treatment_total": rep.treatment_total,
        "surgery_total": rep.surgery_total,
        "us_total": rep.us_total,
        "shop_surgery_share": rep.shop_surgery_share,
        "refunds": rep.refunds,
        "expenses_by_category": to_plain(dict(rep.expenses_by_category)),
        "expenses_total": rep.expenses_total,
        "payroll_lines": [to_plain(line) for line in rep.payroll.lines],
        "payroll_total": rep.payroll.total,
        "profit": p.profit,
        "recon_diff": rep.recon_diff,
        "pending_days": rep.pending_days,
        "unclassified_count": rep.unclassified_count,
        "balances": [
            {
                "name": b.name, "kind": b.kind, "opening": b.opening, "inflow": b.inflow,
                "outflow": b.outflow, "closing": b.closing, "adjustments": b.adjustments,
                "statement_closing": b.statement_closing, "statement_mismatch": b.statement_mismatch,
            }
            for b in rep.balances
        ],
        "warnings": list(rep.warnings),
    }


def dumps(rep: MonthReport) -> str:
    return json.dumps(snapshot_month(rep), ensure_ascii=False, sort_keys=True)
