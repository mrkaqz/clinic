from sqlalchemy import select

from app import db as appdb
from app.models import AuditLog, Person, Role, User, YearConfig
from tests.conftest import ADMIN, add_user, create_first_admin, csrf, hidden_token, login


def test_healthz(client):
    assert client.get("/healthz").text == "ok"


def test_first_admin_flow(client):
    r = client.get("/login")
    assert r.status_code == 303 and r.headers["location"] == "/setup-first-admin"
    r = create_first_admin(client)
    assert r.status_code == 303
    assert client.get("/setup-first-admin").status_code == 404
    assert client.post("/setup-first-admin", data={"username": "x"}).status_code == 404
    assert client.get("/setup/people").status_code == 200  # auto-logged in
    with appdb.SessionLocal() as s:
        assert [p.display_name for p in s.scalars(select(Person).order_by(Person.id))] == ["แนท", "บี", "โก้"]
        assert [y for y in s.scalars(select(YearConfig.year_be).order_by(YearConfig.year_be))] == [2569, 2570]
        assert s.scalar(select(AuditLog.id).where(AuditLog.entity == "user")) is not None


def test_first_admin_requires_csrf_and_matching_passwords(client):
    page = client.get("/setup-first-admin")
    r = client.post("/setup-first-admin", data={"username": "a", "password": "longenough1", "password2": "longenough1", "csrf_token": "bad"})
    assert r.status_code == 403
    r = client.post("/setup-first-admin", data={"username": "a", "password": "longenough1", "password2": "different11",
                                                "csrf_token": hidden_token(page.text)})
    assert r.status_code == 400


def test_login_logout(admin_client):
    c = admin_client
    token = csrf(c)
    r = c.post("/logout", data={"csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = c.get("/today")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert login(c, *ADMIN).status_code == 303
    assert c.get("/today").status_code == 200
    assert "กำลังพัฒนา" in c.get("/today").text


def test_wrong_password(admin_client):
    c = admin_client
    c.post("/logout", data={"csrf_token": csrf(c)})
    r = login(c, ADMIN[0], "nope-nope-nope")
    assert r.status_code == 400
    assert c.get("/today").status_code == 303


def test_lockout_after_five_failures(admin_client):
    c = admin_client
    c.post("/logout", data={"csrf_token": csrf(c)})
    for _ in range(5):
        assert login(c, ADMIN[0], "wrong-wrong").status_code == 400
    # correct password is now refused while locked
    assert login(c, *ADMIN).status_code == 400
    with appdb.SessionLocal() as s:
        u = s.scalar(select(User).where(User.username == ADMIN[0]))
        assert u.locked_until is not None
    assert c.get("/today").status_code == 303


def test_csrf_rejection(admin_client):
    c = admin_client
    r = c.post("/setup/people", data={"name": "ทดสอบ"})
    assert r.status_code == 403
    r = c.post("/setup/people", data={"name": "ทดสอบ", "csrf_token": "wrong"})
    assert r.status_code == 403
    # header token accepted (HTMX style)
    r = c.post("/setup/people", data={"name": "ทดสอบ"}, headers={"X-CSRF-Token": csrf(c)})
    assert r.status_code == 303
    r = c.post("/logout", data={})
    assert r.status_code == 403


def test_login_csrf(client, app):
    add_user("u1", Role.viewer)
    client.get("/login")
    r = client.post("/login", data={"username": "u1", "password": "user-pass-123", "csrf_token": "nope"})
    assert r.status_code == 403


def test_cookie_flags(admin_client):
    c = admin_client
    c.post("/logout", data={"csrf_token": csrf(c)})
    page = c.get("/login")
    r = c.post("/login", data={"username": ADMIN[0], "password": ADMIN[1], "csrf_token": hidden_token(page.text)})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_change_password(admin_client, app):
    c = admin_client
    r = c.post("/account/password", data={"current_password": "bad", "new_password": "new-pass-12345",
                                          "new_password2": "new-pass-12345", "csrf_token": csrf(c)})
    assert r.status_code == 400
    r = c.post("/account/password", data={"current_password": ADMIN[1], "new_password": "new-pass-12345",
                                          "new_password2": "new-pass-12345", "csrf_token": csrf(c)})
    assert r.status_code == 303
    c.post("/logout", data={"csrf_token": csrf(c)})
    assert login(c, ADMIN[0], ADMIN[1]).status_code == 400
    assert login(c, ADMIN[0], "new-pass-12345").status_code == 303


def test_viewer_cannot_post_setup(make_client):
    v = make_client(Role.viewer)
    assert v.get("/setup/people").status_code == 200
    assert v.get("/setup/year").status_code == 200
    r = v.post("/setup/people", data={"name": "x", "csrf_token": csrf(v)})
    assert r.status_code == 403
    assert v.get("/setup/settings").status_code == 403


def test_editor_cannot_access_users_or_edit_setup(make_client):
    e = make_client(Role.editor)
    assert e.get("/users").status_code == 403
    assert e.post("/users", data={"username": "z", "password": "zzzzzzzzzz", "csrf_token": csrf(e)}).status_code == 403
    assert e.get("/setup/accounts").status_code == 200
    assert e.post("/setup/accounts", data={"name": "x", "kind": "bank", "csrf_token": csrf(e)}).status_code == 403


def test_users_admin_crud(admin_client):
    c = admin_client
    r = c.post("/users", data={"username": "bob", "password": "bobbob-1234", "role": "editor", "csrf_token": csrf(c)})
    assert r.status_code == 303
    with appdb.SessionLocal() as s:
        bob = s.scalar(select(User).where(User.username == "bob"))
        assert bob.role == Role.editor
        bob_id = bob.id
        admin_id = s.scalar(select(User.id).where(User.username == ADMIN[0]))
    c.post(f"/users/{bob_id}/update", data={"role": "viewer", "csrf_token": csrf(c)})  # is_active unchecked
    with appdb.SessionLocal() as s:
        bob = s.get(User, bob_id)
        assert bob.role == Role.viewer and bob.is_active is False
    # an admin cannot demote/deactivate themselves
    c.post(f"/users/{admin_id}/update", data={"role": "viewer", "is_active": "on", "csrf_token": csrf(c)})
    with appdb.SessionLocal() as s:
        assert s.get(User, admin_id).role == Role.admin
    # inactive users cannot log in; reset password works
    c2 = type(c)(c.app, follow_redirects=False)
    assert login(c2, "bob", "bobbob-1234").status_code == 400
    c.post(f"/users/{bob_id}/update", data={"role": "editor", "is_active": "on", "csrf_token": csrf(c)})
    c.post(f"/users/{bob_id}/reset-password", data={"password": "brand-new-pass", "csrf_token": csrf(c)})
    assert login(c2, "bob", "brand-new-pass").status_code == 303
