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
    assert r.status_code == 303 and r.headers["location"] == "/today"
