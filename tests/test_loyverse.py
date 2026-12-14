import datetime as dt

import httpx
import pytest
import respx
from sqlalchemy import select

from app import db as appdb
from app import settings_store
from app.models import AppSetting, LoyverseDaily, LoyverseReceipt, MonthClose, Role
from app.services import loyverse
from tests.conftest import csrf

SECRET = "test-secret-key-test-secret-key"
BASE = loyverse.API_BASE
TOKEN = "tok-abc-123"


@pytest.fixture(autouse=True)
def _nosleep(monkeypatch):
    monkeypatch.setattr(loyverse, "_sleep", lambda s: None)


@pytest.fixture
def db(app):
    with appdb.SessionLocal() as s:
        settings_store.set_setting(s, loyverse.TOKEN_KEY, TOKEN, SECRET)
        s.commit()
        yield s


def rc(number, created, payments, rtype="SALE", cancelled=None):
    return {"receipt_number": number, "receipt_type": rtype, "created_at": created, "receipt_date": created,
            "cancelled_at": cancelled, "payments": payments}


def pay(amount, ptype="CASH", pid="p-cash"):
    return {"payment_type_id": pid, "money_amount": amount, "name": ptype, "type": ptype}


def run(db, receipts_pages, **kw):
    with respx.mock(assert_all_called=False) as m:
        pages = list(receipts_pages)
        route = m.get(f"{BASE}/receipts")
        route.side_effect = [httpx.Response(200, json=p) for p in pages]
        res = loyverse.sync(db, SECRET, **kw)
        return res, route


def daily(db):
    return {r.date: r.cash_satang for r in db.scalars(select(LoyverseDaily))}


def test_cash_vs_card_refund_cancel_pagination(db):
    today = loyverse.today_bkk()
    t = f"{today.isoformat()}T05:00:00Z"
    page1 = {"receipts": [rc("1", t, [pay(100.5), pay(50, "NONCASH", "p-card")])], "cursor": "c2"}
    page2 = {"receipts": [rc("2", t, [pay(20)], "REFUND"), rc("3", t, [pay(999)], cancelled=t)]}
    res, route = run(db, [page1, page2], days=3)
    assert route.call_count == 2
    assert "cursor=c2" in str(route.calls[1].request.url)
    assert daily(db) == {today: 10050 - 2000}
    assert res.receipts == 2 and res.cancelled == 1
    assert "Authorization" in route.calls[0].request.headers


def test_selected_payment_types(db):
    settings_store.set_setting(db, loyverse.CASH_IDS_KEY, "p-card", SECRET)
    db.commit()
    today = loyverse.today_bkk()
    t = f"{today.isoformat()}T05:00:00Z"
    run(db, [{"receipts": [rc("1", t, [pay(100), pay(50, "NONCASH", "p-card")])]}])
    assert daily(db) == {today: 5000}


def test_timezone_boundary(db):
    res, _ = run(db, [{"receipts": [rc("1", "2026-08-01T17:30:00Z", [pay(10)]),
                                    rc("2", "2026-08-01T16:30:00Z", [pay(5)])]}],
                 first=dt.date(2026, 8, 1), last=dt.date(2026, 8, 2))
    assert daily(db) == {dt.date(2026, 8, 2): 1000, dt.date(2026, 8, 1): 500}


def test_idempotent_and_cancel_later(db):
    page = {"receipts": [rc("1", "2026-08-02T05:00:00Z", [pay(10)])]}
    kw = dict(first=dt.date(2026, 8, 2), last=dt.date(2026, 8, 2))
    run(db, [page], **kw)
    run(db, [page], **kw)
    assert len(db.scalars(select(LoyverseReceipt)).all()) == 1
    assert daily(db) == {dt.date(2026, 8, 2): 1000}
    run(db, [{"receipts": [rc("1", "2026-08-02T05:00:00Z", [pay(10)], cancelled="2026-08-02T06:00:00Z")]}], **kw)
    assert daily(db) == {dt.date(2026, 8, 2): 0}


def test_closed_month_not_modified(db):
    db.add(MonthClose(year=2026, month=8))
    db.commit()
    res, _ = run(db, [{"receipts": [rc("1", "2026-08-02T05:00:00Z", [pay(10)])]}],
                 first=dt.date(2026, 8, 2), last=dt.date(2026, 8, 2))
    assert daily(db) == {} and res.skipped_closed


def test_401_friendly_and_status(db):
    with respx.mock() as m:
        m.get(f"{BASE}/receipts").mock(return_value=httpx.Response(401, json={}))
        with pytest.raises(loyverse.LoyverseError) as ei:
            loyverse.sync(db, SECRET)
    assert "token" in str(ei.value).lower()
    assert TOKEN not in str(ei.value)
    rows = [r.value for r in db.scalars(select(AppSetting)) if r.key.startswith("job_status")]
    assert rows and all(TOKEN not in v for v in rows) and '"ok": false' in rows[0]


def test_retry_on_429_then_ok(db):
    with respx.mock() as m:
        m.get(f"{BASE}/receipts").side_effect = [httpx.Response(429), httpx.Response(503),
                                                 httpx.Response(200, json={"receipts": []})]
        assert loyverse.sync(db, SECRET).receipts == 0


def test_no_token(app):
    with appdb.SessionLocal() as s:
        with pytest.raises(loyverse.LoyverseError):
            loyverse.sync(s, SECRET)


def test_loyverse_page_and_permissions(admin_client, make_client):
    with respx.mock() as m:
        m.get(f"{BASE}/payment_types").respond(200, json={"payment_types": [
            {"id": "p1", "name": "Cash", "type": "CASH"}, {"id": "p2", "name": "Card", "type": "NONCASH"}]})
        r = admin_client.post("/ops/loyverse/settings", data={"token": TOKEN, "csrf_token": csrf(admin_client)})
        assert r.status_code == 303
        page = admin_client.get("/ops/loyverse")
        assert page.status_code == 200 and TOKEN not in page.text
        assert 'value="p1" checked' in page.text and 'value="p2" checked' not in page.text
    assert make_client(Role.editor).get("/ops/loyverse").status_code == 403
    viewer = make_client(Role.viewer)
    assert viewer.post("/ops/loyverse/sync", data={"csrf_token": csrf(viewer)}).status_code == 403


def test_editor_sync_button(admin_client, make_client):
    admin_client.post("/ops/loyverse/settings", data={"token": TOKEN, "csrf_token": csrf(admin_client)})
    ed = make_client(Role.editor)
    with respx.mock() as m:
        m.get(f"{BASE}/receipts").respond(200, json={"receipts": []})
        r = ed.post("/ops/loyverse/sync", data={"csrf_token": csrf(ed), "next": "//evil.com"})
    assert r.status_code == 303 and r.headers["location"] == "/month"


# ---------------------------------------------------------------- monthly auto sync
def _today(monkeypatch, d):
    monkeypatch.setattr(loyverse, "today_bkk", lambda: d)


def _recorder(monkeypatch, receipts_by_month=None, fail_month=None):
    """Patch fetch_receipts; returns the list of (first, last) local-date windows requested."""
    calls = []

    def fake(token, start_utc, end_utc):
        first = start_utc.astimezone(loyverse.BKK).date()
        last = (end_utc - dt.timedelta(days=1)).astimezone(loyverse.BKK).date()
        calls.append((first, last))
        if fail_month == (first.year, first.month):
            raise loyverse.LoyverseError("Loyverse ตอบกลับ 500")
        return list((receipts_by_month or {}).get((first.year, first.month), []))

    monkeypatch.setattr(loyverse, "fetch_receipts", fake)
    return calls


def _set(db, key, value):
    settings_store.set_setting(db, key, value, SECRET)
    db.commit()


def _synced(db):
    return loyverse.synced_months(db, SECRET)


def _status_row(db):
    from app.services import jobstatus
    return jobstatus.get(db, loyverse.JOB, SECRET)


def test_auto_sync_backlog_oldest_first_then_no_refetch(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    _set(db, loyverse.START_MONTH_KEY, "2026-08")
    calls = _recorder(monkeypatch)
    msg = loyverse.auto_sync(db, SECRET)
    assert calls == [
        (dt.date(2026, 12, 1), dt.date(2026, 12, 14)),
        (dt.date(2026, 8, 1), dt.date(2026, 8, 31)),
        (dt.date(2026, 9, 1), dt.date(2026, 9, 30)),
        (dt.date(2026, 10, 1), dt.date(2026, 10, 31)),
    ]
    assert _synced(db) == {(2026, 8), (2026, 9), (2026, 10)}
    assert "ธ.ค. 2569" in msg and "ส.ค. 2569, ก.ย. 2569, ต.ค. 2569" in msg and "เหลือรอ 1 เดือน" in msg
    assert _status_row(db)["ok"] is True and _status_row(db)["message"] == msg

    calls.clear()
    loyverse.auto_sync(db, SECRET)
    assert calls == [(dt.date(2026, 12, 1), dt.date(2026, 12, 14)), (dt.date(2026, 11, 1), dt.date(2026, 11, 30))]
    assert (2026, 11) in _synced(db)
    calls.clear()
    msg = loyverse.auto_sync(db, SECRET)
    assert calls == [(dt.date(2026, 12, 1), dt.date(2026, 12, 14))]
    assert "ย้อนหลัง" not in msg


def test_auto_sync_previous_month_resynced_in_first_week(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 3))
    _set(db, loyverse.START_MONTH_KEY, "2026-11")
    calls = _recorder(monkeypatch)
    loyverse.auto_sync(db, SECRET)
    # Nov ended < 7 days ago: synced once (not twice) and not yet marked
    assert calls == [(dt.date(2026, 12, 1), dt.date(2026, 12, 3)), (dt.date(2026, 11, 1), dt.date(2026, 11, 30))]
    assert _synced(db) == set()
    calls.clear()
    _set(db, loyverse.SYNCED_MONTHS_KEY, "2026-11")  # once marked it is left alone
    loyverse.auto_sync(db, SECRET)
    assert calls == [(dt.date(2026, 12, 1), dt.date(2026, 12, 3))]


def test_auto_sync_skips_closed_months(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    _set(db, loyverse.START_MONTH_KEY, "2026-10")
    db.add(MonthClose(year=2026, month=10))
    db.commit()
    calls = _recorder(monkeypatch)
    loyverse.auto_sync(db, SECRET)
    assert [c[0].month for c in calls] == [12, 11]
    assert _synced(db) == {(2026, 11)}
    assert [m["state"] for m in loyverse.month_statuses(db, SECRET)] == [
        "ปิดงวดแล้ว", "ซิงค์ครบแล้ว", "เดือนปัจจุบัน (ซิงค์ทุกชั่วโมง)"]


def test_auto_sync_error_names_month_and_keeps_earlier(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    _set(db, loyverse.START_MONTH_KEY, "2026-09")
    calls = _recorder(monkeypatch, {(2026, 9): [rc("A1", "2026-09-02T05:00:00Z", [pay(55)])]}, fail_month=(2026, 10))
    with pytest.raises(loyverse.LoyverseError) as ei:
        loyverse.auto_sync(db, SECRET)
    assert "ต.ค. 2569" in str(ei.value)
    assert [c[0].month for c in calls] == [12, 9, 10]  # stopped at Oct, Nov never tried
    db.expire_all()
    assert daily(db) == {dt.date(2026, 9, 2): 5500}
    assert _synced(db) == {(2026, 9)}
    st = _status_row(db)
    assert st["ok"] is False and "ต.ค. 2569" in st["message"]


def test_auto_sync_requires_token(app):
    with appdb.SessionLocal() as s:
        with pytest.raises(loyverse.LoyverseError):
            loyverse.auto_sync(s, SECRET)


def test_start_month_default_is_january_of_this_year(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    assert loyverse.get_start_month(db, SECRET) == (2026, 1)


def _month_post(c, year, month):
    return c.post("/ops/loyverse/month", data={"year": year, "month": month, "csrf_token": csrf(c)})


def test_month_route_forces_resync_and_permissions(admin_client, make_client, monkeypatch):
    admin_client.post("/ops/loyverse/settings", data={"token": TOKEN, "csrf_token": csrf(admin_client)})
    _today(monkeypatch, dt.date(2026, 12, 14))
    calls = _recorder(monkeypatch)
    with appdb.SessionLocal() as s:
        _set(s, loyverse.SYNCED_MONTHS_KEY, "2026-09")
        s.add(MonthClose(year=2026, month=10))
        s.commit()
    r = _month_post(admin_client, 2026, 9)
    assert r.status_code == 303 and calls == [(dt.date(2026, 9, 1), dt.date(2026, 9, 30))]
    with appdb.SessionLocal() as s:
        assert (2026, 9) in loyverse.synced_months(s, SECRET)
        from app.models import AuditLog
        assert any(a.entity == "loyverse" and a.entity_id == "2026-09" for a in s.scalars(select(AuditLog)))
    calls.clear()
    r = _month_post(admin_client, 2026, 10)  # closed -> refused, no fetch
    assert r.status_code == 303 and calls == []
    assert "ปิดงวด" in admin_client.get("/ops/loyverse").text
    assert _month_post(admin_client, 2026, 13).status_code == 303 and calls == []
    ed = make_client(Role.editor)
    assert _month_post(ed, 2026, 9).status_code == 403


def test_start_month_setting_validation(admin_client, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))

    def post(v):
        return admin_client.post("/ops/loyverse/settings", data={"start_month": v, "csrf_token": csrf(admin_client)})

    def stored():
        with appdb.SessionLocal() as s:
            return settings_store.get_setting(s, loyverse.START_MONTH_KEY, SECRET)

    post("2026-03")
    assert stored() == "2026-03"
    for bad in ("2019-12", "2999-01", "abc", "2026-13", "2027-01"):
        post(bad)
        assert stored() == "2026-03", bad
    page = admin_client.get("/ops/loyverse").text
    assert 'type="month"' in page and "มี.ค. 2569" in page


def test_failed_status_banner_on_ops_and_month_pages(admin_client):
    with appdb.SessionLocal() as s:
        from app.services import jobstatus
        jobstatus.record(s, loyverse.JOB, False, "ซิงค์ ก.ย. 2569 ไม่สำเร็จ: ทดสอบ", SECRET)
    assert "ไม่สำเร็จ: ทดสอบ" in admin_client.get("/ops/loyverse").text
    page = admin_client.get("/month").text
    assert "ไม่สำเร็จ: ทดสอบ" in page and 'href="/ops/loyverse"' in page


def test_scheduler_job_calls_auto_sync_and_is_hourly(app, monkeypatch):
    from app import scheduler
    calls = []
    monkeypatch.setattr(loyverse, "auto_sync", lambda db, secret: calls.append(secret) or "ok")
    s = app.state.settings
    with appdb.SessionLocal() as d:
        settings_store.set_setting(d, loyverse.TOKEN_KEY, TOKEN, s.secret_key)
        d.commit()
    scheduler.job_loyverse(s)
    assert calls == [s.secret_key]
    monkeypatch.delenv("DISABLE_SCHEDULER", raising=False)
    monkeypatch.setattr(scheduler, "_scheduler", None)
    sch = scheduler.start(s)
    try:
        job = sch.get_job("loyverse")
        assert job.trigger.interval == dt.timedelta(minutes=60)
        now = dt.datetime.now(sch.timezone)
        assert dt.timedelta(seconds=30) < job.next_run_time - now <= dt.timedelta(seconds=61)
    finally:
        scheduler.stop()


def test_year_boundary_previous_month_resync(db, monkeypatch):
    _today(monkeypatch, dt.date(2027, 1, 3))
    _set(db, loyverse.START_MONTH_KEY, "2026-12")
    calls = _recorder(monkeypatch)
    loyverse.auto_sync(db, SECRET)
    assert calls == [(dt.date(2027, 1, 1), dt.date(2027, 1, 3)), (dt.date(2026, 12, 1), dt.date(2026, 12, 31))]
    states = [m["state"] for m in loyverse.month_statuses(db, SECRET)]
    assert states == ["รอครบ 7 วัน (ซิงค์ทุกชั่วโมง)", "เดือนปัจจุบัน (ซิงค์ทุกชั่วโมง)"]


def test_backlog_crossing_dec_to_jan(db, monkeypatch):
    _today(monkeypatch, dt.date(2027, 1, 20))
    _set(db, loyverse.START_MONTH_KEY, "2026-11")
    calls = _recorder(monkeypatch)
    loyverse.auto_sync(db, SECRET)
    assert [(c[0].year, c[0].month) for c in calls] == [(2027, 1), (2026, 11), (2026, 12)]
    assert _synced(db) == {(2026, 11), (2026, 12)}


def test_auto_sync_no_backlog_and_closed_current_month(db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    _set(db, loyverse.START_MONTH_KEY, "2026-10")
    calls = _recorder(monkeypatch)
    loyverse.auto_sync(db, SECRET, backlog=False)
    assert [c[0].month for c in calls] == [12] and _synced(db) == set()
    calls.clear()
    db.add(MonthClose(year=2026, month=12))
    db.commit()
    msg = loyverse.auto_sync(db, SECRET)
    assert [c[0].month for c in calls] == [10, 11] and "ปิดงวดแล้ว" in msg


def test_start_month_equal_to_effective_not_rewritten(admin_client, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    admin_client.post("/ops/loyverse/settings", data={"start_month": "2026-01", "csrf_token": csrf(admin_client)})
    with appdb.SessionLocal() as s:
        assert settings_store.get_setting(s, loyverse.START_MONTH_KEY, SECRET) is None  # equals default


def test_month_table_shows_receipt_count(admin_client, db, monkeypatch):
    _today(monkeypatch, dt.date(2026, 12, 14))
    _set(db, loyverse.START_MONTH_KEY, "2026-12")
    _recorder(monkeypatch, {(2026, 12): [rc("Z1", "2026-12-02T05:00:00Z", [pay(10)])]})
    loyverse.auto_sync(db, SECRET)
    assert loyverse.month_statuses(db, SECRET)[0]["receipts"] == 1
    assert "ตรวจ Payment type" in admin_client.get("/ops/loyverse").text
