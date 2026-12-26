"""DATABASE_URL handling for local SQLite and deployed Neon/Postgres."""

from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.engine import make_url

from app.config import Settings
from app.db import init_db, make_engine, normalize_database_url


NEON_HOST = "ep-cool-darkness-123456.ap-southeast-1.aws.neon.tech"


def test_normalize_database_url_rewrites_neon_postgres_scheme_and_keeps_ssl_query():
    raw = (
        f"postgres://delivery:secret@{NEON_HOST}/neondb"
        "?sslmode=require&channel_binding=require"
    )
    normalized = normalize_database_url(raw)
    parsed = make_url(normalized)

    assert normalized.startswith("postgresql+psycopg://")
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.username == "delivery"
    assert parsed.password == "secret"
    assert parsed.host == NEON_HOST
    assert parsed.database == "neondb"
    assert parsed.query["sslmode"] == "require"
    assert parsed.query["channel_binding"] == "require"


def test_normalize_database_url_enforces_ssl_for_remote_postgres_without_sslmode():
    for scheme in ("postgres://", "postgresql://", "postgresql+psycopg://"):
        parsed = make_url(
            normalize_database_url(f"{scheme}user:pass@{NEON_HOST}/neondb")
        )
        assert parsed.drivername == "postgresql+psycopg"
        assert parsed.query["sslmode"] == "require"


def test_normalize_database_url_keeps_explicit_ssl_choice_and_local_postgres():
    disabled = make_url(
        normalize_database_url(f"postgres://u:p@{NEON_HOST}/db?sslmode=disable")
    )
    assert disabled.query["sslmode"] == "disable"

    with_ssl_flag = make_url(
        normalize_database_url(f"postgresql://u:p@{NEON_HOST}/db?ssl=true")
    )
    assert "sslmode" not in with_ssl_flag.query
    assert with_ssl_flag.query["ssl"] == "true"

    for host in ("localhost", "127.0.0.1", "[::1]"):
        local = make_url(normalize_database_url(f"postgresql://u:p@{host}/db"))
        assert local.drivername == "postgresql+psycopg"
        assert "sslmode" not in local.query


def test_normalize_database_url_leaves_sqlite_untouched_and_trims_whitespace():
    assert normalize_database_url("  sqlite:///./local.db  ") == "sqlite:///./local.db"
    assert normalize_database_url("sqlite://") == "sqlite://"


def test_settings_reads_database_url_and_init_db_creates_tables_on_sqlite(
    monkeypatch, tmp_path
):
    db_url = f"sqlite:///{(tmp_path / 'deploy_check.db').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    settings = Settings(_env_file=None)
    assert settings.database_url == db_url

    engine = make_engine(settings.database_url)
    try:
        init_db(engine)
        tables = set(inspect(engine).get_table_names())
        assert {
            "conversations",
            "messages",
            "ndr_events",
            "timeline_events",
            "write_jobs",
            "reminders",
            "opt_outs",
        } <= tables
    finally:
        engine.dispose()
