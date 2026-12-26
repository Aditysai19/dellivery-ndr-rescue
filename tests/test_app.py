"""HTTP layer: health, eval hooks (gated), per-conversation TMS keys, webhooks."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app.llm.rules import RulesExtractor
from app.main import create_app
from app.models import Conversation, Message, NdrEvent, WriteJob
from tests.part2_helpers import NOW0, make_settings
from tests.fake_tms import FakeTMS

KEY_A = "tms_evalkey_aaaaaaaaaaaaaaaa"
KEY_B = "tms_evalkey_bbbbbbbbbbbbbbbb"
AWB_A = "DLVAPP0000001"
AWB_B = "DLVAPP0000002"


@pytest.fixture
def env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    Session_ = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    fake = FakeTMS()

    def build(**overrides):
        params = {"enable_eval_hooks": True, "tms_api_key": ""}
        params.update(overrides)
        settings = make_settings(**params)
        app = create_app(
            settings=settings,
            session_factory=Session_,
            transport=fake.transport(),
            extractor=RulesExtractor(),
            init_database=False,
            now_fn=lambda: NOW0,
        )
        return app, TestClient(app)

    yield fake, Session_, build
    engine.dispose()


def _auth_by_awb(fake: FakeTMS) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in fake.requests:
        path = r["path"]
        if path.startswith("/v1/shipments/"):
            awb = path.split("/v1/shipments/", 1)[1].split("/", 1)[0]
        elif path == "/v1/ndr" and r["query"].get("awb"):
            awb = r["query"]["awb"]
        else:
            continue
        out.setdefault(awb, set()).add(r["headers"].get("authorization", ""))
    return out


def test_root_and_health_report_runtime_configuration(env):
    _fake, _sessions, build = env
    app, client = build()
    assert app.version == "0.4.0"
    assert client.get("/").json()["health"] == "/health"

    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["llm_provider"] == "rules"
    assert body["eval_hooks"] is True
    assert body["background_worker"] is False

    _app2, client2 = build(enable_eval_hooks=False)
    assert client2.get("/health").json()["eval_hooks"] is False


def test_eval_routes_are_404_when_hooks_disabled(env):
    fake, _sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    _app, client = build(enable_eval_hooks=False)

    r = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A})
    assert r.status_code == 404
    r = client.post("/api/eval/conversations/1/messages", json={"text": "hi"})
    assert r.status_code == 404
    # disabled hooks never reach TMS or create rows
    assert fake.requests == []
    r = client.post("/api/eval/conversations", json={})  # dependency runs before validation
    assert r.status_code == 404


def test_eval_conversation_creation_stores_sandbox_key_and_is_idempotent(env):
    fake, sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    _app, client = build()

    r = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True
    assert body["awb"] == AWB_A and body["ndr_id"] == "NDR-APP-1"
    assert body["status"] == "awaiting_customer" and body["language"] == "en"
    assert body["template"] == "opening_reattempt"
    assert body["agent_message"] and "Hello" in body["agent_message"]
    conv_id = body["conversation_id"]

    with sessions() as db:
        conv = db.get(Conversation, conv_id)
        assert conv.tms_api_key == KEY_A
        assert db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == "NDR-APP-1")).awb == AWB_A
        assert len(db.scalars(select(Message).where(Message.conversation_id == conv_id)).all()) == 1

    # every TMS call so far used the supplied sandbox key, never the (empty) env key
    assert fake.requests
    for req in fake.requests:
        assert req["headers"]["authorization"] == f"Bearer {KEY_A}"
        assert KEY_A not in json.dumps(req["query"])  # key travels only in the header

    # duplicate create returns the same conversation without a second opening message
    again = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A})
    assert again.status_code == 200
    body2 = again.json()
    assert body2["created"] is False and body2["conversation_id"] == conv_id
    assert body2["agent_message"] == body["agent_message"]
    with sessions() as db:
        assert len(db.scalars(select(Conversation)).all()) == 1
        assert len(db.scalars(select(Message)).all()) == 1


def test_eval_create_error_mapping(env):
    fake, sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    _app, client = build()

    # 401 from TMS -> 401 invalid key
    fake.fault("GET", "/v1/ndr", status=401, times=1, body={"error": {"code": "UNAUTHORIZED", "message": "bad key"}})
    r = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": "wrong-key"})
    assert r.status_code == 401
    assert "wrong-key" not in r.text  # key never echoed

    # unknown AWB -> 404
    r = client.post("/api/eval/conversations", json={"awb": "DLVDOESNOTEXIST", "tms_api_key": KEY_A})
    assert r.status_code == 404

    # transient TMS outage -> 502 (GETs are retried by the client)
    fake.fault("GET", "/v1/ndr", status=500, times=10)
    r = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A})
    assert r.status_code == 502
    fake.faults.clear()

    # validation errors
    assert client.post("/api/eval/conversations", json={"awb": "", "tms_api_key": KEY_A}).status_code == 422
    assert client.post("/api/eval/conversations", json={"awb": "   ", "tms_api_key": KEY_A}).status_code == 422
    assert client.post("/api/eval/conversations", json={"awb": AWB_A}).status_code == 422
    with sessions() as db:
        assert db.scalars(select(Conversation)).all() == []
        assert db.scalars(select(NdrEvent)).all() == []

    # nothing was created by any failed request; a good one now succeeds
    ok = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A})
    assert ok.status_code == 200 and ok.json()["created"] is True


def test_eval_message_flow_reattempt_and_key_isolation_between_conversations(env):
    fake, sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    fake.add_shipment(AWB_B, ndr_id="NDR-APP-2")
    _app, client = build()

    a = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A}).json()
    b = client.post("/api/eval/conversations", json={"awb": AWB_B, "tms_api_key": KEY_B}).json()
    assert a["conversation_id"] != b["conversation_id"]

    r = client.post(f"/api/eval/conversations/{a['conversation_id']}/messages", json={"text": "tomorrow morning"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["template"] == "confirm_reattempt"
    assert body["status"] == "awaiting_customer" and body["outcome"] is None
    assert body["language"] == "en" and body["silent"] is False and body["handover"] is False
    assert "Friday, 25 Dec 2026" in body["reply"]
    assert fake.write_requests() == []

    # second conversation confirms in Hinglish with its own key
    r2 = client.post(f"/api/eval/conversations/{b['conversation_id']}/messages", json={"text": "kal subah"})
    assert r2.status_code == 200
    assert r2.json()["template"] == "confirm_reattempt" and r2.json()["language"] == "hinglish"
    r2 = client.post(f"/api/eval/conversations/{b['conversation_id']}/messages", json={"text": "haan"})
    assert r2.status_code == 200
    assert r2.json()["template"] == "confirmed_reattempt"
    assert r2.json()["status"] == "resolved" and r2.json()["outcome"] == "reattempt"

    r = client.post(f"/api/eval/conversations/{a['conversation_id']}/messages", json={"text": "haan"})
    assert r.status_code == 200
    assert r.json()["template"] == "confirmed_reattempt"
    assert r.json()["status"] == "resolved" and r.json()["outcome"] == "reattempt"

    auth = _auth_by_awb(fake)
    assert auth[AWB_A] == {f"Bearer {KEY_A}"}
    assert auth[AWB_B] == {f"Bearer {KEY_B}"}
    assert len(fake.write_requests("reattempt", AWB_A)) == 1
    assert len(fake.write_requests("reattempt", AWB_B)) == 1
    assert fake.write_requests("reattempt", AWB_A)[0]["json"] == {"date": "2026-12-25", "slot": "morning"}
    # B never wrote under A's key and vice versa
    assert fake.write_requests("reattempt", AWB_B)[0]["headers"]["authorization"] == f"Bearer {KEY_B}"

    # repeat after resolution -> silent 200, no extra write
    after = client.post(f"/api/eval/conversations/{a['conversation_id']}/messages", json={"text": "hello"})
    assert after.status_code == 200
    assert after.json()["silent"] is True and after.json()["reply"] is None
    assert len(fake.write_requests("reattempt", AWB_A)) == 1

    with sessions() as db:
        assert len(db.scalars(select(WriteJob)).all()) == 2
        assert db.get(Conversation, a["conversation_id"]).tms_api_key == KEY_A
        assert db.get(Conversation, b["conversation_id"]).tms_api_key == KEY_B


def test_eval_message_errors_and_failure_safety(env):
    fake, sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    _app, client = build()

    conv = client.post("/api/eval/conversations", json={"awb": AWB_A, "tms_api_key": KEY_A}).json()
    cid = conv["conversation_id"]

    assert client.post("/api/eval/conversations/999/messages", json={"text": "hi"}).status_code == 404
    assert client.post(f"/api/eval/conversations/{cid}/messages", json={"text": ""}).status_code == 422
    assert client.post(f"/api/eval/conversations/{cid}/messages", json={}).status_code == 422

    # an unexpected handler error is a 500 that leaks nothing about the customer text
    _app2, client2 = build()

    def boom(*_a, **_k):
        raise RuntimeError("sensitive 9167021521 exploded")

    import app.main as main_mod

    original = main_mod.handle_customer_message
    main_mod.handle_customer_message = boom
    try:
        r = client2.post(f"/api/eval/conversations/{cid}/messages", json={"text": "secret text 9167021521"})
    finally:
        main_mod.handle_customer_message = original
    assert r.status_code == 500
    assert "9167021521" not in r.text and "secret text" not in r.text

    # 500 from a workflow-free handler must not corrupt state; next request still works
    ok = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "tomorrow morning"})
    assert ok.status_code == 200 and ok.json()["template"] == "confirm_reattempt"


def test_webhook_always_200_ignores_payload_and_wakes_worker(env):
    fake, sessions, build = env
    fake.add_shipment(AWB_A, ndr_id="NDR-APP-1")
    app, client = build()

    class StubWorker:
        def __init__(self):
            self.wakes = 0

        def wake(self):
            self.wakes += 1

    # without a running worker: still 200, wake flag false
    for payload in (b"{not json", b"", b'{"event":"ndr.updated","awb":"X"}', b"[1,2,3]", b"\xff\xfe"):
        r = client.post("/api/webhooks/tms", content=payload, headers={"content-type": "application/json"})
        assert r.status_code == 200, payload
        assert r.json() == {"ok": True, "wake": False}
    assert fake.requests == []  # webhook is a wake-up trigger: no TMS call, no DB write
    with sessions() as db:
        assert db.scalars(select(NdrEvent)).all() == []
        assert db.scalars(select(Conversation)).all() == []

    # with a worker attached: each webhook (duplicates included) wakes it once
    stub = StubWorker()
    app.state.worker = stub
    payload = json.dumps({"event": "ndr.updated", "awb": AWB_A})
    for _ in range(3):
        r = client.post("/api/webhooks/tms", content=payload, headers={"content-type": "application/json"})
        assert r.status_code == 200 and r.json() == {"ok": True, "wake": True}
    assert stub.wakes == 3
    assert fake.requests == []
    with sessions() as db:
        assert db.scalars(select(NdrEvent)).all() == []
        assert db.scalars(select(Conversation)).all() == []
    app.state.worker = None


def test_webhook_still_200_if_worker_wake_raises(env):
    _fake, _sessions, build = env
    app, client = build()

    class BrokenWorker:
        def wake(self):
            raise RuntimeError("worker dead")

    app.state.worker = BrokenWorker()
    r = client.post("/api/webhooks/tms", content=b"{}")
    assert r.status_code == 200 and r.json() == {"ok": True, "wake": False}
    app.state.worker = None
