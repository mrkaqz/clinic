"""Final QC fixes: restore safety, maintenance gate, backup lock, resumable upload, nits."""
import gzip
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app import db as appdb
from app import maintenance, scheduler
from app.models import AppSetting, AuditLog
from app.services import onedrive, restore
from tests.conftest import csrf
from tests.test_onedrive import TOKEN, UPLOAD_URL, client_for


def _marker(value=None):
    with appdb.SessionLocal() as s:
        row = s.scalar(select(AppSetting).where(AppSetting.key == "marker"))
        if value is None:
            return row.value if row else None
        if row:
            row.value = value
        else:
            s.add(AppSetting(key="marker", value=value))
        s.commit()


def _backup_bytes(app, rev=None) -> bytes:
    path = scheduler.create_backup(app.state.settings.data_dir, datetime(2026, 12, 1, 2, 30))
    raw = gzip.decompress(path.read_bytes())
    if rev is not None:
        tmp = app.state.settings.data_dir / "x.db"
        tmp.write_bytes(raw)
        con = sqlite3.connect(tmp)
        con.execute("update alembic_version set version_num=?", (rev,))
        con.commit()
        con.close()
        raw = tmp.read_bytes()
        tmp.unlink()
    return raw


# ------------------------------------------------------------------ I1
def test_restore_unknown_revision_rejected(admin_client, app):
    _marker("live")
    raw = _backup_bytes(app, rev="ffff_from_the_future")
    with pytest.raises(restore.RestoreError) as ei:
        restore.restore_from_bytes(app.state.settings, raw, "x.db", "t", "test")
    assert "ใหม่กว่า" in str(ei.value)
    assert _marker() == "live"
    assert not maintenance.maintenance_lock.locked()
    assert not list(app.state.settings.data_dir.glob(".restore-*"))
    assert not list((app.state.settings.data_dir / "backups").glob("pre-restore-*"))  # rejected before backup


def test_restore_migration_failure_rolls_back(admin_client, app, monkeypatch):
    _marker("v1")
    raw = _backup_bytes(app)
    _marker("v2")  # live differs from the backup being restored

    def boom(settings):
        raise RuntimeError("migration exploded")

    monkeypatch.setattr("app.main.run_migrations", boom)
    with pytest.raises(restore.RestoreError) as ei:
        restore.restore_from_bytes(app.state.settings, raw, "x.db", "t", "test")
    assert "ย้อนกลับ" in str(ei.value)
    assert _marker() == "v2"  # pre-restore DB is back and the engine works
    assert not maintenance.maintenance_lock.locked()
    assert not list(app.state.settings.data_dir.glob(".rollback-*"))


# ------------------------------------------------------------------ S1
def test_requests_get_503_during_restore(admin_client):
    assert maintenance.maintenance_lock.acquire(blocking=False)
    try:
        r = admin_client.get("/today")
        assert r.status_code == 503 and "กำลังกู้คืนข้อมูล" in r.text
        assert admin_client.get("/static/app.css").status_code == 200
    finally:
        maintenance.maintenance_lock.release()
    assert admin_client.get("/today").status_code == 200


def test_jobs_skip_while_restoring(admin_client, app, monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "run_backup_now", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(scheduler, "purge_sessions", lambda: calls.append(2) or 0)
    from app.services import loyverse
    monkeypatch.setattr(loyverse, "auto_sync", lambda *a, **k: calls.append(3))
    s = app.state.settings
    with maintenance.maintenance_lock:
        scheduler.job_backup(s)
        scheduler.job_purge(s)
        scheduler.job_loyverse(s)
        scheduler.after_backup(s.data_dir / "x", s)
    assert calls == []


def test_scheduler_pause_resume_noop_when_not_started():
    assert scheduler.pause() is False
    scheduler.resume()


def test_restore_pauses_scheduler_and_checkpoints(admin_client, app, monkeypatch):
    seen = {}
    monkeypatch.setattr(scheduler, "pause", lambda: seen.setdefault("pause", maintenance.maintenance_lock.locked()) or True)
    monkeypatch.setattr(scheduler, "resume", lambda: seen.setdefault("resume", True))
    monkeypatch.setattr(restore, "_checkpoint_live", lambda s: seen.setdefault("ckpt", True))
    restore.restore_from_bytes(app.state.settings, _backup_bytes(app), "x.db", "t", "test")
    assert seen == {"pause": True, "resume": True, "ckpt": True}


# ------------------------------------------------------------------ S2
def test_validate_leaves_no_sidecars(tmp_path):
    p = tmp_path / "c.db"
    con = sqlite3.connect(p)
    con.execute("pragma journal_mode=wal")
    con.execute("create table alembic_version(version_num text)")
    con.execute("insert into alembic_version values ('0001_initial_schema')")
    con.commit()
    con.close()
    for sfx in ("-wal", "-shm"):
        (tmp_path / ("c.db" + sfx)).unlink(missing_ok=True)
    assert restore.validate_sqlite(p) == "0001_initial_schema"
    assert sorted(x.name for x in tmp_path.iterdir()) == ["c.db"]


def test_restore_leaves_no_orphans(admin_client, app):
    restore.restore_from_bytes(app.state.settings, _backup_bytes(app), "x.db", "t", "test")
    names = [p.name for p in app.state.settings.data_dir.iterdir()]
    assert not [n for n in names if n.startswith(".restore-") or n.startswith(".rollback-")]


# ------------------------------------------------------------------ S3
def test_backup_run_uploads_in_background(admin_client, app, monkeypatch):
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: None)  # capture: never run
    c = admin_client
    r = c.post("/ops/backup/run", data={"csrf_token": csrf(c)})
    assert r.status_code == 303
    assert len(scheduler.list_backups(app.state.settings.data_dir)) == 1
    assert maintenance.backup_lock.locked()  # held by the pending upload thread
    r = c.post("/ops/backup/run", data={"csrf_token": csrf(c)})
    assert "มีการสำรองข้อมูลกำลังทำงานอยู่" in c.get("/ops/backup").text
    maintenance.backup_lock.release()


def test_backup_lock_shared_and_released(admin_client, app, monkeypatch):
    uploaded = []
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: fn(*a))
    monkeypatch.setattr(scheduler, "after_backup", lambda path, s=None: uploaded.append(path))
    c = admin_client
    c.post("/ops/backup/run", data={"csrf_token": csrf(c)})
    assert len(uploaded) == 1 and not maintenance.backup_lock.locked()
    with maintenance.backup_lock:
        scheduler.job_backup(app.state.settings)  # skipped, nothing raised
        r = c.post("/ops/onedrive/backup-now", data={"csrf_token": csrf(c)})
    assert len(uploaded) == 1


def test_backup_temp_names_unique(tmp_path):
    (tmp_path / "app.db").write_bytes(b"")
    sqlite3.connect(tmp_path / "app.db").close()
    now = datetime(2026, 12, 1, 2, 30)
    a = scheduler.create_backup(tmp_path, now, final_name="a.db.gz")
    b = scheduler.create_backup(tmp_path, now, final_name="b.db.gz")
    assert a != b and not list((tmp_path / "backups").glob(".tmp-*"))


# ------------------------------------------------------------------ S4
def test_month_exports_warning_on_pdf_failure(admin_client, app, monkeypatch):
    from app.services import export
    monkeypatch.setattr(export, "html_to_pdf", lambda html: (_ for _ in ()).throw(RuntimeError("no weasy")))
    c = admin_client
    c.post("/close/2569/8/close", data={"csrf_token": csrf(c)})
    page = c.get("/close?year=2569").text
    assert "ข้ามการสร้างไฟล์ PDF" in page
    with appdb.SessionLocal() as s:
        paths, warns = export.generate_month_exports_with_warnings(s, 2026, 9, app.state.settings.data_dir / "e")
    assert len(paths) == 1 and warns


# ------------------------------------------------------------------ S5
def test_upload_session_resumes_after_dropped_response_and_416(respx_mock, tmp_path, monkeypatch):
    monkeypatch.setattr(onedrive, "_sleep", lambda s: None)
    size = 12 * 1024 * 1024
    chunk = onedrive.CHUNK_SIZE
    f = tmp_path / "big.bin"
    f.write_bytes(b"\xab" * size)
    respx_mock.post(url__regex=r".*/createUploadSession").respond(200, json={"uploadUrl": UPLOAD_URL})
    put = respx_mock.put(UPLOAD_URL)
    put.side_effect = [
        httpx.Response(202, json={}),                 # chunk 0 ok
        httpx.ReadTimeout("response dropped"),        # chunk 1 sent, response lost
        httpx.Response(416),                          # resend refused: server already has it
        httpx.Response(201, json={"id": "BIG"}),      # last chunk
    ]
    status = respx_mock.get(UPLOAD_URL)
    status.side_effect = [
        httpx.Response(200, json={"nextExpectedRanges": [f"{chunk}-"]}),      # after the timeout: resend chunk 1
        httpx.Response(200, json={"nextExpectedRanges": [f"{2 * chunk}-{size - 1}"]}),  # after 416: skip ahead
    ]
    out = client_for().upload(f, "big.bin", "backups")
    assert out["id"] == "BIG"
    ranges = [c.request.headers["Content-Range"] for c in put.calls]
    assert ranges == [f"bytes 0-{chunk - 1}/{size}", f"bytes {chunk}-{2 * chunk - 1}/{size}",
                      f"bytes {chunk}-{2 * chunk - 1}/{size}", f"bytes {2 * chunk}-{size - 1}/{size}"]
    assert all("Authorization" not in c.request.headers for c in status.calls)


# ------------------------------------------------------------------ N1-N5
def test_audit_extreme_dates_no_500(admin_client):
    for q in ("date_from=0001-01-01", "date_to=9999-12-31", "date_from=2026-01-01&date_to=0001-01-01"):
        assert admin_client.get("/audit?" + q).status_code == 200


def test_reopen_validates_params(admin_client):
    c = admin_client
    assert c.post("/close/2569/13/reopen", data={"csrf_token": csrf(c)}).status_code == 404
    assert c.post("/close/1/8/reopen", data={"csrf_token": csrf(c)}).status_code == 404


def test_closed_month_regenerates_after_later_edit(admin_client, app):
    from openpyxl import Workbook
    from app.services import export
    c = admin_client
    c.post("/close/2569/8/close", data={"csrf_token": csrf(c)})
    d = export.exports_dir(app.state.settings.data_dir, 2569)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "saimoon-2569-08.xlsx"
    wb = Workbook()
    wb.active.title = "stored"
    wb.save(f)
    old = time.time() - 3600
    os.utime(f, (old, old))
    with appdb.SessionLocal() as s:
        s.add(AuditLog(action="update", entity="daily_entry", entity_id="1"))  # edit after the file was written
        s.commit()
    r = c.get("/export/month.xlsx?year=2569&month=8")
    assert r.status_code == 200
    from io import BytesIO
    from openpyxl import load_workbook
    assert load_workbook(BytesIO(r.content)).sheetnames != ["stored"]
    assert f.stat().st_mtime == pytest.approx(old, abs=2)  # stored file not overwritten


def test_msal_app_and_token_cached(admin_client, monkeypatch):
    from tests.test_onedrive import FakeApp, connect_state, SECRET
    connect_state()
    made, silent = [], []

    class App(FakeApp):
        def __init__(self, *a):
            super().__init__(*a)
            made.append(1)

        def get_accounts(self):
            return [{"username": "owner@example.com"}]

        def acquire_token_silent(self, scopes, account=None):
            silent.append(1)
            return {"access_token": TOKEN, "expires_in": 3600}

    monkeypatch.setattr(onedrive, "_make_msal_app", lambda cid, auth, cache: App(cid, auth, cache))
    with appdb.SessionLocal() as s:
        from app import settings_store
        onedrive._put_secret(s, onedrive.KEY_CACHE, '{"fake": "x"}', SECRET)
        s.commit()
    with appdb.SessionLocal() as s:
        assert onedrive.get_token(s, SECRET) == TOKEN
        assert onedrive.get_token(s, SECRET) == TOKEN
    assert len(made) == 1 and len(silent) == 1
    # near expiry -> refreshed again
    for k in list(onedrive._tokens):
        onedrive._tokens[k] = (TOKEN, time.time() + 100)
    with appdb.SessionLocal() as s:
        onedrive.get_token(s, SECRET)
    assert len(silent) == 2 and len(made) == 1


def test_pre_restore_pruned_to_five(admin_client, app):
    d = app.state.settings.data_dir / "backups"
    d.mkdir(exist_ok=True)
    for i in range(8):
        (d / f"pre-restore-2026010{i}-000000.db.gz").write_bytes(b"x")
    restore.restore_from_bytes(app.state.settings, _backup_bytes(app), "x.db", "t", "test")
    left = sorted(p.name for p in d.glob("pre-restore-*.db.gz"))
    assert len(left) == 5 and left[-1] > "pre-restore-20260107"  # newest (the new one) kept
