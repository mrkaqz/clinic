"""Operations router: Loyverse settings/sync, month close, audit log, local backups."""
from __future__ import annotations

import importlib
import json
import logging
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth, maintenance, scheduler, settings_store
from app.audit import log_change
from app.db import get_db
from app.formatting import THAI_MONTHS_FULL
from app.models import AuditLog, MonthClose, User
from app.routers._common import back, job_status as _status, local_time as _local_time
from app.services import ledger, loyverse, onedrive, restore, snapshot
from app.timeutil import BKK, today_bkk
from app.web import check_date, render

log = logging.getLogger(__name__)
router = APIRouter()


def _safe_next(path: str | None, default: str) -> str:
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path and "\n" not in path:
        return path
    return default


# ====================================================================== Loyverse
@router.get("/ops/loyverse")
def loyverse_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    token_set = settings_store.is_set(db, loyverse.TOKEN_KEY)
    selected = {x.lower() for x in loyverse.selected_cash_ids(db, secret)}
    types: list[dict] = []
    types_error = None
    if token_set:
        try:
            token = settings_store.get_setting(db, loyverse.TOKEN_KEY, secret) or ""
            types = [{"id": t.get("id"), "name": t.get("name"), "type": t.get("type"),
                      "checked": str(t.get("id", "")).lower() in selected if selected else t.get("type") == "CASH"}
                     for t in loyverse.fetch_payment_types(token)]
        except loyverse.LoyverseError as exc:
            types_error = str(exc)
    today = today_bkk()
    return render(request, "ops/loyverse.html", {
        "token_set": token_set, "types": types, "types_error": types_error,
        "using_default": not selected, "status": _status(db, request, loyverse.JOB),
        "default_from": (today - timedelta(days=30)).isoformat(), "default_to": today.isoformat(),
        "months": list(reversed(loyverse.month_statuses(db, secret))),
        "start_month": "%04d-%02d" % loyverse.get_start_month(db, secret),
        "start_month_label": loyverse.month_label(*loyverse.get_start_month(db, secret)),
        "max_month": today.strftime("%Y-%m"),
    })


@router.post("/ops/loyverse/settings")
async def loyverse_settings(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(auth.require_admin)):
    form = await request.form()
    secret = request.app.state.settings.secret_key
    changed: dict[str, str] = {}
    token = str(form.get("token", "")).strip()
    if form.get("clear_token") == "on":
        settings_store.set_setting(db, loyverse.TOKEN_KEY, None, secret)
        changed["token"] = "(ล้างค่า)"
    elif token:
        settings_store.set_setting(db, loyverse.TOKEN_KEY, token, secret)
        changed["token"] = "(ตั้งค่าใหม่)"
    if form.get("types_submitted") == "1":
        ids = [str(v).strip() for v in form.getlist("cash_id") if str(v).strip()]
        settings_store.set_setting(db, loyverse.CASH_IDS_KEY, ",".join(ids), secret)
        changed["cash_payment_type_ids"] = ",".join(ids) or "(ค่าเริ่มต้น: ชนิด CASH)"
    start_raw = str(form.get("start_month", "")).strip()
    if start_raw:
        parsed = loyverse.parse_month(start_raw) if len(start_raw) == 7 else None
        cur = today_bkk()
        if parsed is None or parsed < (2020, 1) or parsed > (cur.year, cur.month):
            db.rollback()
            return back(db, request, "/ops/loyverse", "เดือนเริ่มซิงค์ไม่ถูกต้อง (ต้องอยู่ระหว่าง 2020-01 ถึงเดือนปัจจุบัน)", "error")
        if start_raw != "%04d-%02d" % loyverse.get_start_month(db, secret):
            settings_store.set_setting(db, loyverse.START_MONTH_KEY, start_raw, secret)
            changed["start_month"] = start_raw
    log_change(db, user, "update", "app_setting", "loyverse", None, changed)  # token never logged
    db.commit()
    return back(db, request, "/ops/loyverse", "บันทึกการตั้งค่า Loyverse แล้ว")


@router.post("/ops/loyverse/sync")
async def loyverse_sync_now(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(auth.require_editor)):
    form = await request.form()
    target = _safe_next(str(form.get("next", "")), "/month")
    secret = request.app.state.settings.secret_key
    try:
        msg = await run_in_threadpool(loyverse.auto_sync, db, secret, backlog=False)
    except loyverse.LoyverseError as exc:
        return back(db, request, target, str(exc), "error")
    return back(db, request, target, msg)


@router.post("/ops/loyverse/resync")
async def loyverse_resync(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(auth.require_admin)):
    form = await request.form()
    try:
        first = date.fromisoformat(str(form.get("date_from", "")))
        last = date.fromisoformat(str(form.get("date_to", "")))
    except ValueError:
        return back(db, request, "/ops/loyverse", "วันที่ไม่ถูกต้อง", "error")
    secret = request.app.state.settings.secret_key
    try:
        res = await run_in_threadpool(lambda: loyverse.sync(db, secret, first=first, last=last))
    except loyverse.LoyverseError as exc:
        return back(db, request, "/ops/loyverse", str(exc), "error")
    log_change(db, user, "resync", "loyverse", None, None,
               {"from": first, "to": last, "receipts": res.receipts})
    db.commit()
    return back(db, request, "/ops/loyverse", res.message())


@router.post("/ops/loyverse/month")
async def loyverse_month_resync(request: Request, db: Session = Depends(get_db),
                                user: User = Depends(auth.require_admin)):
    form = await request.form()
    try:
        year, month = int(str(form.get("year", ""))), int(str(form.get("month", "")))
        if not (2020 <= year <= 2200 and 1 <= month <= 12):
            raise ValueError
        if date(year, month, 1) > today_bkk():
            raise ValueError
    except ValueError:
        return back(db, request, "/ops/loyverse", "เดือนไม่ถูกต้อง", "error")
    if (year, month) in loyverse.closed_months(db):
        return back(db, request, "/ops/loyverse",
                    f"เดือน {loyverse.month_label(year, month)} ปิดงวดแล้ว ซิงค์ไม่ได้ (เปิดเดือนก่อน)", "error")
    secret = request.app.state.settings.secret_key
    try:
        res = await run_in_threadpool(loyverse.sync_month, db, secret, year, month)
    except loyverse.LoyverseError as exc:
        return back(db, request, "/ops/loyverse", str(exc), "error")
    log_change(db, user, "resync", "loyverse", f"{year}-{month:02d}", None,
               {"month": f"{year}-{month:02d}", "receipts": res.receipts})
    db.commit()
    return back(db, request, "/ops/loyverse", f"{loyverse.month_label(year, month)}: {res.message()}")


# ====================================================================== month close
def _year_param(raw: str | None) -> int:
    try:
        y = int(raw or "")
    except ValueError:
        return today_bkk().year + 543
    return y if 2400 <= y <= 2700 else today_bkk().year + 543


@router.get("/close")
def close_page(request: Request, year: str | None = None, db: Session = Depends(get_db),
               user: User = Depends(auth.require_admin)):
    year_be = _year_param(year)
    year_ad = year_be - 543
    closes = {(c.year, c.month): c for c in db.scalars(select(MonthClose).where(MonthClose.year == year_ad))}
    names = {u.id: u.username for u in db.scalars(select(User))}
    rows = []
    for m in range(1, 13):
        rep = ledger.month_report(db, year_ad, m)
        c = closes.get((year_ad, m))
        rows.append({
            "month": m, "name": THAI_MONTHS_FULL[m - 1], "closed": c is not None,
            "closed_by": names.get(c.closed_by, "-") if c else None,
            "closed_at": _local_time(c.closed_at.isoformat()) if c else None,
            "unclassified": rep.unclassified_count, "pending": rep.pending_days,
            "profit": rep.profit.profit,
        })
    cur = today_bkk().year + 543
    return render(request, "ops/close.html", {
        "year_be": year_be, "rows": rows, "years": sorted({cur - 1, cur, cur + 1, year_be}),
    })


@router.post("/close/{year_be}/{month}/close")
def close_month(year_be: int, month: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(auth.require_admin)):
    if not (1 <= month <= 12) or not (2400 <= year_be <= 2700):
        raise HTTPException(404, "ไม่พบเดือน")
    year_ad = year_be - 543
    url = f"/close?year={year_be}"
    if db.scalar(select(MonthClose.id).where(MonthClose.year == year_ad, MonthClose.month == month)):
        return back(db, request, url, "เดือนนี้ปิดงวดแล้ว", "error")
    rep = ledger.month_report(db, year_ad, month)
    snap = snapshot.snapshot_month(rep)
    row = MonthClose(year=year_ad, month=month, closed_by=user.id, snapshot_json=json.dumps(
        snap, ensure_ascii=False, sort_keys=True))
    db.add(row)
    db.flush()
    log_change(db, user, "close", "month_close", f"{year_ad}-{month:02d}", None,
               {"income": snap["income"], "profit": snap["profit"], "unclassified": snap["unclassified_count"],
                "pending_days": snap["pending_days"]})
    db.commit()
    msg = f"ปิดเดือน {THAI_MONTHS_FULL[month - 1]} {year_be} แล้ว"
    warn = []
    exp_warn = _generate_and_upload_exports(request, db, year_be, year_ad, month)
    if exp_warn:
        warn.append(exp_warn)
    if rep.unclassified_count:
        warn.append(f"ยังมี statement ไม่จัดหมวด {rep.unclassified_count} รายการ")
    if rep.pending_days:
        warn.append(f"มีวันรอ statement {rep.pending_days} วัน")
    if warn:
        msg += " (คำเตือน: " + ", ".join(warn) + ")"
    return back(db, request, url, msg, "error" if warn else "ok")


def _generate_and_upload_exports(request: Request, db: Session, year_be: int, year_ad: int, month: int) -> str | None:
    """Generate the month's PDF/Excel exports and queue the OneDrive upload. Returns a warning or None."""
    settings = request.app.state.settings
    out_dir = settings.data_dir / "exports" / str(year_be)
    try:
        mod = importlib.import_module("app.services.export")
        gen = getattr(mod, "generate_month_exports_with_warnings", None)
        plain = getattr(mod, "generate_month_exports")
    except (ImportError, AttributeError):
        log.warning("generate_month_exports not available; month exports skipped")
        return "ยังไม่ได้สร้างไฟล์ส่งออกรายเดือน (ฟังก์ชันส่งออกยังไม่พร้อม)"
    warnings: list[str] = []
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if gen is not None:
            paths, warnings = gen(db, year_ad, month, out_dir)
            files = list(paths)
        else:
            files = list(plain(db, year_ad, month, out_dir))
    except Exception as exc:
        log.exception("month export generation failed")
        return f"สร้างไฟล์ส่งออกรายเดือนไม่สำเร็จ ({type(exc).__name__})"
    try:
        if files and onedrive.is_connected(db):
            onedrive.upload_in_background(settings, files)
    except Exception:
        log.exception("could not queue onedrive export upload")
        warnings.append("สร้างไฟล์ส่งออกแล้ว แต่เริ่มอัปโหลด OneDrive ไม่สำเร็จ")
    return "; ".join(warnings) or None


@router.post("/close/{year_be}/{month}/reopen")
def reopen_month(year_be: int, month: int, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(auth.require_admin)):
    if not (1 <= month <= 12) or not (2400 <= year_be <= 2700):
        raise HTTPException(404, "ไม่พบเดือน")
    year_ad = year_be - 543
    url = f"/close?year={year_be}"
    row = db.scalar(select(MonthClose).where(MonthClose.year == year_ad, MonthClose.month == month))
    if row is None:
        return back(db, request, url, "เดือนนี้ยังไม่ได้ปิดงวด", "error")
    log_change(db, user, "reopen", "month_close", f"{year_ad}-{month:02d}",
               {"closed_by": row.closed_by, "closed_at": row.closed_at, "snapshot": row.snapshot_json}, None)
    db.delete(row)  # snapshot goes with the row
    db.commit()
    return back(db, request, url, f"เปิดเดือน {THAI_MONTHS_FULL[month - 1]} {year_be} แล้ว")


# ====================================================================== audit log
PAGE_SIZE = 50


def _diff_rows(before_json: str | None, after_json: str | None) -> list[dict]:
    def load(text):
        if not text:
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            return {"(raw)": text}
        return data if isinstance(data, dict) else {"(value)": data}

    b, a = load(before_json), load(after_json)
    rows = []
    for k in sorted(set(a) | set(b)):
        bv, av = b.get(k), a.get(k)
        rows.append({
            "key": k, "before": "" if k not in b else json.dumps(bv, ensure_ascii=False),
            "after": "" if k not in a else json.dumps(av, ensure_ascii=False),
            "changed": (k in b) != (k in a) or bv != av,
        })
    return rows


@router.get("/audit")
def audit_page(request: Request, user_id: str = "", entity: str = "", date_from: str = "", date_to: str = "",
               page: int = 1, db: Session = Depends(get_db), me: User = Depends(auth.require_admin)):
    q = select(AuditLog)
    uid = int(user_id) if user_id.strip().isdigit() else None
    if uid is not None:
        q = q.where(AuditLog.user_id == uid)
    if entity.strip():
        q = q.where(AuditLog.entity == entity.strip())
    try:
        if date_from:
            d0 = check_date(date.fromisoformat(date_from))
            q = q.where(AuditLog.at >= datetime.combine(d0, datetime.min.time()) - timedelta(hours=7))
        if date_to:
            d1 = check_date(date.fromisoformat(date_to))
            q = q.where(AuditLog.at < datetime.combine(d1 + timedelta(days=1),
                                                       datetime.min.time()) - timedelta(hours=7))
    except (ValueError, HTTPException):
        date_from = date_to = ""
        q = select(AuditLog)
        if uid is not None:
            q = q.where(AuditLog.user_id == uid)
        if entity.strip():
            q = q.where(AuditLog.entity == entity.strip())
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 1), pages)
    logs = db.scalars(q.order_by(AuditLog.id.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).all()
    users = {u.id: u.username for u in db.scalars(select(User))}
    entries = [{
        "id": r.id, "at": _local_time(r.at.isoformat()), "user": users.get(r.user_id, "-") if r.user_id else "-",
        "action": r.action, "entity": r.entity, "entity_id": r.entity_id or "",
        "diff": _diff_rows(r.before_json, r.after_json),
    } for r in logs]
    entities = list(db.scalars(select(AuditLog.entity).distinct().order_by(AuditLog.entity)))
    return render(request, "ops/audit.html", {
        "entries": entries, "users": users, "entities": entities, "f_user": uid, "f_entity": entity,
        "date_from": date_from, "date_to": date_to, "page": page, "pages": pages, "total": total,
    })


# ====================================================================== backups
def _backup_view(data_dir) -> list[dict]:
    out = []
    for p in scheduler.list_backups(data_dir):
        ts = scheduler.backup_timestamp(p.name)
        out.append({"name": p.name, "size": p.stat().st_size,
                    "when": f"{ts.day:02d}/{ts.month:02d}/{ts.year + 543} {ts:%H:%M}" if ts else ""})
    return out


@router.get("/ops/backup")
def backup_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    return render(request, "ops/backup.html", {
        "backups": _backup_view(request.app.state.settings.data_dir),
        "backup_status": _status(db, request, "backup"),
        "loyverse_status": _status(db, request, loyverse.JOB),
        "purge_status": _status(db, request, "purge_sessions"),
    })


@router.post("/ops/backup/run")
async def backup_run(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    settings = request.app.state.settings
    try:
        # local backup is made now; the OneDrive upload continues in a background thread
        path = await run_in_threadpool(scheduler.run_locked_backup, settings, True)
    except scheduler.BackupBusy:
        return back(db, request, "/ops/backup", maintenance.BACKUP_BUSY_MESSAGE, "error")
    except Exception as exc:
        return back(db, request, "/ops/backup", f"สำรองข้อมูลไม่สำเร็จ ({type(exc).__name__})", "error")
    log_change(db, user, "backup", "backup", path.name, None, {"file": path.name})
    db.commit()
    return back(db, request, "/ops/backup", f"สำรองข้อมูลแล้ว: {path.name}")


@router.get("/ops/backup/download/{name}")
def backup_download(name: str, request: Request, user: User = Depends(auth.require_admin)):
    if not scheduler.BACKUP_RE.match(name):
        raise HTTPException(404, "ไม่พบไฟล์")
    d = scheduler.backups_dir(request.app.state.settings.data_dir).resolve()
    path = (d / name).resolve()
    if path.parent != d or not path.is_file():
        raise HTTPException(404, "ไม่พบไฟล์")
    return FileResponse(path, media_type="application/gzip", filename=name)


@router.post("/ops/backup/restore")
async def backup_restore(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    form = await request.form()
    if str(form.get("confirm", "")).strip() != "RESTORE":
        return back(db, request, "/ops/backup", "ต้องพิมพ์ RESTORE เพื่อยืนยัน", "error")
    name = str(form.get("name", ""))
    if not scheduler.BACKUP_RE.match(name):
        return back(db, request, "/ops/backup", "ไม่พบไฟล์", "error")
    settings = request.app.state.settings
    d = scheduler.backups_dir(settings.data_dir).resolve()
    path = (d / name).resolve()
    if path.parent != d or not path.is_file():
        return back(db, request, "/ops/backup", "ไม่พบไฟล์", "error")
    username = user.username
    db.close()  # release our SQLite connection before the file swap
    try:
        await run_in_threadpool(restore.restore_local, settings, path, username)
    except restore.RestoreError as exc:
        return back(db, request, "/ops/backup", f"กู้คืนไม่สำเร็จ: {exc}", "error")
    resp = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(request, resp)
    return resp
