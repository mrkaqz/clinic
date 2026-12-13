"""Key/value app settings. Secret values are encrypted at rest (see app.crypto)."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import crypto
from app.models import AppSetting

# (key, Thai label, is_secret, help text)
SETTING_DEFS: list[tuple[str, str, bool, str]] = [
    ("loyverse_token", "Loyverse API token", True, "สร้างใน Loyverse Back Office > Access tokens"),
    ("loyverse_cash_payment_type_ids", "Payment type ที่นับเป็นเงินสด", False,
     "รหัส/ชื่อ payment type ของ Loyverse คั่นด้วยจุลภาค (ตั้งค่าอย่างละเอียดในขั้นตอนถัดไป)"),
    ("onedrive_client_id", "OneDrive: Azure App (client) ID", False, "Application (client) ID ของ Azure app (public client)"),
    ("onedrive_folder", "OneDrive: โฟลเดอร์ปลายทาง", False, "เช่น /saimoon-finance-backup"),
]
SECRET_KEYS = {k for k, _l, secret, _h in SETTING_DEFS if secret}


def get_setting(db: Session, key: str, secret_key: str) -> str | None:
    row = db.scalar(select(AppSetting).where(AppSetting.key == key))
    if row is None or row.value is None:
        return None
    return crypto.decrypt(secret_key, row.value) if key in SECRET_KEYS else row.value


def set_setting(db: Session, key: str, value: str | None, secret_key: str) -> None:
    row = db.scalar(select(AppSetting).where(AppSetting.key == key))
    if value in (None, ""):
        if row is not None:
            db.delete(row)
        return
    stored = crypto.encrypt(secret_key, value) if key in SECRET_KEYS else value
    if row is None:
        db.add(AppSetting(key=key, value=stored))
    else:
        row.value = stored


def is_set(db: Session, key: str) -> bool:
    row = db.scalar(select(AppSetting).where(AppSetting.key == key))
    return bool(row and row.value)
