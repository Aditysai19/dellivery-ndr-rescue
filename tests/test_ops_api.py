"""Ops console API, customer chat API, static UI shell and security headers."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.agent import handover
from app.auth import chat_token
from app.llm.base import BaseExtractor, Extraction
from app.models import Conversation, Message, Reminder, TimelineEvent, WriteJob
from app.ops import (
    OpsConflict,
    OpsNotFound,
    send_operator_message,
    takeover_conversation,
)
from app.outcomes import FINAL_STATUSES
from tests.part2_helpers import NOW0, at, make_conversation
from tests.part3_helpers import OPS_USER, make_env, login

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


@pytest.fixture
def env():
    e = make_env()
    yield e
    e.close()


def _add_in_tms(env, awb: str, **kwargs):
    kwargs.setdefault("ndr_id", f"NDR-{awb}")
    env.fake.add_shipment(awb, **kwargs)


def _create(client, awb: str):
    return client.post("/api/ops/conversations", json={"awb": awb})


# ================================================================== inbox list
def test_list_views_counts_search_and_paging(env):
    with env.sessions() as db:
        make_conversation(db, env.fake, "DLVACT0000001", name="Kavya Sharma", phone="9167021521")
        _, c_res = make_conversation(db, env.fake, "DLVRES0000002", name="Rohan Mehta", phone="9876543210")
        c_res.status = "resolved"
        c_res.outcome = "reattempt"
        c_res.resolved_at = NOW0
        _, c_han = make_conversation(db, env.fake, "DLVHAN0000003", name="Asha Rao", phone="9812345678")
        handover(db, c_han, reason="unclear_twice", now=NOW0)
        _, c_opt = make_conversation(db, env.fake, "DLVOPT0000004", name="Vikram Singh", phone="9900112233")
        c_opt.status = "opted_out"
        c_opt.outcome = "opt_out"
        db.commit()

    app, client = env.build()
    login(client)

    data = client.get("/api/ops/conversations").json()
    assert data["total"] == 4
    assert data["view"] == "all"
    assert data["counts"] == {
        "all": 4, "active": 1, "handover": 1, "resolved": 2, "opted_out": 1,
    }
    raw = json.dumps(data)
    for phone in ("9167021521", "9876543210", "9812345678", "9900112233"):
        assert phone not in raw
    assert data["items"][0]["phone_masked"].startswith("*")
    assert data["items"][0]["phone_masked"].endswith("33")  # newest first

    def awbs(**params):
        resp = client.get("/api/ops/conversations", params=params)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        return [i["awb"] for i in body["items"]], body

    items, body = awbs(view="active")
    assert items == ["DLVACT0000001"]
    assert body["counts"]["all"] == 4  # global counts regardless of view

    items, body = awbs(view="handover")
    assert items == ["DLVHAN0000003"]
    item = body["items"][0]
    assert item["status"] == "handed_over"
    assert item["outcome"] == "handover"
    assert item["human_takeover"] is True
    assert item["takeover_by"] == "auto"
    assert item["handover_reason"] == "unclear_twice"
    assert item["reminder"]["status"] == "cancelled"

    items, _ = awbs(view="resolved")
    assert set(items) == {"DLVRES0000002", "DLVOPT0000004"}
    items, _ = awbs(view="opted_out")
    assert items == ["DLVOPT0000004"]

    # Search: name (case-insensitive, trimmed), phone, AWB fragment, NDR id.
    for q, expected in [
        ("  kavya ", "DLVACT0000001"),
        ("9876543210", "DLVRES0000002"),
        ("DLVHAN", "DLVHAN0000003"),
        ("NDR-DLVOPT0000004", "DLVOPT0000004"),
    ]:
        items, body = awbs(q=q)
        assert items == [expected], q
        assert body["total"] == 1
    items, body = awbs(q="nobody-matches-this")
    assert items == []
    assert body["total"] == 0
    assert body["counts"]["all"] == 4
    items, body = awbs(view="active", q="rohan")
    assert items == []
    assert body["total"] == 0

    # Status filter
    items, _ = awbs(status="awaiting_customer")
    assert items == ["DLVACT0000001"]
    items, _ = awbs(status="resolved")
    assert items == ["DLVRES0000002"]
    assert client.get("/api/ops/conversations", params={"status": "bogus"}).status_code == 422

    # Paging
    page1 = client.get("/api/ops/conversations", params={"limit": 2, "offset": 0}).json()
    page2 = client.get("/api/ops/conversations", params={"limit": 2, "offset": 2}).json()
    assert page1["total"] == page2["total"] == 4
    assert len(page1["items"]) == len(page2["items"]) == 2
    ids1 = {i["id"] for i in page1["items"]}
    ids2 = {i["id"] for i in page2["items"]}
    assert ids1.isdisjoint(ids2)
    assert page1["limit"] == 2 and page2["offset"] == 2

    # Bad params
    assert client.get("/api/ops/conversations", params={"view": "nope"}).status_code == 422
    assert client.get("/api/ops/conversations", params={"limit": 0}).status_code == 422
    assert client.get("/api/ops/conversations", params={"limit": 500}).status_code == 422
    assert client.get("/api/ops/conversations", params={"offset": -1}).status_code == 422

    # Draft / pending job indicators on inbox rows
    with env.sessions() as db:
        conv = db.scalar(select(Conversation).where(Conversation.awb == "DLVACT0000001"))
        conv.draft_json = {"kind": "reattempt", "date": "2026-12-25", "slot": "morning", "awaiting": "confirm"}
        db.add(WriteJob(
            awb=conv.awb, action="reattempt", payload_json={"date": "2026-12-25", "slot": "morning"},
            idempotency_key="idem-active-1", conversation_id=conv.id, ndr_id=conv.ndr_id,
            status="pending", attempts=0, max_attempts=3, created_at=NOW0, updated_at=NOW0,
        ))
        db.commit()
    items, body = awbs(view="active")
    active = body["items"][0]
    assert active["has_draft"] is True
    assert active["draft_kind"] == "reattempt"
    assert active["draft_awaiting"] == "confirm"
    assert active["pending_jobs"] == 1


# ========================================================== create from AWB
def test_create_from_awb_detail_and_idempotency(env):
    _add_in_tms(
        env, "DLVOPS0000001", name="Meera Nair", phone="9123456780",
        pincode="400021", line1="12 Sea View", city="Mumbai",
    )
    app, client = env.build()
    login(client)

    resp = _create(client, "DLVOPS0000001")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["created"] is True
    conv = body["conversation"]
    cid = conv["id"]
    assert conv["awb"] == "DLVOPS0000001"
    assert conv["status"] == "awaiting_customer"
    assert conv["outcome"] is None
    assert conv["language"] == "en"
    assert conv["customer_name"] == "Meera Nair"
    assert conv["phone_masked"] == "********80"
    assert conv["city"] == "Mumbai"
    assert conv["pincode"] == "400021"
    assert conv["cod_amount"] == 399
    assert conv["brand"] == "Wakefit"
    assert conv["first_contacted_at"] is not None

    ndr = body["ndr"]
    assert ndr["ndr_id"] == "NDR-DLVOPS0000001"
    assert ndr["address_city"] == "Mumbai"
    assert ndr["address_pincode"] == "400021"
    assert ndr["phone_masked"] == "********80"
    assert ndr["tms_status"] == "open"
    assert "customer_phone" not in ndr and "phone" not in ndr

    assert len(body["messages"]) == 1
    opening = body["messages"][0]
    assert opening["role"] == "agent"
    assert opening["template_id"]
    assert opening["body"]
    assert body["draft"] is None
    assert body["jobs"] == []
    assert body["reminder"]["status"] == "scheduled"
    assert body["reminder"]["due_at"] is not None

    events = [e["event"] for e in body["timeline"]]
    assert "conversation.started" in events
    assert "agent.message" in events
    assert "ndr.ingested" in events
    # The detail timeline is the full AWB audit trail, ordered oldest first.
    times = [e["at"] for e in body["timeline"]]
    assert times == sorted(times)

    expected_url = f"/chat/{cid}#t={chat_token(cid, app.state.settings)}"
    assert body["chat_url"] == expected_url

    # PII: raw phone never appears in any API payload.
    assert "9123456780" not in resp.text
    assert "9123456780" not in client.get(f"/api/ops/conversations/{cid}").text

    # Idempotent: posting the same AWB again returns the same conversation.
    again = _create(client, "DLVOPS0000001").json()
    assert again["created"] is False
    assert again["conversation"]["id"] == cid
    assert len(again["messages"]) == 1
    with env.sessions() as db:
        assert db.scalar(select(func.count(Conversation.id))) == 1
        assert db.scalar(select(func.count(Message.id))) == 1
        existing_conv = db.get(Conversation, cid)
        assert existing_conv.tms_api_key is None  # ops-created chats never store the env key

    # Detail endpoint matches and 404s sensibly.
    detail = client.get(f"/api/ops/conversations/{cid}").json()
    assert detail["conversation"]["id"] == cid
    assert detail["chat_url"] == expected_url
    assert client.get("/api/ops/conversations/999999").status_code == 404


def test_create_from_awb_errors(env):
    app, client = env.build()
    login(client)

    # Unknown AWB in the TMS
    resp = _create(client, "DLVUNKNOWN0001")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "No NDR found for this AWB"

    # Validation
    assert _create(client, "").status_code == 422
    assert _create(client, "   ").status_code == 422
    assert client.post("/api/ops/conversations", json={}).status_code == 422

    # A closed NDR still opens a conversation and records its TMS status.
    _add_in_tms(env, "DLVCLOSED0001", name="Closed NDR")
    env.fake.ndr_status["NDR-DLVCLOSED0001"] = "closed"
    resp = _create(client, "DLVCLOSED0001")
    assert resp.status_code == 200
    assert resp.json()["ndr"]["tms_status"] == "closed"

    # Missing server TMS key -> 503
    _app2, client2 = env.build(tms_api_key="")
    login(client2)
    _add_in_tms(env, "DLVNOKEY00001")
    resp = _create(client2, "DLVNOKEY00001")
    assert resp.status_code == 503
    assert "TMS_API_KEY" in resp.json()["detail"]

    # Upstream 5xx -> 502 (no retry wait in tests)
    _app3, client3 = env.build(
        tms_max_retries=0, tms_backoff_base_seconds=0.0, tms_backoff_max_seconds=0.0
    )
    login(client3)
    _add_in_tms(env, "DLVFAULT00001")
    env.fake.fault("GET", "/v1/ndr", status=500, times=1, query={"awb": "DLVFAULT00001"})
    resp = _create(client3, "DLVFAULT00001")
    assert resp.status_code == 502
    assert "TMS unavailable" in resp.json()["detail"]

    # TMS auth rejection -> 502 with a safe message; never echoes the key
    env.fake.fault("GET", "/v1/ndr", status=401, times=1, query={"awb": "DLVFAULT00001"},
                   body={"error": {"code": "UNAUTHORIZED", "message": "bad key"}})
    resp = _create(client3, "DLVFAULT00001")
    assert resp.status_code == 502
    assert "rejected the server API key" in resp.json()["detail"]
    assert "tms_" not in resp.text

    # Nothing was created for the failures
    with env.sessions() as db:
        awbs = set(db.scalars(select(Conversation.awb)).all())
    assert "DLVFAULT00001" not in awbs
    assert "DLVNOKEY00001" not in awbs


# ================================================= takeover + human replies
def test_takeover_clears_draft_cancels_reminder_and_blocks_second_operator(env):
    _add_in_tms(env, "DLVTAKE000001", name="Neha Gupta", phone="9345678901")
    app, client = env.build()
    login(client)
    created = _create(client, "DLVTAKE000001").json()
    cid = created["conversation"]["id"]

    # Simulate a pending draft before takeover.
    with env.sessions() as db:
        conv = db.get(Conversation, cid)
        conv.draft_json = {"kind": "reattempt", "date": "2026-12-25", "slot": "morning", "awaiting": "confirm"}
        db.commit()

    resp = client.post(f"/api/ops/conversations/{cid}/takeover")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["changed"] is True
    conv = body["conversation"]
    assert conv["status"] == "handed_over"
    assert conv["outcome"] == "handover"
    assert conv["handover_reason"] == "ops_takeover"
    assert conv["human_takeover"] is True
    assert conv["takeover_by"] == OPS_USER
    assert conv["takeover_at"] is not None
    assert conv["draft_kind"] is None
    assert body["draft"] is None
    assert body["reminder"]["status"] == "cancelled"
    assert body["reminder"]["note"] == f"ops_takeover:{OPS_USER}"

    takeovers = [e for e in body["timeline"] if e["event"] == "ops.takeover"]
    assert len(takeovers) == 1
    assert takeovers[0]["actor"] == "ops"
    assert takeovers[0]["meta"]["operator"] == OPS_USER
    assert takeovers[0]["meta"]["previous_status"] == "awaiting_customer"
    assert "claimed_handover" in takeovers[0]["meta"]
    assert takeovers[0]["detail"]  # no customer body in timeline

    # Same operator again: idempotent, no duplicate timeline event or message.
    again = client.post(f"/api/ops/conversations/{cid}/takeover").json()
    assert again["changed"] is False
    assert len([e for e in again["timeline"] if e["event"] == "ops.takeover"]) == 1
    assert len(again["messages"]) == len(body["messages"])

    # Unknown conversation -> 404
    assert client.post("/api/ops/conversations/999999/takeover").status_code == 404

    # Second operator cannot reply or take over via the service layer.
    with env.sessions() as db:
        with pytest.raises(OpsConflict):
            takeover_conversation(db, cid, operator="other-operator", now=NOW0)
        with pytest.raises(OpsConflict):
            send_operator_message(db, cid, "hi from intruder", operator="other-operator", now=NOW0)
        with pytest.raises(OpsNotFound):
            takeover_conversation(db, 999999, operator="other-operator", now=NOW0)
        # Same operator service call is idempotent too.
        _conv, changed = takeover_conversation(db, cid, operator=OPS_USER, now=NOW0)
        assert changed is False
        # The owner can still reply.
        msg = send_operator_message(db, cid, "  Hello from support  ", operator=OPS_USER, now=NOW0)
        assert msg.role == "ops"
        assert msg.body == "Hello from support"
        db.commit()


def test_ops_reply_appends_human_message_without_timeline_body_leak(env):
    _add_in_tms(env, "DLVREPLY00001", name="Arjun Patel", phone="9456789012")
    app, client = env.build()
    login(client)
    cid = _create(client, "DLVREPLY00001").json()["conversation"]["id"]

    # Replying before takeover is refused.
    resp = client.post(f"/api/ops/conversations/{cid}/reply", json={"text": "Hello there"})
    assert resp.status_code == 409
    assert "Take over" in resp.json()["detail"]

    # Blank / oversized replies are refused.
    client.post(f"/api/ops/conversations/{cid}/takeover")
    assert client.post(f"/api/ops/conversations/{cid}/reply", json={"text": ""}).status_code == 422
    assert client.post(f"/api/ops/conversations/{cid}/reply", json={"text": "   "}).status_code == 422
    assert client.post(f"/api/ops/conversations/{cid}/reply", json={"text": "x" * 4001}).status_code == 422

    secret_reply = "Namaste Arjun, aapka reattempt kal subah schedule ho jayega. Support team."
    resp = client.post(f"/api/ops/conversations/{cid}/reply", json={"text": secret_reply})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    msg = body["message"]
    assert msg["role"] == "ops"
    assert msg["body"] == secret_reply
    assert msg["template_id"] is None
    assert msg["id"] > 0

    detail = client.get(f"/api/ops/conversations/{cid}").json()
    roles = [m["role"] for m in detail["messages"]]
    assert roles == ["agent", "ops"]
    assert detail["timeline"][-1]["event"] == "ops.message"
    assert detail["timeline"][-1]["actor"] == "ops"
    assert detail["timeline"][-1]["meta"]["operator"] == OPS_USER
    assert str(len(secret_reply)) in detail["timeline"][-1]["detail"]
    # The reply body is in the transcript only, never in the audit timeline.
    assert secret_reply not in json.dumps(detail["timeline"])

    # Customer message after takeover: stored, agent stays silent.
    tok = chat_token(cid, app.state.settings)
    before_agent = len([m for m in detail["messages"] if m["role"] == "agent"])
    chat = client.post(
        f"/api/chat/conversations/{cid}/messages",
        headers={"X-Chat-Token": tok},
        json={"text": "kal subah"},
    )
    assert chat.status_code == 200
    assert chat.json()["silent"] is True
    assert chat.json()["reply"] is None
    assert chat.json()["status"] == "handed_over"
    after = client.get(f"/api/ops/conversations/{cid}").json()
    assert [m["role"] for m in after["messages"]] == ["agent", "ops", "customer"]
    assert len([m for m in after["messages"] if m["role"] == "agent"]) == before_agent
    assert not env.fake.write_requests()  # no TMS write from agent after takeover
    assert client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": tok}).json()["can_send"] is True


def test_takeover_edge_cases_auto_handover_resolved_and_opted_out(env):
    with env.sessions() as db:
        # Auto-handover thread: operator claims it, original reason preserved.
        _, c_auto = make_conversation(db, env.fake, "DLVEHG0000001", name="Auto Handover")
        handover(db, c_auto, reason="unclear_twice", now=NOW0)
        # Already resolved thread: takeover preserves the final outcome.
        _, c_res = make_conversation(db, env.fake, "DLVEHG0000002", name="Resolved Case")
        c_res.status = "resolved"
        c_res.outcome = "reattempt"
        c_res.resolved_at = NOW0
        # Opted-out thread: takeover and replies are permanently blocked.
        _, c_opt = make_conversation(db, env.fake, "DLVEHG0000003", name="Opted Out")
        c_opt.status = "opted_out"
        c_opt.outcome = "opt_out"
        db.commit()
        ids = (c_auto.id, c_res.id, c_opt.id)

    app, client = env.build()
    login(client)

    auto = client.post(f"/api/ops/conversations/{ids[0]}/takeover").json()
    assert auto["changed"] is True
    c = auto["conversation"]
    assert c["status"] == "handed_over"
    assert c["outcome"] == "handover"
    assert c["takeover_by"] == OPS_USER
    assert c["handover_reason"] == "unclear_twice"  # original reason preserved
    ev = [e for e in auto["timeline"] if e["event"] == "ops.takeover"][-1]
    assert ev["meta"]["claimed_handover"] is True
    assert client.post(f"/api/ops/conversations/{ids[0]}/reply", json={"text": "Hi, support here."}).status_code == 200

    res = client.post(f"/api/ops/conversations/{ids[1]}/takeover").json()
    assert res["changed"] is True
    c = res["conversation"]
    assert c["status"] == "resolved"
    assert c["outcome"] == "reattempt"
    assert c["human_takeover"] is True
    assert c["takeover_by"] == OPS_USER
    assert c["handover_reason"] == "ops_takeover"
    assert client.post(f"/api/ops/conversations/{ids[1]}/reply", json={"text": "Closing note."}).status_code == 200

    assert client.post(f"/api/ops/conversations/{ids[2]}/takeover").status_code == 409
    assert client.post(f"/api/ops/conversations/{ids[2]}/reply", json={"text": "hello"}).status_code == 409
    detail = client.get(f"/api/ops/conversations/{ids[2]}").json()
    assert detail["conversation"]["human_takeover"] is False
    assert detail["timeline"][-1]["event"] != "ops.takeover"

    # Opted-out inbox view count stays correct
    data = client.get("/api/ops/conversations", params={"view": "opted_out"}).json()
    assert [i["id"] for i in data["items"]] == [ids[2]]


# ================================================================== chat API
def test_chat_api_tokens_and_validation(env):
    _add_in_tms(env, "DLVCHAT000001", name="Priya Sen", phone="9234567890")
    app, client = env.build()
    settings = app.state.settings
    tok = chat_token(1, settings)
    login(client)
    cid = _create(client, "DLVCHAT000001").json()["conversation"]["id"]
    tok = chat_token(cid, settings)
    other_tok = chat_token(cid + 1, settings)

    assert client.get(f"/api/chat/conversations/{cid}").status_code == 403
    assert client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": "nope"}).status_code == 403
    assert client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": other_tok}).status_code == 403
    assert client.post(
        f"/api/chat/conversations/{cid}/messages", json={"text": "hi"}
    ).status_code == 403
    assert client.post(
        f"/api/chat/conversations/{cid}/messages", headers={"X-Chat-Token": other_tok}, json={"text": "hi"}
    ).status_code == 403
    # A validly signed token for an id that does not exist -> 404, not 403.
    missing = 987654
    assert client.get(
        f"/api/chat/conversations/{missing}",
        headers={"X-Chat-Token": chat_token(missing, settings)},
    ).status_code == 404

    got = client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": tok})
    assert got.status_code == 200
    state = got.json()
    assert set(state) == {
        "conversation_id", "status", "outcome", "language", "human_takeover",
        "handover", "can_send", "messages",
    }
    assert state["conversation_id"] == cid
    assert state["can_send"] is True
    assert state["human_takeover"] is False
    assert state["handover"] is False
    assert state["status"] == "awaiting_customer"
    assert len(state["messages"]) == 1
    assert set(state["messages"][0]) == {"id", "role", "body", "language", "created_at"}
    # Chat link never requires ops auth and leaks nothing about PII or keys.
    assert "9234567890" not in got.text
    assert "Priya Sen" not in json.dumps(state)

    # Message validation
    assert client.post(
        f"/api/chat/conversations/{cid}/messages", headers={"X-Chat-Token": tok}, json={"text": ""}
    ).status_code == 422
    assert client.post(
        f"/api/chat/conversations/{cid}/messages", headers={"X-Chat-Token": tok}, json={"text": "x" * 4001}
    ).status_code == 422
    assert client.post(
        f"/api/chat/conversations/{cid}/messages", headers={"X-Chat-Token": tok}, json={}
    ).status_code == 422


def test_chat_full_flow_refund_draft_confirm_and_closed(env):
    awb = "DLVCHAT000002"
    _add_in_tms(env, awb, name="Rakesh Kumar", phone="9345000111")
    app, client = env.build()
    settings = app.state.settings
    login(client)
    cid = _create(client, awb).json()["conversation"]["id"]
    headers = {"X-Chat-Token": chat_token(cid, settings)}

    # 1) Local safety refusal (no promise, no TMS write)
    r1 = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "refund chahiye"})
    assert r1.status_code == 200, r1.text
    p1 = r1.json()
    assert p1["silent"] is False
    assert p1["template"] == "refund_decline"
    assert p1["status"] == "awaiting_customer"
    assert p1["outcome"] is None
    assert not env.fake.write_requests()

    # 2) Reattempt choice -> confirmation asked, nothing written yet
    r2 = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "kal subah"})
    assert r2.status_code == 200
    p2 = r2.json()
    assert p2["silent"] is False
    assert p2["reply"]
    assert not env.fake.write_requests()
    detail = client.get(f"/api/ops/conversations/{cid}").json()
    assert detail["draft"]["kind"] == "reattempt"
    assert detail["draft"]["awaiting"] == "confirm"
    assert detail["draft"]["date"] == "2026-12-25"  # tomorrow (Fri), IST
    assert detail["draft"]["slot"] == "morning"

    # 3) Confirm -> job created with own key, executed once, outcome resolved
    r3 = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "haan"})
    assert r3.status_code == 200
    p3 = r3.json()
    assert p3["silent"] is False
    assert p3["template"] == "confirmed_reattempt"
    assert p3["status"] == "resolved"
    assert p3["outcome"] == "reattempt"
    writes = env.fake.write_requests("reattempt", awb=awb)
    assert len(writes) == 1
    assert writes[0]["json"]["date"] == "2026-12-25"
    assert writes[0]["json"]["slot"] == "morning"
    assert writes[0]["headers"].get("idempotency-key")

    detail = client.get(f"/api/ops/conversations/{cid}").json()
    assert detail["draft"] is None
    assert len(detail["jobs"]) == 1
    job = detail["jobs"][0]
    assert job["action"] == "reattempt"
    assert job["status"] == "confirmed"
    assert job["attempts"] == 1
    assert job["idempotency_key"] == writes[0]["headers"]["idempotency-key"]
    assert job["confirmed_at"] is not None

    # 4) Closed: UI cannot send, API silently ignores further text
    state = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()
    assert state["can_send"] is False
    assert state["status"] == "resolved"
    assert state["outcome"] == "reattempt"
    msg_count = len(state["messages"])
    r4 = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "hello?"})
    assert r4.status_code == 200
    assert r4.json()["silent"] is True
    assert r4.json()["outcome"] == "reattempt"
    assert len(env.fake.write_requests("reattempt", awb=awb)) == 1
    after = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()
    # Only the customer's new message was stored; no new agent reply was generated.
    assert len(after["messages"]) == msg_count + 1
    assert after["messages"][-1]["role"] == "customer"


def test_chat_stop_is_handled_once_and_chat_closes(env):
    awb = "DLVCHAT000003"
    _add_in_tms(env, awb, name="Sneha Rao", phone="9456000222")
    app, client = env.build()
    headers = {"X-Chat-Token": chat_token(1, app.state.settings)}
    login(client)
    cid = _create(client, awb).json()["conversation"]["id"]
    headers = {"X-Chat-Token": chat_token(cid, app.state.settings)}

    first = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "STOP"})
    assert first.status_code == 200
    p = first.json()
    assert p["template"] == "confirmed_optout"
    assert p["silent"] is False
    assert p["status"] == "opted_out"
    assert p["outcome"] == "opt_out"
    write_calls = env.fake.write_requests("opt-out", awb=awb)
    assert len(write_calls) == 1
    assert write_calls[0]["headers"].get("idempotency-key")

    state = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()
    assert state["can_send"] is False
    assert state["status"] == "opted_out"
    assert state["outcome"] == "opt_out"

    # Repeated STOP and later messages produce silence and no second TMS write.
    for text in ("STOP", "hello", "kal subah"):
        again = client.post(f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": text})
        assert again.status_code == 200
        assert again.json()["silent"] is True
        assert again.json()["reply"] is None
    assert len(env.fake.write_requests("opt-out", awb=awb)) == 1
    with env.sessions() as db:
        opt_msgs = db.scalar(
            select(func.count(Message.id)).where(
                Message.conversation_id == cid, Message.template_id == "confirmed_optout"
            )
        )
        assert opt_msgs == 1
        rem = db.scalar(select(Reminder).where(Reminder.conversation_id == cid))
        assert rem.status == "cancelled"


def test_chat_message_without_tms_key_returns_503(env):
    app, client = env.build(tms_api_key="")
    with env.sessions() as db:
        _, conv = make_conversation(db, env.fake, "DLVCHAT000004", name="No Key")
        cid = conv.id
    tok = chat_token(cid, app.state.settings)
    before = len(client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": tok}).json()["messages"])
    resp = client.post(
        f"/api/chat/conversations/{cid}/messages", headers={"X-Chat-Token": tok}, json={"text": "kal subah"}
    )
    assert resp.status_code == 503
    assert "No TMS API key" in resp.json()["detail"]
    after = client.get(f"/api/chat/conversations/{cid}", headers={"X-Chat-Token": tok}).json()
    assert len(after["messages"]) == before


class _ExplodingExtractor(BaseExtractor):
    name = "exploding"

    def extract(self, masked_text, *, language="en", today=None, reason_code="", context=None):
        raise RuntimeError("SECRET-INTERNAL-DETAIL should never reach the client")


def test_chat_unexpected_error_is_500_without_leaking_details(env):
    _add_in_tms(env, "DLVCHAT000005", name="Boom Case", phone="9456000333")
    app, client = env.build(extractor=_ExplodingExtractor())
    login(client)
    cid = _create(client, "DLVCHAT000005").json()["conversation"]["id"]
    headers = {"X-Chat-Token": chat_token(cid, app.state.settings)}

    resp = client.post(
        f"/api/chat/conversations/{cid}/messages", headers=headers, json={"text": "zzz qqq random"}
    )
    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal error while handling the message"}
    assert "SECRET-INTERNAL-DETAIL" not in resp.text
    # The failed turn was rolled back: no customer message was persisted.
    state = client.get(f"/api/chat/conversations/{cid}", headers=headers).json()
    assert [m["role"] for m in state["messages"]] == ["agent"]
    assert state["status"] == "awaiting_customer"


# ================================================================== timeline
def test_timeline_api_filters_by_awb_and_orders_events(env):
    for awb in ("DLVTL00000001", "DLVTL00000002"):
        _add_in_tms(env, awb, name="Timeline User")
    app, client = env.build()
    login(client)
    c1 = _create(client, "DLVTL00000001").json()["conversation"]["id"]
    c2 = _create(client, "DLVTL00000002").json()["conversation"]["id"]
    client.post(f"/api/ops/conversations/{c1}/takeover")
    client.post(f"/api/ops/conversations/{c1}/reply", json={"text": "Timeline reply body"})

    one = client.get("/api/ops/timeline", params={"awb": "DLVTL00000001"})
    assert one.status_code == 200
    body = one.json()
    assert body["awb"] == "DLVTL00000001"
    events = body["events"]
    assert events and all(e["meta"] is not None for e in events)
    names = [e["event"] for e in events]
    assert "conversation.started" in names
    assert names.index("ops.takeover") < names.index("ops.message")
    assert [e["at"] for e in events] == sorted(e["at"] for e in events)
    assert "Timeline reply body" not in json.dumps(events)

    two = client.get("/api/ops/timeline", params={"awb": "DLVTL00000002"}).json()
    assert "ops.takeover" not in [e["event"] for e in two["events"]]

    recent = client.get("/api/ops/timeline", params={"limit": 5}).json()
    assert recent["awb"] is None
    assert len(recent["events"]) == 5
    # Global view is newest first (or equal timestamps by descending id).
    ats = [e["at"] for e in recent["events"]]
    assert ats == sorted(ats, reverse=True)

    nothing = client.get("/api/ops/timeline", params={"awb": "DLVNOPE"}).json()
    assert nothing == {"awb": "DLVNOPE", "events": []}
    blank = client.get("/api/ops/timeline", params={"awb": "   ", "limit": 5}).json()
    assert blank["awb"] is None and len(blank["events"]) == 5

    assert client.get("/api/ops/timeline", params={"limit": 0}).status_code == 422
    assert client.get("/api/ops/timeline", params={"limit": 501}).status_code == 422
    assert client.get("/api/ops/timeline").status_code == 200


# ===================================================== pages + security headers
def _assert_security_headers(resp, *, csp: bool, no_store: bool = True):
    headers = {k.lower(): v for k, v in resp.headers.items()}
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("referrer-policy") == "no-referrer"
    if csp:
        policy = headers.get("content-security-policy", "")
        assert "default-src 'self'" in policy
        assert "script-src 'self'" in policy
        assert "style-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy
        assert "unsafe-inline" not in policy
        assert "unsafe-eval" not in policy
    if no_store:
        assert headers.get("cache-control") == "no-store"


def test_static_pages_are_served_with_security_headers(env):
    _add_in_tms(env, "DLVPAGE000001", name="Page User")
    app, client = env.build()
    login(client)
    cid = _create(client, "DLVPAGE000001").json()["conversation"]["id"]

    chat_home = client.get("/chat")
    assert chat_home.status_code == 200
    assert 'id="chat-app"' in chat_home.text
    assert "/static/chat.js" in chat_home.text
    assert "/static/common.js" in chat_home.text
    assert "Page User" not in chat_home.text
    _assert_security_headers(chat_home, csp=True)

    chat_conv = client.get(f"/chat/{cid}")
    assert chat_conv.status_code == 200
    assert chat_conv.text == chat_home.text
    token = chat_token(cid, app.state.settings)
    assert token not in chat_conv.text
    _assert_security_headers(chat_conv, csp=True)

    _app_anon, anon = env.build()
    login_page = anon.get("/ops/login")
    assert login_page.status_code == 200
    assert 'method="post"' in login_page.text
    assert 'action="/ops/login"' in login_page.text
    assert "/static/style.css" in login_page.text
    _assert_security_headers(login_page, csp=True)

    ops_home = client.get("/ops")
    assert ops_home.status_code == 200
    assert "/static/ops.js" in ops_home.text
    assert 'id="metrics-cards"' in ops_home.text
    assert 'id="conv-list"' in ops_home.text
    assert 'id="section-timeline"' in ops_home.text
    _assert_security_headers(ops_home, csp=True)

    for path, ctype in [
        ("/static/style.css", "text/css"),
        ("/static/common.js", "javascript"),
        ("/static/chat.js", "javascript"),
        ("/static/ops.js", "javascript"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert ctype in resp.headers["content-type"]
        _assert_security_headers(resp, csp=True, no_store=False)
        assert len(resp.text) > 100

    # API responses carry no-store and the security headers too.
    me = client.get("/api/ops/me")
    _assert_security_headers(me, csp=True)
    api_403 = client.get(f"/api/chat/conversations/{cid}")
    assert api_403.status_code == 403
    _assert_security_headers(api_403, csp=True)

    # Unauthenticated ops redirect is not cached either.
    _app_anon2, anon2 = env.build()
    redirect = anon2.get("/ops", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/ops/login"
    _assert_security_headers(redirect, csp=True)


def test_csp_compliance_no_inline_script_style_or_handlers():
    pages = ["chat.html", "ops.html", "ops_login.html"]
    for name in pages:
        html = (STATIC / name).read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.I), name
        assert not re.search(r"\sstyle\s*=", html, re.I), name
        assert not re.search(r"\son[a-z]+\s*=", html, re.I), name
        assert "javascript:" not in html.lower(), name
        # Every referenced static asset exists.
        for ref in re.findall(r'(?:src|href)="(/static/[^"]+)"', html):
            assert (STATIC / ref.split("/static/", 1)[1]).is_file(), ref
    for js in ("common.js", "chat.js", "ops.js"):
        code = (STATIC / js).read_text(encoding="utf-8")
        assert "innerHTML" not in code, js
        assert "outerHTML" not in code, js
        assert "insertAdjacentHTML" not in code, js
        assert "document.write" not in code, js
        assert "eval(" not in code, js
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "url(" not in css.lower()  # no external fetches from CSS
    chat_js = (STATIC / "chat.js").read_text(encoding="utf-8")
    assert "X-Chat-Token" in chat_js
    assert "Support agent" in chat_js
    assert "location.hash" in chat_js
    ops_js = (STATIC / "ops.js").read_text(encoding="utf-8")
    for needle in ("/api/ops/metrics", "/takeover", "/reply", "/api/ops/timeline", "/api/ops/conversations"):
        assert needle in ops_js
