"""Dashboard page: renders for every role, embeds parseable JSON for dashboard.js (made-up data)."""
import datetime as dt
import json
import re

import pytest

from app import db as appdb
from app.models import Role
from app.services import ledger
from tests.test_ledger import build_august


@pytest.fixture(autouse=True)
def _far_future_today(monkeypatch):
    monkeypatch.setattr(ledger, "today_bkk", lambda: dt.date(2030, 1, 1))


def _data(html: str) -> dict:
    m = re.search(r'<script type="application/json" id="dash-data">(.*?)</script>', html, re.S)
    assert m, "dash-data block missing"
    return json.loads(m.group(1))


def test_dashboard_all_roles(admin_client, make_client):
    with appdb.SessionLocal() as s:
        build_august(s)
    clients = [admin_client] + [make_client(r) for r in (Role.editor, Role.viewer)]
    for c in clients:
        r = c.get("/dashboard?year=2569&month=8")
        assert r.status_code == 200
        assert "/static/dashboard.js" in r.text and "/static/vendor/chart.umd.min.js" in r.text
        d = _data(r.text)
        assert d["year_be"] == 2569 and d["month"] == 8
        assert len(d["daily"]["labels"]) == 31 and len(d["daily"]["expected"]) == 31
        assert d["daily"]["expected"][0] == 10000.0  # day 1 keyed 10,000 baht
    html = admin_client.get("/dashboard?year=2569&month=8").text
    assert "Dashboard" in html and "export/month.xlsx" in html
    assert "<script>" not in html  # CSP: no inline executable scripts


def test_dashboard_data_matches_ledger(admin_client):
    with appdb.SessionLocal() as s:
        build_august(s)
        rep = ledger.month_report(s, 2026, 8)
    d = _data(admin_client.get("/dashboard?year=2569&month=8").text)
    assert d["trend"]["income"][7] == rep.income / 100
    assert d["trend"]["profit"][7] == rep.profit.profit / 100
    assert len(d["trend"]["prev_income"]) == 12
    assert d["mix"]["values"][1] == rep.surgery_total / 100
    assert dict(zip(d["expenses"]["labels"], d["expenses"]["values"])) == {
        k: v / 100 for k, v in rep.expenses_by_category.items()}


def test_dashboard_empty_and_bad_params(admin_client):
    r = admin_client.get("/dashboard")
    assert r.status_code == 200
    _data(r.text)
    assert admin_client.get("/dashboard?year=2569&month=13").status_code == 400
    assert admin_client.get("/dashboard?year=5").status_code == 400


def test_dashboard_requires_login(client):
    assert client.get("/dashboard").status_code in (303, 401)


def test_static_assets_present():
    from app.web import STATIC_DIR
    assert (STATIC_DIR / "vendor" / "chart.umd.min.js").stat().st_size > 100_000
    assert (STATIC_DIR / "dashboard.js").is_file()
    for f in ("Sarabun-Regular.ttf", "Sarabun-Bold.ttf", "OFL.txt"):
        assert (STATIC_DIR / "fonts" / f).is_file()
