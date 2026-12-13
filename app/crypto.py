"""Encrypt secret settings at rest with a key derived from APP_SECRET_KEY."""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc:"


def _fernet(secret_key: str) -> Fernet:
    digest = hashlib.sha256(("saimoon-settings|" + secret_key).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(secret_key: str, plain: str) -> str:
    return PREFIX + _fernet(secret_key).encrypt(plain.encode()).decode()


def decrypt(secret_key: str, stored: str | None) -> str | None:
    if not stored:
        return None
    if not stored.startswith(PREFIX):
        return stored
    try:
        return _fernet(secret_key).decrypt(stored[len(PREFIX):].encode()).decode()
    except InvalidToken:
        return None
