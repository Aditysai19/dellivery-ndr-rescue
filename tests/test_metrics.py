"""Pilot metrics (M4): contacted, contact SLA, rescued vs resolved, time, AI cost."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.ingest import upsert_ndr
from app.llm.base import BaseExtractor, Extraction
from app.llm.gemini import GeminiExtractor
from app.metrics import compute_metrics
from app.models import Conversation, TimelineEvent
from app.timeline import add_event
from tests.part2_helpers import (
    NOW0,
    TEST_SECRET,
    at,
    fake_client,
    make_conversation,
    make_settings,
    say,
)
from tests.part3_helpers import make_env, login

GEMINI_KEY = "fake-gemini-key-0123456789"


@pytest.fixture
def env():
    e = make_env()
    yield e
    e.close()


def _row(
    db,
    fake,
    awb: str,
    *,
    first_seen=NOW0,
    contacted_at=NOW0,
    status: str = "new",
    outcome: str | None = None,
    resolved_at=None,
    human_takeover: bool = False,
    takeover_by: str | None = None,
) -> Conversation:
    """Insert one NDR + conversation row with exact timestamps for metric math."""
    raw, _ship = fake.add_shipment(
        awb, ndr_id=f"NDR-{awb}", name=f"User {awb[-2:]}", phone="9000000000"
    )
    ndr, _created = upsert_ndr(db, raw, now=first_seen)
    conv = Conversation(
        ndr_id=ndr.ndr_id,
        awb=awb,
        brand=ndr.brand,
        reason_code=ndr.reason_code,
        language="en",
        status=status,
        outcome=outcome,
        human_takeover=human_takeover,
        takeover_by=takeover_by,
        created_at=first_seen,
        updated_at=first_seen,
        first_contacted_at=contacted_at,
        resolved_at=resolved_at,
        closed_at=resolved_at,
    )
    db.add(conv)
    db.flush()
    return conv


def _minutes(n: int):
    return NOW0 + timedelta(minutes=n)


# --------------------------------------------------------------- empty state
def test_metrics_empty_database_and_endpoint_matches_service(env):
    app, client = env.build()
    login(client)
    resp = client.get("/api/ops/metrics")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    m = resp.json()

    assert m["total_conversations"] == 0
    assert m["contacted"] == 0
    assert m["contacted_within_sla"] == 0
    assert m["contact_sla_pct"] == 0.0
    assert m["contact_sla_target_minutes"] == 30
    assert m["rescued"] == 0
    assert m["rescued_pct"] == 0.0
    assert m["resolved"] == 0
    assert m["resolved_pct"] == 0.0
    assert m["handed_over"] == 0
    assert m["by_outcome"] == {}
    assert m["time_to_resolve"] == {
        "samples": 0, "median_minutes": None, "p90_minutes": None, "average_minutes": None,
    }
    assert m["time_to_contact"] == {
        "samples": 0, "median_minutes": None, "p90_minutes": None, "average_minutes": None,
    }

    llm = m["llm"]
    assert llm["calls"] == 0
    assert llm["tokens_in"] == 0 and llm["tokens_out"] == 0
    assert llm["notional_usd"] == 0.0
    assert llm["notional_cost_inr"] == 0.0
    assert llm["actual_cost_inr"] == 0.0
    assert llm["notional_cost_per_rescued_inr"] is None
    assert llm["actual_cost_per_rescued_inr"] is None
    assert llm["free_tier"] is True
    assert llm["price_input_usd_per_million"] == 0.10
    assert llm["price_output_usd_per_million"] == 0.40
    assert llm["usd_inr_rate"] == 88.0

    assert m["generated_at"] == "2026-12-24T06:30:00Z"
    assert set(m["definitions"]) == {
        "contacted", "contact_sla", "rescued", "rescued_pct", "resolved",
        "time_to_resolve", "cost",
    }
    assert "30 min" in m["definitions"]["contact_sla"]
    assert "Rs 0" in m["definitions"]["cost"]

    with env.sessions() as db:
        direct = compute_metrics(db, app.state.settings, now=NOW0)
    assert m == direct


# ----------------------------------------------------- counts, SLA and timing
def test_metrics_counts_sla_rescue_resolve_and_time(env):
    with env.sessions() as db:
        # A: on-time contact, rescued reattempt, resolve 20 min
        _row(db, env.fake, "DLVMET0000001", status="resolved", outcome="reattempt", resolved_at=_minutes(20))
        # B: first seen 45 min earlier, contacted NOW -> late contact; resolve 90 min from first seen
        _row(
            db, env.fake, "DLVMET0000002",
            first_seen=NOW0 - timedelta(minutes=45), contacted_at=NOW0,
            status="resolved", outcome="address_update", resolved_at=_minutes(45),
        )
        # C: on-time, prepaid, 10 min
        _row(db, env.fake, "DLVMET0000003", status="resolved", outcome="prepaid", resolved_at=_minutes(10))
        # D: on-time, RTO -> resolved but NOT rescued, 30 min
        _row(db, env.fake, "DLVMET0000004", status="rto", outcome="rto", resolved_at=_minutes(30))
        # E: on-time, opt-out -> resolved but NOT rescued, 50 min
        _row(db, env.fake, "DLVMET0000005", status="opted_out", outcome="opt_out", resolved_at=_minutes(50))
        # F: on-time, handed over to a human -> neither rescued nor resolved outcome
        _row(
            db, env.fake, "DLVMET0000006", status="handed_over", outcome="handover",
            human_takeover=True, takeover_by="auto", resolved_at=None,
        )
        # G: never contacted -> excluded from contacted/rescued/resolved percentages
        _row(db, env.fake, "DLVMET0000007", status="new", contacted_at=None)
        db.commit()

    with env.sessions() as db:
        m = compute_metrics(db, make_settings(), now=NOW0)

    assert m["total_conversations"] == 7
    assert m["contacted"] == 6
    assert m["contacted_within_sla"] == 5  # everyone except B
    assert m["contact_sla_pct"] == 83.33
    assert m["contact_sla_target_minutes"] == 30

    assert m["rescued"] == 3  # A, B, C
    assert m["rescued_pct"] == 50.0  # 3 / 6 contacted
    assert m["resolved"] == 5  # A, B, C, D, E
    assert m["resolved_pct"] == 83.33  # 5 / 6 contacted (RTO/opt-out are resolved, not rescued)
    assert m["handed_over"] == 1
    assert m["by_outcome"] == {
        "address_update": 1,
        "handover": 1,
        "opt_out": 1,
        "prepaid": 1,
        "reattempt": 1,
        "rto": 1,
    }

    # Time to resolve measured from NDR first_seen_at to resolved_at.
    assert m["time_to_resolve"] == {
        "samples": 5, "median_minutes": 30.0, "p90_minutes": 90.0, "average_minutes": 40.0,
    }
    # Contact latency measured from NDR first_seen_at to first_contacted_at.
    assert m["time_to_contact"] == {
        "samples": 6, "median_minutes": 0.0, "p90_minutes": 45.0, "average_minutes": 7.5,
    }

    # No LLM calls recorded; notional cost is zero. 0/3 = 0.0, actual is free.
    assert m["llm"]["calls"] == 0
    assert m["llm"]["notional_cost_inr"] == 0.0
    assert m["llm"]["notional_cost_per_rescued_inr"] == 0.0
    assert m["llm"]["actual_cost_per_rescued_inr"] == 0.0


# --------------------------------------------------------------- LLM costing
def test_metrics_cost_with_recorded_llm_usage(env):
    app, client = env.build(
        llm_price_input_usd_per_million=1.0,
        llm_price_output_usd_per_million=2.0,
        usd_inr_rate=80.0,
    )
    with env.sessions() as db:
        _, conv = make_conversation(db, env.fake, "DLVCOST000001")
        # Take it through the real state machine: confirm a Friday morning reattempt.
        settings = make_settings()
        reply1 = say(db, conv, "kal subah", fake_client(env.fake), settings=settings)
        assert reply1.silent is False
        reply2 = say(db, conv, "haan", fake_client(env.fake), settings=settings)
        assert reply2.template == "confirmed_reattempt"
        assert conv.status == "resolved" and conv.outcome == "reattempt"

        awb = conv.awb
        usage_rows = [
            # 1M prompt + 0.5M output tokens -> 2.0 USD -> 160.0 INR
            ("llm.extract", {"usage": {"promptTokenCount": 1_000_000, "candidatesTokenCount": 500_000, "totalTokenCount": 1_500_000}}),
            # candidates/thoughts absent -> output from totalTokenCount - prompt
            ("llm.extract", {"usage": {"promptTokenCount": 2_000, "totalTokenCount": 2_500}}),
            # thoughts count as output tokens
            ("llm.extract", {"usage": {"promptTokenCount": 100, "candidatesTokenCount": 60, "thoughtsTokenCount": 40, "totalTokenCount": 200}}),
            # no totalTokenCount -> candidates + thoughts used directly
            ("llm.extract", {"usage": {"promptTokenCount": 50, "candidatesTokenCount": 25, "thoughtsTokenCount": 10}}),
            # no usage at all -> rules/failed call, not billable
            ("llm.extract", {"provider": "rules"}),
            # empty usage dict -> ignored
            ("llm.extract", {"usage": {}}),
            # non-LLM event carrying a usage-looking dict -> ignored
            ("agent.message", {"usage": {"promptTokenCount": 999_999}}),
        ]
        for event, meta in usage_rows:
            add_event(db, awb=awb, event=event, detail="test row", meta=meta, at=NOW0)
        db.commit()

    login(client)
    m = client.get("/api/ops/metrics").json()
    assert m["contacted"] == 1
    assert m["contacted_within_sla"] == 1
    assert m["rescued"] == 1
    assert m["rescued_pct"] == 100.0
    assert m["resolved"] == 1
    assert m["resolved_pct"] == 100.0
    assert m["time_to_resolve"]["samples"] == 1
    assert m["time_to_resolve"]["median_minutes"] == 0.0

    llm = m["llm"]
    assert llm["calls"] == 4
    assert llm["tokens_in"] == 1_002_150
    assert llm["tokens_out"] == 500_635
    expected_usd = 1_002_150 / 1e6 * 1.0 + 500_635 / 1e6 * 2.0  # 2.00342
    expected_inr = expected_usd * 80.0  # 160.2736
    assert llm["notional_usd"] == round(expected_usd, 6) == 2.00342
    assert llm["notional_cost_inr"] == round(expected_inr, 6) == 160.2736
    assert llm["actual_cost_inr"] == 0.0
    assert llm["notional_cost_per_rescued_inr"] == round(expected_inr / 1, 6) == 160.2736
    assert llm["actual_cost_per_rescued_inr"] == 0.0
    assert llm["price_input_usd_per_million"] == 1.0
    assert llm["price_output_usd_per_million"] == 2.0
    assert llm["usd_inr_rate"] == 80.0
    assert llm["free_tier"] is True


def test_metrics_cost_per_rescued_none_when_no_shipment_rescued(env):
    with env.sessions() as db:
        conv = _row(
            db, env.fake, "DLVCOST000002", status="opted_out", outcome="opt_out", resolved_at=_minutes(5)
        )
        add_event(
            db, awb=conv.awb, event="llm.extract", detail="gemini call", at=NOW0,
            meta={"provider": "gemini", "intent": "other",
                  "usage": {"promptTokenCount": 100_000, "candidatesTokenCount": 50_000}},
        )
        db.commit()

    with env.sessions() as db:
        m = compute_metrics(db, make_settings(), now=NOW0)

    assert m["rescued"] == 0
    assert m["resolved"] == 1  # opt-out counts as resolved, never as rescued
    llm = m["llm"]
    assert llm["calls"] == 1
    assert llm["tokens_in"] == 100_000
    assert llm["tokens_out"] == 50_000
    # 100k * 0.10/M + 50k * 0.40/M = 0.01 + 0.02 = 0.03 USD -> 2.64 INR at 88
    assert llm["notional_usd"] == 0.03
    assert llm["notional_cost_inr"] == 2.64
    assert llm["actual_cost_inr"] == 0.0
    assert llm["notional_cost_per_rescued_inr"] is None
    assert llm["actual_cost_per_rescued_inr"] is None


# ------------------------------------------------- usage recorded by the agent
class _UsageExtractor(BaseExtractor):
    name = "fake-gemini"

    def __init__(self) -> None:
        self.last_usage = None
        self.seen: list[str] = []

    def extract(self, masked_text, *, language="en", today=None, reason_code="", context=None):
        self.seen.append(masked_text)
        self.last_usage = {
            "promptTokenCount": 1000, "candidatesTokenCount": 200, "totalTokenCount": 1200,
        }
        return Extraction(intent="other")


def test_agent_records_llm_usage_metadata_without_prompt_text(env):
    with env.sessions() as db:
        _, conv = make_conversation(db, env.fake, "DLVUSE0000001", phone="9345678901")
        extractor = _UsageExtractor()
        reply = say(
            db, conv, "zzz qqq random 9345678901", fake_client(env.fake),
            extractor=extractor, settings=make_settings(), now=at(minutes=5),
        )
        assert reply.template == "retry_ask"
        assert len(extractor.seen) == 1
        assert "9345678901" not in extractor.seen[0]

        events = list(
            db.scalars(select(TimelineEvent).where(TimelineEvent.event == "llm.extract")).all()
        )
        assert len(events) == 1
        ev = events[0]
        assert ev.meta_json["provider"] == "fake-gemini"
        assert ev.meta_json["intent"] == "other"
        assert ev.meta_json["usage"] == {
            "promptTokenCount": 1000, "candidatesTokenCount": 200, "totalTokenCount": 1200,
        }
        assert "zzz qqq" not in json.dumps(ev.meta_json)
        assert "zzz qqq" not in (ev.detail or "")
        assert "9345678901" not in json.dumps(ev.meta_json)

        m = compute_metrics(db, make_settings(), now=at(minutes=5))
    assert m["llm"]["calls"] == 1
    assert m["llm"]["tokens_in"] == 1000
    assert m["llm"]["tokens_out"] == 200
    expected_usd = 1000 / 1e6 * 0.10 + 200 / 1e6 * 0.40  # 0.00018
    assert m["llm"]["notional_usd"] == 0.00018
    assert m["llm"]["notional_cost_inr"] == round(expected_usd * 88.0, 6) == 0.01584
    assert m["llm"]["notional_cost_per_rescued_inr"] is None  # nothing rescued yet
    assert m["llm"]["actual_cost_per_rescued_inr"] is None


# ----------------------------------------------- gemini usage is per-call only
def _gemini_transport(responses: list[httpx.Response]):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    return httpx.MockTransport(handler), calls


def _gemini_ok(usage: dict | None):
    payload: dict = {
        "candidates": [{"content": {"parts": [{"text": json.dumps({"intent": "other"})}]}}]
    }
    if usage is not None:
        payload["usageMetadata"] = usage
    return httpx.Response(200, json=payload)


def test_gemini_last_usage_resets_on_fallback_and_missing_usage():
    usage = {"promptTokenCount": 120, "candidatesTokenCount": 30, "totalTokenCount": 150}
    transport, calls = _gemini_transport([
        _gemini_ok(usage),
        httpx.Response(400, json={"error": {"code": 400, "message": "bad request"}}),
        _gemini_ok(None),
    ])
    extractor = GeminiExtractor(
        GEMINI_KEY,
        model="gemini-3.5-flash-lite",
        base_url="https://gemini.test/v1beta",
        transport=transport,
        sleep_fn=lambda _s: None,
        max_retries=1,
        backoff_seconds=0.0,
    )

    first = extractor.extract("zzz qqq", language="en", today=NOW0.date(), reason_code="")
    assert first.intent == "other"
    assert extractor.last_usage == usage
    assert len(calls) == 1

    # Non-retryable HTTP 400 -> immediate local rules fallback, stale usage cleared.
    second = extractor.extract("kal subah", language="en", today=NOW0.date(), reason_code="")
    assert second.intent == "reattempt"
    assert extractor.fallbacks == 1
    assert extractor.last_usage is None
    assert len(calls) == 2

    # A later success without usageMetadata must stay None (not the first call's numbers).
    third = extractor.extract("zzz qqq", language="en", today=NOW0.date(), reason_code="")
    assert third.intent == "other"
    assert extractor.last_usage is None
    assert len(calls) == 3


def test_gemini_success_usage_reaches_metrics(env):
    usage = {"promptTokenCount": 500, "candidatesTokenCount": 100, "totalTokenCount": 600}
    transport, _calls = _gemini_transport([_gemini_ok(usage)])
    extractor = GeminiExtractor(
        GEMINI_KEY, model="gemini-3.5-flash-lite", base_url="https://gemini.test/v1beta",
        transport=transport, sleep_fn=lambda _s: None, max_retries=0, backoff_seconds=0.0,
    )
    with env.sessions() as db:
        _, conv = make_conversation(db, env.fake, "DLVUSE0000002")
        say(db, conv, "zzz qqq", fake_client(env.fake), extractor=extractor,
            settings=make_settings(), now=NOW0)
        m = compute_metrics(db, make_settings(), now=NOW0)
    assert m["llm"]["calls"] == 1
    assert m["llm"]["tokens_in"] == 500
    assert m["llm"]["tokens_out"] == 100
