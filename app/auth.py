"""Authentication, server-side sessions, CSRF, login throttling and role guards."""
from __future__ import annotations

import ipaddress
import json
import secrets
import time
from collections import deque
from datetime import timedelta
from hmac import compare_digest

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Role, User, UserSession
from app.timeutil import utcnow

COOKIE_NAME = "sm_session"
PRE_CSRF_COOKIE = "sm_pre"
SESSION_TTL = timedelta(hours=12)
COOKIE_MAX_AGE = 30 * 24 * 3600  # browser-side lifetime; the DB expiry (sliding 12h) governs
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
MIN_PASSWORD_LEN = 8
UNSAFE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


# ------------------------------------------------------------------ passwords


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def burn_verify(password: str) -> None:
    """Equalise timing when the username does not exist."""
    verify_password(_DUMMY_HASH, password)


def password_problem(password: str) -> str | None:
    if len(password) < MIN_PASSWORD_LEN:
        return f"รหัสผ่านต้องยาวอย่างน้อย {MIN_PASSWORD_LEN} ตัวอักษร"
    return None


# ------------------------------------------------------------------ IP + limiter


def _as_ip(value: str | None):
    try:
        return ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None


def _in_networks(ip, networks) -> bool:
    return ip is not None and any(ip in n for n in networks)


def client_ip(request: Request) -> str:
    """Peer IP, unless the peer is a trusted proxy; then CF-Connecting-IP / X-Forwarded-For."""
    peer = request.client.host if request.client else "unknown"
    settings = getattr(request.app.state, "settings", None)
    networks = getattr(settings, "trusted_proxies", ()) if settings else ()
    if not _in_networks(_as_ip(peer), networks):
        return peer
    cf = _as_ip(request.headers.get("cf-connecting-ip"))
    if cf is not None:
        return str(cf)
    xff = request.headers.get("x-forwarded-for", "")
    # walk from the right: first hop that is not itself a trusted proxy is the client
    for part in reversed([p.strip() for p in xff.split(",") if p.strip()]):
        ip = _as_ip(part)
        if ip is None:
            break
        if not _in_networks(ip, networks):
            return str(ip)
    return peer


def request_is_https(request: Request) -> bool:
    """True if the browser used https: direct TLS, or a trusted proxy (Cloudflare Tunnel) says so."""
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else "unknown"
    settings = getattr(request.app.state, "settings", None)
    networks = getattr(settings, "trusted_proxies", ()) if settings else ()
    if not _in_networks(_as_ip(peer), networks):
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or '"scheme":"https"' in request.headers.get("cf-visitor", "").replace(" ", "")


def cookie_secure(request: Request) -> bool:
    """Secure flag for cookies: forced by COOKIE_SECURE=true/false, else follow the request scheme."""
    forced = getattr(request.app.state.settings, "cookie_secure", None)
    return request_is_https(request) if forced is None else bool(forced)


class FailureLimiter:
    """In-memory sliding-window limiter on failed logins per IP."""

    MAX_KEYS = 10_000

    def __init__(self, max_failures: int = 20, window_s: int = 900, max_keys: int | None = None) -> None:
        self.max = max_failures
        self.window = window_s
        self.max_keys = max_keys or self.MAX_KEYS
        self._hits: dict[str, deque[float]] = {}

    def _prune(self, key: str) -> deque[float] | None:
        q = self._hits.get(key)
        if q is None:
            return None
        cutoff = time.monotonic() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        if not q:
            del self._hits[key]
            return None
        return q

    def blocked(self, key: str) -> bool:
        q = self._prune(key)
        return q is not None and len(q) >= self.max

    def record(self, key: str) -> None:
        q = self._prune(key)
        if q is None:
            while len(self._hits) >= self.max_keys:
                del self._hits[next(iter(self._hits))]  # dict preserves insertion order: drop oldest
            q = self._hits[key] = deque()
        q.append(time.monotonic())

    def reset(self) -> None:
        self._hits.clear()


ip_limiter = FailureLimiter()


# ------------------------------------------------------------------ cookies / sessions


def _serializer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(request.app.state.settings.secret_key, salt="saimoon-session")


def create_session(db: Session, request: Request, response: Response, user: User) -> UserSession:
    now = utcnow()
    sess = UserSession(
        id=secrets.token_urlsafe(32),
        user_id=user.id,
        csrf_token=secrets.token_urlsafe(32),
        created_at=now,
        last_seen=now,
        expires_at=now + SESSION_TTL,
        ip=client_ip(request),
    )
    db.add(sess)
    db.commit()
    response.set_cookie(
        COOKIE_NAME,
        _serializer(request).dumps(sess.id),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request),
        path="/",
    )
    return sess


def clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request),
    )


def set_flash(db: Session, sess: UserSession | None, message: str, kind: str = "ok") -> None:
    if sess is None:
        return
    sess.flash_json = json.dumps({"kind": kind, "message": message}, ensure_ascii=False)
    db.commit()


def _load_session(request: Request, db: Session) -> tuple[UserSession, User] | None:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        sid = _serializer(request).loads(raw, max_age=COOKIE_MAX_AGE)
    except BadSignature:
        return None
    sess = db.get(UserSession, sid)
    if sess is None:
        return None
    now = utcnow()
    if sess.expires_at <= now:
        db.delete(sess)
        db.commit()
        return None
    user = db.get(User, sess.user_id)
    if user is None or not user.is_active:
        return None
    if (now - sess.last_seen).total_seconds() > 60:  # sliding expiry, write at most once a minute
        sess.last_seen = now
        sess.expires_at = now + SESSION_TTL
        db.commit()
    return sess, user


def optional_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    loaded = _load_session(request, db)
    if loaded is None:
        return None
    request.state.session, request.state.user = loaded
    return loaded[1]


class LoginRequired(Exception):
    def __init__(self, next_path: str = "/") -> None:
        self.next_path = next_path


async def _check_csrf(request: Request, expected: str) -> None:
    token = request.headers.get("x-csrf-token")
    if not token:
        ctype = request.headers.get("content-type", "")
        if ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get("csrf_token")
            token = value if isinstance(value, str) else None
    if not token or not compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="CSRF token ไม่ถูกต้อง กรุณารีเฟรชหน้าแล้วลองใหม่")


async def require_user(request: Request, user: User | None = Depends(optional_user)) -> User:
    if user is None:
        path = request.url.path if request.method == "GET" else "/"
        raise LoginRequired(path)
    if request.method in UNSAFE_METHODS:
        await _check_csrf(request, request.state.session.csrf_token)
    return user


def require_role(role: str):
    """role='admin' -> admins only; role='editor' -> admin or editor (viewer is read-only)."""
    allowed = {Role.admin} if role == "admin" else {Role.admin, Role.editor}

    async def dep(user: User = Depends(require_user)) -> User:
        if user.role not in allowed:
            raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์ทำรายการนี้")
        return user

    return dep


require_admin = require_role("admin")
require_editor = require_role("editor")


# ------------------------------------------------------------------ pre-auth CSRF (login / first admin)


def pre_csrf_token(request: Request) -> tuple[str, bool]:
    existing = request.cookies.get(PRE_CSRF_COOKIE)
    if existing and len(existing) >= 20:
        return existing, False
    return secrets.token_urlsafe(24), True


def set_pre_csrf_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        PRE_CSRF_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request),
        path="/",
    )


def verify_pre_csrf(request: Request, form_token: str) -> None:
    cookie = request.cookies.get(PRE_CSRF_COOKIE, "")
    if not cookie or not form_token or not compare_digest(cookie.encode(), form_token.encode()):
        raise HTTPException(status_code=403, detail="CSRF token ไม่ถูกต้อง กรุณารีเฟรชหน้าแล้วลองใหม่")


# ------------------------------------------------------------------ misc


def safe_next(path: str | None) -> str:
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return "/"


def delete_user_sessions(db: Session, user_id: int, except_id: str | None = None) -> None:
    stmt = delete(UserSession).where(UserSession.user_id == user_id)
    if except_id:
        stmt = stmt.where(UserSession.id != except_id)
    db.execute(stmt)


def has_users(db: Session) -> bool:
    return db.scalar(select(User.id).limit(1)) is not None
