import gzip
import json
import sqlite3
from datetime import datetime

from sqlalchemy import select

from app import db as appdb
from app import scheduler
from app.models import AuditLog, MonthClose, Role
from tests.conftest import csrf


def test_close_and_reopen_month(admin_client, make_client):
    c = admin_client
    r = c.post("/close/2569/8/close", data={"csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        mc = s.scalar(select(MonthClose).where(MonthClose.year == 2026, MonthClose.month == 8))
        assert mc and mc.closed_by
        snap = json.loads(mc.snapshot_json)
        assert snap["month"] == 8 and "profit" in snap and "payroll_lines" in snap and "balances" in snap
        assert {a.action for a in s.scalars(select(AuditLog))} >= {"close"}
    page = c.get("/close?year=2569")
    assert page.status_code == 200 and "ปิดแล้ว" in page.text
    ed = make_client(Role.editor)
    r = ed.post("/today/save", data={"date": "2026-08-05", "total": "1000", "us": "0", "csrf_token": csrf(ed)})
    assert r.status_code == 403
    assert c.post("/close/2569/8/close", data={"csrf_token": csrf(c)}).status_code == 303  # dup -> flash only
    c.post("/close/2569/8/reopen", data={"csrf_token": csrf(c)})
    with appdb.SessionLocal() as s:
        assert s.scalar(select(MonthClose.id)) is None
        assert "reopen" in {a.action for a in s.scalars(select(AuditLog))}
    r = ed.post("/today/save", data={"date": "2026-08-05", "total": "1000", "us": "0", "csrf_token": csrf(ed)})
    assert r.status_code in (200, 303)


def test_close_admin_only(admin_client, make_client):
    ed = make_client(Role.editor)
    assert ed.get("/close").status_code == 403
    assert ed.post("/close/2569/8/close", data={"csrf_token": csrf(ed)}).status_code == 403


def test_audit_page(admin_client, make_client):
    admin_client.post("/close/2569/8/close", data={"csrf_token": csrf(admin_client)})
    page = admin_client.get("/audit")
    assert page.status_code == 200 and "month_close" in page.text
    assert admin_client.get("/audit?entity=month_close&user_id=1&date_from=2020-01-01&date_to=2099-01-01&page=9").status_code == 200
    assert admin_client.get("/audit?date_from=bad").status_code == 200
    assert make_client(Role.editor).get("/audit").status_code == 403
    assert make_client(Role.viewer).get("/audit").status_code == 403


def test_backup_creates_valid_gz(admin_client, app, tmp_path):
    c = admin_client
    r = c.post("/ops/backup/run", data={"csrf_token": csrf(c)})
    assert r.status_code == 303
    files = scheduler.list_backups(app.state.settings.data_dir)
    assert len(files) == 1
    out = tmp_path / "restored.db"
    out.write_bytes(gzip.decompress(files[0].read_bytes()))
    con = sqlite3.connect(out)
    n = con.execute("select count(*) from sqlite_master where type='table'").fetchone()[0]
    users = con.execute("select count(*) from users").fetchone()[0]
    con.close()
    assert n > 10 and users == 1
    page = c.get("/ops/backup")
    assert files[0].name in page.text and "สำเร็จ" in page.text
    dl = c.get(f"/ops/backup/download/{files[0].name}")
    assert dl.status_code == 200 and gzip.decompress(dl.content)[:6] == b"SQLite"


def test_download_traversal_and_perms(admin_client, make_client, app):
    c = admin_client
    for bad in ["app.db", "..%2Fapp.db", "..%2F..%2Fsecret.key", "%2e%2e%2fapp.db", "app-20260101-0000.db.gz"]:
        assert c.get(f"/ops/backup/download/{bad}").status_code == 404, bad
    scheduler.create_backup(app.state.settings.data_dir)
    name = scheduler.list_backups(app.state.settings.data_dir)[0].name
    ed = make_client(Role.editor)
    assert ed.get(f"/ops/backup/download/{name}").status_code == 403
    assert ed.get("/ops/backup").status_code == 403


def test_retention_logic():
    names = []
    for m in (1, 2, 3):
        for d in range(1, 29):
            names.append(f"app-2026{m:02d}{d:02d}-0230.db.gz")
    gone = scheduler.select_backups_to_delete(names, keep=30)
    kept = set(names) - set(gone)
    assert len(names) == 84
    # newest 30 (Mar 28 .. Feb 27ish) + last of Jan + last of Feb
    assert "app-20260128-0230.db.gz" in kept and "app-20260228-0230.db.gz" in kept
    assert "app-20260328-0230.db.gz" in kept and "app-20260101-0230.db.gz" not in kept
    assert len(kept) == 30 + 1  # Jan month-end extra; Feb 28 is within newest 30
    assert scheduler.select_backups_to_delete(["junk.txt"], 1) == []


def test_prune_removes_files(tmp_path):
    d = scheduler.backups_dir(tmp_path)
    d.mkdir()
    for i in range(1, 6):
        (d / f"app-2026010{i}-0230.db.gz").write_bytes(b"x")
    assert len(scheduler.prune_backups(tmp_path, keep=2)) == 3
    assert len(scheduler.list_backups(tmp_path)) == 2
    assert sorted(p.name for p in scheduler.list_backups(tmp_path))[-1] == "app-20260105-0230.db.gz"


def test_purge_sessions(admin_client):
    from datetime import timedelta
    from app.models import UserSession
    from app.timeutil import utcnow
    with appdb.SessionLocal() as s:
        s.add(UserSession(id="old", user_id=1, csrf_token="x", expires_at=utcnow() - timedelta(days=1)))
        s.commit()
    assert scheduler.purge_sessions() == 1
