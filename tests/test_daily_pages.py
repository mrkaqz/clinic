import datetime as dt

import pytest
from sqlalchemy import select

from app import db as appdb
from app.models import (Account, AccountTxn, AuditLog, DailyIncome, DividendAdvance, MonthClose, OtEntry, Person,
                        PtEntry, Role, SurgeryEntry, UsEntry)
from tests.conftest import csrf

PAGES = ["/today", "/today?date=2026-08-05", "/month?ym=2569-08", "/ot?ym=2569-08", "/expenses?ym=2569-08",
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


# ---------------------------------------------------------------- /month editable grid
def month_form(c, **kw):
    nat = pid("แนท")
    data = {"ym": "2569-08", "doc": str(nat), "csrf_token": csrf(c)}
    for iso in ("2026-08-05", "2026-08-06"):
        data[f"total_{iso}"] = ""
    data.update(kw)
    return data


def test_month_grid_renders_inputs_and_doctor_columns(make_client):
    c = make_client(Role.editor)
    page = c.get("/month?ym=2569-08").text
    assert 'name="total_2026-08-01"' in page and 'name="total_2026-08-31"' in page
    assert f'name="surg_{pid("แนท")}_2026-08-17"' in page and 'name="us_2026-08-17"' in page
    assert "บันทึกทั้งเดือน" in page
    assert c.get("/month").status_code == 200
    r = c.get("/today/month?ym=2569-08")
    assert r.status_code == 303 and r.headers["location"] == "/month?ym=2569-08"


def test_month_grid_viewer_has_no_inputs(make_client):
    page = make_client(Role.viewer).get("/month?ym=2569-08").text
    assert "grid-in" not in page and "บันทึกทั้งเดือน" not in page


def test_month_grid_saves_changed_days_only(make_client):
    c = make_client(Role.editor)
    nat = pid("แนท")
    # day 7 pre-exists with two surgery lines + a note (via the day form route helpers)
    d7 = dt.date(2026, 8, 7)
    with appdb.SessionLocal() as s:
        s.add(DailyIncome(date=d7, total_satang=500000, note="เก็บไว้"))
        s.add(SurgeryEntry(date=d7, operator_person_id=nat, amount_satang=10000))
        s.add(SurgeryEntry(date=d7, operator_person_id=nat, amount_satang=20000))
        s.commit()
    data = month_form(c, **{"total_2026-08-05": "1,000", f"surg_{nat}_2026-08-05": "300", "us_2026-08-05": "100",
                            "total_2026-08-06": "800",
                            "total_2026-08-07": "5000", f"surg_{nat}_2026-08-07": "300"})  # day 7 unchanged (sum 300)
    r = c.post("/month/save", data=data)
    assert r.status_code == 303 and r.headers["location"] == "/month?ym=2569-08"
    assert "บันทึกแล้ว 2 วัน" in c.get("/month?ym=2569-08").text
    with appdb.SessionLocal() as s:
        d5 = dt.date(2026, 8, 5)
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == d5)).total_satang == 100000
        assert s.scalar(select(SurgeryEntry).where(SurgeryEntry.date == d5)).amount_satang == 30000
        assert s.scalar(select(UsEntry).where(UsEntry.date == d5)).amount_satang == 10000
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == dt.date(2026, 8, 6))).total_satang == 80000
        inc7 = s.scalar(select(DailyIncome).where(DailyIncome.date == d7))
        assert inc7.note == "เก็บไว้"
        assert sorted(x.amount_satang for x in s.scalars(select(SurgeryEntry).where(SurgeryEntry.date == d7))) == [10000, 20000]
    # re-saving a changed day keeps its note
    c.post("/month/save", data=month_form(c, **{"total_2026-08-07": "6000", f"surg_{nat}_2026-08-07": "300"}))
    with appdb.SessionLocal() as s:
        inc7 = s.scalar(select(DailyIncome).where(DailyIncome.date == d7))
        assert inc7.total_satang == 600000 and inc7.note == "เก็บไว้"
        assert [x.amount_satang for x in s.scalars(select(SurgeryEntry).where(SurgeryEntry.date == d7))] == [30000]


def test_month_grid_errors_save_nothing(make_client):
    c = make_client(Role.editor)
    nat = pid("แนท")
    r = c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000", "total_2026-08-06": "abc"}))
    assert r.status_code == 400 and "abc" in r.text
    r = c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000", f"surg_{nat}_2026-08-06": "300"}))
    assert r.status_code == 400 and "กรุณากรอกยอดรวมรายวัน" in r.text
    assert 'value="1000"' in r.text  # typed values preserved
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome)) is None and s.scalar(select(SurgeryEntry)) is None


def test_month_grid_matches_day_form_totals(make_client):
    from app.services import ledger
    c = make_client(Role.editor)
    nat = pid("แนท")
    c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000", f"surg_{nat}_2026-08-05": "300",
                                                "us_2026-08-05": "100"}))
    with appdb.SessionLocal() as s:
        grid = ledger.month_report(s, 2026, 8)
        grid_vals = (grid.income, grid.surgery_total, grid.us_total, grid.treatment_total)
        for m in (DailyIncome, SurgeryEntry, UsEntry):
            for row in s.scalars(select(m)).all():
                s.delete(row)
        s.commit()
    c.post("/today/save", data=day_form(c, total="1000", surg_amount="300", us="100", note=""))
    with appdb.SessionLocal() as s:
        rep = ledger.month_report(s, 2026, 8)
        assert (rep.income, rep.surgery_total, rep.us_total, rep.treatment_total) == grid_vals


def test_month_grid_closed_month(admin_client, make_client):
    with appdb.SessionLocal() as s:
        s.add(MonthClose(year=2026, month=8))
        s.commit()
    ed = make_client(Role.editor)
    page = ed.get("/month?ym=2569-08").text
    assert "grid-in" not in page and "ปิดงวดแล้ว" in page
    assert ed.post("/month/save", data=month_form(ed, **{"total_2026-08-05": "1000"})).status_code == 403
    assert "grid-in" in admin_client.get("/month?ym=2569-08").text
    assert ed.post("/month/save", data=month_form(ed, ym="2569-09", **{"total_2026-09-05": "10"})).status_code == 303


def test_month_grid_unknown_or_non_doctor_id(make_client):
    c = make_client(Role.editor)
    with appdb.SessionLocal() as s:
        non_doc = s.scalar(select(Person.id).where(Person.is_doctor.is_(False)))
    for bad in (non_doc, 999999):
        data = month_form(c, doc=[str(pid("แนท")), str(bad)], **{"total_2026-08-05": "1000",
                                                                  f"surg_{bad}_2026-08-05": "100"})
        assert c.post("/month/save", data=data).status_code == 400
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome)) is None and s.scalar(select(SurgeryEntry)) is None


def test_month_grid_audit_delete_and_note_guard(make_client):
    c = make_client(Role.editor)
    c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000", "total_2026-08-06": "500"}))
    with appdb.SessionLocal() as s:
        assert len(s.scalars(select(AuditLog).where(AuditLog.entity == "daily", AuditLog.action == "create")).all()) == 2
    # unchanged re-save writes no audit rows
    c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000", "total_2026-08-06": "500"}))
    with appdb.SessionLocal() as s:
        assert len(s.scalars(select(AuditLog).where(AuditLog.entity == "daily")).all()) == 2
    # clear total of a day without note -> deleted
    r = c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "", "total_2026-08-06": "500"}))
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == dt.date(2026, 8, 5))) is None
        assert s.scalar(select(AuditLog).where(AuditLog.entity == "daily", AuditLog.action == "delete"))
        s.scalar(select(DailyIncome).where(DailyIncome.date == dt.date(2026, 8, 6))).note = "มีโน้ต"
        s.commit()
    r = c.post("/month/save", data=month_form(c, **{"total_2026-08-06": ""}))
    assert r.status_code == 400 and "หมายเหตุ" in r.text
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == dt.date(2026, 8, 6))).total_satang == 50000


def test_month_grid_stale_conflict(make_client):
    c = make_client(Role.editor)
    c.post("/month/save", data=month_form(c, **{"total_2026-08-05": "1000"}))
    # another editor changes the day after this page was rendered (orig = 1000.00)
    c.post("/today/save", data={"date": "2026-08-05", "total": "2000", "csrf_token": csrf(c)})
    stale = month_form(c, **{"total_2026-08-05": "1500", "orig_total_2026-08-05": "1000.00",
                             "orig_us_2026-08-05": ""})
    r = c.post("/month/save", data=stale)
    assert r.status_code == 400 and "มีคนแก้ไขวันนี้ไปแล้ว" in r.text
    assert 'name="orig_total_2026-08-05" value="1000.00"' in r.text
    with appdb.SessionLocal() as s:
        assert s.scalar(select(DailyIncome).where(DailyIncome.date == dt.date(2026, 8, 5))).total_satang == 200000


def test_nav_groups_and_system_dropdown(admin_client, make_client):
    html = admin_client.get("/month").text
    assert 'class="nav-menu"' in html and "ระบบ" in html
    for label in ("Users", "ปิดเดือน", "Audit", "Backup", "OneDrive", "Loyverse", "Setup"):
        assert f">{label}</a>" in html
    html = admin_client.get("/ops/backup").text
    assert 'summary class="active"' in html  # a page inside the dropdown highlights "ระบบ"
    v = make_client(Role.viewer).get("/month").text
    assert ">Setup</a>" in v
    for label in ("Users", "Audit", "Backup", "OneDrive", "Loyverse"):
        assert f">{label}</a>" not in v
