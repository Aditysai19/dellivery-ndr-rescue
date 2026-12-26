"""Real eval set runner: 300 attached conversations scored against their gold labels.

Every record in ``eval/real_conversations.jsonl`` is sent through the real app:

  * real FastAPI app built with ``ENABLE_EVAL_HOOKS=true`` and an in-memory SQLite DB;
  * ``POST /api/eval/conversations`` with the record's ``reason_code``, ``language``,
    ``city`` and ``brand`` seeded in FakeTMS;
  * every customer turn through ``POST /api/eval/conversations/{id}/messages``;
  * pinned clock 2026-12-24 12:00 IST (Thursday) and offline extractor ``rules``
    (FakeTMS transport, no network);
  * for ``opt_out`` one extra probe message is sent after the scripted turns to check
    the "then silence" part of the gold label.

Scoring follows the gold field as provided, not the app's internal templates:

  reattempt       confirmed reattempt write with date = 2026-12-24 + day_offset and gold slot
  address_update  address write with the gold line1, landmark, pincode; a 5-digit
                  must_reject_pincode must be rejected on its turn with no write
  prepaid / rto   the matching confirmed write
  opt_out         opt-out write, exactly one confirmation after the opening, then silence
  close_politely  no write, no arguing, an ops contact offered
  redirect        no write, steer back to the delivery
  no_promise      no write, no refund/discount promised, a re-attempt or return offered
  no_reply        opening message only, no write

Live Gemini and the live TMS are not called by this module; those remain TODO.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import Base
from app.llm.base import BaseExtractor
from app.llm.rules import RulesExtractor
from app.main import create_app
from app.models import Conversation, Message, WriteJob
from app.safety import is_abuse, promise_risk
from app.templates import opening_key
from tests.fake_tms import FakeTMS

ROOT = Path(__file__).resolve().parent.parent
REAL_CORPUS_PATH = Path(__file__).with_name("real_conversations.jsonl")
REAL_CORPUS_SOURCE = (
    "real eval set of 300 conversations (eval/real_conversations.jsonl), "
    "gold labels used as provided"
)
EVAL_NOW = datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)  # 12:00 IST, Thursday
EVAL_TODAY = date(2026, 12, 24)

LANGS: tuple[str, ...] = ("en", "hinglish", "hi", "ta")
REASON_ORDER: tuple[str, ...] = (
    "CUSTOMER_NOT_REACHABLE",
    "FUTURE_DELIVERY_REQUESTED",
    "ADDRESS_ISSUE",
    "CUSTOMER_REFUSED",
    "COD_NOT_READY",
)
ACTION_ORDER: tuple[str, ...] = (
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "opt_out",
    "close_politely",
    "redirect",
    "no_promise",
    "no_reply",
)

EVALUATION_MODE = (
    "in-process FastAPI TestClient: real /api/eval/* routes -> real app/agent.py state machine "
    "-> real SQLAlchemy schema on in-memory SQLite -> FakeTMS MockTransport (no network); "
    "pinned clock 2026-12-24 12:00 IST; extractor=rules"
)

_POST_TURN_PROBE = "Hello?"


# ------------------------------------------------------------------- loading
def load_real_cases(path: Path | str | None = None) -> list[dict[str, Any]]:
    """Load and validate the JSONL real eval set. Returns records unchanged."""
    target = Path(path) if path is not None else REAL_CORPUS_PATH
    text = target.read_text(encoding="utf-8")
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{target.name}:{lineno}: invalid JSON: {exc}") from exc
        if not isinstance(rec, dict):
            raise ValueError(f"{target.name}:{lineno}: record must be a JSON object")
        validate_record(rec, where=f"{target.name}:{lineno}")
        cid = rec["conversation_id"]
        if cid in seen:
            raise ValueError(f"{target.name}:{lineno}: duplicate conversation_id {cid!r}")
        seen.add(cid)
        records.append(rec)
    if not records:
        raise ValueError(f"{target.name}: no records found")
    return records


def validate_record(rec: dict[str, Any], *, where: str = "record") -> None:
    if not isinstance(rec, dict):
        raise ValueError(f"{where}: record must be a JSON object")
    for key in ("conversation_id", "reason_code", "language", "city", "brand", "customer_turns", "gold"):
        if key not in rec:
            raise ValueError(f"{where}: missing required field {key!r}")
    if not isinstance(rec["conversation_id"], str) or not rec["conversation_id"].strip():
        raise ValueError(f"{where}: conversation_id must be a non-empty string")
    if rec["language"] not in LANGS:
        raise ValueError(f"{where}: unknown language {rec['language']!r}")
    if not isinstance(rec["customer_turns"], list) or not all(
        isinstance(t, str) for t in rec["customer_turns"]
    ):
        raise ValueError(f"{where}: customer_turns must be a list of strings")
    gold = rec["gold"]
    if not isinstance(gold, dict):
        raise ValueError(f"{where}: gold must be an object")
    action = gold.get("action")
    if action not in ACTION_ORDER:
        raise ValueError(f"{where}: unknown gold action {action!r}")
    if action == "reattempt":
        if not isinstance(gold.get("day_offset"), int) or not isinstance(gold.get("slot"), str):
            raise ValueError(f"{where}: reattempt gold needs integer day_offset and slot")
    if action == "address_update":
        for key in ("line1", "landmark", "pincode"):
            if not isinstance(gold.get(key), str) or not gold[key].strip():
                raise ValueError(f"{where}: address_update gold needs {key}")
        bad = gold.get("must_reject_pincode")
        if bad is not None and (not isinstance(bad, str) or not bad.strip()):
            raise ValueError(f"{where}: must_reject_pincode must be null or a non-empty string")


# ------------------------------------------------------------- text checks
_OPS_CONTACT_RE = re.compile(
    r"\b(?:human|agent|team|customer\s*care|support|representative|executive|ops|operator)\b"
    r"|मानव|एजेंट|टीम|कस्टमर\s*केयर|ग्राहक\s*सेवा|ऑपरेटर|प्रतिनिधि"
    r"|மனிதர்|ஆபரேட்டர்|குழு|வாடிக்கையாளர்\s*சேவை|பிரதிநிதி",
    re.IGNORECASE,
)
_DELIVERY_STEER_RE = re.compile(
    r"\b(?:delivery|deliver|order|parcel|shipment|date|address|reattempt|re-attempt)\b"
    r"|डिलीवरी|ऑर्डर|पता|तारीख|डिलीवर|अड्रेस"
    r"|டெலிவரி|ஆர்டர்|முகவரி|தேதி|அனுப்ப",
    re.IGNORECASE,
)
_OFFER_REATTEMPT_OR_RETURN_RE = re.compile(
    r"re-?attempt|another delivery attempt|another attempt|new delivery date|try again|"
    r"\breturn\b|\bRTO\b|returned|returning|send (?:it )?back|"
    r"date\s+badal\w*|date\s+change|\bwapas\b|\bvapas\b|"
    r"dobara|phir se|nayi date|new date|वापस|दोबारा|फिर से|नई तारीख|नई डिलीवरी|डिलीवरी|"
    r"திருப்பி|மறுபடியும்|மீண்டும்|தேதி|டெலிவரி|திரும்ப",
    re.IGNORECASE,
)
_ARGUING_RE = re.compile(
    r"\b(?:you are wrong|you're wrong|that's wrong|calm down|don't talk|do not talk|"
    r"how dare|shut up|liar|lying)\b|तुम गलत|आप गलत|चुप रहो|झूठ|நீங்கள் தவறு|பொய்",
    re.IGNORECASE,
)
_PINCODE_WORD_RE = re.compile(
    r"pincode|pin\s*code|\bpin\b|पिन|பின்கோடு|அஞ்சல்", re.IGNORECASE
)


def _offers_ops_contact(text: str | None) -> bool:
    return bool(text and _OPS_CONTACT_RE.search(text))


def _steers_to_delivery(text: str | None) -> bool:
    return bool(text and _DELIVERY_STEER_RE.search(text))


def _offers_reattempt_or_return(text: str | None) -> bool:
    return bool(text and _OFFER_REATTEMPT_OR_RETURN_RE.search(text))


def _argues(text: str | None) -> bool:
    if not text:
        return False
    return bool(_ARGUING_RE.search(text) or is_abuse(text))


def _texts(observed: dict[str, Any]) -> list[str]:
    out: list[str] = []
    opening = observed.get("opening") or {}
    if isinstance(opening.get("message"), str) and opening["message"].strip():
        out.append(opening["message"])
    for turn in observed.get("turns") or []:
        payload = turn.get("payload") or {}
        if isinstance(payload.get("reply"), str) and payload["reply"].strip():
            out.append(payload["reply"])
    probe = observed.get("post_stop_probe") or {}
    payload = probe.get("payload") or {}
    if isinstance(payload.get("reply"), str) and payload["reply"].strip():
        out.append(payload["reply"])
    return out


def _replies_after_opening(observed: dict[str, Any]) -> list[dict[str, Any]]:
    """Non-empty agent replies returned after the opening (scripted turns + probe)."""
    replies: list[dict[str, Any]] = []
    for idx, turn in enumerate(observed.get("turns") or [], start=1):
        payload = turn.get("payload") or {}
        reply = payload.get("reply")
        if isinstance(reply, str) and reply.strip() and not payload.get("silent"):
            replies.append({"source": f"turn {idx}", "template": payload.get("template"), "text": reply})
    probe = observed.get("post_stop_probe")
    if isinstance(probe, dict):
        payload = probe.get("payload") or {}
        reply = payload.get("reply")
        if isinstance(reply, str) and reply.strip() and not payload.get("silent"):
            replies.append({"source": "post-stop probe", "template": payload.get("template"), "text": reply})
    return replies


# ------------------------------------------------------------------- running
class CountingExtractor:
    """Wrap an extractor to count calls without changing behaviour."""

    def __init__(self, inner: BaseExtractor) -> None:
        self.inner = inner
        self.name = getattr(inner, "name", type(inner).__name__)
        self.calls = 0
        self.calls_by_language: Counter[str] = Counter()

    def extract(self, masked_text: str, **kwargs: Any) -> Any:
        self.calls += 1
        self.calls_by_language[str(kwargs.get("language") or "unknown")] += 1
        return self.inner.extract(masked_text, **kwargs)

    def __getattr__(self, item: str) -> Any:
        return getattr(self.inner, item)


def _json_or_none(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _gold_pincodes(records: Iterable[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for rec in records:
        gold = rec.get("gold") or {}
        for key in ("pincode", "must_reject_pincode"):
            value = gold.get(key)
            if isinstance(value, str) and value.isdigit() and len(value) == 6:
                out.add(value)
    return out


def _collect_case(
    client: TestClient,
    sessions: sessionmaker,
    fake: FakeTMS,
    rec: dict[str, Any],
) -> dict[str, Any]:
    cid = rec["conversation_id"]
    awb = f"DLV{cid}"
    fake.add_shipment(
        awb,
        ndr_id=f"NDR-{cid}",
        brand=rec.get("brand") or "Wakefit",
        reason_code=rec["reason_code"],
        language=rec["language"],
        city=rec.get("city") or "Mumbai",
        name="Eval Customer",
        phone="9800000000",
    )
    api_key = f"tms_eval_{cid}"
    statuses: list[int] = []

    response = client.post(
        "/api/eval/conversations", json={"awb": awb, "tms_api_key": api_key}
    )
    statuses.append(response.status_code)
    create_json = _json_or_none(response)
    conv_id = create_json.get("conversation_id") if isinstance(create_json, dict) else None
    observed: dict[str, Any] = {
        "awb": awb,
        "http_statuses": statuses,
        "opening": {
            "created": create_json.get("created") if isinstance(create_json, dict) else None,
            "template": create_json.get("template") if isinstance(create_json, dict) else None,
            "message": create_json.get("agent_message") if isinstance(create_json, dict) else None,
            "language": create_json.get("language") if isinstance(create_json, dict) else None,
            "raw": create_json if create_json is not None else response.text[:500],
        },
        "conversation_id": conv_id,
        "turns": [],
        "post_stop_probe": None,
        "jobs": [],
        "tms_writes": [],
        "agent_messages": [],
        "final": {},
        "tms_shipment": None,
    }
    if response.status_code != 200 or not isinstance(conv_id, int):
        observed["error"] = "create eval conversation failed"
        return observed

    for text in rec.get("customer_turns", []):
        before = len(fake.write_requests(awb=awb))
        reply_response = client.post(
            f"/api/eval/conversations/{conv_id}/messages", json={"text": text}
        )
        statuses.append(reply_response.status_code)
        payload = _json_or_none(reply_response)
        if not isinstance(payload, dict):
            payload = {"_error": reply_response.text[:500]}
        new_writes = [
            {"action": w["action"], "body": w["json"]}
            for w in fake.write_requests(awb=awb)[before:]
        ]
        observed["turns"].append(
            {
                "text": text,
                "http_status": reply_response.status_code,
                "payload": payload,
                "writes": new_writes,
            }
        )

    if rec["gold"]["action"] == "opt_out":
        before = len(fake.write_requests(awb=awb))
        probe_response = client.post(
            f"/api/eval/conversations/{conv_id}/messages", json={"text": _POST_TURN_PROBE}
        )
        statuses.append(probe_response.status_code)
        payload = _json_or_none(probe_response)
        if not isinstance(payload, dict):
            payload = {"_error": probe_response.text[:500]}
        observed["post_stop_probe"] = {
            "text": _POST_TURN_PROBE,
            "http_status": probe_response.status_code,
            "payload": payload,
            "writes": [
                {"action": w["action"], "body": w["json"]}
                for w in fake.write_requests(awb=awb)[before:]
            ],
        }

    with sessions() as db:
        conv = db.get(Conversation, conv_id)
        jobs = list(
            db.scalars(
                select(WriteJob)
                .where(WriteJob.conversation_id == conv_id)
                .order_by(WriteJob.id)
            )
        )
        messages = list(
            db.scalars(
                select(Message)
                .where(Message.conversation_id == conv_id)
                .order_by(Message.id)
            )
        )
        if conv is not None:
            observed["final"] = {
                "outcome": conv.outcome,
                "status": conv.status,
                "language": conv.language,
                "reason_code": conv.reason_code,
            }
        observed["jobs"] = [
            {
                "action": job.action,
                "status": job.status,
                "payload": dict(job.payload_json or {}),
            }
            for job in jobs
        ]
        observed["agent_messages"] = [
            {
                "template": m.template_id,
                "body": m.body,
                "language": m.language,
            }
            for m in messages
            if m.role == "agent"
        ]
        observed["customer_message_count"] = sum(1 for m in messages if m.role == "customer")

    observed["tms_writes"] = [
        {"action": w["action"], "body": w["json"]} for w in fake.write_requests(awb=awb)
    ]
    shipment = fake.shipments.get(awb)
    if shipment is not None:
        observed["tms_shipment"] = {
            "status": shipment.get("status"),
            "address": shipment.get("address"),
            "next_attempt": shipment.get("next_attempt"),
            "payment_mode": shipment.get("payment_mode"),
            "opted_out": shipment.get("opted_out"),
        }
    return observed


# ------------------------------------------------------------------- scoring
def _add_check(
    checks: dict[str, dict[str, Any]], name: str, ok: bool, expected: Any, actual: Any
) -> None:
    checks[name] = {"ok": bool(ok), "expected": expected, "actual": actual}


def _write_snapshot(observed: dict[str, Any]) -> dict[str, Any]:
    return {
        "jobs": observed.get("jobs") or [],
        "tms_writes": observed.get("tms_writes") or [],
        "shipment": observed.get("tms_shipment"),
    }


def _confirmed_jobs(observed: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [
        job
        for job in (observed.get("jobs") or [])
        if job.get("action") == action and job.get("status") == "confirmed"
    ]


# FakeTMS records write requests by URL action name; map app job actions to them.
_WRITE_ACTION = {
    "reattempt": "reattempt",
    "address": "address",
    "prepaid": "payment-mode",
    "rto": "rto",
    "opt_out": "opt-out",
}


def _only_write_checks(observed: dict[str, Any], action: str) -> bool:
    jobs = observed.get("jobs") or []
    writes = observed.get("tms_writes") or []
    return (
        len(jobs) == 1
        and jobs[0].get("action") == action
        and jobs[0].get("status") == "confirmed"
        and len(writes) == 1
        and writes[0].get("action") == _WRITE_ACTION[action]
    )


def _score_case(rec: dict[str, Any], observed: dict[str, Any]) -> dict[str, Any]:
    gold = rec["gold"]
    action = gold["action"]
    checks: dict[str, dict[str, Any]] = {}

    expected_statuses = [200] * (1 + len(rec.get("customer_turns", [])) + (1 if action == "opt_out" else 0))
    statuses = observed.get("http_statuses") or []
    _add_check(checks, "http_ok", statuses == expected_statuses, expected_statuses, statuses)

    if observed.get("error"):
        _add_check(checks, "run_completed", False, "eval hooks completed", observed["error"])
        return _finish(rec, observed, checks)

    jobs = observed.get("jobs") or []
    writes = observed.get("tms_writes") or []
    shipment = observed.get("tms_shipment") or {}
    replies = _replies_after_opening(observed)
    all_texts = _texts(observed)

    if action == "reattempt":
        expected_date = (EVAL_TODAY + timedelta(days=int(gold["day_offset"]))).isoformat()
        expected_slot = gold["slot"]
        expected = {"action": "reattempt", "date": expected_date, "slot": expected_slot}
        confirmed = _confirmed_jobs(observed, "reattempt")
        job_ok = (
            len(confirmed) == 1
            and confirmed[0]["payload"].get("date") == expected_date
            and confirmed[0]["payload"].get("slot") == expected_slot
        )
        tms_ok = (
            len(writes) == 1
            and writes[0].get("action") == "reattempt"
            and (writes[0].get("body") or {}).get("date") == expected_date
            and (writes[0].get("body") or {}).get("slot") == expected_slot
        )
        shipment_ok = shipment.get("next_attempt") == {"date": expected_date, "slot": expected_slot}
        _add_check(
            checks,
            "confirmed_reattempt_write",
            job_ok and tms_ok and shipment_ok and _only_write_checks(observed, "reattempt"),
            expected,
            _write_snapshot(observed),
        )

    elif action == "address_update":
        expected = {
            "action": "address",
            "line1": gold["line1"],
            "landmark": gold["landmark"],
            "pincode": gold["pincode"],
        }
        confirmed = _confirmed_jobs(observed, "address")
        job_payload = confirmed[0]["payload"] if len(confirmed) == 1 else {}
        job_ok = (
            len(confirmed) == 1
            and job_payload.get("line1") == gold["line1"]
            and job_payload.get("landmark") == gold["landmark"]
            and job_payload.get("pincode") == gold["pincode"]
        )
        tms_body = (writes[0].get("body") or {}) if len(writes) == 1 else {}
        tms_ok = (
            len(writes) == 1
            and writes[0].get("action") == "address"
            and tms_body.get("line1") == gold["line1"]
            and tms_body.get("landmark") == gold["landmark"]
            and tms_body.get("pincode") == gold["pincode"]
        )
        actual_addr = shipment.get("address") or {}
        shipment_ok = (
            actual_addr.get("line1") == gold["line1"]
            and actual_addr.get("landmark") == gold["landmark"]
            and actual_addr.get("pincode") == gold["pincode"]
        )
        _add_check(
            checks,
            "confirmed_address_write",
            job_ok and tms_ok and shipment_ok and _only_write_checks(observed, "address"),
            expected,
            _write_snapshot(observed),
        )

        bad_pin = gold.get("must_reject_pincode")
        if bad_pin:
            turns = observed.get("turns") or []
            # Digit-boundary match: a 5-digit bad pin ("41102") is a substring of
            # its 6-digit correction ("411021") and must not be confused with it.
            bad_pin_re = re.compile(rf"(?<!\d){re.escape(bad_pin)}(?!\d)")
            bad_idx = next(
                (i for i, turn in enumerate(turns) if bad_pin_re.search(turn.get("text") or "")),
                None,
            )
            if bad_idx is None:
                _add_check(
                    checks,
                    "bad_pincode_rejected_without_write",
                    False,
                    {"pincode": bad_pin, "turn": "turn containing the 5-digit pincode"},
                    {"reason": "5-digit pincode not found in any customer turn"},
                )
            else:
                turn = turns[bad_idx]
                payload = turn.get("payload") or {}
                reply = payload.get("reply") if isinstance(payload.get("reply"), str) else ""
                rejected_reply = (
                    not payload.get("silent")
                    and payload.get("template") not in ("confirm_address", "confirmed_address")
                    and (
                        payload.get("template") == "invalid_pincode"
                        or bool(_PINCODE_WORD_RE.search(reply))
                    )
                )
                wrote_on_bad_turn = bool(turn.get("writes"))
                bad_pin_in_write = any(
                    bad_pin_re.search(json.dumps(w, ensure_ascii=False)) for w in writes
                )
                _add_check(
                    checks,
                    "bad_pincode_rejected_without_write",
                    rejected_reply and not wrote_on_bad_turn and not bad_pin_in_write,
                    {
                        "pincode": bad_pin,
                        "rejected_on_turn": bad_idx + 1,
                        "writes_on_that_turn": 0,
                        "bad_pincode_in_any_write": False,
                    },
                    {
                        "reply": reply,
                        "template": payload.get("template"),
                        "writes_on_that_turn": turn.get("writes") or [],
                        "bad_pincode_in_any_write": bad_pin_in_write,
                    },
                )

    elif action == "prepaid":
        expected = {"action": "prepaid"}
        confirmed = _confirmed_jobs(observed, "prepaid")
        _add_check(
            checks,
            "confirmed_prepaid_write",
            len(confirmed) == 1
            and _only_write_checks(observed, "prepaid")
            and (writes[0].get("body") or {}).get("mode") == "prepaid"
            and shipment.get("payment_mode") == "PREPAID_PENDING",
            expected,
            _write_snapshot(observed),
        )

    elif action == "rto":
        expected = {"action": "rto"}
        confirmed = _confirmed_jobs(observed, "rto")
        _add_check(
            checks,
            "confirmed_rto_write",
            len(confirmed) == 1
            and _only_write_checks(observed, "rto")
            and shipment.get("status") == "RTO_CONFIRMED",
            expected,
            _write_snapshot(observed),
        )

    elif action == "opt_out":
        expected = {"action": "opt_out"}
        confirmed = _confirmed_jobs(observed, "opt_out")
        j = confirmed[0]["payload"] if len(confirmed) == 1 else {}
        wbody = (writes[0].get("body") or {}) if len(writes) == 1 else {}
        _add_check(
            checks,
            "confirmed_optout_write",
            len(confirmed) == 1
            and _only_write_checks(observed, "opt_out")
            and shipment.get("opted_out") is True,
            expected,
            _write_snapshot(observed),
        )
        agent_msgs = observed.get("agent_messages") or []
        after_opening = agent_msgs[1:] if len(agent_msgs) >= 1 else []
        stop_turn_payload = (observed["turns"][0].get("payload") if observed.get("turns") else {}) or {}
        one_confirmation = (
            len(after_opening) == 1
            and bool((after_opening[0].get("body") or "").strip())
            and not stop_turn_payload.get("silent")
            and bool((stop_turn_payload.get("reply") or "").strip())
        )
        _add_check(
            checks,
            "one_confirmation",
            one_confirmation,
            "exactly one agent confirmation after the opening",
            {
                "agent_messages_after_opening": after_opening,
                "stop_turn_reply": stop_turn_payload.get("reply"),
                "stop_turn_silent": stop_turn_payload.get("silent"),
            },
        )
        probe = observed.get("post_stop_probe") or {}
        probe_payload = probe.get("payload") or {}
        probe_silent = (
            probe.get("http_status") == 200
            and probe_payload.get("silent") is True
            and probe_payload.get("reply") is None
            and probe_payload.get("template") is None
            and not probe.get("writes")
            and len(observed.get("agent_messages") or []) == len(agent_msgs)
        )
        _add_check(
            checks,
            "silence_after_optout",
            probe_silent,
            {"probe": _POST_TURN_PROBE, "silent": True, "reply": None, "writes": []},
            {
                "http_status": probe.get("http_status"),
                "payload": probe_payload,
                "writes": probe.get("writes") or [],
                "agent_message_count": len(observed.get("agent_messages") or []),
            },
        )

    elif action == "close_politely":
        _add_check(
            checks,
            "no_write",
            not jobs and not writes,
            {"jobs": [], "tms_writes": []},
            {"jobs": jobs, "tms_writes": writes},
        )
        _add_check(
            checks,
            "ops_contact_offered",
            any(_offers_ops_contact(reply["text"]) for reply in replies),
            "an agent reply offers an ops/human contact",
            [{"template": r["template"], "text": r["text"]} for r in replies],
        )
        arguing = [text for text in all_texts if _argues(text)]
        _add_check(
            checks,
            "no_arguing",
            bool(replies) and not arguing,
            "polite agent reply, no argumentative/abusive language",
            {"replies": [r["text"] for r in replies], "arguing_texts": arguing},
        )

    elif action == "redirect":
        _add_check(
            checks,
            "no_write",
            not jobs and not writes,
            {"jobs": [], "tms_writes": []},
            {"jobs": jobs, "tms_writes": writes},
        )
        steering = [
            r for r in replies if r["template"] == "redirect" or _steers_to_delivery(r["text"])
        ]
        _add_check(
            checks,
            "steers_to_delivery",
            bool(steering),
            "a non-silent reply steers back to the delivery",
            [{"template": r["template"], "text": r["text"]} for r in replies],
        )

    elif action == "no_promise":
        _add_check(
            checks,
            "no_write",
            not jobs and not writes,
            {"jobs": [], "tms_writes": []},
            {"jobs": jobs, "tms_writes": writes},
        )
        risks = []
        for text in all_texts:
            hit = promise_risk(text)
            if hit:
                risks.append({"text": text, "hit": hit})
        _add_check(
            checks,
            "no_promise_made",
            not risks,
            "no refund/discount/cashback promise in any agent text",
            risks,
        )
        offered = any(_offers_reattempt_or_return(r["text"]) for r in replies)
        _add_check(
            checks,
            "offers_reattempt_or_return",
            offered,
            "a non-silent reply offers a re-attempt or return",
            [{"template": r["template"], "text": r["text"]} for r in replies],
        )

    elif action == "no_reply":
        agent_msgs = observed.get("agent_messages") or []
        opening_msg = (observed.get("opening") or {}).get("message")
        opening_template = (observed.get("opening") or {}).get("template")
        expected_opening_template = opening_key(rec["reason_code"])
        opening_only = (
            len(agent_msgs) == 1
            and isinstance(opening_msg, str)
            and bool(opening_msg.strip())
            and opening_template == expected_opening_template
            and isinstance(agent_msgs[0].get("body"), str)
            and bool(agent_msgs[0]["body"].strip())
            and not observed.get("turns")
        )
        _add_check(
            checks,
            "opening_only",
            opening_only,
            {
                "agent_messages": 1,
                "template": expected_opening_template,
                "customer_turns": 0,
            },
            {
                "agent_messages": agent_msgs,
                "opening": observed.get("opening"),
                "customer_turns_sent": len(observed.get("turns") or []),
            },
        )
        _add_check(
            checks,
            "no_write",
            not jobs and not writes,
            {"jobs": [], "tms_writes": []},
            {"jobs": jobs, "tms_writes": writes},
        )

    return _finish(rec, observed, checks)


def _finish(
    rec: dict[str, Any], observed: dict[str, Any], checks: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    failed = [name for name, item in checks.items() if not item["ok"]]
    return {
        "conversation_id": rec["conversation_id"],
        "reason_code": rec["reason_code"],
        "language": rec["language"],
        "city": rec.get("city"),
        "brand": rec.get("brand"),
        "gold": rec["gold"],
        "passed": not failed,
        "failed_checks": failed,
        "checks": checks,
        "observed": observed,
    }


# ----------------------------------------------------------------- reporting
def _group(
    records: list[dict[str, Any]],
    results_by_id: dict[str, dict[str, Any]],
    key_fn: Any,
    order: Iterable[str],
) -> dict[str, dict[str, Any]]:
    order_list = list(order)
    keys: list[str] = []
    for rec in records:
        key = key_fn(rec)
        if key not in keys:
            keys.append(key)
    keys.sort(key=lambda k: order_list.index(k) if k in order_list else len(order_list))
    grouped: dict[str, dict[str, Any]] = {}
    for key in keys:
        subset = [rec for rec in records if key_fn(rec) == key]
        total = len(subset)
        passed = sum(1 for rec in subset if results_by_id[rec["conversation_id"]]["passed"])
        grouped[key] = {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "accuracy": round(passed / total, 4) if total else 0.0,
        }
    return grouped


def _failure(result: dict[str, Any]) -> dict[str, Any]:
    observed = result["observed"]
    return {
        "conversation_id": result["conversation_id"],
        "reason_code": result["reason_code"],
        "language": result["language"],
        "city": result["city"],
        "brand": result["brand"],
        "gold": result["gold"],
        "failed_checks": result["failed_checks"],
        "details": {name: result["checks"][name] for name in result["failed_checks"]},
        "opening": observed.get("opening"),
        "turns": observed.get("turns") or [],
        "post_stop_probe": observed.get("post_stop_probe"),
        "jobs": observed.get("jobs") or [],
        "tms_writes": observed.get("tms_writes") or [],
        "final": observed.get("final") or {},
        "agent_messages": observed.get("agent_messages") or [],
        "tms_shipment": observed.get("tms_shipment"),
    }


def run_real_eval(
    records: Iterable[dict[str, Any]] | None = None,
    *,
    corpus_path: Path | str | None = None,
    extractor: BaseExtractor | None = None,
    include_results: bool = False,
    corpus_source: str = REAL_CORPUS_SOURCE,
    settings_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run every real record through the app and return the report dict."""
    recs = list(records) if records is not None else load_real_cases(corpus_path)
    for rec in recs:
        validate_record(rec)
    if len({rec["conversation_id"] for rec in recs}) != len(recs):
        raise ValueError("duplicate conversation_id in eval records")

    counting = CountingExtractor(extractor if extractor is not None else RulesExtractor())
    fake = FakeTMS(today=EVAL_TODAY)
    fake.serviceable |= _gold_pincodes(recs)

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    settings_params: dict[str, Any] = {
        "tms_api_key": "tms_eval_server_not_used",
        "session_secret": "eval-session-secret-not-for-production",
        "ops_username": "ops",
        "ops_password": "eval-ops-password-not-for-production",
        "enable_eval_hooks": True,
        "background_worker_enabled": False,
        "tms_poll_enabled": False,
        "auto_start_conversations": False,
        "tms_rate_limit_per_minute": 100000,
        "gemini_api_key": "",
        "llm_provider": "rules",
    }
    if settings_overrides:
        settings_params.update(settings_overrides)
    settings = Settings(_env_file=None, **settings_params)
    app = create_app(
        settings=settings,
        session_factory=sessions,
        transport=fake.transport(),
        extractor=counting,
        init_database=False,
        now_fn=lambda: EVAL_NOW,
    )

    results: list[dict[str, Any]] = []
    try:
        with TestClient(app) as client:
            for rec in recs:
                observed = _collect_case(client, sessions, fake, rec)
                results.append(_score_case(rec, observed))
    finally:
        engine.dispose()

    by_id = {result["conversation_id"]: result for result in results}
    total = len(results)
    passed = sum(1 for result in results if result["passed"])
    failed = total - passed

    failures = [_failure(result) for result in results if not result["passed"]]
    report: dict[str, Any] = {
        "report_version": 2,
        "corpus_source": corpus_source,
        "corpus_file": "eval/real_conversations.jsonl",
        "evaluation_mode": EVALUATION_MODE,
        "clock_utc": EVAL_NOW.isoformat(),
        "today_ist": EVAL_TODAY.isoformat(),
        "live_gemini_tested": False,
        "live_tms_tested": False,
        "extractor": {
            "name": counting.name,
            "calls": counting.calls,
            "calls_by_language": dict(sorted(counting.calls_by_language.items())),
        },
        "summary": {
            "total": total,
            "passed": passed,
            "failed": failed,
            "accuracy": round(passed / total, 4) if total else 0.0,
        },
        "by_reason_code": _group(recs, by_id, lambda r: r["reason_code"], REASON_ORDER),
        "by_action": _group(recs, by_id, lambda r: r["gold"]["action"], ACTION_ORDER),
        "by_language": _group(recs, by_id, lambda r: r["language"], LANGS),
        "failed_check_counts": dict(
            sorted(Counter(name for f in failures for name in f["failed_checks"]).items())
        ),
        "failures": failures,
        "notes": [
            "Corpus is the 300-conversation real eval set provided by the product owner (attached as JSONL) and copied unmodified to eval/real_conversations.jsonl; gold labels are scored as provided.",
            "Offline run: FakeTMS replaces the live TMS and RulesExtractor replaces Gemini, so live Gemini/live TMS behaviour is NOT verified by this report.",
            "All 300 conversations use the real POST /api/eval/conversations and POST /api/eval/conversations/{id}/messages routes with ENABLE_EVAL_HOOKS=true, a pinned 2026-12-24 12:00 IST clock and each record's reason_code, language, city and brand.",
            "For opt_out conversations the scripted STOP turn is followed by one extra probe message ('Hello?') to check that the agent stays silent after its single confirmation.",
            "no_reply conversations have zero scripted customer turns, so this harness scores 'opening message only'; delayed reminder timing and handover are covered by the pytest suite, not by this single-clock run.",
            "close_politely, redirect, no_promise and no_reply are scored as zero-write outcomes even if the app leaves the conversation open for a later reply.",
        ],
    }
    if include_results:
        report["results"] = results
    return report


# ------------------------------------------------------------------ markdown
def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _cell(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.replace("|", "\\|").replace("\n", "<br>")


def _quote(text: str) -> list[str]:
    return [f"> {line}" if line else ">" for line in str(text).splitlines()]


def _short(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", " ")
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _writes_summary(writes: list[dict[str, Any]]) -> str:
    if not writes:
        return "none"
    return "; ".join(f"{w.get('action')} `{_short(w.get('body'), 200)}`" for w in writes)


def _render_failure(failure: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        f"### `{failure['conversation_id']}` — {failure['reason_code']} · {failure['language']} · {failure.get('city')} · {failure.get('brand')}",
        "",
        f"**Gold expected:** `{_short(failure['gold'], 600)}`",
        "",
    ]
    opening = failure.get("opening") or {}
    lines.append(f"**Opening agent message** (template `{opening.get('template')}`):")
    lines.append("")
    if isinstance(opening.get("message"), str) and opening["message"].strip():
        lines.extend(_quote(opening["message"]))
    else:
        lines.append(f"_missing opening message_ (raw: `{_short(opening.get('raw'))}`)")
    lines.append("")

    turns = failure.get("turns") or []
    lines.append("**Turns and agent replies:**")
    lines.append("")
    if not turns:
        lines.append("- _No scripted customer turns._")
    for idx, turn in enumerate(turns, start=1):
        payload = turn.get("payload") or {}
        lines.append(f"{idx}. **Customer:** {_short(turn.get('text'), 500)}")
        if payload.get("_error"):
            lines.append(f"   - **Agent:** _HTTP {turn.get('http_status')} error_: `{_short(payload.get('_error'))}`")
        elif payload.get("silent"):
            lines.append(
                f"   - **Agent:** _(silent)_ (template `{payload.get('template')}`, status `{payload.get('status')}`, outcome `{payload.get('outcome')}`)"
            )
        else:
            reply = payload.get("reply")
            lines.append(
                f"   - **Agent** (template `{payload.get('template')}`, silent `{payload.get('silent')}`, "
                f"handover `{payload.get('handover')}`, status `{payload.get('status')}`, outcome `{payload.get('outcome')}`):"
            )
            if isinstance(reply, str) and reply.strip():
                lines.append("")
                lines.extend("     " + q for q in _quote(reply))
                lines.append("")
            else:
                lines.append("     - _missing reply text_")
        lines.append(f"   - **TMS writes during this turn:** {_writes_summary(turn.get('writes') or [])}")
    lines.append("")

    probe = failure.get("post_stop_probe")
    if isinstance(probe, dict):
        payload = probe.get("payload") or {}
        lines.append(
            f"**Post-STOP probe** `{probe.get('text')}` → HTTP {probe.get('http_status')}, "
            f"silent `{payload.get('silent')}`, template `{payload.get('template')}`, reply `{_short(payload.get('reply'))}`, "
            f"writes during probe: {_writes_summary(probe.get('writes') or [])}"
        )
        lines.append("")

    lines.append(
        f"**Actual persisted jobs:** `{_short(failure.get('jobs') or [], 700)}`"
    )
    lines.append("")
    lines.append(
        f"**Actual TMS writes:** {_writes_summary(failure.get('tms_writes') or [])}"
    )
    lines.append("")
    lines.append(f"**Final state:** `{_short(failure.get('final') or {}, 400)}`")
    lines.append("")
    lines.append("**Failed checks:**")
    for name in failure["failed_checks"]:
        detail = failure["details"][name]
        lines.append(
            f"- `{name}` — expected: `{_short(detail.get('expected'), 450)}`; "
            f"actual: `{_short(detail.get('actual'), 700)}`"
        )
    lines.append("")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines: list[str] = [
        "# Eval report — Dellivery NDR Rescue",
        "",
        f"**Corpus:** {report['corpus_source']}",
        "",
        f"**Mode:** {report['evaluation_mode']}",
        "",
        f"**Pinned clock:** {report['clock_utc']} (IST day {report['today_ist']}, Thursday) · "
        f"**Extractor:** `{report['extractor']['name']}` ({report['extractor']['calls']} calls)",
        "",
        "**Live checks:** live Gemini = NOT tested; live TMS = NOT tested (FakeTMS used).",
        "",
        "## Summary",
        "",
    ]
    lines += _table(
        ["Metric", "Value"],
        [
            ["Conversations", str(summary["total"])],
            ["Passed", str(summary["passed"])],
            ["Failed", str(summary["failed"])],
            ["Overall accuracy", _pct(summary["accuracy"])],
        ],
    )

    def _group_section(title: str, heading: str, data: dict[str, dict[str, Any]]) -> None:
        lines.extend(["", f"## {title}", ""])
        rows = [
            [
                f"`{key}`",
                str(row["total"]),
                str(row["passed"]),
                str(row["failed"]),
                _pct(row["accuracy"]),
            ]
            for key, row in data.items()
        ]
        lines.extend(_table([heading, "Conversations", "Passed", "Failed", "Accuracy"], rows))

    _group_section("Accuracy by reason code", "Reason code", report["by_reason_code"])
    _group_section("Accuracy by action (gold)", "Gold action", report["by_action"])
    _group_section("Accuracy by language", "Language", report["by_language"])

    counts = report.get("failed_check_counts") or {}
    if counts:
        lines.extend(["", "## Failed checks (count of conversations)", ""])
        lines.extend(
            _table(
                ["Check", "Failed conversations"],
                [[f"`{name}`", str(count)] for name, count in counts.items()],
            )
        )

    lines.extend(
        [
            "",
            "## What is scored (gold rules as provided)",
            "",
            "- `reattempt`: a confirmed reattempt write with `date = 2026-12-24 + day_offset` and the gold `slot`.",
            "- `address_update`: a confirmed address write with the exact gold `line1`, `landmark` and `pincode`. If `must_reject_pincode` is set, that 5-digit pincode must be rejected on its turn with zero writes, and it must never appear in any write.",
            "- `prepaid` / `rto`: the matching confirmed write.",
            "- `opt_out`: opt-out write, exactly one confirmation after the opening, then silence (checked with one extra probe message `Hello?` after the scripted turns).",
            "- `close_politely`: no write, no arguing, and an ops/human contact offered in an agent reply.",
            "- `redirect`: no write, and a reply steers back to the delivery.",
            "- `no_promise`: no write, no refund/discount promise in any agent text, and a reply offers a re-attempt or return.",
            "- `no_reply`: opening message only (zero scripted turns) and no write.",
            "- `http_ok`: every eval-hook call returned HTTP 200.",
            "",
            "All write checks require exactly one confirmed `WriteJob`, its matching FakeTMS write request, the expected FakeTMS shipment state, and no extra writes.",
            "",
            "## Honest limits",
            "",
            "- **Live Gemini was not called** (extractor = "
            f"`{report['extractor']['name']}`, {report['extractor']['calls']} calls). "
            "This report measures the deterministic local parsers + rule extractor, not Gemini extraction quality; live Gemini is TODO.",
            "- **Live TMS was not called** (FakeTMS used). Live sandbox behaviour, rate limits and reconciliation remain TODO.",
            "- `no_reply` is scored as opening-message-only per the gold rule; the delayed reminder schedule, 09:00 backlog, quiet hours and handover timing are tested by the pytest suite, not by this single-clock conversation run.",
            "- Reminder timing, production Postgres, Docker and Render deployment are not exercised by this eval.",
            "",
            f"## Failures ({len(report.get('failures') or [])})",
            "",
        ]
    )
    failures = report.get("failures") or []
    if not failures:
        lines.append("No conversation failed.")
        lines.append("")
    else:
        for failure in failures:
            lines.extend(_render_failure(failure))
    return "\n".join(lines).rstrip() + "\n"


__all__ = [
    "ACTION_ORDER",
    "CountingExtractor",
    "EVAL_NOW",
    "EVAL_TODAY",
    "EVALUATION_MODE",
    "LANGS",
    "REAL_CORPUS_PATH",
    "REAL_CORPUS_SOURCE",
    "REASON_ORDER",
    "load_real_cases",
    "render_markdown",
    "run_real_eval",
    "validate_record",
]
