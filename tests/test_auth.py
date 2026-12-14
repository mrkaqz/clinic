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
    assert "กระทบยอด" in c.get("/today").text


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


# ------------------------------------------------------------------ client IP / limiter


def _fake_request(peer, headers=None, networks=None):
    from types import SimpleNamespace
    from app.config import DEFAULT_TRUSTED_PROXY_IPS, parse_networks
    nets = parse_networks(networks if networks is not None else DEFAULT_TRUSTED_PROXY_IPS)
    return SimpleNamespace(
        client=SimpleNamespace(host=peer), headers={k.lower(): v for k, v in (headers or {}).items()},
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(trusted_proxies=nets))),
    )


def test_client_ip_ignores_spoofed_header_from_untrusted_peer():
    from app.auth import client_ip
    req = _fake_request("203.0.113.9", {"CF-Connecting-IP": "1.2.3.4", "X-Forwarded-For": "5.6.7.8"})
    assert client_ip(req) == "203.0.113.9"


def test_client_ip_honors_header_from_trusted_peer():
    from app.auth import client_ip
    assert client_ip(_fake_request("192.168.1.10", {"CF-Connecting-IP": "1.2.3.4"})) == "1.2.3.4"
    assert client_ip(_fake_request("10.0.0.5", {"X-Forwarded-For": "9.9.9.9, 10.0.0.7"})) == "9.9.9.9"
    # garbage header falls back to the peer
    assert client_ip(_fake_request("172.16.0.3", {"CF-Connecting-IP": "not-an-ip"})) == "172.16.0.3"
    # custom list: LAN peer not trusted any more
    assert client_ip(_fake_request("192.168.1.10", {"CF-Connecting-IP": "1.2.3.4"}, networks="10.1.1.1")) == "192.168.1.10"


def test_login_limiter_uses_peer_not_spoofed_header(app, admin_client):
    from fastapi.testclient import TestClient
    from app import auth
    from tests.conftest import hidden_token
    c = TestClient(app, follow_redirects=False)  # peer 'testclient' is not an IP -> untrusted
    for i in range(auth.ip_limiter.max):
        page = c.get("/login")
        c.post("/login", data={"username": "nobody", "password": "x", "csrf_token": hidden_token(page.text)},
               headers={"CF-Connecting-IP": f"198.51.100.{i}"})
    page = c.get("/login")
    r = c.post("/login", data={"username": "nobody", "password": "x", "csrf_token": hidden_token(page.text)},
               headers={"CF-Connecting-IP": "198.51.100.250"})
    assert r.status_code == 429


def test_limiter_evicts_empty_and_caps_keys(monkeypatch):
    from app import auth
    lim = auth.FailureLimiter(max_failures=2, window_s=10, max_keys=3)
    for k in "abcd":
        lim.record(k)
    assert len(lim._hits) == 3 and "a" not in lim._hits  # oldest dropped
    lim.record("d")
    assert lim.blocked("d") and not lim.blocked("zzz") and "zzz" not in lim._hits
    t = [auth.time.monotonic() + 100]
    monkeypatch.setattr(auth.time, "monotonic", lambda: t[0])
    assert not lim.blocked("d")
    assert lim._hits == {} or "d" not in lim._hits  # expired deque evicted


def test_login_is_audited_and_hsts(client):
    from sqlalchemy import select
    from app import db as appdb
    from app.models import AuditLog
    from tests.conftest import ADMIN, create_first_admin, login
    create_first_admin(client)
    client.cookies.clear()
    assert login(client, *ADMIN).status_code == 303
    with appdb.SessionLocal() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.action == "login")) is not None


def test_hsts_header_when_cookie_secure(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as appdb
    from app.main import create_app
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-test-secret-key")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    c = TestClient(create_app())
    assert c.get("/healthz").headers["strict-transport-security"] == "max-age=31536000"
    appdb.dispose()
    monkeypatch.setenv("COOKIE_SECURE", "false")
    c = TestClient(create_app())
    assert "strict-transport-security" not in c.get("/healthz").headers
    appdb.dispose()


# ------------------------------------------------------------------ first-admin setup token


def _prod_app(tmp_path, monkeypatch, token=None):
    from app.main import create_app
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "prod"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-test-secret-key")
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    if token is None:
        monkeypatch.delenv("SETUP_TOKEN", raising=False)
    else:
        monkeypatch.setenv("SETUP_TOKEN", token)
    return create_app()


def _first_admin_post(c, token=None):
    from tests.conftest import hidden_token
    page = c.get("/setup-first-admin")
    data = {"username": "boss", "password": "long-enough-1", "password2": "long-enough-1",
            "csrf_token": hidden_token(page.text)}
    if token is not None:
        data["setup_token"] = token
    return page, c.post("/setup-first-admin", data=data)


def test_first_admin_prod_requires_setup_token(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as appdb
    c = TestClient(_prod_app(tmp_path, monkeypatch, token="s3cret-token"), follow_redirects=False)
    page, r = _first_admin_post(c)  # missing
    assert 'name="setup_token"' in page.text and r.status_code == 400
    _, r = _first_admin_post(c, "wrong")
    assert r.status_code == 400
    _, r = _first_admin_post(c, "s3cret-token")
    assert r.status_code == 303
    appdb.dispose()


def test_first_admin_prod_without_configured_token_refuses(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db as appdb
    c = TestClient(_prod_app(tmp_path, monkeypatch, token=None), follow_redirects=False)
    page, r = _first_admin_post(c, "anything")
    assert "SETUP_TOKEN" in page.text and r.status_code == 400 and "SETUP_TOKEN" in r.text
    _, r = _first_admin_post(c, "")
    assert r.status_code == 400
    appdb.dispose()


def test_cookie_secure_auto_follows_scheme(tmp_path, monkeypatch):
    """COOKIE_SECURE=auto: plain cookie over http on the LAN, Secure + HSTS behind an https proxy."""
    from fastapi.testclient import TestClient
    from app import db as appdb
    from app.main import create_app
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-test-secret-key")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("COOKIE_SECURE", "auto")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8")
    c = TestClient(create_app())
    r = c.get("/login")
    assert r.status_code == 200
    set_cookie = r.headers.get("set-cookie", "")
    assert set_cookie and "secure" not in set_cookie.lower()
    assert "strict-transport-security" not in r.headers
    # https://… direct
    cs = TestClient(c.app, base_url="https://testserver")
    r = cs.get("/login")
    assert "secure" in r.headers.get("set-cookie", "").lower()
    assert r.headers["strict-transport-security"] == "max-age=31536000"
    # untrusted peer claiming https via header is ignored (TestClient peer is "testclient", not an IP)
    r = c.get("/login", headers={"X-Forwarded-Proto": "https"})
    assert "secure" not in r.headers.get("set-cookie", "").lower()
    appdb.dispose()
