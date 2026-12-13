"""Excel/PDF export: synthetic month (made-up numbers), workbook sheets and totals match ledger.month_report."""
import datetime as dt
import io
import json

import pytest
from openpyxl import load_workbook

from app import db as appdb
from app.models import MonthClose, Role
from app.services import export, ledger
from tests.test_ledger import build_august


@pytest.fixture(autouse=True)
def _far_future_today(monkeypatch):
    monkeypatch.setattr(ledger, "today_bkk", lambda: dt.date(2030, 1, 1))


@pytest.fixture
def s(admin_client):
    with appdb.SessionLocal() as session:
        yield session


def _find(ws, label, col=2):
    for row in ws.iter_rows():
        if row[0].value == label:
            return row[col - 1].value
    raise AssertionError(f"{label!r} not found in {ws.title}")


def _sat(v):
    return round(v * 100)


def test_month_xlsx_sheets_and_totals(s):
    build_august(s)
    rep = ledger.month_report(s, 2026, 8)
    wb = load_workbook(io.BytesIO(export.month_xlsx(s, rep)))
    assert wb.sheetnames == ["สรุป", "รายวัน", "รายจ่าย", "OT-PT", "Payroll", "Statement"]
    summ = wb["สรุป"]
    assert _sat(_find(summ, "รายได้รวม (ยอดที่คีย์)")) == rep.income
    assert _sat(_find(summ, "กำไรสุทธิ")) == rep.profit.profit
    assert _sat(_find(summ, "Payroll")) == rep.payroll.total
    assert _sat(_find(summ, "รายจ่ายทั่วไป")) == rep.expenses_total
    daily = wb["รายวัน"]
    assert _sat(_find(daily, "รวม")) == rep.income
    assert daily.freeze_panes
    assert _sat(_find(wb["รายจ่าย"], "รวม", 6)) == rep.expenses_total
    assert _sat(_find(wb["Payroll"], "รวม", 7)) == rep.payroll.total
    assert wb["Payroll"]["B5"].number_format == "#,##0.00" or any(
        c.number_format == "#,##0.00" for r in wb["Payroll"].iter_rows() for c in r if isinstance(c.value, float))
    # statement sheet lists the month's bank rows
    assert wb["Statement"].max_row >= 4 + 7


def test_quarter_and_year_xlsx(s):
    build_august(s)
    yr = ledger.year_report(s, 2569)
    wb = load_workbook(io.BytesIO(export.year_xlsx(yr)))
    assert wb.sheetnames[0] == "รวม" and "ปันผล Q3" in wb.sheetnames
    assert _sat(_find(wb["รวม"], "รวมปี")) == yr.total("income")
    qr = ledger.quarter_report(s, 2026, 3)
    wq = load_workbook(io.BytesIO(export.quarter_xlsx(qr)))
    assert wq.sheetnames == ["ปันผล"]
    assert _sat(_find(wq["ปันผล"], "รวมไตรมาส")) == qr.profit


def test_html_templates_render(s):
    build_august(s)
    rep = ledger.month_report(s, 2026, 8)
    html = export.month_html(rep)
    assert "สรุปเดือน สิงหาคม 2569" in html and "Sarabun-Regular.ttf" in html
    assert export.quarter_html(ledger.quarter_report(s, 2026, 3)).startswith("<!doctype html>")
    assert "สรุปรายปี 2569" in export.year_html(ledger.year_report(s, 2569))


def test_generate_month_exports(s, tmp_path):
    build_august(s)
    out = tmp_path / "x" / "exports"
    paths = export.generate_month_exports(s, 2026, 8, out)
    names = {p.name for p in paths}
    assert "saimoon-2569-08.xlsx" in names
    assert all(p.is_file() for p in paths)
    load_workbook(out / "saimoon-2569-08.xlsx")
    if export.pdf_available():
        assert "saimoon-2569-08.pdf" in names
        assert (out / "saimoon-2569-08.pdf").read_bytes().startswith(b"%PDF")
    else:
        assert names == {"saimoon-2569-08.xlsx"}


def test_pdf_with_weasyprint():
    if not export.pdf_available():  # package missing, or pango/gobject libs missing (Windows dev)
        pytest.skip("WeasyPrint system libraries unavailable")
    assert export.html_to_pdf("<p>ทดสอบ</p>").startswith(b"%PDF")


def test_routes_download_all_roles(s, admin_client, make_client):
    build_august(s)
    for role in (Role.viewer, Role.editor):
        c = make_client(role)
        r = c.get("/export/month.xlsx?year=2569&month=8")
        assert r.status_code == 200, role
        assert "spreadsheetml" in r.headers["content-type"]
        assert "saimoon-2569-08.xlsx" in r.headers["content-disposition"]
        wb = load_workbook(io.BytesIO(r.content))
        assert "สรุป" in wb.sheetnames
    assert admin_client.get("/export/quarter.xlsx?year=2569&q=3").status_code == 200
    assert admin_client.get("/export/year.xlsx?year=2569").status_code == 200
    assert admin_client.get("/export/year.xlsx?year=2026").status_code == 200  # AD accepted


def test_pdf_route_503_without_weasyprint(s, admin_client, monkeypatch):
    monkeypatch.setattr(export, "pdf_available", lambda: False)
    for url in ("/export/month.pdf?year=2569&month=8", "/export/quarter.pdf?year=2569&q=1", "/export/year.pdf?year=2569"):
        r = admin_client.get(url)
        assert r.status_code == 503
        assert "PDF" in r.text


def test_bad_params_400(admin_client):
    for url in ("/export/month.xlsx?year=1&month=8", "/export/month.xlsx?year=2569&month=13",
                "/export/month.xlsx?year=2569&month=0", "/export/quarter.xlsx?year=2569&q=5",
                "/export/year.xlsx?year=99999", "/export/month.pdf?year=2569&month=99"):
        assert admin_client.get(url).status_code == 400, url


def test_requires_login(client):
    assert client.get("/export/month.xlsx?year=2569&month=8").status_code in (303, 401)


def test_closed_month_serves_stored_file(s, admin_client, app):
    build_august(s)
    stored_dir = export.exports_dir(app.state.settings.data_dir, 2569)
    stored_dir.mkdir(parents=True)
    marker = stored_dir / "saimoon-2569-08.xlsx"
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.title = "stored"
    wb.save(marker)
    # not closed -> generated on the fly (ignores the stored file)
    live = load_workbook(io.BytesIO(admin_client.get("/export/month.xlsx?year=2569&month=8").content))
    assert live.sheetnames[0] == "สรุป"
    s.add(MonthClose(year=2026, month=8, snapshot_json=json.dumps({})))
    s.commit()
    got = load_workbook(io.BytesIO(admin_client.get("/export/month.xlsx?year=2569&month=8").content))
    assert got.sheetnames == ["stored"]
