"""Background jobs (APScheduler, Asia/Bangkok): Loyverse sync, nightly DB backup, session purge."""
from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import delete

from app import db as appdb
from app import maintenance, settings_store
from app.config import Settings
from app.models import UserSession
from app.services import jobstatus, loyverse
from app.timeutil import now_bkk, utcnow

log = logging.getLogger(__name__)

BACKUP_RE = re.compile(r"^app-(\d{8})-(\d{4})\.db\.gz$")
KEEP_NEWEST = 30

_scheduler: BackgroundScheduler | None = None
_settings: Settings | None = None


def backups_dir(data_dir: Path) -> Path:
    return data_dir / "backups"


# ------------------------------------------------------------------ backup
def after_backup(path: Path, settings: Settings | None = None) -> None:
    """Offsite upload to OneDrive when connected. Never raises: failures only set the ``onedrive`` job status."""
    s = settings or _settings
    if s is None or maintenance.maintenance_lock.locked():
        return
    from app.services import onedrive  # lazy: onedrive imports this module's helpers
    try:
        with appdb.SessionLocal() as db:
            if not onedrive.is_connected(db):
                return
            ok, msg = onedrive.sync_after_backup(db, s.secret_key, s.data_dir, path)
        _record(s, onedrive.JOB, ok, msg)
    except Exception as exc:
        log.warning("onedrive upload failed: %s", type(exc).__name__)
        _record(s, onedrive.JOB, False, onedrive.safe_message(exc))


def backup_timestamp(name: str) -> datetime | None:
    m = BACKUP_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M")
    except ValueError:
        return None


def list_backups(data_dir: Path) -> list[Path]:
    d = backups_dir(data_dir)
    if not d.is_dir():
        return []
    files = [p for p in d.iterdir() if p.is_file() and backup_timestamp(p.name)]
    return sorted(files, key=lambda p: p.name, reverse=True)


def select_backups_to_delete(names: list[str], keep: int = KEEP_NEWEST) -> list[str]:
    """Keep the newest ``keep`` backups plus the last backup of every calendar month (month-end copy)."""
    stamped = sorted(((backup_timestamp(n), n) for n in names if backup_timestamp(n)), reverse=True)
    keepers = {n for _t, n in stamped[:keep]}
    seen_months: set[tuple[int, int]] = set()
    for t, n in stamped:  # newest first -> first seen per month is that month's latest
        ym = (t.year, t.month)
        if ym not in seen_months:
            seen_months.add(ym)
            keepers.add(n)
    return [n for _t, n in stamped if n not in keepers]


def prune_backups(data_dir: Path, keep: int = KEEP_NEWEST) -> list[str]:
    d = backups_dir(data_dir)
    removed = []
    for name in select_backups_to_delete([p.name for p in list_backups(data_dir)], keep):
        try:
            (d / name).unlink()
            removed.append(name)
        except OSError:
            log.warning("could not delete old backup %s", name)
    return removed


def create_backup(data_dir: Path, now: datetime | None = None, final_name: str | None = None) -> Path:
    """Online SQLite backup -> gzip in ``{data_dir}/backups``. Returns the final path."""
    now = now or now_bkk().replace(tzinfo=None)
    d = backups_dir(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    final = d / (final_name or f"app-{now:%Y%m%d-%H%M}.db.gz")
    raw = d / f".tmp-{os.getpid()}-{uuid.uuid4().hex}.db"
    gz_tmp = final.with_name(final.name + ".tmp")
    src = sqlite3.connect(str(data_dir / "app.db"), timeout=30)
    try:
        dst = sqlite3.connect(str(raw))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    try:
        with open(raw, "rb") as fin, gzip.open(gz_tmp, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.replace(gz_tmp, final)
    finally:
        raw.unlink(missing_ok=True)
        gz_tmp.unlink(missing_ok=True)
    return final


class BackupBusy(Exception):
    """Another backup (or a restore) is in progress."""


def run_backup_now(settings: Settings | None = None, upload: bool = True) -> Path:
    """Create a backup, prune old ones, record status. Raises on failure (status recorded first).

    ``upload=False`` skips the offsite step (the caller runs :func:`after_backup` itself)."""
    s = settings or _settings
    if s is None:
        raise RuntimeError("scheduler settings not configured")
    try:
        path = create_backup(s.data_dir)
        prune_backups(s.data_dir)
        if upload:
            after_backup(path, s)
    except Exception as exc:
        log.exception("backup failed")
        _record(s, "backup", False, f"{type(exc).__name__}: {exc}")
        raise
    _record(s, "backup", True, f"{path.name} ({path.stat().st_size:,} bytes)")
    return path


def run_locked_backup(settings: Settings | None = None, background_upload: bool = False) -> Path:
    """Backup under the shared ``backup_lock``. Raises :class:`BackupBusy` when one is already running.

    With ``background_upload`` the local backup is made synchronously and the offsite upload runs in a
    background thread (which then releases the lock)."""
    s = settings or _settings
    if s is None:
        raise RuntimeError("scheduler settings not configured")
    if maintenance.maintenance_lock.locked() or not maintenance.backup_lock.acquire(blocking=False):
        raise BackupBusy()
    handed_off = False
    try:
        path = run_backup_now(s, upload=not background_upload)
        if background_upload:
            from app.services import onedrive  # lazy

            def upload_job() -> None:
                try:
                    after_backup(path, s)
                finally:
                    maintenance.backup_lock.release()

            onedrive._spawn(upload_job)
            handed_off = True
        return path
    finally:
        if not handed_off:
            maintenance.backup_lock.release()


# ------------------------------------------------------------------ jobs
def _record(s: Settings, job: str, ok: bool, message: str) -> None:
    try:
        with appdb.SessionLocal() as db:
            jobstatus.record(db, job, ok, message, s.secret_key)
    except Exception:
        log.exception("could not record status for %s", job)


def job_loyverse(s: Settings) -> None:
    if maintenance.maintenance_lock.locked():
        return
    try:
        with appdb.SessionLocal() as db:
            if not settings_store.is_set(db, loyverse.TOKEN_KEY):
                return
            loyverse.auto_sync(db, s.secret_key)  # records its own status
    except loyverse.LoyverseError as exc:
        log.warning("loyverse sync: %s", exc)
    except Exception:
        log.exception("loyverse job crashed")


def job_backup(s: Settings) -> None:
    try:
        run_locked_backup(s)
    except BackupBusy:
        log.info("backup skipped: another backup or a restore is running")
    except Exception:
        pass  # already logged + recorded


def purge_sessions() -> int:
    with appdb.SessionLocal() as db:
        res = db.execute(delete(UserSession).where(UserSession.expires_at < utcnow()))
        db.commit()
        return res.rowcount or 0


def job_purge(s: Settings) -> None:
    if maintenance.maintenance_lock.locked():
        return
    try:
        n = purge_sessions()
        _record(s, "purge_sessions", True, f"ลบ session หมดอายุ {n} รายการ")
    except Exception as exc:
        log.exception("session purge failed")
        _record(s, "purge_sessions", False, f"{type(exc).__name__}: {exc}")


# ------------------------------------------------------------------ lifecycle
def start(settings: Settings) -> BackgroundScheduler | None:
    """Start the scheduler unless DISABLE_SCHEDULER=1."""
    global _scheduler, _settings
    _settings = settings
    if os.environ.get("DISABLE_SCHEDULER", "").strip() in ("1", "true", "yes"):
        return None
    if _scheduler is not None:
        return _scheduler
    sch = BackgroundScheduler(timezone="Asia/Bangkok")
    sch.add_job(job_loyverse, "interval", minutes=60, args=[settings], id="loyverse", max_instances=1,
                coalesce=True, misfire_grace_time=600,
                next_run_time=datetime.now(sch.timezone) + timedelta(seconds=60))
    sch.add_job(job_backup, "cron", hour=2, minute=30, args=[settings], id="backup", max_instances=1,
                coalesce=True, misfire_grace_time=3600)
    sch.add_job(job_purge, "cron", hour=3, minute=0, args=[settings], id="purge_sessions", max_instances=1,
                coalesce=True, misfire_grace_time=3600)
    sch.start()
    _scheduler = sch
    return sch


def pause() -> bool:
    """Pause scheduled jobs (restore in progress). No-op (False) when the scheduler is not running."""
    if _scheduler is None:
        return False
    try:
        _scheduler.pause()
        return True
    except Exception:
        log.exception("could not pause scheduler")
        return False


def resume() -> None:
    if _scheduler is not None:
        try:
            _scheduler.resume()
        except Exception:
            log.exception("could not resume scheduler")


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
