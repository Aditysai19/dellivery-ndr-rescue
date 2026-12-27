import os
os.chdir("D:\myproject")

import pytest
from fastapi.testclient import TestClient
from tests.fake_tms import FakeTMS
from tests.conftest import env
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.db import Base, SessionLocal
from app.models import Conversation


# Tests for eval messages list shape
def test_eval_messages_has_text_when_not_silent(env):
    """Messages list contains the reply text when the agent is not silent."""
    fake, build = env
    app, client = build()

    # Start a conversation with CUSTOMER_NOT_REACHABLE (results in non-silent replies)
    fake.add_shipment("DLVTEST001", ndr_id="NDR-TEST-1", reason_code="CUSTOMER_NOT_REACHABLE")
    r = client.post("/api/eval/conversations", json={"awb": "DLVTEST001", "tms_api_key": "tms_fakekey_0123456789abcdef"})
    assert r.status_code == 200, r.text
    cid = r.json()["conversation_id"]

    # Send "kal subah" (tomorrow morning in Hinglish)
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    assert r.status_code == 200, r.text
    body = r.json()

    # messages list should contain the reply text when agent is not silent
    assert "messages" in body, "Response missing 'messages' key"
    assert len(body["messages"]) == 1, f"Expected 1 message, got {len(body['messages'])}"
    assert body["messages"][0]["text"] == body.get("reply", ""), \
        f'messages[0]["text"] ({body["messages"][0]["text"]}) != reply ({body.get("reply", "")})'
    assert body["messages"][0]["text"], "Reply text should be non-empty"
    # Also verify the existing reply field is correct
    assert body["reply"], "Existing reply field should be non-empty"


def test_eval_messages_has_text_after_haan(env):
    """Messages list contains the reply text after 'haan' confirmation, when agent is not silent."""
    fake, build = env
    app, client = build()

    # Start a conversation with CUSTOMER_NOT_REACHABLE
    fake.add_shipment("DLVTEST002", ndr_id="NDR-TEST-2", reason_code="CUSTOMER_NOT_REACHABLE")
    r = client.post("/api/eval/conversations", json={"awb": "DLVTEST002", "tms_api_key": "tms_fakekey_0123456789abcdef"})
    assert r.status_code == 200, r.text
    cid = r.json()["conversation_id"]

    # Set status to awaiting_customer so agent can reply
    db = SessionLocal()
    db_conv = db.get(Conversation, cid)
    db_conv.status = "awaiting_customer"
    db_conv.outcome = None
    db_conv.human_takeover = False
    db.commit()
    db.refresh(db_conv)
    db.close()

    # Send "kal subah" to open
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    assert r.status_code == 200, r.text
    body = r.json()

    # Send "haan" to confirm
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})
    assert r.status_code == 200, r.text
    body = r.json()

    # Messages list should contain the reply text when agent is not silent
    assert "messages" in body, "Response missing 'messages' key"
    assert len(body["messages"]) == 1, f"Expected 1 message, got {len(body['messages'])}"
    assert body["messages"][0]["text"], "Reply text should be non-empty"
    assert body["messages"][0]["text"] == body.get("reply", ""), \
        f'messages[0]["text"] ({body["messages"][0]["text"]}) != reply ({body.get("reply", "")})'


def test_eval_messages_empty_when_silent(env):
    """Messages list is empty when the agent is silent (STOP, takeover, closed chat)."""
    fake, build = env
    app, client = build()

    # Start a conversation with CUSTOMER_REFUSED (results in silent mode with STOP)
    fake.add_shipment("DLVTEST003", ndr_id="NDR-TEST-3", reason_code="CUSTOMER_REFUSED")
    r = client.post("/api/eval/conversations", json={"awb": "DLVTEST003", "tms_api_key": "tms_fakekey_0123456789abcdef"})
    assert r.status_code == 200, r.text
    cid = r.json()["conversation_id"]

    # Send "STOP" to trigger silent mode
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "STOP"})
    assert r.status_code == 200, r.text
    body = r.json()

    # Messages list should be empty when silent
    assert "messages" in body, "Response missing 'messages' key"
    assert body["messages"] == [], f"Expected empty messages list, got {body['messages']}"
    # The reply field should also indicate silence
    assert body["silent"] is True, "silent should be True"


def test_webhook_still_200_if_worker_wake_raises(env):
    _fake, build = env
    app, client = build()

    class BrokenWorker:
        def wake(self):
            raise RuntimeError("worker dead")

    app.state.worker = BrokenWorker()
    r = client.post("/api/webhooks/tms", content=b"{}")
    assert r.status_code == 200 and r.json() == {"ok": True, "wake": False}
    app.state.worker = None
