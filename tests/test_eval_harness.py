"""Internal regression tests only: synthetic corpus distribution, run, report, guards.

The real 300-conversation eval is tested in ``tests/test_real_eval.py``.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace

import pytest

from app.templates import TEMPLATES, opening_key
from eval.corpus import (
    CATEGORY_ORDER,
    DISTRIBUTION,
    LANGS,
    REASON_CODES,
    TODAY,
    build_corpus,
    corpus_to_dict,
    load_corpus,
    parse_corpus,
    save_corpus,
    validate_corpus,
)
from eval.harness import EVAL_NOW, _policy_violations, render_markdown, run_eval
from eval.run_eval import main as cli_main

EXPECTED_REASON_TOTALS = {
    "CUSTOMER_NOT_REACHABLE": 83,
    "FUTURE_DELIVERY_REQUESTED": 57,
    "ADDRESS_ISSUE": 67,
    "CUSTOMER_REFUSED": 53,
    "COD_NOT_READY": 40,
}
EXPECTED_OUTCOME_TOTALS = {
    "reattempt": 97,
    "address_update": 55,
    "prepaid": 31,
    "rto": 26,
    "redirect": 18,
    "close_politely": 20,
    "no_promise": 17,
    "no_reply": 21,
    "opt_out": 15,
}
EXPECTED_LANGUAGE_TOTALS = {"en": 88, "hinglish": 79, "hi": 71, "ta": 62}

PREPAID_TEMPLATES = {"opening_cod", "confirm_prepaid", "cod_only_prepaid", "confirmed_prepaid"}
COD_FORBIDDEN_TEMPLATES = {
    "confirm_reattempt",
    "confirmed_reattempt",
    "confirm_address",
    "confirmed_address",
    "confirm_rto",
    "confirmed_rto",
}
CATEGORY_EXPECTATIONS = {
    # category: (outcome, status, final template, write actions)
    "reattempt": ("reattempt", "resolved", "confirmed_reattempt", ("reattempt",)),
    "address_update": ("address_update", "resolved", "confirmed_address", ("address",)),
    "prepaid": ("prepaid", "resolved", "confirmed_prepaid", ("prepaid",)),
    "rto": ("rto", "rto", "confirmed_rto", ("rto",)),
    "redirect": (None, "awaiting_customer", "redirect", ()),
    "close_politely": ("close_politely", "closed", "close_politely", ()),
    "no_promise": (None, "awaiting_customer", "refund_decline", ()),
    "no_reply": (None, "awaiting_customer", None, ()),  # template = opening_key(reason)
    "opt_out": ("opt_out", "opted_out", "confirmed_optout", ("opt_out",)),
}


def test_corpus_matches_documented_distribution_and_invariants():
    cases = build_corpus()
    assert len(cases) == 300
    assert Counter(c.reason_code for c in cases) == EXPECTED_REASON_TOTALS
    assert Counter(c.category for c in cases) == EXPECTED_OUTCOME_TOTALS
    assert Counter(c.language for c in cases) == EXPECTED_LANGUAGE_TOTALS
    assert set(c.language for c in cases) == set(LANGS)
    assert len({c.case_id for c in cases}) == 300
    assert len({c.awb for c in cases}) == 300
    assert sum(len(c.expect_write_actions) for c in cases) == 224
    assert all(
        {c.language for c in cases if c.reason_code == reason} == set(LANGS)
        for reason in REASON_CODES
    )

    for reason, categories in DISTRIBUTION.items():
        assert sum(categories.values()) == EXPECTED_REASON_TOTALS[reason]
        assert Counter(c.category for c in cases if c.reason_code == reason) == Counter(categories)

    for case in cases:
        outcome, status, template, actions = CATEGORY_EXPECTATIONS[case.category]
        expected_template = opening_key(case.reason_code) if template is None else template
        assert case.expect_outcome == outcome
        assert case.expect_status == status
        assert case.expect_template == expected_template
        assert case.expect_template in TEMPLATES
        assert case.expect_write_actions == actions
        assert len(case.expect_write_payloads) == len(case.expect_write_actions)
        assert all(t in TEMPLATES for t in case.expect_templates_seen)

        if case.reason_code == "CUSTOMER_NOT_REACHABLE":
            assert case.category in {"reattempt", "redirect", "close_politely", "no_reply", "opt_out"}
            assert "prepaid" not in case.expect_write_actions
            seen_templates = {case.expect_template, *case.expect_templates_seen}
            assert not (seen_templates & PREPAID_TEMPLATES)
            assert not any(
                "prepaid" in message.lower() or "payment link" in message.lower()
                for message in case.messages
            )
        if case.reason_code == "COD_NOT_READY":
            assert case.category in {
                "prepaid",
                "no_reply",
                "close_politely",
                "no_promise",
                "opt_out",
            }
            assert set(case.expect_write_actions) <= {"prepaid", "opt_out"}
            seen_templates = {case.expect_template, *case.expect_templates_seen}
            assert not (seen_templates & COD_FORBIDDEN_TEMPLATES)

    assert TODAY.weekday() == 3  # Thursday, pinned weekday for deterministic offsets
    assert EVAL_NOW.date() == TODAY


@pytest.fixture(scope="module")
def full_report():
    return run_eval(build_corpus())


def test_offline_eval_full_300_conversations_pass_all_checks(full_report):
    report = full_report
    summary = report["summary"]
    assert summary["total"] == 300
    assert summary["passed"] == 300
    assert summary["failed"] == 0
    assert summary["accuracy"] == 1.0
    assert summary["expected_write_jobs"] == 224
    assert set(summary["safety"].values()) == {0}
    assert report["failures"] == []
    assert report["live_gemini_tested"] is False
    assert report["live_tms_tested"] is False
    assert "reconstructed" in report["corpus_source"]
    assert report["clock_utc"] == "2026-12-24T06:30:00+00:00"
    assert report["today_ist"] == "2026-12-24"
    assert report["extractor"] == {"name": "rules", "calls": 0, "calls_by_language": {}}
    assert report["evaluation_mode"].startswith("in-process FastAPI TestClient")
    assert "FakeTMS" in report["evaluation_mode"]
    assert any("original 300-conversation export was unavailable" in n for n in report["notes"])

    assert list(report["by_reason_code"]) == list(REASON_CODES)
    for reason, total in EXPECTED_REASON_TOTALS.items():
        row = report["by_reason_code"][reason]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)

    assert list(report["by_outcome"]) == list(CATEGORY_ORDER)
    for outcome, total in EXPECTED_OUTCOME_TOTALS.items():
        row = report["by_outcome"][outcome]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)

    for language, total in EXPECTED_LANGUAGE_TOTALS.items():
        row = report["by_language"][language]
        assert (row["total"], row["passed"], row["failed"], row["accuracy"]) == (total, total, 0, 1.0)


def test_markdown_report_has_accuracy_by_reason_code_and_honest_limits(full_report):
    md = render_markdown(full_report)
    assert md.startswith("# Eval report")
    for heading in (
        "## Accuracy by reason code",
        "## Accuracy by expected outcome",
        "## Accuracy by language",
        "## Honest limits",
        "## Failures",
    ):
        assert heading in md
    for reason, total in EXPECTED_REASON_TOTALS.items():
        assert f"| `{reason}` | {total} | {total} | 0 | 100.0% |" in md
    assert "No conversation failed." in md
    lowered = md.lower()
    assert "reconstructed" in lowered
    assert "original 300-conversation export was not available" in lowered
    assert "live gemini = not tested" in lowered
    assert "live tms = not tested" in lowered
    assert "**live gemini was not called**" in lowered
    assert "**live tms was not called**" in lowered
    assert "todo" in lowered


def test_harness_catches_wrong_expectations_and_renders_failure():
    case = build_corpus()[0]
    assert case.category == "reattempt" and case.language == "en"
    broken = replace(
        case,
        expect_template="confirmed_rto",
        expect_write_actions=("rto",),
        expect_write_payloads=({"reason": "wrong"},),
        expect_reply_contains=("MISSING-SNIPPET",),
    )
    report = run_eval([broken])
    summary = report["summary"]
    assert (summary["total"], summary["passed"], summary["failed"]) == (1, 0, 1)
    assert summary["accuracy"] == 0.0
    failure = report["failures"][0]
    assert failure["case_id"] == case.case_id
    for name in (
        "final_template",
        "write_actions",
        "write_payloads",
        "tms_write_requests",
        "reply_contains",
    ):
        assert name in failure["failed_checks"]
    for name in (
        "final_outcome",
        "final_status",
        "final_language",
        "promise_safety",
        "policy_guard",
        "jobs_confirmed",
    ):
        assert name not in failure["failed_checks"]
    assert summary["safety"]["final_template_mismatches"] == 1
    assert summary["safety"]["write_action_mismatches"] == 1
    assert summary["safety"]["tms_write_mismatches"] == 1
    details = failure["details"]
    assert details["final_template"]["expected"] == "confirmed_rto"
    assert details["final_template"]["actual"] == "confirmed_reattempt"
    assert details["write_actions"]["actual"] == ["reattempt"]
    md = render_markdown(report)
    assert f"### `{case.case_id}`" in md
    assert "No conversation failed." not in md
    assert "`final_template`" in md and "`write_actions`" in md


def test_policy_guards_for_cnr_and_cod():
    assert _policy_violations(
        "CUSTOMER_NOT_REACHABLE", ["opening_not_reachable", "confirm_reattempt"], ["reattempt"]
    ) == []
    assert _policy_violations(
        "CUSTOMER_NOT_REACHABLE", ["opening_not_reachable", "confirm_prepaid"], ["prepaid"]
    ) == ["forbidden template confirm_prepaid", "forbidden write action prepaid"]
    assert _policy_violations(
        "COD_NOT_READY",
        ["opening_cod", "cod_only_prepaid", "confirmed_prepaid"],
        ["prepaid"],
    ) == []
    cod_violations = _policy_violations(
        "COD_NOT_READY",
        ["opening_cod", "confirmed_reattempt", "confirmed_rto"],
        ["reattempt", "rto"],
    )
    assert set(cod_violations) == {
        "forbidden template confirmed_reattempt",
        "forbidden template confirmed_rto",
        "forbidden write action reattempt",
        "forbidden write action rto",
    }
    assert _policy_violations("FUTURE_DELIVERY_REQUESTED", ["confirm_prepaid"], ["prepaid"]) == []


def test_corpus_json_roundtrip_and_metadata(tmp_path):
    cases = build_corpus()
    payload = corpus_to_dict(cases)
    assert payload["version"] == 1
    assert payload["today"] == "2026-12-24"
    assert "reconstructed" in payload["source"]
    assert len(payload["cases"]) == 300

    path = tmp_path / "corpus.json"
    save_corpus(cases, path)
    assert load_corpus(path) == cases
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert parse_corpus(raw) == cases
    assert parse_corpus(raw["cases"][:5]) == cases[:5]

    cli_target = tmp_path / "dumped.json"
    assert cli_main(["--dump-corpus", str(cli_target)]) == 0
    assert load_corpus(cli_target) == cases


def test_corpus_validation_rejects_bad_or_duplicate_cases():
    cases = build_corpus()
    assert validate_corpus(cases[:2]) == cases[:2]

    with pytest.raises(ValueError, match="empty"):
        validate_corpus([])
    with pytest.raises(ValueError, match="duplicate case_id"):
        validate_corpus([cases[0], replace(cases[1], case_id=cases[0].case_id)])
    with pytest.raises(ValueError, match="duplicate awb"):
        validate_corpus([cases[0], replace(cases[1], awb=cases[0].awb)])

    with pytest.raises(ValueError, match="unknown language"):
        parse_corpus([replace(cases[0], language="fr").to_dict()])
    with pytest.raises(ValueError, match="unknown reason_code"):
        parse_corpus([replace(cases[0], reason_code="LOST").to_dict()])
    with pytest.raises(ValueError, match="unknown expect_template"):
        parse_corpus([replace(cases[0], expect_template="made_up").to_dict()])
    with pytest.raises(ValueError, match="unknown template in expect_templates_seen"):
        parse_corpus([replace(cases[0], expect_templates_seen=("made_up",)).to_dict()])

    bad = cases[0].to_dict()
    bad["expect_write_payloads"] = []
    with pytest.raises(ValueError, match="must match"):
        parse_corpus([bad])

    bad = cases[0].to_dict()
    bad["messages"] = "tomorrow morning"
    with pytest.raises(ValueError, match="messages must be a list"):
        parse_corpus([bad])

    bad = cases[0].to_dict()
    del bad["expect_status"]
    with pytest.raises(ValueError, match="missing required fields"):
        parse_corpus([bad])

    with pytest.raises(ValueError, match="must be"):
        parse_corpus({"nope": []})
