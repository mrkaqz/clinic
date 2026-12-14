"""OneDrive offsite backup: settings, device-code connect, status, remote list, restore."""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import auth, maintenance, scheduler, settings_store
from app.audit import log_change
from app.db import get_db
from app.models import User
from app.routers._common import back
from app.services import jobstatus, onedrive, restore
from app.web import render

log = logging.getLogger(__name__)
router = APIRouter()

PAGE = "/ops/onedrive"
CONFIRM_WORD = "RESTORE"
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _local(value: str | None) -> str:
    if not value:
        return "-"
    try:
        dt = datetime.fromisoformat(value).replace(tzinfo=None) + timedelta(hours=7)
    except ValueError:
        return value
    return f"{dt.day:02d}/{dt.month:02d}/{dt.year + 543} {dt:%H:%M}"


def _sid(request: Request) -> str:
    return request.state.session.id


def _run_in_background(fn, *args) -> None:
    onedrive._spawn(fn, *args)


@router.get(PAGE)
def onedrive_page(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    cfg = onedrive.load_config(db, secret)
    st = jobstatus.get(db, onedrive.JOB, secret)
    if st:
        st = {**st, "at_local": _local(st.get("at"))}
    pend = onedrive.pending_for(_sid(request))
    return render(request, "onedrive/index.html", {
        "cfg": cfg, "connected": onedrive.is_connected(db), "pending": pend,
        "authorities": list(onedrive.AUTHORITIES.items()),
        "authority_key": next((k for k, v in onedrive.AUTHORITIES.items() if v == cfg.authority), "common"),
        "status": st, "last_upload": _local(settings_store.get_setting(db, onedrive.KEY_LAST_UPLOAD, secret)),
        "passphrase_set": bool(os.environ.get("BACKUP_PASSPHRASE")),
        "confirm_word": CONFIRM_WORD,
    })


@router.post(PAGE + "/settings")
async def onedrive_settings(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(auth.require_admin)):
    form = await request.form()
    secret = request.app.state.settings.secret_key
    old = onedrive.load_config(db, secret)
    client_id = str(form.get("client_id", "")).strip()
    if client_id and not _CLIENT_ID_RE.match(client_id):
        return back(db, request, PAGE, "Client ID ไม่ถูกต้อง", "error")
    authority = onedrive.AUTHORITIES.get(str(form.get("authority", "common")), onedrive.AUTHORITIES["common"])
    try:
        folder = onedrive.clean_folder(str(form.get("folder", "")))
    except ValueError as exc:
        return back(db, request, PAGE, str(exc), "error")
    encrypt = form.get("encrypt") == "on"
    settings_store.set_setting(db, onedrive.KEY_CLIENT_ID, client_id, secret)
    settings_store.set_setting(db, onedrive.KEY_AUTHORITY, authority, secret)
    settings_store.set_setting(db, onedrive.KEY_FOLDER, folder, secret)
    settings_store.set_setting(db, onedrive.KEY_ENCRYPT, "1" if encrypt else "0", secret)
    note = ""
    if (client_id, authority) != (old.client_id, old.authority) and onedrive.is_connected(db):
        onedrive.disconnect(db, secret)  # token cache belongs to the old app registration
        note = " (ยกเลิกการเชื่อมต่อเดิมแล้ว กรุณาเชื่อมต่อใหม่)"
    log_change(db, user, "update", "app_setting", "onedrive", None,
               {"client_id": client_id, "authority": authority, "folder": folder, "encrypt": encrypt})
    db.commit()
    return back(db, request, PAGE, "บันทึกการตั้งค่า OneDrive แล้ว" + note)


# ---------------------------------------------------------------- connect / disconnect
@router.post(PAGE + "/connect")
async def onedrive_connect(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    cfg = onedrive.load_config(db, secret)
    try:
        await run_in_threadpool(onedrive.start_device_flow, _sid(request), cfg, secret)
    except onedrive.OneDriveError as exc:
        return back(db, request, PAGE, str(exc), "error")
    return RedirectResponse(PAGE, status_code=303)


@router.get(PAGE + "/connect/status")
def onedrive_connect_status(request: Request, user: User = Depends(auth.require_admin)):
    pend = onedrive.pending_for(_sid(request))
    resp = render(request, "onedrive/_connect.html", {"pending": pend})
    if pend and pend.state == "ok":
        onedrive.clear_pending(_sid(request))
        resp.headers["HX-Refresh"] = "true"
    return resp


@router.post(PAGE + "/connect/cancel")
def onedrive_connect_cancel(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(auth.require_admin)):
    onedrive.clear_pending(_sid(request))
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/disconnect")
def onedrive_disconnect(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    onedrive.disconnect(db, secret)
    onedrive.clear_pending(_sid(request))
    log_change(db, user, "disconnect", "app_setting", "onedrive", None, None)
    db.commit()
    return back(db, request, PAGE, "ยกเลิกการเชื่อมต่อ OneDrive แล้ว")


# ---------------------------------------------------------------- backup now (background)
def _backup_and_upload(settings) -> None:
    try:
        scheduler.run_backup_now(settings)  # records its own status + calls after_backup (OneDrive)
    except Exception:
        pass  # recorded
    finally:
        maintenance.backup_lock.release()


@router.post(PAGE + "/backup-now")
def onedrive_backup_now(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    if not onedrive.is_connected(db):
        return back(db, request, PAGE, "ยังไม่ได้เชื่อมต่อ OneDrive", "error")
    if maintenance.maintenance_lock.locked() or not maintenance.backup_lock.acquire(blocking=False):
        return back(db, request, PAGE, maintenance.BACKUP_BUSY_MESSAGE, "error")
    try:
        _run_in_background(_backup_and_upload, request.app.state.settings)
    except Exception:
        maintenance.backup_lock.release()
        raise
    log_change(db, user, "backup", "backup", "onedrive", None, {"mode": "backup+upload"})
    db.commit()
    return back(db, request, PAGE, "เริ่มสำรองและอัปโหลดเบื้องหลังแล้ว ดูผลที่สถานะด้านล่าง")


# ---------------------------------------------------------------- remote list + restore
@router.get(PAGE + "/remote")
def onedrive_remote(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_admin)):
    secret = request.app.state.settings.secret_key
    items: list[dict] = []
    error = None
    if onedrive.is_connected(db):
        try:
            client = onedrive.get_client(db, secret)
            items = _remote_view(client)
        except onedrive.OneDriveError as exc:
            error = str(exc)
    return render(request, "onedrive/_remote.html", {
        "items": items, "error": error, "confirm_word": CONFIRM_WORD, "connected": onedrive.is_connected(db)})


def _remote_view(client: onedrive.GraphClient) -> list[dict]:
    items = sorted(client.list_remote("backups"), key=lambda i: i["name"], reverse=True)
    for it in items:
        it["encrypted"] = it["name"].endswith(".enc")
        it["modified_local"] = _local(it["modified"].replace("Z", "")) if it["modified"] else "-"
    return items


@router.post(PAGE + "/restore")
async def onedrive_restore(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(auth.require_admin)):
    form = await request.form()
    if str(form.get("confirm", "")).strip() != CONFIRM_WORD:
        return back(db, request, PAGE, f"ต้องพิมพ์ {CONFIRM_WORD} เพื่อยืนยัน", "error")
    item_id = str(form.get("item_id", ""))
    settings = request.app.state.settings
    secret = settings.secret_key
    username = user.username
    try:
        client = onedrive.get_client(db, secret)
        listing = await run_in_threadpool(client.list_remote, "backups")
        item = next((i for i in listing if i["id"] == item_id), None)
        if item is None:
            return back(db, request, PAGE, "ไม่พบไฟล์สำรองบน OneDrive", "error")
        data = await run_in_threadpool(client.download, item_id)
        db.close()  # release our SQLite connection before the file swap
        await run_in_threadpool(restore.restore_from_bytes, settings, data, item["name"], username, "onedrive")
    except (onedrive.OneDriveError, restore.RestoreError) as exc:
        return back(db, request, PAGE, f"กู้คืนไม่สำเร็จ: {exc}", "error")
    return _after_restore(request)


def _after_restore(request: Request) -> RedirectResponse:
    resp = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(request, resp)
    return resp
