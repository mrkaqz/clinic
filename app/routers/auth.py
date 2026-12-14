"""Login, logout, first-admin setup and own-password change."""
from __future__ import annotations

from datetime import timedelta
from hmac import compare_digest

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.models import Role, User
from app.seed import seed_defaults
from app.timeutil import utcnow
from app.web import render

router = APIRouter()

GENERIC_FAIL = "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง หรือบัญชีถูกล็อกชั่วคราว"


def _login_page(request: Request, name: str, ctx: dict | None = None, status: int = 200):
    token, is_new = auth.pre_csrf_token(request)
    request.state.pre_csrf = token
    resp = render(request, name, ctx, status)
    if is_new:
        auth.set_pre_csrf_cookie(request, resp, token)
    return resp


@router.get("/")
def index(request: Request, user: User | None = Depends(auth.optional_user)):
    return RedirectResponse("/month" if user else "/login", status_code=303)


@router.get("/login")
def login_form(request: Request, next: str = "/", db: Session = Depends(get_db),
               user: User | None = Depends(auth.optional_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    if not auth.has_users(db):
        return RedirectResponse("/setup-first-admin", status_code=303)
    return _login_page(request, "login.html", {"next": auth.safe_next(next)})


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    auth.verify_pre_csrf(request, csrf_token)
    ip = auth.client_ip(request)
    username = username.strip()

    def fail(status: int = 400):
        request.state.pre_csrf = request.cookies.get(auth.PRE_CSRF_COOKIE, "")
        return render(request, "login.html", {"error": GENERIC_FAIL, "username": username,
                                              "next": auth.safe_next(next)}, status)

    if auth.ip_limiter.blocked(ip):
        auth.burn_verify(password)
        return fail(429)

    user = db.scalar(select(User).where(User.username == username))
    now = utcnow()
    if user is None or not user.is_active:
        auth.burn_verify(password)
        auth.ip_limiter.record(ip)
        return fail()
    if user.locked_until and user.locked_until > now:
        auth.burn_verify(password)
        auth.ip_limiter.record(ip)
        return fail()
    if not auth.verify_password(user.password_hash, password):
        user.failed_attempts += 1
        if user.failed_attempts >= auth.MAX_FAILED_ATTEMPTS:
            user.locked_until = now + timedelta(minutes=auth.LOCK_MINUTES)
            user.failed_attempts = 0
            log_change(db, user, "lockout", "user", user.id, None, {"locked_until": user.locked_until})
        db.commit()
        auth.ip_limiter.record(ip)
        return fail()

    user.failed_attempts = 0
    user.locked_until = None
    log_change(db, user, "login", "user", user.id, None, {"ip": ip})
    db.commit()
    resp = RedirectResponse(auth.safe_next(next), status_code=303)
    auth.create_session(db, request, resp, user)
    return resp


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db), user: User = Depends(auth.require_user)):
    sess = request.state.session
    db.delete(sess)
    db.commit()
    resp = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(request, resp)
    return resp


# ------------------------------------------------------------------ first admin


NO_SETUP_TOKEN_MSG = "ยังไม่ได้ตั้งค่า SETUP_TOKEN — ให้ผู้ดูแลระบบตั้งค่าตัวแปร SETUP_TOKEN ใน environment ของ container แล้วเริ่มระบบใหม่ จึงจะสร้างผู้ดูแลคนแรกได้"
BAD_SETUP_TOKEN_MSG = "รหัส SETUP_TOKEN ไม่ถูกต้อง"


def _token_ctx(request: Request) -> dict:
    s = request.app.state.settings
    required = s.env == "prod"
    return {"token_required": required, "token_missing": required and not s.setup_token}


@router.get("/setup-first-admin")
def first_admin_form(request: Request, db: Session = Depends(get_db)):
    if auth.has_users(db):
        raise HTTPException(status_code=404)
    return _login_page(request, "first_admin.html", _token_ctx(request))


@router.post("/setup-first-admin")
def first_admin_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
    csrf_token: str = Form(""),
    setup_token: str = Form(""),
    db: Session = Depends(get_db),
):
    if auth.has_users(db):
        raise HTTPException(status_code=404)
    auth.verify_pre_csrf(request, csrf_token)
    username = username.strip()
    error = None
    tctx = _token_ctx(request)
    expected = request.app.state.settings.setup_token
    if tctx["token_missing"]:
        error = NO_SETUP_TOKEN_MSG
    elif tctx["token_required"] and not compare_digest(setup_token.encode(), expected.encode()):
        error = BAD_SETUP_TOKEN_MSG
    elif not username or len(username) > 64:
        error = "กรุณากรอกชื่อผู้ใช้ (ไม่เกิน 64 ตัวอักษร)"
    elif password != password2:
        error = "รหัสผ่านทั้งสองช่องไม่ตรงกัน"
    else:
        error = auth.password_problem(password)
    if error:
        request.state.pre_csrf = request.cookies.get(auth.PRE_CSRF_COOKIE, "")
        return render(request, "first_admin.html", {"error": error, "username": username, **tctx}, 400)

    user = User(username=username, password_hash=auth.hash_password(password), role=Role.admin)
    db.add(user)
    db.flush()
    seed_defaults(db)
    log_change(db, user, "create", "user", user.id, None, {"username": username, "role": "admin", "first_admin": True})
    db.commit()
    resp = RedirectResponse("/", status_code=303)
    sess = auth.create_session(db, request, resp, user)
    auth.set_flash(db, sess, "สร้างผู้ดูแลระบบและข้อมูลเริ่มต้นเรียบร้อย")
    return resp


# ------------------------------------------------------------------ own password


@router.get("/account/password")
def password_form(request: Request, user: User = Depends(auth.require_user)):
    return render(request, "change_password.html")


@router.post("/account/password")
def password_submit(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    new_password2: str = Form(""),
    db: Session = Depends(get_db),
    user: User = Depends(auth.require_user),
):
    error = None
    if not auth.verify_password(user.password_hash, current_password):
        error = "รหัสผ่านปัจจุบันไม่ถูกต้อง"
    elif new_password != new_password2:
        error = "รหัสผ่านใหม่ทั้งสองช่องไม่ตรงกัน"
    else:
        error = auth.password_problem(new_password)
    if error:
        return render(request, "change_password.html", {"error": error}, 400)
    user.password_hash = auth.hash_password(new_password)
    auth.delete_user_sessions(db, user.id, except_id=request.state.session.id)
    log_change(db, user, "change_password", "user", user.id)
    db.commit()
    auth.set_flash(db, request.state.session, "เปลี่ยนรหัสผ่านเรียบร้อย")
    return RedirectResponse("/account/password", status_code=303)
