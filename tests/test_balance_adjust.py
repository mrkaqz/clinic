import pytest
from datetime import date
from sqlalchemy import select
from app import db as appdb
from app.models import Account, AccountKind, BalanceAdjustment
from app.routers import daily
from tests.conftest import csrf

@pytest.fixture
def ctx(admin_client):
    with appdb.SessionLocal() as s:
        acc = s.scalar(select(Account).where(Account.kind == AccountKind.cash)).id
    return admin_client, acc

def test_balance_adjust_on_open_month_lifecycle(ctx):
    c, acc = ctx
    d = date(2026, 8, 1)

    token = csrf(c)
    # Add adjustment to cash
    r = c.post("/balance-adjust", data={
        "account": acc, "date": d.isoformat(), "amount": "100.00", "note": "found under desk",
        "csrf_token": token
    })
    assert r.status_code == 303

    with appdb.SessionLocal() as s:
        adj = s.scalar(select(BalanceAdjustment).where(BalanceAdjustment.account_id == acc))
        assert adj is not None
        assert adj.amount_satang == 10000
        assert adj.note == "found under desk"

    # Delete adjustment
    r = c.post(f"/balance-adjust/{adj.id}/delete", data={"csrf_token": token})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(BalanceAdjustment).where(BalanceAdjustment.id == adj.id)) is None
