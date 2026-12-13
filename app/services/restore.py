"""Restore the SQLite database from a backup (local or downloaded from OneDrive)."""
from __future__ import annotations

import gzip
import io
import logging
import os
import sqlite3
import tempfile
import threading
from pathlib import Path

from sqlalchemy import delete

from app import db as appdb
from app.audit import log_change
from app.config import Settings
from app.models import UserSession
from app.services import onedrive

log = logging.getLogger(__name__)

SQLITE_MAGIC = b"SQLite format 3\x00"
MAX_RESTORE_BYTES = 2 * 1024 ** 3
_lock = threading.Lock()


class RestoreError(Exception):
    """Message is safe and Thai, shown to the admin."""


def prepare_bytes(data: bytes, name: str) -> bytes:
    """Decrypt (``.enc``) and gunzip if needed -> raw SQLite bytes (not yet validated)."""
    if name.endswith(".enc") or data.startswith(onedrive.MAGIC):
        try:
            data = onedrive.decrypt_bytes(data, onedrive.get_passphrase())
        except onedrive.BackupCryptoError as exc:
            raise RestoreError(str(exc)) from None
    if data[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
                data = gz.read(MAX_RESTORE_BYTES + 1)
        except (OSError, EOFError):
            raise RestoreError("ไฟล์ gzip เสียหาย") from None
        if len(data) > MAX_RESTORE_BYTES:
            raise RestoreError("ไฟล์ใหญ่เกินไป")
    return data


def validate_sqlite(path: Path) -> None:
    """Raise RestoreError unless ``path`` is an intact SQLite DB of this app."""
    with open(path, "rb") as fh:
        if fh.read(16) != SQLITE_MAGIC:
            raise RestoreError("ไม่ใช่ไฟล์ฐานข้อมูล SQLite")
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        raise RestoreError("เปิดไฟล์ฐานข้อมูลไม่ได้") from None
    try:
        try:
            rows = con.execute("PRAGMA integrity_check").fetchall()
            has_alembic = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'").fetchone()
        except sqlite3.Error:
            raise RestoreError("ฐานข้อมูลเสียหาย (integrity check ไม่ผ่าน)") from None
        if rows != [("ok",)]:
            raise RestoreError("ฐานข้อมูลเสียหาย (integrity check ไม่ผ่าน)")
        if not has_alembic:
            raise RestoreError("ไม่ใช่ฐานข้อมูลของระบบนี้ (ไม่พบ alembic_version)")
    finally:
        con.close()


def _pre_restore_backup(settings: Settings) -> Path:
    from app import scheduler
    from app.timeutil import now_bkk
    now = now_bkk().replace(tzinfo=None)
    return scheduler.create_backup(settings.data_dir, now, final_name=f"pre-restore-{now:%Y%m%d-%H%M%S}.db.gz")


def restore_from_bytes(settings: Settings, data: bytes, name: str, actor: str, source: str) -> Path:
    """Validate ``data`` then swap it in as the live DB. Returns the pre-restore backup path.

    The caller must have closed its own DB session. All sessions are cleared afterwards (re-login required).
    """
    if not _lock.acquire(blocking=False):
        raise RestoreError("กำลังมีการกู้คืนอีกรายการหนึ่งอยู่")
    try:
        raw = prepare_bytes(data, name)
        data_dir = settings.data_dir
        fd, tmp_name = tempfile.mkstemp(prefix=".restore-", suffix=".db", dir=str(data_dir))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            del raw
            validate_sqlite(tmp)
            pre = _pre_restore_backup(settings)
            appdb.dispose()
            live = settings.db_path
            try:
                for suffix in ("-wal", "-shm"):
                    Path(str(live) + suffix).unlink(missing_ok=True)
                os.replace(tmp, live)
            finally:
                appdb.configure(settings)
        finally:
            tmp.unlink(missing_ok=True)
        from app.main import run_migrations  # lazy: avoids import cycle
        run_migrations(settings)
        with appdb.SessionLocal() as db:
            db.execute(delete(UserSession))
            log_change(db, None, "restore", "database", None, None,
                       {"source": source, "file": name, "by": actor, "pre_restore": pre.name})
            db.commit()
        return pre
    finally:
        _lock.release()


def restore_local(settings: Settings, path: Path, actor: str) -> Path:
    return restore_from_bytes(settings, path.read_bytes(), path.name, actor, "local")

