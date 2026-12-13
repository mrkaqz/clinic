"""Audit trail helper. Callers commit; this only adds the row."""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog, User


def _default(o: Any) -> str:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if hasattr(o, "value"):  # enums
        return str(o.value)
    return str(o)


def _dump(data: Any) -> str | None:
    if data is None:
        return None
    return json.dumps(data, ensure_ascii=False, default=_default, sort_keys=True)


def log_change(
    db: Session,
    user: User | None,
    action: str,
    entity: str,
    entity_id: Any,
    before: Any = None,
    after: Any = None,
) -> AuditLog:
    row = AuditLog(
        user_id=user.id if user else None,
        action=action,
        entity=entity,
        entity_id=None if entity_id is None else str(entity_id),
        before_json=_dump(before),
        after_json=_dump(after),
    )
    db.add(row)
    return row
