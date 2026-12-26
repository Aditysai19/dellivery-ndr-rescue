"""LLM extraction contract: rules extractor, Gemini JSON-only extractor, fallback."""

from __future__ import annotations

import json
import logging
from datetime import date

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.llm import GeminiExtractor, RulesExtractor, build_extractor
from app.llm.base import Extraction

TODAY = date(2026, 12, 24)
KEY = "fake-gemini-key-0123456789"
SECRET_TEXT = "kal subah [ADDRESS], near [LANDMARK], [PINCODE]"


def _gemini_ok(data: dict, usage: dict | None = None) -> httpx.Response:
    payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(data)}]}}]}
    if usage is not None:
        payload["usageMetadata"] = usage
    return httpx.Response(200, json=payload)


def _make_extractor(handler, **kwargs):
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    extractor = GeminiExtractor(
        KEY,
        model="gemini-3.5-flash-lite",
        base_url="https://gemini.test/v1beta",
        transport=httpx.MockTransport(wrapped),
        sleep_fn=lambda _s: None,
        max_retries=kwargs.pop("max_retries", 1),
        backoff_seconds=kwargs.pop("backoff_seconds", 0.0),
        **kwargs,
    )
    return extractor, calls


# ------------------------------------------------------------------ rules
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("kal subah", "reattempt"),
        ("I want to change my address [ADDRESS] [PINCODE]", "address"),
        ("prepaid kar do", "prepaid"),
        ("order wapas bhejo", "rto"),
        ("human se baat karni hai", "human"),
        ("haan", "confirm_yes"),
        ("nahi", "confirm_no"),
        ("hmm", "other"),
    ],
)
def test_rules_extractor_intents(text, intent):
    out = RulesExtractor().extract(text, today=TODAY)
    assert out.intent == intent


def test_rules_extractor_date_slot_and_no_pii_needed():
    out = RulesExtractor().extract("parso shaam", today=TODAY)
    assert out == Extraction(intent="reattempt", day_offset=2, slot="evening")
    explicit = RulesExtractor().extract("2026-12-26 afternoon", today=TODAY)
    assert explicit.date_iso == "2026-12-26"
    assert explicit.slot == "afternoon"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"intent": "reattempt", "day_offset": -1},
        {"intent": "reattempt", "day_offset": 31},
        {"intent": "reattempt", "slot": "midnight"},
        {"intent": "refund"},
        {"intent": "reattempt", "date_iso": "26-12-2026"},
    ],
)
def test_extraction_schema_rejects_bad_model_output(kwargs):
    with pytest.raises(ValidationError):
        Extraction(**kwargs)


# ---------------------------------------------------------------- Gemini
def test_gemini_happy_path_parses_json_only_and_sends_masked_text():
    data = {"intent": "reattempt", "day_offset": 1, "slot": "morning", "date_iso": None}
    extractor, calls = _make_extractor(lambda _r: _gemini_ok(data, {"totalTokenCount": 120}))
    out = extractor.extract(SECRET_TEXT, language="hinglish", today=TODAY, reason_code="FUTURE_DELIVERY_REQUESTED")

    assert out == Extraction(intent="reattempt", day_offset=1, slot="morning")
    assert extractor.calls == 1 and extractor.fallbacks == 0
    assert extractor.last_usage == {"totalTokenCount": 120}
    assert len(calls) == 1
    req = calls[0]
    assert str(req.url) == "https://gemini.test/v1beta/models/gemini-3.5-flash-lite:generateContent"
    assert req.headers["x-goog-api-key"] == KEY
    body = json.loads(req.content)
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["responseSchema"]["properties"]["intent"]["enum"] == [
        "reattempt", "address", "prepaid", "rto", "confirm_yes", "confirm_no", "human", "other",
    ]
    assert body["generationConfig"]["temperature"] == 0
    system = body["systemInstruction"]["parts"][0]["text"]
    user = body["contents"][0]["parts"][0]["text"]
    assert "2026-12-24" in system and "Thursday" in system
    assert "hinglish" in system and "FUTURE_DELIVERY_REQUESTED" in system
    assert user == "<message>\n" + SECRET_TEXT + "\n</message>"
    assert "Kavya" not in json.dumps(body) and "400021" not in json.dumps(body)


def test_gemini_accepts_markdown_fenced_json_and_empty_optional_fields():
    fenced = '```json\n{"intent": "prepaid", "day_offset": null, "date_iso": "", "slot": null}\n```'
    resp = httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": fenced}]}}]})
    extractor, calls = _make_extractor(lambda _r: resp)
    out = extractor.extract("prepaid kar do", today=TODAY)
    assert out == Extraction(intent="prepaid")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": "boom"}),
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"candidates": []}),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{\"intent\": \"reattempt\", \"day_offset\": 99}"}]}}]}),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Sure! I can help."}]}}]}),
    ],
)
def test_gemini_retries_once_then_falls_back_to_rules(response):
    sleeps: list[float] = []
    extractor, calls = _make_extractor(lambda _r: response, max_retries=1, backoff_seconds=0.25)
    extractor._sleep = sleeps.append
    out = extractor.extract("kal subah", today=TODAY)
    # rules extractor handles the same masked text
    assert out.intent == "reattempt" and out.day_offset == 1 and out.slot == "morning"
    assert len(calls) == 2
    assert extractor.fallbacks == 1
    assert sleeps == [0.25]
    assert extractor.last_error is not None


def test_gemini_transport_timeout_falls_back():
    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    extractor, calls = _make_extractor(handler, max_retries=0)
    out = extractor.extract("I want to change my address [ADDRESS]", today=TODAY)
    assert out.intent == "address"
    assert len(calls) == 1
    assert extractor.last_error == "transport:ReadTimeout"


def test_gemini_400_auth_error_is_not_retried():
    extractor, calls = _make_extractor(lambda _r: httpx.Response(400, json={"error": "bad key"}))
    out = extractor.extract("prepaid kar do", today=TODAY)
    assert out.intent == "prepaid"
    assert len(calls) == 1
    assert extractor.last_error == "http:400"


def test_gemini_429_is_retried_and_can_succeed():
    responses = [httpx.Response(429, json={"error": "rate"}), _gemini_ok({"intent": "human"})]
    extractor, calls = _make_extractor(lambda _r: responses.pop(0))
    out = extractor.extract("customer care se baat karni hai", today=TODAY)
    assert out.intent == "human"
    assert len(calls) == 2
    assert extractor.fallbacks == 0


def test_gemini_key_and_raw_text_never_in_repr_or_logs(caplog):
    def handler(_request):
        return httpx.Response(500, json={"error": "boom"})

    extractor, _calls = _make_extractor(handler)
    with caplog.at_level(logging.WARNING, logger="ndr.llm"):
        out = extractor.extract("my phone 9876543210 [ADDRESS]", today=TODAY)
    assert out.intent == "address"  # masked placeholder still readable by fallback rules
    assert KEY not in repr(extractor)
    assert "gemini-3.5-flash-lite" in repr(extractor)
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "9876543210" not in logged
    assert KEY not in logged
    assert "http:500" in logged


def test_gemini_requires_key():
    with pytest.raises(ValueError):
        GeminiExtractor("")


# ------------------------------------------------------------ factory
def _settings(**kw) -> Settings:
    base = {"tms_api_key": "tms_fakekey_0123456789abcdef", "gemini_api_key": "", "llm_provider": "auto"}
    base.update(kw)
    return Settings(_env_file=None, **base)


def test_build_extractor_selects_gemini_only_when_key_present():
    assert isinstance(build_extractor(_settings()), RulesExtractor)
    assert isinstance(build_extractor(_settings(gemini_api_key=KEY)), GeminiExtractor)
    assert isinstance(build_extractor(_settings(gemini_api_key=KEY, llm_provider="rules")), RulesExtractor)
    assert isinstance(build_extractor(_settings(gemini_api_key=KEY, llm_provider="gemini")), GeminiExtractor)
    assert isinstance(build_extractor(_settings(llm_provider="gemini")), RulesExtractor)
    assert isinstance(build_extractor(_settings(gemini_api_key=KEY, llm_provider="unknown")), RulesExtractor)
