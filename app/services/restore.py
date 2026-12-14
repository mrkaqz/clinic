"""Restore the SQLite database from a backup (local or downloaded from OneDrive)."""
from __future__ import annotations

import gzip
import io
import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from sqlalchemy import delete

from app import db as appdb
from app import maintenance
from app.audit import log_change
from app.config import Settings
from app.models import UserSession
from app.services import onedrive

log = logging.getLogger(__name__)

SQLITE_MAGIC = b"SQLite format 3\x00"
MAX_RESTORE_BYTES = 2 * 1024 ** 3
KEEP_PRE_RESTORE = 5
NEWER_VERSION_MESSAGE = "ไฟล์สำรองนี้มาจากเวอร์ชันที่ใหม่กว่าแอปนี้ — อัปเดตแอปก่อนกู้คืน"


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


def validate_sqlite(path: Path) -> str | None:
    """Raise RestoreError unless ``path`` is an intact SQLite DB of this app. Returns its alembic revision.

    Opened read-only + immutable so no ``-wal``/``-shm`` sidecars are created; any leftovers are removed anyway."""
    with open(path, "rb") as fh:
        if fh.read(16) != SQLITE_MAGIC:
            raise RestoreError("ไม่ใช่ไฟล์ฐานข้อมูล SQLite")
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        raise RestoreError("เปิดไฟล์ฐานข้อมูลไม่ได้") from None
    try:
        try:
            rows = con.execute("PRAGMA integrity_check").fetchall()
            has_alembic = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'").fetchone()
            rev_row = con.execute("SELECT version_num FROM alembic_version").fetchone() if has_alembic else None
        except sqlite3.Error:
            raise RestoreError("ฐานข้อมูลเสียหาย (integrity check ไม่ผ่าน)") from None
        if rows != [("ok",)]:
            raise RestoreError("ฐานข้อมูลเสียหาย (integrity check ไม่ผ่าน)")
        if not has_alembic:
            raise RestoreError("ไม่ใช่ฐานข้อมูลของระบบนี้ (ไม่พบ alembic_version)")
        return rev_row[0] if rev_row else None
    finally:
        con.close()
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(path) + suffix).unlink(missing_ok=True)


def _alembic_config(settings: Settings):
    from alembic.config import Config

    from app.main import ROOT  # lazy: avoids import cycle
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", settings.db_url.replace("%", "%%"))
    return cfg


def check_revision_known(settings: Settings, revision: str | None) -> None:
    """Reject backups whose alembic revision this app does not know (made by a newer version)."""
    from alembic.script import ScriptDirectory

    if not revision:
        raise RestoreError("ไม่ใช่ฐานข้อมูลของระบบนี้ (alembic_version ว่าง)")
    try:
        known = ScriptDirectory.from_config(_alembic_config(settings)).get_revision(revision)
    except Exception:
        known = None
    if known is None:
        raise RestoreError(NEWER_VERSION_MESSAGE)


def _prune_pre_restore(data_dir: Path, keep: int = KEEP_PRE_RESTORE) -> None:
    files = sorted((data_dir / "backups").glob("pre-restore-*.db.gz"), key=lambda p: p.name, reverse=True)
    for p in files[keep:]:
        try:
            p.unlink()
        except OSError:
            log.warning("could not delete old pre-restore backup %s", p.name)


def _pre_restore_backup(settings: Settings) -> Path:
    from app import scheduler
    from app.timeutil import now_bkk
    now = now_bkk().replace(tzinfo=None)
    path = scheduler.create_backup(settings.data_dir, now, final_name=f"pre-restore-{now:%Y%m%d-%H%M%S}.db.gz")
    _prune_pre_restore(settings.data_dir)
    return path


def _checkpoint_live(settings: Settings) -> None:
    """Fold the WAL into the main file so the live DB is one consistent file before the swap."""
    try:
        con = sqlite3.connect(str(settings.db_path), timeout=30)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        log.warning("wal_checkpoint before restore failed")


def _swap_in(settings: Settings, src: Path) -> None:
    live = settings.db_path
    for suffix in ("-wal", "-shm"):
        Path(str(live) + suffix).unlink(missing_ok=True)
    os.replace(src, live)


def _rollback(settings: Settings, pre: Path) -> None:
    """Put the pre-restore backup back as the live DB."""
    appdb.dispose()
    fd, tmp_name = tempfile.mkstemp(prefix=".rollback-", suffix=".db", dir=str(settings.data_dir))
    tmp = Path(tmp_name)
    try:
        with gzip.open(pre, "rb") as gz, os.fdopen(fd, "wb") as fh:
            shutil.copyfileobj(gz, fh)
        _swap_in(settings, tmp)
    finally:
        tmp.unlink(missing_ok=True)
        appdb.configure(settings)


def restore_from_bytes(settings: Settings, data: bytes, name: str, actor: str, source: str) -> Path:
    """Validate ``data`` then swap it in as the live DB. Returns the pre-restore backup path.

    The caller must have closed its own DB session. All sessions are cleared afterwards (re-login required).
    Holds the global maintenance lock (jobs skip, requests get 503); any failure after the swap rolls back."""
    from app import scheduler

    if not maintenance.maintenance_lock.acquire(blocking=False):
        raise RestoreError("กำลังมีการกู้คืนอีกรายการหนึ่งอยู่")
    paused = False
    try:
        if maintenance.backup_lock.locked():
            raise RestoreError(maintenance.BACKUP_BUSY_MESSAGE + " ลองใหม่ภายหลัง")
        paused = scheduler.pause()
        raw = prepare_bytes(data, name)
        data_dir = settings.data_dir
        fd, tmp_name = tempfile.mkstemp(prefix=".restore-", suffix=".db", dir=str(data_dir))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            del raw
            check_revision_known(settings, validate_sqlite(tmp))
            _checkpoint_live(settings)
            pre = _pre_restore_backup(settings)
            appdb.dispose()
            swapped = False
            try:
                try:
                    _swap_in(settings, tmp)
                    swapped = True
                finally:
                    appdb.configure(settings)
                from app.main import run_migrations  # lazy: avoids import cycle
                run_migrations(settings)
                with appdb.SessionLocal() as db:
                    db.execute(delete(UserSession))
                    log_change(db, None, "restore", "database", None, None,
                               {"source": source, "file": name, "by": actor, "pre_restore": pre.name})
                    db.commit()
            except Exception as exc:
                log.exception("restore failed after swap")
                if swapped:
                    try:
                        _rollback(settings, pre)
                    except Exception:
                        log.exception("rollback of failed restore ALSO failed; pre-restore backup: %s", pre.name)
                        raise RestoreError(
                            f"กู้คืนไม่สำเร็จและย้อนกลับอัตโนมัติไม่สำเร็จ — ใช้ไฟล์ {pre.name} ในโฟลเดอร์ backups") from None
                raise RestoreError("กู้คืนไม่สำเร็จ ระบบย้อนกลับเป็นข้อมูลเดิมแล้ว") from exc
            return pre
        finally:
            tmp.unlink(missing_ok=True)
    finally:
        if paused:
            scheduler.resume()
        maintenance.maintenance_lock.release()


def restore_local(settings: Settings, path: Path, actor: str) -> Path:
    return restore_from_bytes(settings, path.read_bytes(), path.name, actor, "local")

