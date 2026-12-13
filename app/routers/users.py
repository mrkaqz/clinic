"""Admin: user management."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import auth
from app.audit import log_change
from app.db import get_db
from app.models import Role, User
from app.web import render

router = APIRouter(prefix="/users")


def _snapshot(u: User) -> dict:
    return {"username": u.username, "role": u.role.value, "is_active": u.is_active}


def _back(db: Session, request: Request, message: str, kind: str = "ok"):
    auth.set_flash(db, request.state.session, message, kind)
    return RedirectResponse("/users", status_code=303)


def _get_user(db: Session, user_id: int) -> User:
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, "ไม่พบผู้ใช้")
    return target


@router.get("")
def list_users(request: Request, db: Session = Depends(get_db), admin: User = Depends(auth.require_admin)):
    users = db.scalars(select(User).order_by(User.username)).all()
    return render(request, "users.html", {"users": users, "roles": list(Role)})


@router.post("")
def create_user(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    role: str = Form("viewer"),
    db: Session = Depends(get_db),
    admin: User = Depends(auth.require_admin),
):
    username = username.strip()
    if not username or len(username) > 64:
        return _back(db, request, "กรุณากรอกชื่อผู้ใช้ (ไม่เกิน 64 ตัวอักษร)", "error")
    if role not in {r.value for r in Role}:
        return _back(db, request, "สิทธิ์ไม่ถูกต้อง", "error")
    problem = auth.password_problem(password)
    if problem:
        return _back(db, request, problem, "error")
    if db.scalar(select(User.id).where(User.username == username)):
        return _back(db, request, "ชื่อผู้ใช้นี้มีอยู่แล้ว", "error")
    u = User(username=username, password_hash=auth.hash_password(password), role=Role(role))
    db.add(u)
    db.flush()
    log_change(db, admin, "create", "user", u.id, None, _snapshot(u))
    db.commit()
    return _back(db, request, f"สร้างผู้ใช้ {username} แล้ว")


@router.post("/{user_id}/update")
def update_user(
    user_id: int,
    request: Request,
    role: str = Form(...),
    is_active: str = Form(""),
    db: Session = Depends(get_db),
    admin: User = Depends(auth.require_admin),
):
    target = _get_user(db, user_id)
    if role not in {r.value for r in Role}:
        return _back(db, request, "สิทธิ์ไม่ถูกต้อง", "error")
    new_active = is_active == "on"
    was_admin = target.role == Role.admin and target.is_active
    stays_admin = Role(role) == Role.admin and new_active
    if was_admin and not stays_admin:
        others = db.scalar(
            select(func.count(User.id)).where(
                User.role == Role.admin, User.is_active.is_(True), User.id != target.id
            )
        )
        if target.id == admin.id or not others:
            return _back(db, request, "ต้องมี Admin ที่ใช้งานอยู่อย่างน้อย 1 คน และห้ามลดสิทธิ์/ปิดบัญชีตัวเอง", "error")
    before = _snapshot(target)
    target.role = Role(role)
    target.is_active = new_active
    if not new_active:
        auth.delete_user_sessions(db, target.id)
    log_change(db, admin, "update", "user", target.id, before, _snapshot(target))
    db.commit()
    return _back(db, request, f"บันทึกผู้ใช้ {target.username} แล้ว")


@router.post("/{user_id}/reset-password")
def reset_password(
    user_id: int,
    request: Request,
    password: str = Form(""),
    db: Session = Depends(get_db),
    admin: User = Depends(auth.require_admin),
):
    target = _get_user(db, user_id)
    problem = auth.password_problem(password)
    if problem:
        return _back(db, request, problem, "error")
    target.password_hash = auth.hash_password(password)
    target.failed_attempts = 0
    target.locked_until = None
    keep = request.state.session.id if target.id == admin.id else None
    auth.delete_user_sessions(db, target.id, except_id=keep)
    log_change(db, admin, "reset_password", "user", target.id)
    db.commit()
    return _back(db, request, f"รีเซ็ตรหัสผ่านของ {target.username} แล้ว")
