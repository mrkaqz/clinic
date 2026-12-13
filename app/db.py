"""SQLAlchemy engine/session (SQLite, WAL, foreign keys on)."""
from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings

engine: Engine | None = None
SessionLocal = sessionmaker(autoflush=False, expire_on_commit=False)


def _set_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


def configure(settings: Settings) -> Engine:
    """(Re)bind the global engine/session factory to this settings' database."""
    global engine
    if engine is not None:
        engine.dispose()
    engine = create_engine(
        settings.db_url,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    event.listen(engine, "connect", _set_pragmas)
    SessionLocal.configure(bind=engine)
    return engine


def dispose() -> None:
    global engine
    if engine is not None:
        engine.dispose()
        engine = None


def get_db() -> Iterator[Session]:
    with SessionLocal() as session:
        yield session
