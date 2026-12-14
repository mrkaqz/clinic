import re

import pytest
from fastapi.testclient import TestClient

from app import db as appdb
from app.auth import hash_password
from app.main import create_app
from app.models import Role, User

ADMIN = ("admin", "admin-pass-123")


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-test-secret-key")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    from app.services import onedrive
    onedrive.reset_caches()
    application = create_app()
    yield application
    appdb.dispose()
    onedrive.reset_caches()


@pytest.fixture
def client(app):
    return TestClient(app, follow_redirects=False)


def hidden_token(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "csrf_token not found in page"
    return m.group(1)


def create_first_admin(client, username=ADMIN[0], password=ADMIN[1]):
    page = client.get("/setup-first-admin")
    assert page.status_code == 200
    return client.post(
        "/setup-first-admin",
        data={"username": username, "password": password, "password2": password,
              "csrf_token": hidden_token(page.text)},
    )


def login(client, username, password):
    page = client.get("/login")
    return client.post(
        "/login", data={"username": username, "password": password, "csrf_token": hidden_token(page.text)}
    )


def csrf(client) -> str:
    """Session CSRF token of a logged-in client."""
    return hidden_token(client.get("/account/password").text)


def add_user(username: str, role: Role, password: str = "user-pass-123") -> None:
    with appdb.SessionLocal() as s:
        s.add(User(username=username, password_hash=hash_password(password), role=role))
        s.commit()


@pytest.fixture
def admin_client(client):
    assert create_first_admin(client).status_code == 303
    return client


@pytest.fixture
def make_client(app, admin_client):
    """Factory: logged-in client for a freshly created user of the given role."""
    def _make(role: Role):
        name = f"user_{role.value}"
        add_user(name, role)
        c = TestClient(app, follow_redirects=False)
        assert login(c, name, "user-pass-123").status_code == 303
        return c
    return _make
