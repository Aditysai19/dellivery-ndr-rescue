"""Database engine, session factory and schema creation.

Locally we use SQLite; deployed we use Neon Postgres (DATABASE_URL).
All state lives in the database so a Render restart loses nothing.
"""

from __future__ import annotations

from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_LOCAL_POSTGRES_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


def normalize_database_url(url: str) -> str:
    """Use psycopg (v3) for Postgres URLs and require SSL for remote hosts.

    Neon hands out ``postgres://`` (or ``postgresql://``) URLs. SQLAlchemy needs a
    driver-qualified URL, so rewrite the scheme to ``postgresql+psycopg://``. If a
    remote Postgres URL has no ``sslmode``/``ssl`` setting, add ``sslmode=require``
    (Neon requires SSL); an explicit setting such as ``sslmode=disable`` is kept.
    Local SQLite and local Postgres URLs are returned without SSL changes.
    """
    raw = (url or "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql+psycopg://" + raw[len("postgres://"):]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+psycopg://" + raw[len("postgresql://"):]

    if raw.startswith("postgresql+psycopg://"):
        parsed = make_url(raw)
        query = {str(key).lower(): value for key, value in parsed.query.items()}
        host = (parsed.host or "").lower()
        if (
            host not in _LOCAL_POSTGRES_HOSTS
            and "sslmode" not in query
            and "ssl" not in query
        ):
            parsed = parsed.set(query={**dict(parsed.query), "sslmode": "require"})
        return parsed.render_as_string(hide_password=False)
    return raw


def make_engine(url: str | None = None, *, echo: bool = False) -> Engine:
    url = normalize_database_url(url or get_settings().database_url)
    if url.startswith("sqlite"):
        # SQLite + FastAPI background threads need check_same_thread=False.
        return create_engine(
            url, echo=echo, future=True, connect_args={"check_same_thread": False}
        )
    return create_engine(url, echo=echo, future=True, pool_pre_ping=True)


engine: Engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def init_db(bind: Engine | None = None) -> None:
    """Create all tables (idempotent). Import models so they register on Base."""
    from . import models  # noqa: F401

    Base.metadata.create_all(bind=bind or engine)


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
