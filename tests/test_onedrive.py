import gzip
import json
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import msal
import pytest
from sqlalchemy import select

from app import db as appdb
from app import scheduler, settings_store
from app.models import AppSetting, AuditLog, Role
from app.services import jobstatus, onedrive, restore
from tests.conftest import csrf

SECRET = "test-secret-key-test-secret-key"
TOKEN = "TOKEN-SECRET-abc123"
UPLOAD_URL = "https://upload.example.test/sess/SECRETSESSIONTOKEN"
G = "https://graph.microsoft.com/v1.0"


# ------------------------------------------------------------------ helpers
class FakeApp:
    """Stand-in for msal.PublicClientApplication."""

    def __init__(self, client_id, authority, cache):
        self.cache = cache

    def initiate_device_flow(self, scopes):
        assert "offline_access" not in scopes  # msal adds it; passing it raises
        return {"user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin",
                "expires_at": 9e12, "interval": 5}

    def acquire_token_by_device_flow(self, flow):
        self.cache.deserialize(json.dumps({"fake": "refresh-token-state"}))
        return {"access_token": TOKEN, "id_token_claims": {"preferred_username": "owner@example.com"}}

    def get_accounts(self):
        return [{"username": "owner@example.com"}] if "fake" in self.cache.serialize() else []

    def acquire_token_silent(self, scopes, account=None):
        return {"access_token": TOKEN}


@pytest.fixture
def fake_msal(monkeypatch):
    monkeypatch.setattr(onedrive, "_make_msal_app", lambda cid, auth, cache: FakeApp(cid, auth, cache))
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: fn(*a))
    monkeypatch.setattr(onedrive, "_sleep", lambda s: None)


def connect_state(encrypt: str = "0", folder: str = "SaimoonFinance") -> None:
    with appdb.SessionLocal() as s:
        settings_store.set_setting(s, onedrive.KEY_CLIENT_ID, "11111111-2222-3333-4444-555555555555", SECRET)
        settings_store.set_setting(s, onedrive.KEY_ENCRYPT, encrypt, SECRET)
        settings_store.set_setting(s, onedrive.KEY_FOLDER, folder, SECRET)
        settings_store.set_setting(s, onedrive.KEY_ACCOUNT, "owner@example.com", SECRET)
        onedrive._put_secret(s, onedrive.KEY_CACHE, json.dumps({"fake": "refresh-token-state"}), SECRET)
        s.commit()


def client_for(tmp_token=TOKEN, folder="SaimoonFinance"):
    return onedrive.GraphClient(lambda: tmp_token, folder)


# ------------------------------------------------------------------ encryption
def test_encrypt_roundtrip_and_format():
    data = b"hello sqlite" * 1000
    blob = onedrive.encrypt_bytes(data, "pass-phrase")
    assert blob[:4] == b"SMF1" and len(blob) == 4 + 16 + 12 + len(data) + 16
    assert onedrive.decrypt_bytes(blob, "pass-phrase") == data
    assert onedrive.encrypt_bytes(data, "pass-phrase") != blob  # fresh salt/nonce


def test_decrypt_wrong_passphrase_and_garbage():
    blob = onedrive.encrypt_bytes(b"secret", "right")
    with pytest.raises(onedrive.BackupCryptoError):
        onedrive.decrypt_bytes(blob, "wrong")
    with pytest.raises(onedrive.BackupCryptoError):
        onedrive.decrypt_bytes(b"NOPE" + b"\0" * 64, "right")
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(onedrive.BackupCryptoError):
        onedrive.decrypt_bytes(tampered, "right")


def test_passphrase_missing_message(monkeypatch):
    monkeypatch.delenv("BACKUP_PASSPHRASE", raising=False)
    with pytest.raises(onedrive.BackupPassphraseMissing) as ei:
        onedrive.get_passphrase()
    assert "BACKUP_PASSPHRASE" in str(ei.value)


# ------------------------------------------------------------------ Graph upload
def test_small_upload_put_path(respx_mock, tmp_path, monkeypatch):
    f = tmp_path / "app-20261201-0230.db.gz"
    f.write_bytes(b"x" * 1000)
    route = respx_mock.put(url__regex=r".*/SaimoonFinance/backups/app-20261201-0230\.db\.gz:/content.*").respond(
        201, json={"id": "ITEM1", "name": f.name})
    out = client_for().upload(f, f.name, "backups")
    assert out["id"] == "ITEM1"
    req = route.calls.last.request
    assert str(req.url).startswith(f"{G}/me/drive/root:/SaimoonFinance/backups/app-20261201-0230.db.gz:/content")
    assert req.headers["Authorization"] == "Bearer " + TOKEN
    assert req.content == b"x" * 1000


def test_retry_on_429_and_5xx(respx_mock, tmp_path, monkeypatch):
    sleeps = []
    monkeypatch.setattr(onedrive, "_sleep", sleeps.append)
    f = tmp_path / "a.bin"
    f.write_bytes(b"1")
    route = respx_mock.put(url__regex=r".*:/content.*")
    route.side_effect = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503),
                         httpx.Response(200, json={"id": "X"})]
    assert client_for().upload(f, "a.bin", "exports")["id"] == "X"
    assert sleeps[0] == 7 and len(sleeps) == 2 and route.call_count == 3


def test_error_has_no_token(respx_mock, tmp_path):
    f = tmp_path / "a.bin"
    f.write_bytes(b"1")
    respx_mock.put(url__regex=r".*:/content.*").respond(403, json={"error": {"code": "accessDenied"}})
    with pytest.raises(onedrive.OneDriveError) as ei:
        client_for().upload(f, "a.bin", "")
    assert "accessDenied" in str(ei.value) and TOKEN not in str(ei.value)


def test_large_upload_session_chunks(respx_mock, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    size = 12 * 1024 * 1024
    f = tmp_path / "big.bin"
    f.write_bytes(b"\xab" * size)
    sess = respx_mock.post(url__regex=r".*/SaimoonFinance/backups/big\.bin:/createUploadSession").respond(
        200, json={"uploadUrl": UPLOAD_URL})
    put = respx_mock.put(UPLOAD_URL)
    put.side_effect = [httpx.Response(202, json={}), httpx.Response(202, json={}),
                       httpx.Response(201, json={"id": "BIG"})]
    out = client_for().upload(f, "big.bin", "backups")
    assert out["id"] == "BIG" and sess.call_count == 1
    chunk = 5 * 1024 * 1024
    assert chunk % (320 * 1024) == 0
    ranges = [c.request.headers["Content-Range"] for c in put.calls]
    assert ranges == [f"bytes 0-{chunk - 1}/{size}", f"bytes {chunk}-{2 * chunk - 1}/{size}",
                      f"bytes {2 * chunk}-{size - 1}/{size}"]
    assert [len(c.request.content) for c in put.calls] == [chunk, chunk, size - 2 * chunk]
    assert all("Authorization" not in c.request.headers for c in put.calls)  # session URL is pre-authed
    assert "SECRETSESSIONTOKEN" not in caplog.text and TOKEN not in caplog.text


def test_list_download_delete(respx_mock):
    respx_mock.get(url__regex=r".*/SaimoonFinance/backups:/children.*").respond(200, json={
        "value": [{"id": "A", "name": "app-20261201-0230.db.gz", "size": 5, "file": {}, "lastModifiedDateTime": "2026-12-01T01:00:00Z"},
                  {"id": "F", "name": "folder"}]})
    respx_mock.get(f"{G}/me/drive/items/A/content").respond(200, content=b"DATA")
    d = respx_mock.delete(f"{G}/me/drive/items/A").respond(204)
    c = client_for()
    items = c.list_remote("backups")
    assert [i["id"] for i in items] == ["A"] and items[0]["size"] == 5
    assert c.download("A") == b"DATA"
    c.delete("A")
    assert d.call_count == 1


def test_list_remote_404_is_empty(respx_mock):
    respx_mock.get(url__regex=r".*:/children.*").respond(404, json={"error": {"code": "itemNotFound"}})
    assert client_for().list_remote("backups") == []


# ------------------------------------------------------------------ retention
def _names(start: datetime, days: int) -> list[str]:
    return [f"app-{(start + timedelta(days=i)):%Y%m%d}-0230.db.gz" for i in range(days)]


def test_select_backups_to_delete_on_remote_names():
    names = ["app-20251210-0230.db.gz", "app-20251231-0230.db.gz"] + _names(datetime(2026, 1, 1), 40)
    gone = scheduler.select_backups_to_delete(names)
    assert "app-20251231-0230.db.gz" not in gone and "app-20251210-0230.db.gz" in gone
    assert "app-20260131-0230.db.gz" not in gone  # month end
    assert "app-20260101-0230.db.gz" in gone and "app-20260209-0230.db.gz" not in gone
    assert len(names) - len(gone) == 31 + 0  # 30 newest + 2025-12-31 (Jan-31 is within newest 30)


def test_apply_retention_deletes_remote_items(respx_mock):
    names = ["app-20251210-0230.db.gz", "app-20251231-0230.db.gz"] + _names(datetime(2026, 1, 1), 40)
    value = [{"id": f"id-{n}", "name": n + (".enc" if i % 2 else ""), "size": 1, "file": {}}
             for i, n in enumerate(names)]
    value.append({"id": "other", "name": "notes.txt", "size": 1, "file": {}})
    respx_mock.get(url__regex=r".*/backups:/children.*").respond(200, json={"value": value})
    deleted = []
    respx_mock.delete(url__regex=r".*/me/drive/items/.*").mock(
        side_effect=lambda req: (deleted.append(req.url.path.rsplit("/", 1)[-1]), httpx.Response(204))[1])
    removed = onedrive.apply_retention(client_for())
    assert "id-app-20251231-0230.db.gz" not in deleted and "other" not in deleted
    assert "id-app-20251210-0230.db.gz" in deleted and "id-app-20260101-0230.db.gz" in deleted
    assert len(removed) == len(deleted) == 11  # 12-10 plus Jan 1..10


# ------------------------------------------------------------------ after_backup
def _make_backup(app):
    return scheduler.create_backup(app.state.settings.data_dir, datetime(2026, 12, 14, 2, 30))


def _mock_graph(respx_mock):
    puts = []

    def on_put(req):
        puts.append((req.url.path, req.content))
        return httpx.Response(201, json={"id": "i"})

    respx_mock.put(url__regex=r".*:/content.*").mock(side_effect=on_put)
    respx_mock.get(url__regex=r".*:/children.*").respond(200, json={"value": []})
    return puts


def test_after_backup_uploads_once_and_tracks(admin_client, app, respx_mock, monkeypatch):
    connect_state(encrypt="0")
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    settings = app.state.settings
    sdir = settings.data_dir / "statements"
    sdir.mkdir()
    (sdir / "1_a.pdf").write_bytes(b"%PDF-1 enc")
    path = _make_backup(app)
    puts = _mock_graph(respx_mock)
    scheduler.after_backup(path, settings)
    paths = [p for p, _ in puts]
    assert len(puts) == 2
    assert any("/backups/app-20261214-0230.db.gz:/content" in p for p in paths)
    assert any("/statements/1_a.pdf:/content" in p for p in paths)
    assert next(c for p, c in puts if "statements" in p) == b"%PDF-1 enc"  # as-is
    with appdb.SessionLocal() as s:
        st = jobstatus.get(s, onedrive.JOB, SECRET)
    assert st["ok"] is True
    # second run: backup again, statement not re-uploaded
    scheduler.after_backup(path, settings)
    assert len(puts) == 3
    (sdir / "2_b.pdf").write_bytes(b"%PDF-2")
    scheduler.after_backup(path, settings)
    assert [p for p, _ in puts[3:]].count("/v1.0/me/drive/root:/SaimoonFinance/backups/app-20261214-0230.db.gz:/content") == 1
    assert sum("2_b.pdf" in p for p, _ in puts) == 1 and sum("1_a.pdf" in p for p, _ in puts) == 1


def test_after_backup_encrypts(admin_client, app, respx_mock, monkeypatch):
    connect_state(encrypt="1")
    monkeypatch.setenv("BACKUP_PASSPHRASE", "my-pass")
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    path = _make_backup(app)
    puts = _mock_graph(respx_mock)
    scheduler.after_backup(path, app.state.settings)
    (p, body), = puts
    assert p.endswith("/backups/app-20261214-0230.db.gz.enc:/content") and body.startswith(b"SMF1")
    assert onedrive.decrypt_bytes(body, "my-pass") == path.read_bytes()
    assert not list(path.parent.glob(".tmp-enc-*"))


def test_after_backup_missing_passphrase_records_error(admin_client, app, respx_mock, monkeypatch):
    connect_state(encrypt="1")
    monkeypatch.delenv("BACKUP_PASSPHRASE", raising=False)
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    path = _make_backup(app)
    puts = _mock_graph(respx_mock)
    scheduler.after_backup(path, app.state.settings)  # must not raise
    assert puts == []
    with appdb.SessionLocal() as s:
        st = jobstatus.get(s, onedrive.JOB, SECRET)
    assert st["ok"] is False and "BACKUP_PASSPHRASE" in st["message"]


def test_after_backup_noop_when_not_connected(admin_client, app, respx_mock):
    path = _make_backup(app)
    scheduler.after_backup(path, app.state.settings)
    assert respx_mock.calls.call_count == 0
    with appdb.SessionLocal() as s:
        assert jobstatus.get(s, onedrive.JOB, SECRET) is None


def test_run_backup_now_calls_hook(admin_client, app, respx_mock, monkeypatch):
    connect_state(encrypt="0")
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    puts = _mock_graph(respx_mock)
    scheduler.run_backup_now(app.state.settings)
    assert len(puts) == 1


# ------------------------------------------------------------------ token handling
def test_get_token_persists_and_encrypts_cache(admin_client, fake_msal):
    connect_state()
    with appdb.SessionLocal() as s:
        assert onedrive.get_token(s, SECRET) == TOKEN
        raw = s.scalar(select(AppSetting.value).where(AppSetting.key == onedrive.KEY_CACHE))
    assert raw.startswith("enc:") and "refresh-token-state" not in raw


def test_get_token_not_connected(admin_client):
    with appdb.SessionLocal() as s:
        with pytest.raises(onedrive.OneDriveNotConnected):
            onedrive.get_token(s, SECRET)


def test_get_token_silent_failure_means_not_connected(admin_client, monkeypatch, fake_msal):
    connect_state()
    monkeypatch.setattr(FakeApp, "acquire_token_silent", lambda self, scopes, account=None: None)
    with appdb.SessionLocal() as s:
        with pytest.raises(onedrive.OneDriveNotConnected):
            onedrive.get_token(s, SECRET)


def test_real_msal_scope_not_reserved():
    # msal rejects reserved scopes; ours must be accepted by the real library's decorator
    app = msal.PublicClientApplication("11111111-2222-3333-4444-555555555555",
                                       authority=onedrive.AUTHORITIES["common"], instance_discovery=False)
    app._decorate_scope(onedrive.SCOPES)


# ------------------------------------------------------------------ routes
def test_settings_and_device_flow_routes(admin_client, fake_msal, caplog):
    caplog.set_level(logging.DEBUG)
    c = admin_client
    t = csrf(c)
    bad = c.post("/ops/onedrive/settings", data={"csrf_token": t, "client_id": "not valid!", "authority": "common"})
    assert bad.status_code == 303
    assert c.post("/ops/onedrive/settings", data={"csrf_token": t, "client_id": "11111111-2222-3333-4444-555555555555",
                                                  "authority": "common", "folder": "../x"}).status_code == 303
    with appdb.SessionLocal() as s:
        assert not settings_store.is_set(s, onedrive.KEY_CLIENT_ID)
    ok = c.post("/ops/onedrive/settings", data={
        "csrf_token": t, "client_id": "11111111-2222-3333-4444-555555555555", "authority": "consumers",
        "folder": "/Apps/Saimoon/", "encrypt": "on"})
    assert ok.status_code == 303
    page = c.get("/ops/onedrive")
    assert page.status_code == 200 and "ยังไม่เชื่อมต่อ" in page.text and "Apps/Saimoon" in page.text
    assert c.post("/ops/onedrive/connect", data={"csrf_token": t}).status_code == 303
    st = c.get("/ops/onedrive/connect/status")
    assert st.status_code == 200 and st.headers.get("HX-Refresh") == "true"
    page = c.get("/ops/onedrive")
    assert "เชื่อมต่อแล้ว" in page.text and "owner@example.com" in page.text
    assert TOKEN not in page.text and "refresh-token-state" not in page.text
    with appdb.SessionLocal() as s:
        assert onedrive.is_connected(s)
        assert onedrive.load_config(s, SECRET).folder == "Apps/Saimoon"
        assert {a.entity_id for a in s.scalars(select(AuditLog)) if a.entity == "app_setting"} >= {"onedrive"}
        assert "refresh-token-state" not in json.dumps([a.after_json for a in s.scalars(select(AuditLog))])
    assert c.post("/ops/onedrive/disconnect", data={"csrf_token": t}).status_code == 303
    with appdb.SessionLocal() as s:
        assert not onedrive.is_connected(s)
    assert TOKEN not in caplog.text


def test_device_flow_pending_page_shows_code(admin_client, monkeypatch, fake_msal):
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: None)  # leave the flow pending
    c = admin_client
    c.post("/ops/onedrive/settings", data={"csrf_token": csrf(c), "client_id": "11111111-2222-3333-4444-555555555555",
                                           "authority": "common"})
    c.post("/ops/onedrive/connect", data={"csrf_token": csrf(c)})
    page = c.get("/ops/onedrive")
    assert "ABCD-1234" in page.text and "microsoft.com/devicelogin" in page.text and "every 5s" in page.text
    st = c.get("/ops/onedrive/connect/status")
    assert "HX-Refresh" not in st.headers and "ABCD-1234" in st.text


def test_remote_list_route(admin_client, respx_mock, monkeypatch):
    connect_state()
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    respx_mock.get(url__regex=r".*/backups:/children.*").respond(200, json={"value": [
        {"id": "A1", "name": "app-20261201-0230.db.gz.enc", "size": 2048, "file": {},
         "lastModifiedDateTime": "2026-12-01T01:00:00Z"}]})
    r = admin_client.get("/ops/onedrive/remote")
    assert r.status_code == 200 and "app-20261201-0230.db.gz.enc" in r.text and "A1" in r.text
    assert TOKEN not in r.text


def test_backup_now_runs_backup_and_upload(admin_client, app, respx_mock, monkeypatch):
    connect_state()
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: fn(*a))
    puts = _mock_graph(respx_mock)
    r = admin_client.post("/ops/onedrive/backup-now", data={"csrf_token": csrf(admin_client)})
    assert r.status_code == 303 and len(puts) == 1
    assert len(scheduler.list_backups(app.state.settings.data_dir)) == 1


def test_onedrive_routes_admin_only(admin_client, make_client, client):
    ed = make_client(Role.editor)
    t = csrf(ed)
    for path in ("/ops/onedrive", "/ops/onedrive/remote", "/ops/onedrive/connect/status"):
        assert ed.get(path).status_code == 403
    for path in ("settings", "connect", "disconnect", "backup-now", "restore", "connect/cancel"):
        assert ed.post(f"/ops/onedrive/{path}", data={"csrf_token": t}).status_code == 403
    assert ed.post("/ops/backup/restore", data={"csrf_token": t, "name": "x", "confirm": "RESTORE"}).status_code == 403
    from fastapi.testclient import TestClient
    anon = TestClient(client.app, follow_redirects=False)
    assert anon.get("/ops/onedrive").status_code == 303


# ------------------------------------------------------------------ restore
def _marker(value: str | None):
    with appdb.SessionLocal() as s:
        if value is None:
            row = s.scalar(select(AppSetting).where(AppSetting.key == "marker"))
            return row.value if row else None
        s.add(AppSetting(key="marker", value=value))
        s.commit()


def test_restore_local_backup_swaps_db(admin_client, app):
    c = admin_client
    _marker("before")
    c.post("/ops/backup/run", data={"csrf_token": csrf(c)})
    name = scheduler.list_backups(app.state.settings.data_dir)[0].name
    with appdb.SessionLocal() as s:
        s.scalar(select(AppSetting).where(AppSetting.key == "marker")).value = "after"
        s.commit()
    # wrong confirmation -> nothing happens
    r = c.post("/ops/backup/restore", data={"csrf_token": csrf(c), "name": name, "confirm": "restore"})
    assert r.status_code == 303 and r.headers["location"] == "/ops/backup"
    assert _marker(None) == "after"
    r = c.post("/ops/backup/restore", data={"csrf_token": csrf(c), "name": name, "confirm": "RESTORE"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert _marker(None) == "before"
    pre = list((app.state.settings.data_dir / "backups").glob("pre-restore-*.db.gz"))
    assert len(pre) == 1
    out = pre[0].with_suffix("")
    out.write_bytes(gzip.decompress(pre[0].read_bytes()))
    con = sqlite3.connect(out)
    assert con.execute("select value from app_setting where key='marker'").fetchone() == ("after",)
    con.close()
    with appdb.SessionLocal() as s:
        assert "restore" in {a.action for a in s.scalars(select(AuditLog))}
    # sessions cleared -> must log in again, but users survive
    assert c.get("/ops/backup").status_code == 303
    from tests.conftest import ADMIN, login
    assert login(c, *ADMIN).status_code == 303


def test_restore_local_rejects_bad_name(admin_client):
    c = admin_client
    r = c.post("/ops/backup/restore", data={"csrf_token": csrf(c), "name": "../app.db", "confirm": "RESTORE"})
    assert r.status_code == 303 and r.headers["location"] == "/ops/backup"


def test_restore_rejects_invalid_inputs(admin_client, app, monkeypatch, tmp_path):
    settings = app.state.settings
    _marker("keep")
    with pytest.raises(restore.RestoreError):
        restore.restore_from_bytes(settings, b"this is not sqlite", "x.db", "a", "t")
    with pytest.raises(restore.RestoreError):
        restore.restore_from_bytes(settings, gzip.compress(b"not sqlite either"), "x.db.gz", "a", "t")
    # valid sqlite, but not our schema (no alembic_version)
    other = tmp_path / "o.db"
    con = sqlite3.connect(other)
    con.execute("create table t(x)")
    con.commit()
    con.close()
    with pytest.raises(restore.RestoreError) as ei:
        restore.restore_from_bytes(settings, other.read_bytes(), "o.db", "a", "t")
    assert "alembic_version" in str(ei.value)
    # encrypted with another passphrase
    monkeypatch.setenv("BACKUP_PASSPHRASE", "right-pass")
    blob = onedrive.encrypt_bytes(b"whatever", "other-pass")
    with pytest.raises(restore.RestoreError) as ei:
        restore.restore_from_bytes(settings, blob, "app-20261201-0230.db.gz.enc", "a", "t")
    assert "BACKUP_PASSPHRASE" in str(ei.value)
    monkeypatch.delenv("BACKUP_PASSPHRASE")
    with pytest.raises(restore.RestoreError):
        restore.restore_from_bytes(settings, blob, "app-20261201-0230.db.gz.enc", "a", "t")
    assert _marker(None) == "keep"  # live DB untouched
    assert not list(settings.data_dir.glob(".restore-*"))


def test_restore_from_encrypted_bytes(admin_client, app, monkeypatch):
    monkeypatch.setenv("BACKUP_PASSPHRASE", "pp")
    _marker("v1")
    path = scheduler.create_backup(app.state.settings.data_dir, datetime(2026, 12, 1, 2, 30))
    blob = onedrive.encrypt_bytes(path.read_bytes(), "pp")
    with appdb.SessionLocal() as s:
        s.scalar(select(AppSetting).where(AppSetting.key == "marker")).value = "v2"
        s.commit()
    restore.restore_from_bytes(app.state.settings, blob, path.name + ".enc", "tester", "onedrive")
    assert _marker(None) == "v1"


def test_onedrive_restore_route(admin_client, app, respx_mock, monkeypatch):
    connect_state()
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    _marker("v1")
    path = scheduler.create_backup(app.state.settings.data_dir, datetime(2026, 12, 1, 2, 30))
    respx_mock.get(url__regex=r".*/backups:/children.*").respond(200, json={"value": [
        {"id": "R1", "name": path.name, "size": 1, "file": {}}]})
    respx_mock.get(f"{G}/me/drive/items/R1/content").respond(200, content=path.read_bytes())
    with appdb.SessionLocal() as s:
        s.scalar(select(AppSetting).where(AppSetting.key == "marker")).value = "v2"
        s.commit()
    c = admin_client
    r = c.post("/ops/onedrive/restore", data={"csrf_token": csrf(c), "item_id": "nope", "confirm": "RESTORE"})
    assert r.headers["location"] == "/ops/onedrive" and _marker(None) == "v2"
    r = c.post("/ops/onedrive/restore", data={"csrf_token": csrf(c), "item_id": "R1", "confirm": "yes"})
    assert r.headers["location"] == "/ops/onedrive" and _marker(None) == "v2"
    r = c.post("/ops/onedrive/restore", data={"csrf_token": csrf(c), "item_id": "R1", "confirm": "RESTORE"})
    assert r.headers["location"] == "/login" and _marker(None) == "v1"


# ------------------------------------------------------------------ month close hook
def _fake_export(monkeypatch, with_func=True, raises=False):
    mod = types.ModuleType("app.services.export")
    calls = []
    if with_func:
        def generate_month_exports(db, year_ad, month, out_dir: Path):
            calls.append((year_ad, month, out_dir))
            if raises:
                raise RuntimeError("boom")
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / "report-2569-08.pdf"
            p.write_bytes(b"%PDF-report")
            return [p]
        mod.generate_month_exports = generate_month_exports
    monkeypatch.setitem(sys.modules, "app.services.export", mod)
    return calls


def test_month_close_generates_and_uploads_exports(admin_client, app, respx_mock, monkeypatch):
    connect_state()
    monkeypatch.setattr(onedrive, "get_token", lambda db, secret: TOKEN)
    monkeypatch.setattr(onedrive, "_spawn", lambda fn, *a: fn(*a))
    calls = _fake_export(monkeypatch)
    puts = _mock_graph(respx_mock)
    c = admin_client
    assert c.post("/close/2569/8/close", data={"csrf_token": csrf(c)}).status_code == 303
    assert calls and calls[0][:2] == (2026, 8) and calls[0][2] == app.state.settings.data_dir / "exports" / "2569"
    assert [p for p, _ in puts] == ["/v1.0/me/drive/root:/SaimoonFinance/exports/2569/report-2569-08.pdf:/content"]
    with appdb.SessionLocal() as s:
        assert jobstatus.get(s, onedrive.JOB, SECRET)["ok"] is True
    # the nightly sweep must not upload it a second time
    path = _make_backup(app)
    scheduler.after_backup(path, app.state.settings)
    assert sum("report-2569-08" in p for p, _ in puts) == 1


def test_month_close_tolerates_missing_or_failing_export(admin_client, monkeypatch):
    c = admin_client
    _fake_export(monkeypatch, with_func=False)
    assert c.post("/close/2569/7/close", data={"csrf_token": csrf(c)}).status_code == 303
    _fake_export(monkeypatch, raises=True)
    assert c.post("/close/2569/8/close", data={"csrf_token": csrf(c)}).status_code == 303
    page = c.get("/close?year=2569")
    assert page.status_code == 200 and "ปิดแล้ว" in page.text
    with appdb.SessionLocal() as s:
        from app.models import MonthClose
        assert len(s.scalars(select(MonthClose)).all()) == 2
