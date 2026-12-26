"""Shared fixtures for Part 3 tests (chat API, ops console, metrics)."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.llm.rules import RulesExtractor
from app.main import create_app
from tests.fake_tms import FakeTMS
from tests.part2_helpers import NOW0, make_settings

OPS_USER = "ops"
OPS_PASSWORD = "test-ops-pass"
OPS_TTL_HOURS = 12
OPS_COOKIE = "ndr_ops_session"
CHAT_HEADER = "X-Chat-Token"


class Part3Env:
    """One in-memory database + one FakeTMS, reusable across app builds."""

    def __init__(self) -> None:
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.fake = FakeTMS()

    def build(self, *, extractor: Any = None, now_fn: Any = None, **overrides: Any):
        params: dict[str, Any] = {
            "ops_username": OPS_USER,
            "ops_password": OPS_PASSWORD,
            "ops_session_ttl_hours": OPS_TTL_HOURS,
            # Tests make many TMS calls in one process; never wait on the limiter.
            "tms_rate_limit_per_minute": 1000,
        }
        params.update(overrides)
        settings = make_settings(**params)
        app = create_app(
            settings=settings,
            session_factory=self.sessions,
            transport=self.fake.transport(),
            extractor=extractor if extractor is not None else RulesExtractor(),
            init_database=False,
            now_fn=now_fn if now_fn is not None else (lambda: NOW0),
        )
        return app, TestClient(app)

    def close(self) -> None:
        self.engine.dispose()


def make_env() -> Part3Env:
    return Part3Env()


def login(
    client: TestClient,
    username: str = OPS_USER,
    password: str = OPS_PASSWORD,
    **kwargs: Any,
):
    return client.post(
        "/ops/login",
        data={"username": username, "password": password},
        follow_redirects=False,
        **kwargs,
    )
