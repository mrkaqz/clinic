from sqlalchemy import select

from app import db as appdb
from app.models import (Account, AccountKind, AppSetting, ExpenseCategory, PartnerShare, Person, Salary,
                        SurgerySplit, UsSplit)
from tests.conftest import csrf


def _people():
    with appdb.SessionLocal() as s:
        return {p.display_name: p.id for p in s.scalars(select(Person))}


def _partners(year):
    with appdb.SessionLocal() as s:
        return {r.person_id: r.percent_bp for r in s.scalars(select(PartnerShare).where(PartnerShare.year_be == year))}


def test_seed_values(admin_client):
    ids = _people()
    with appdb.SessionLocal() as s:
        assert _partners(2569) == {ids["แนท"]: 7000, ids["บี"]: 1000, ids["โก้"]: 2000}
        sal = {r.person_id: r.monthly_amount_satang for r in s.scalars(select(Salary).where(Salary.year_be == 2569))}
        assert sal == {}  # salaries are not seeded
        surg = {(r.operator_person_id, r.recipient_person_id): r.percent_bp
                for r in s.scalars(select(SurgerySplit).where(SurgerySplit.year_be == 2569))}
        assert surg[(ids["บี"], None)] == 7000 and surg[(ids["บี"], ids["แนท"])] == 500
        assert sum(v for (op, _), v in surg.items() if op == ids["แนท"]) == 10000
        assert sum(r.percent_bp for r in s.scalars(select(UsSplit).where(UsSplit.year_be == 2569))) == 10000
        assert [a.name for a in s.scalars(select(Account).order_by(Account.id))] == ["เงินสด", "SCB"]
        assert s.scalar(select(ExpenseCategory).where(ExpenseCategory.name == "Lab (vetdiag)")) is not None


def test_year_page_renders(admin_client):
    r = admin_client.get("/setup/year?year=2569")
    assert r.status_code == 200 and "สัดส่วนหุ้นส่วน" in r.text 


def test_partner_split_validation(admin_client):
    c, ids = admin_client, _people()
    bad = {f"partner_{ids['แนท']}": "70", f"partner_{ids['บี']}": "10", f"partner_{ids['โก้']}": "10"}
    r = c.post("/setup/year/2569/partners", data={**bad, "csrf_token": csrf(c)})
    assert r.status_code == 400 and "ต้องเท่ากับ 100%" in r.text
    assert _partners(2569)[ids["โก้"]] == 2000  # unchanged
    good = {f"partner_{ids['แนท']}": "60", f"partner_{ids['บี']}": "20.5", f"partner_{ids['โก้']}": "19.5"}
    r = c.post("/setup/year/2569/partners", data={**good, "csrf_token": csrf(c)})
    assert r.status_code == 303
    assert _partners(2569) == {ids["แนท"]: 6000, ids["บี"]: 2050, ids["โก้"]: 1950}


def test_surgery_split_validation(admin_client):
    c, ids = admin_client, _people()
    data = {}
    for op in ("แนท", "บี"):
        for name in ("shop", *ids.values()):
            data[f"surg_{ids[op]}_{name}"] = "0"
        data[f"surg_{ids[op]}_shop"] = "70"
        data[f"surg_{ids[op]}_{ids[op]}"] = "20"
    # แนท: 70+20 = 90 -> invalid
    r = c.post("/setup/year/2569/surgery", data={**data, "csrf_token": csrf(c)})
    assert r.status_code == 400 and "ต้องเท่ากับ 100%" in r.text
    data[f"surg_{ids['แนท']}_{ids['โก้']}"] = "10"
    data[f"surg_{ids['บี']}_{ids['โก้']}"] = "10"
    r = c.post("/setup/year/2569/surgery", data={**data, "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        rows = {(x.operator_person_id, x.recipient_person_id): x.percent_bp
                for x in s.scalars(select(SurgerySplit).where(SurgerySplit.year_be == 2569))}
    assert rows[(ids["บี"], ids["โก้"])] == 1000 and (ids["บี"], ids["แนท"]) not in rows


def test_us_split_validation(admin_client):
    c, ids = admin_client, _people()
    data = {"us_shop": "10", f"us_{ids['แนท']}": "25", f"us_{ids['บี']}": "60", f"us_{ids['โก้']}": "15"}
    r = c.post("/setup/year/2569/us", data={**data, "csrf_token": csrf(c)})
    assert r.status_code == 400
    data["us_shop"] = "0"
    assert c.post("/setup/year/2569/us", data={**data, "csrf_token": csrf(c)}).status_code == 303
    r = c.post("/setup/year/2569/us", data={**data, "us_shop": "abc", "csrf_token": csrf(c)})
    assert r.status_code == 400


def test_salaries(admin_client):
    c, ids = admin_client, _people()
    data = {f"salary_{ids['แนท']}": "40,000.50", f"salary_{ids['บี']}": "", f"salary_{ids['โก้']}": "20000"}
    assert c.post("/setup/year/2570/salaries", data={**data, "csrf_token": csrf(c)}).status_code == 303
    with appdb.SessionLocal() as s:
        sal = {r.person_id: r.monthly_amount_satang for r in s.scalars(select(Salary).where(Salary.year_be == 2570))}
    assert sal == {ids["แนท"]: 4000050, ids["โก้"]: 2000000}
    r = c.post("/setup/year/2570/salaries", data={**data, f"salary_{ids['โก้']}": "-5", "csrf_token": csrf(c)})
    assert r.status_code == 400


def test_new_year_copies_previous(admin_client):
    c, ids = admin_client, _people()
    with appdb.SessionLocal() as s:
        s.add(Salary(year_be=2570, person_id=ids["แนท"], monthly_amount_satang=1_234_500))
        s.commit()
    r = c.post("/setup/year/new", data={"year_be": "2571", "csrf_token": csrf(c)})
    assert r.status_code == 303 and r.headers["location"] == "/setup/year?year=2571"
    assert _partners(2571) == _partners(2570)
    with appdb.SessionLocal() as s:
        assert s.scalar(select(Salary).where(Salary.year_be == 2571, Salary.person_id == ids["แนท"])).monthly_amount_satang == 1_234_500
        n = lambda m, y: len(s.scalars(select(m).where(m.year_be == y)).all())
        assert n(SurgerySplit, 2571) == n(SurgerySplit, 2570) > 0
        assert n(UsSplit, 2571) == n(UsSplit, 2570) > 0
    # existing year is refused, absurd year too
    c.post("/setup/year/new", data={"year_be": "2571", "csrf_token": csrf(c)})
    r = c.post("/setup/year/new", data={"year_be": "1999", "csrf_token": csrf(c)})
    assert r.status_code == 303
    assert c.get("/setup/year?year=1999").status_code == 200


def test_people_and_accounts_and_categories(admin_client):
    c = admin_client
    c.post("/setup/people", data={"name": "ฟ้า", "is_staff": "on", "csrf_token": csrf(c)})
    with appdb.SessionLocal() as s:
        p = s.scalar(select(Person).where(Person.name == "ฟ้า"))
        assert p.display_name == "ฟ้า" and p.is_staff and not p.is_partner
        pid = p.id
    c.post(f"/setup/people/{pid}", data={"name": "ฟ้า", "display_name": "ฟ้า2", "csrf_token": csrf(c)})
    with appdb.SessionLocal() as s:
        p = s.get(Person, pid)
        assert p.display_name == "ฟ้า2" and p.active is False

    r = c.post("/setup/accounts", data={"name": "KBank", "kind": "bank", "opening_balance": "1,000.25",
                                        "opening_date": "2026-01-01", "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        a = s.scalar(select(Account).where(Account.name == "KBank"))
        assert a.opening_balance_satang == 100025 and a.kind == AccountKind.bank and a.opening_date.year == 2026

    c.post("/setup/categories", data={"name": "ภาษี", "csrf_token": csrf(c)})
    c.post("/setup/categories", data={"name": "ภาษี", "csrf_token": csrf(c)})  # duplicate ignored
    with appdb.SessionLocal() as s:
        assert len(s.scalars(select(ExpenseCategory).where(ExpenseCategory.name == "ภาษี")).all()) == 1


def test_secret_settings_never_echoed(admin_client):
    c = admin_client
    c.post("/setup/settings", data={"loyverse_token": "SUPER-SECRET-TOKEN-123", "onedrive_client_id": "abc",
                                    "csrf_token": csrf(c)})
    page = c.get("/setup/settings").text
    assert "SUPER-SECRET-TOKEN-123" not in page and "ตั้งค่าแล้ว" in page and 'value="abc"' in page
    with appdb.SessionLocal() as s:
        stored = s.scalar(select(AppSetting).where(AppSetting.key == "loyverse_token")).value
        assert stored.startswith("enc:") and "SUPER-SECRET" not in stored
    # blank = unchanged
    c.post("/setup/settings", data={"loyverse_token": "", "csrf_token": csrf(c)})
    assert "ตั้งค่าแล้ว" in c.get("/setup/settings").text
    c.post("/setup/settings", data={"clear_loyverse_token": "on", "csrf_token": csrf(c)})
    assert "ยังไม่ได้ตั้งค่า" in c.get("/setup/settings").text


# ------------------------------------------------------------------ inactive people keep their rows


def _deactivate(c, pid):
    c.post(f"/setup/people/{pid}", data={"name": "x", "display_name": "x", "is_partner": "on",
                                          "csrf_token": csrf(c)})  # no 'active' flag -> inactive


def test_salary_save_keeps_inactive_person_row(admin_client):
    c, ids = admin_client, _people()
    with appdb.SessionLocal() as s:
        s.add(Salary(year_be=2569, person_id=ids["โก้"], monthly_amount_satang=3_000_000))
        s.add(Salary(year_be=2569, person_id=ids["บี"], monthly_amount_satang=1_000_000))
        s.commit()
    _deactivate(c, ids["โก้"])
    page = c.get("/setup/year?year=2569").text
    assert "(ไม่ใช้งาน)" in page and "30000.00" in page.replace(",", "") or "30,000" in page
    data = {f"salary_{ids['แนท']}": "50000", f"salary_{ids['บี']}": "12000", "csrf_token": csrf(c)}
    assert c.post("/setup/year/2569/salaries", data=data).status_code == 303
    with appdb.SessionLocal() as s:
        sal = {r.person_id: r.monthly_amount_satang for r in s.scalars(select(Salary).where(Salary.year_be == 2569))}
    assert sal == {ids["โก้"]: 3_000_000, ids["แนท"]: 5_000_000, ids["บี"]: 1_200_000}


def test_partner_split_includes_inactive_rows(admin_client):
    c, ids = admin_client, _people()
    _deactivate(c, ids["โก้"])  # โก้ keeps 20% in the DB
    # remaining active partners must sum to 80
    bad = {f"partner_{ids['แนท']}": "70", f"partner_{ids['บี']}": "30", "csrf_token": csrf(c)}
    r = c.post("/setup/year/2569/partners", data=bad)
    assert r.status_code == 400 and "ต้องเท่ากับ 100%" in r.text
    good = {f"partner_{ids['แนท']}": "60", f"partner_{ids['บี']}": "20", "csrf_token": csrf(c)}
    assert c.post("/setup/year/2569/partners", data=good).status_code == 303
    assert _partners(2569) == {ids["แนท"]: 6000, ids["บี"]: 2000, ids["โก้"]: 2000}


def test_us_and_surgery_keep_inactive_rows(admin_client):
    c, ids = admin_client, _people()
    with appdb.SessionLocal() as s:  # give แนท's surgery a recipient who is about to become inactive
        shop = s.scalar(select(SurgerySplit).where(SurgerySplit.year_be == 2569,
                                                    SurgerySplit.operator_person_id == ids["แนท"],
                                                    SurgerySplit.recipient_person_id.is_(None)))
        shop.percent_bp -= 500
        s.add(SurgerySplit(year_be=2569, operator_person_id=ids["แนท"], recipient_person_id=ids["บี"], percent_bp=500))
        s.commit()
    with appdb.SessionLocal() as s:
        us = {r.person_id: r.percent_bp for r in s.scalars(select(UsSplit).where(UsSplit.year_be == 2569))}
        surg = {(r.operator_person_id, r.recipient_person_id): r.percent_bp
                for r in s.scalars(select(SurgerySplit).where(SurgerySplit.year_be == 2569))}
    assert us.get(ids["บี"]) and surg.get((ids["แนท"], ids["บี"])) and surg.get((ids["บี"], None))
    _deactivate(c, ids["บี"])
    # US: post only the active people's current values -> total must still be 100 with บี's row counted
    data = {"us_shop": bp_pct(us.get(None, 0)), f"us_{ids['แนท']}": bp_pct(us.get(ids["แนท"], 0)),
            f"us_{ids['โก้']}": bp_pct(us.get(ids["โก้"], 0)), "csrf_token": csrf(c)}
    assert c.post("/setup/year/2569/us", data=data).status_code == 303
    bad = {**data, "us_shop": "99", "csrf_token": csrf(c)}
    assert c.post("/setup/year/2569/us", data=bad).status_code == 400
    # Surgery: แนท's recipients include inactive บี; resubmit active values unchanged
    form = {"csrf_token": csrf(c)}
    for op in ("แนท", "โก้"):
        form[f"surg_{ids[op]}_shop"] = bp_pct(surg.get((ids[op], None), 0))
        for rec in ("แนท", "โก้"):
            form[f"surg_{ids[op]}_{ids[rec]}"] = bp_pct(surg.get((ids[op], ids[rec]), 0))
    r = c.post("/setup/year/2569/surgery", data=form)
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        us2 = {r.person_id: r.percent_bp for r in s.scalars(select(UsSplit).where(UsSplit.year_be == 2569))}
        surg2 = {(r.operator_person_id, r.recipient_person_id): r.percent_bp
                 for r in s.scalars(select(SurgerySplit).where(SurgerySplit.year_be == 2569))}
    assert us2 == us
    assert surg2 == {k: v for k, v in surg.items() if v}  # inactive operator บี and recipient rows survived


def bp_pct(bp):
    return str(bp / 100)


# ------------------------------------------------------------------ closed months


def test_year_edit_requires_confirm_when_month_closed(admin_client):
    from app.models import MonthClose
    c, ids = admin_client, _people()
    with appdb.SessionLocal() as s:
        s.add(MonthClose(year=2026, month=8))  # 2569 BE
        s.commit()
    data = {f"salary_{ids['แนท']}": "40000"}
    r = c.post("/setup/year/2569/salaries", data={**data, "csrf_token": csrf(c)})
    assert r.status_code == 409 and "ปิดงวด" in r.text and "8" in r.text
    with appdb.SessionLocal() as s:
        assert s.scalars(select(Salary).where(Salary.year_be == 2569)).first() is None
    r = c.post("/setup/year/2569/salaries", data={**data, "confirm_closed": "1", "csrf_token": csrf(c)})
    assert r.status_code == 303
    from app.models import AuditLog
    with appdb.SessionLocal() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.action == "edit_closed_year")) is not None
    # other open years are unaffected
    assert c.post("/setup/year/2570/salaries", data={**data, "csrf_token": csrf(c)}).status_code == 303


def test_migration_0002_schema(admin_client):
    from sqlalchemy import inspect
    with appdb.SessionLocal() as s:
        insp = inspect(s.get_bind())
        tables = insp.get_table_names()
        assert "account_txn" in tables and "expense" not in tables
        assert "snapshot_json" in {c["name"] for c in insp.get_columns("month_close")}
        uqs = {tuple(u["column_names"]) for u in insp.get_unique_constraints("dividend_advance")}
        assert ("bank_txn_id",) in uqs
