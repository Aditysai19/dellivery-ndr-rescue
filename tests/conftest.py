from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app import models  # noqa: F401  (register tables on Base.metadata)
from tests.helpers import FakeClock, make_client
from tests.fake_tms import FakeTMS
from app.config import Settings


TEST_API_KEY = "tms_fakekey_0123456789abcdef"


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session_ = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session_()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def env():
    """Provide a test environment: fake TMS, DB sessions, and app builder with eval hooks enabled."""
    fake = FakeTMS()
    settings = Settings(enable_eval_hooks=True, background_worker_enabled=True)

    def build():
        from app.main import create_app
        app = create_app(settings=settings, transport=fake.transport())
        client = TestClient(app)
        return app, client

    return fake, build
