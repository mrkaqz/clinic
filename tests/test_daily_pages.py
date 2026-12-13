import datetime as dt

import pytest
from sqlalchemy import select

from app import db as appdb
from app.models import (Account, AccountTxn, AuditLog, DailyIncome, DividendAdvance, MonthClose, OtEntry, Person,
                        PtEntry, Role, SurgeryEntry, UsEntry)
from tests.conftest import csrf

PAGES = ["/today", "/today?date=2026-08-05", "/today/month?ym=2569-08", "/ot?ym=2569-08", "/expenses?ym=2569-08",
         "/payroll?ym=2569-08", "/summary?ym=2569-08", "/dividends?year=2569&q=3", "/yearly?year=2569",
         "/summary", "/dividends", "/yearly"]


def pid(name):
    with appdb.SessionLocal() as s:
        return s.scalar(select(Person.id).where(Person.display_name == name))


def day_form(c, **kw):
    data = {"date": "2026-08-05", "total": "1,000", "surg_person": str(pid("แนท")), "surg_amount": "300",
            "us": "100", "note": "x", "csrf_token": csrf(c)}
    data.update(kw)
    return data


@pytest.mark.parametrize("role", [Role.admin, Role.editor, Role.viewer])
def test_pages_render_for_all_roles(role, admin_client, make_client):
    c = admin_client if role == Role.admin else make_client(role)
    for path in PAGES:
        r = c.get(path)
        assert r.status_code == 200, path
    page = c.get("/today?date=2026-08-05").text
    assert ("disabled" in page) == (role == Role.viewer)


def test_editor_saves_daily_form_and_audit(make_client):
    c = make_client(Role.editor)
    r = c.post("/today/save", data=day_form(c))
    assert r.status_code == 303 and r.headers["location"] == "/today?date=2026-08-05"
    d = dt.date(2026, 8, 5)
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == d)).total_satang == 100000
        assert s.scalar(select(SurgeryEntry).where(SurgeryEntry.date == d)).amount_satang == 30000
        assert s.scalar(select(UsEntry).where(UsEntry.date == d)).amount_satang == 10000
        assert s.scalar(select(AuditLog).where(AuditLog.entity == "daily", AuditLog.action == "create")) is not None
    page = c.get("/today?date=2026-08-05").text
    assert "1000.00" in page
    # update replaces lines (no duplicates) and logs an update
    c.post("/today/save", data=day_form(c, total="2000", surg_amount="400"))
    with appdb.SessionLocal() as s:
        assert [x.amount_satang for x in s.scalars(select(SurgeryEntry))] == [40000]
        assert s.scalar(select(AuditLog).where(AuditLog.entity == "daily", AuditLog.action == "update")) is not None
    # clearing everything deletes the day
    c.post("/today/save", data={"date": "2026-08-05", "total": "", "csrf_token": csrf(c)})
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome)) is None and s.scalar(select(SurgeryEntry)) is None


def test_daily_validation(make_client):
    c = make_client(Role.editor)
    r = c.post("/today/save", data=day_form(c, total="abc"))
    assert r.status_code == 400
    r = c.post("/today/save", data=day_form(c, total=""))  # surgery without total
    assert r.status_code == 400
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome)) is None


def test_viewer_cannot_post(make_client):
    c = make_client(Role.viewer)
    assert c.post("/today/save", data=day_form(c)).status_code == 403
    assert c.post("/ot/entry", data={"csrf_token": csrf(c)}).status_code == 403
    assert c.post("/expenses", data={"csrf_token": csrf(c)}).status_code == 403
    assert c.get("/today/surgery-row").status_code == 403
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome)) is None


def test_csrf_required(make_client):
    c = make_client(Role.editor)
    data = day_form(c)
    data.pop("csrf_token")
    assert c.post("/today/save", data=data).status_code == 403
    assert c.post("/today/save", data={**data, "csrf_token": "bad"}).status_code == 403


def test_closed_month_blocks_editor_not_admin(admin_client, make_client):
    with appdb.SessionLocal() as s:
        s.add(MonthClose(year=2026, month=8))
        s.commit()
    ed = make_client(Role.editor)
    assert ed.post("/today/save", data=day_form(ed)).status_code == 403
    assert ed.post("/ot/entry", data={"date": "2026-08-05", "person_id": str(pid("โก้")), "amount": "100",
                                      "csrf_token": csrf(ed)}).status_code == 403
    # another month is fine
    assert ed.post("/today/save", data=day_form(ed, date="2026-09-05")).status_code == 303
    assert admin_client.post("/today/save", data=day_form(admin_client)).status_code == 303


def test_htmx_surgery_row(make_client):
    c = make_client(Role.editor)
    r = c.get("/today/surgery-row")
    assert r.status_code == 200 and 'name="surg_person"' in r.text and "แนท" in r.text


def test_ot_and_pt_crud(make_client):
    c = make_client(Role.editor)
    data = {"date": "2026-08-03", "person_id": str(pid("โก้")), "amount": "-300", "note": "ลา", "csrf_token": csrf(c)}
    assert c.post("/ot/entry", data=data).status_code == 303
    assert c.post("/ot/pt", data={"date": "2026-08-03", "worker_name": "ฟ้า", "amount": "800",
                                  "csrf_token": csrf(c)}).status_code == 303
    assert c.post("/ot/entry", data={**data, "amount": "0"}).status_code == 400
    with appdb.SessionLocal() as s:
        ot = s.scalar(select(OtEntry))
        assert ot.amount_satang == -30000
        pt = s.scalar(select(PtEntry))
        ot_id, pt_id = ot.id, pt.id
    assert "ฟ้า" in c.get("/ot?ym=2569-08").text
    assert c.post(f"/ot/entry/{ot_id}", data={**data, "amount": "-500", "csrf_token": csrf(c)}).status_code == 303
    p = c.get("/payroll?ym=2569-08").text
    assert "-500.00" in p
    assert c.post(f"/ot/entry/{ot_id}/delete", data={"csrf_token": csrf(c)}).status_code == 303
    assert c.post(f"/ot/pt/{pt_id}/delete", data={"csrf_token": csrf(c)}).status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(OtEntry)) is None and s.scalar(select(PtEntry)) is None
        assert s.scalar(select(AuditLog).where(AuditLog.entity == "ot_entry", AuditLog.action == "delete"))


def test_expense_advance_creates_dividend_advance(make_client):
    c = make_client(Role.editor)
    with appdb.SessionLocal() as s:
        cash = s.scalar(select(Account.id).where(Account.name == "เงินสด"))
        scb = s.scalar(select(Account.id).where(Account.name == "SCB"))
    base = {"account_id": str(cash), "date": "2026-08-04", "direction": "out", "amount": "1,500",
            "txn_class": "advance_dividend", "person_id": str(pid("แนท")), "csrf_token": csrf(c)}
    assert c.post("/expenses", data={**base, "person_id": ""}).status_code == 400
    assert c.post("/expenses", data={**base, "direction": "in"}).status_code == 400
    assert c.post("/expenses", data=base).status_code == 303
    with appdb.SessionLocal() as s:
        t = s.scalar(select(AccountTxn))
        assert t.amount_satang == -150000
        adv = s.scalar(select(DividendAdvance))
        assert adv.account_txn_id == t.id and adv.amount_satang == 150000
        tid = t.id
    assert "1,500.00" in c.get("/dividends?year=2569&q=3").text
    # edit to a plain expense -> advance removed
    r = c.post(f"/expenses/{tid}", data={**base, "txn_class": "expense", "category": "ค่าเช่า",
                                         "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DividendAdvance)) is None
    # cash -> SCB deposit: one row on cash with counter account
    dep = {"account_id": str(cash), "date": "2026-08-04", "direction": "out", "amount": "2000",
           "txn_class": "internal", "counter_account_id": str(scb), "csrf_token": csrf(c)}
    assert c.post("/expenses", data=dep).status_code == 303
    assert c.post("/expenses", data={**dep, "counter_account_id": str(cash)}).status_code == 400
    with appdb.SessionLocal() as s:
        assert len(s.scalars(select(AccountTxn)).all()) == 2
    # delete + cash count
    assert c.post(f"/expenses/{tid}/delete", data={"csrf_token": csrf(c)}).status_code == 303
    assert c.post("/expenses/cash-count", data={"date": "2026-08-04", "counted": "100",
                                                "csrf_token": csrf(c)}).status_code == 303
    assert "นับได้" in c.get("/expenses?ym=2569-08").text
