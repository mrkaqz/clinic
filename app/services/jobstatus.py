"""Last-run status of background jobs, stored in app_setting (plain, never secrets)."""
from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app import settings_store
from app.timeutil import utcnow


def record(db: Session, job: str, ok: bool, message: str, secret_key: str) -> None:
    """Persist ``{at, ok, message}`` for ``job``. Caller's session is committed."""
    payload = json.dumps(
        {"at": utcnow().isoformat(timespec="seconds"), "ok": ok, "message": (message or "")[:500]},
        ensure_ascii=False,
    )
    settings_store.set_setting(db, f"job_status_{job}", payload, secret_key)
    db.commit()


def get(db: Session, job: str, secret_key: str) -> dict | None:
    raw = settings_store.get_setting(db, f"job_status_{job}", secret_key)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
