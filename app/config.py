"""Settings read from environment variables."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "./data")).resolve()


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secret_key: str
    cookie_secure: bool
    tz: str
    env: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path.as_posix()}"


def _load_secret(data_dir: Path, env: str) -> str:
    key = os.environ.get("APP_SECRET_KEY", "").strip()
    if key:
        return key
    if env == "prod":
        raise RuntimeError("APP_SECRET_KEY must be set when APP_ENV=prod")
    path = data_dir / "secret.key"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    key = secrets.token_urlsafe(48)
    path.write_text(key, encoding="utf-8")
    return key


def get_settings() -> Settings:
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.get("APP_ENV", "dev").strip().lower()
    return Settings(
        data_dir=data_dir,
        secret_key=_load_secret(data_dir, env),
        cookie_secure=_bool(os.environ.get("COOKIE_SECURE"), True),
        tz=os.environ.get("TZ", "Asia/Bangkok"),
        env=env,
    )
