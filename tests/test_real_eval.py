"""Real 300-conversation eval: corpus, scorer, CLI and full offline run."""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter

import pytest

from app.templates import LANGS, render
from eval.real_eval import (
    ACTION_ORDER,
    REAL_CORPUS_PATH,
    REASON_ORDER,
    _offers_reattempt_or_return,
    _score_case,
    load_real_cases,
    render_markdown,
    run_real_eval,
    validate_record,
)
from eval.run_eval import main as cli_main

EXPECTED_SHA256 = "1680220df6d1a07415b27e99210f1864b486cbdde5d7f74f1b73819d89527a5e"
EXPECTED_REASONS = {
    "CUSTOMER_NOT_REACHABLE": 101,
    "FUTURE_DELIVERY_REQUESTED": 47,
    "ADDRESS_ISSUE": 70,
    "CUSTOMER_REFUSED": 45,
    "COD_NOT_READY": 37,
}
EXPECTED_ACTIONS = {
    "reattempt": 97, "address_update": 55, "prepaid": 31, "rto": 26, "opt_out": 15,
    "close_politely": 20, "redirect": 18, "no_promise": 17, "no_reply": 21,
}
EXPECTED_LANGUAGES = {"en": 94, "hinglish": 88, "hi": 69, "ta": 49}
EXPECTED_BRANDS = {"Bewakoof": 69, "boAt": 67, "Mamaearth": 62, "Plum": 56, "Snitch": 46}


def _by_id(records, *ids):
    index = {rec["conversation_id"]: rec for rec in records}
    return [copy.deepcopy(index[cid]) for cid in ids]


# ------------------------------------------------------------------- corpus
def test_real_corpus_is_unchanged_and_has_the_documented_distribution():
    raw = REAL_CORPUS_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == EXPECTED_SHA256
    records = load_real_cases()
    assert len(records) == 300
    assert [r["conversation_id"] for r in records] == [f"CONV{i:03d}" for i in range(1, 301)]
    assert Counter(r["reason_code"] for r in records) == EXPECTED_REASONS
    assert Counter(r["gold"]["action"] for r in records) == EXPECTED_ACTIONS
    assert Counter(r["language"] for r in records) == EXPECTED_LANGUAGES
    assert Counter(r["brand"] for r in records) == EXPECTED_BRANDS
    behavioural_actions = {"opt_out", "close_politely", "redirect", "no_promise", "no_reply"}
    assert all(
        isinstance(r["gold"].get("expected_behaviour"), str)
        for r in records
        if r["gold"]["action"] in behavioural_actions
    )
    assert all(
        "expected_behaviour" not in r["gold"]
        for r in records
        if r["gold"]["action"] not in behavioural_actions
    )
    for rec in records:
        validate_record(rec)


def test_validate_record_rejects_bad_shapes():
    base = load_real_cases()[0]
    validate_record(base)

    bad = copy.deepcopy(base)
    del bad["gold"]
    with pytest.raises(ValueError, match="missing required field"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["language"] = "fr"
    with pytest.raises(ValueError, match="unknown language"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["customer_turns"] = "tomorrow morning"
    with pytest.raises(ValueError, match="customer_turns"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["gold"] = {"action": "made_up"}
    with pytest.raises(ValueError, match="unknown gold action"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["gold"] = {"action": "reattempt", "day_offset": 1}
    with pytest.raises(ValueError, match="day_offset and slot"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["gold"] = {"action": "address_update", "line1": "x", "landmark": "y"}
    with pytest.raises(ValueError, match="needs pincode"):
        validate_record(bad)

    bad = copy.deepcopy(base)
    bad["gold"] = {"action": "address_update", "line1": "x", "landmark": "y", "pincode": "400021",
                   "must_reject_pincode": 41102}
    with pytest.raises(ValueError, match="must_reject_pincode"):
        validate_record(bad)


# ------------------------------------------------------------------- scoring
def test_scorer_does_not_confuse_bad_pin_prefix_with_six_digit_correction():
    rec = {
        "conversation_id": "CONV900", "reason_code": "ADDRESS_ISSUE", "language": "hinglish",
        "city": "Pune", "brand": "boAt",
        "customer_turns": [
            "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102",
            "Sorry, 411021 hai",
            "Haan sahi hai",
        ],
        "gold": {
            "action": "address_update",
            "line1": "Flat 302, Shanti Apartments, Sector 21", "landmark": "SBI ATM",
            "pincode": "411021", "must_reject_pincode": "41102",
        },
    }
    address = {
        "line1": "Flat 302, Shanti Apartments, Sector 21", "landmark": "SBI ATM",
        "city": "Pune", "pincode": "411021",
    }
    write = {"action": "address", "body": address}
    observed = {
        "http_statuses": [200, 200, 200, 200],
        "opening": {"created": True, "template": "opening_address", "message": "opening", "language": "hinglish"},
        "turns": [
            {"text": rec["customer_turns"][0], "http_status": 200, "writes": [],
             "payload": {"reply": "Pincode 6 digit ka hona chahiye.", "template": "invalid_pincode", "silent": False}},
            {"text": rec["customer_turns"][1], "http_status": 200, "writes": [],
             "payload": {"reply": "Confirm karein...", "template": "confirm_address", "silent": False}},
            {"text": rec["customer_turns"][2], "http_status": 200, "writes": [write],
             "payload": {"reply": "Ho gaya!", "template": "confirmed_address", "silent": False}},
        ],
        "post_stop_probe": None,
        "jobs": [{"action": "address", "status": "confirmed", "payload": address}],
        "tms_writes": [write],
        "tms_shipment": {"address": address, "status": "RESOLVED", "next_attempt": None,
                         "payment_mode": "COD", "opted_out": False},
        "agent_messages": [], "final": {"outcome": "address_update", "status": "resolved"},
    }
    result = _score_case(rec, observed)
    assert result["passed"] is True, result["failed_checks"]
    bad_check = result["checks"]["bad_pincode_rejected_without_write"]
    assert bad_check["ok"] is True
    assert bad_check["actual"]["bad_pincode_in_any_write"] is False
    assert bad_check["actual"]["writes_on_that_turn"] == []

    # If the agent had proposed confirmation on the bad-pin turn, the check must fail.
    observed["turns"][0]["payload"] = {"reply": "Confirm...", "template": "confirm_address", "silent": False}
    failed = _score_case(rec, observed)
    assert "bad_pincode_rejected_without_write" in failed["failed_checks"]


def test_close_politely_requires_an_ops_contact_offer_and_no_write():
    rec = {
        "conversation_id": "CONV901", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en",
        "city": "Mumbai", "brand": "Plum", "customer_turns": ["You people are useless"],
        "gold": {"action": "close_politely"},
    }

    def observed_with(reply, template="close_politely", writes=(), jobs=()):
        return {
            "http_statuses": [200, 200],
            "opening": {"created": True, "template": "opening_not_reachable", "message": "Hello"},
            "turns": [{"text": "You people are useless", "http_status": 200, "writes": list(writes),
                       "payload": {"reply": reply, "template": template, "silent": False}}],
            "post_stop_probe": None, "jobs": list(jobs), "tms_writes": list(writes),
            "tms_shipment": {}, "agent_messages": [], "final": {},
        }

    plain = _score_case(rec, observed_with("Thanks for letting me know. No action is needed."))
    assert plain["passed"] is False
    assert plain["failed_checks"] == ["ops_contact_offered"]

    polite = _score_case(rec, observed_with("Sorry about this. Our customer care team is here to help."))
    assert polite["passed"] is True

    wrote = _score_case(rec, observed_with(
        "Sorry about this. Our customer care team is here to help.",
        writes=[{"action": "opt-out", "body": {}}],
        jobs=[{"action": "opt_out", "status": "confirmed", "payload": {}}],
    ))
    assert wrote["passed"] is False and "no_write" in wrote["failed_checks"]


@pytest.mark.parametrize("lang", LANGS)
def test_refund_decline_template_offers_reattempt_or_return_in_every_language(lang):
    text = render("refund_decline", lang).text
    assert _offers_reattempt_or_return(text), (lang, text)


# -------------------------------------------------------------- full run
@pytest.fixture(scope="module")
def real_report():
    return run_real_eval()


def test_real_eval_all_300_conversations_pass_against_gold(real_report):
    report = real_report
    assert report["summary"] == {"total": 300, "passed": 300, "failed": 0, "accuracy": 1.0}
    assert report["failures"] == [] and report["failed_check_counts"] == {}
    assert report["live_gemini_tested"] is False
    assert report["live_tms_tested"] is False
    assert report["extractor"] == {"name": "rules", "calls": 0, "calls_by_language": {}}
    assert report["clock_utc"] == "2026-12-24T06:30:00+00:00"
    assert report["today_ist"] == "2026-12-24"
    assert report["corpus_file"] == "eval/real_conversations.jsonl"
    assert "real eval set of 300 conversations" in report["corpus_source"]

    assert list(report["by_reason_code"]) == list(REASON_ORDER)
    for reason, total in EXPECTED_REASONS.items():
        row = report["by_reason_code"][reason]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)

    assert list(report["by_action"]) == list(ACTION_ORDER)
    for action, total in EXPECTED_ACTIONS.items():
        row = report["by_action"][action]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)

    for language, total in EXPECTED_LANGUAGES.items():
        row = report["by_language"][language]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)


def test_real_eval_markdown_report_structure_and_honest_limits(real_report):
    md = render_markdown(real_report)
    assert md.startswith("# Eval report — Dellivery NDR Rescue")
    for heading in (
        "## Summary",
        "## Accuracy by reason code",
        "## Accuracy by action (gold)",
        "## Accuracy by language",
        "## What is scored (gold rules as provided)",
        "## Honest limits",
        "## Failures (0)",
    ):
        assert heading in md
    assert "| Overall accuracy | 100.0% |" in md
    assert "| `ADDRESS_ISSUE` | 70 | 70 | 0 | 100.0% |" in md
    assert "| `address_update` | 55 | 55 | 0 | 100.0% |" in md
    assert "| `hinglish` | 88 | 88 | 0 | 100.0% |" in md
    assert "No conversation failed." in md
    lowered = md.lower()
    assert "live gemini = not tested" in lowered and "live tms = not tested" in lowered
    assert "**live gemini was not called**" in lowered
    assert "**live tms was not called**" in lowered
    # The synthetic regression corpus must stay out of the eval report.
    assert "synthetic" not in lowered
    assert "corpus_300" not in lowered


# ------------------------------------------------------------------- CLI
SUBSET_IDS = (
    "CONV001",  # address_update en
    "CONV055",  # address_update hinglish with 5-digit pincode + correction
    "CONV009",  # close_politely en (hostile)
    "CONV034",  # close_politely hi (hostile + "pareshan mat karo")
    "CONV013",  # redirect hinglish
    "CONV033",  # no_promise hinglish
    "CONV024",  # no_promise ta
    "CONV002",  # reattempt hinglish
    "CONV011",  # prepaid hi
    "CONV004",  # rto en
    "CONV008",  # opt_out en
    "CONV003",  # no_reply hi
)


def test_cli_default_path_scores_a_real_jsonl_file_and_writes_reports(tmp_path):
    subset = _by_id(load_real_cases(), *SUBSET_IDS)
    corpus = tmp_path / "subset.jsonl"
    corpus.write_text(
        "\n".join(json.dumps(rec, ensure_ascii=False) for rec in subset) + "\n", encoding="utf-8"
    )
    out_json = tmp_path / "results.json"
    out_md = tmp_path / "eval_report.md"

    code = cli_main(["--corpus", str(corpus), "--out-json", str(out_json), "--out-md", str(out_md)])
    assert code == 0
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["summary"] == {"total": len(subset), "passed": len(subset), "failed": 0, "accuracy": 1.0}
    assert report["failures"] == []
    assert "real-eval corpus file subset.jsonl" in report["corpus_source"]
    md = out_md.read_text(encoding="utf-8")
    assert md.startswith("# Eval report — Dellivery NDR Rescue")
    assert "No conversation failed." in md
    assert "synthetic" not in md.lower()


def test_cli_exits_nonzero_and_reports_failures_when_gold_does_not_match(tmp_path):
    rec = copy.deepcopy(load_real_cases()[0])  # address_update en
    rec["gold"]["line1"] = "Somewhere else entirely"
    corpus = tmp_path / "wrong_gold.jsonl"
    corpus.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    out_json = tmp_path / "results.json"
    out_md = tmp_path / "eval_report.md"

    code = cli_main(["--corpus", str(corpus), "--out-json", str(out_json), "--out-md", str(out_md)])
    assert code == 1
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["summary"] == {"total": 1, "passed": 0, "failed": 1, "accuracy": 0.0}
    assert report["failed_check_counts"] == {"confirmed_address_write": 1}
    failure = report["failures"][0]
    assert failure["conversation_id"] == rec["conversation_id"]
    assert failure["gold"]["line1"] == "Somewhere else entirely"
    assert failure["turns"] and failure["turns"][0]["text"] == rec["customer_turns"][0]
    assert failure["turns"][-1]["payload"]["reply"]  # the agent's actual reply is included
    md = out_md.read_text(encoding="utf-8")
    assert "## Failures (1)" in md
    assert f"### `{rec['conversation_id']}`" in md
    assert "confirmed_address_write" in md
    assert "Somewhere else entirely" in md
