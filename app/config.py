"""Settings read from environment variables."""
from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TRUSTED_PROXY_IPS = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _cookie_secure(value: str | None) -> bool | None:
    """COOKIE_SECURE=true|false|auto (default auto)."""
    if value is None or value.strip().lower() in {"", "auto"}:
        return None
    return _bool(value, True)


def get_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "./data")).resolve()


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secret_key: str
    cookie_secure: bool | None  # None = auto: Secure only when the request came in over https
    tz: str
    env: str
    trusted_proxies: tuple = ()
    setup_token: str = ""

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


def parse_networks(raw: str) -> tuple:
    """Comma list of IPs/CIDRs -> ip_network objects (invalid entries are ignored)."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return tuple(out)


def get_settings() -> Settings:
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.get("APP_ENV", "dev").strip().lower()
    return Settings(
        data_dir=data_dir,
        secret_key=_load_secret(data_dir, env),
        cookie_secure=_cookie_secure(os.environ.get("COOKIE_SECURE")),
        tz=os.environ.get("TZ", "Asia/Bangkok"),
        env=env,
        trusted_proxies=parse_networks(os.environ.get("TRUSTED_PROXY_IPS") or DEFAULT_TRUSTED_PROXY_IPS),
        setup_token=os.environ.get("SETUP_TOKEN", "").strip(),
    )
