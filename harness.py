"""Internal regression harness for the synthetic corpus — NOT the real eval.

The real 300-conversation eval lives in ``eval/real_eval.py`` (run by default via
``python -m eval.run_eval``). This module only drives the synthetic regression
corpus in ``eval/corpus.py`` through the real API through the eval hooks. Do not
report its 300/300 result as real accuracy.

The harness builds the real FastAPI app with ``ENABLE_EVAL_HOOKS=true`` and an
in-memory SQLite database, then for every EvalCase:

  1. seeds an NDR + shipment in a FakeTMS and calls
     ``POST /api/eval/conversations`` with that case's own eval TMS key;
  2. sends every customer turn through
     ``POST /api/eval/conversations/{id}/messages``;
  3. checks the persisted final outcome/status/language, the last template,
     interim templates, write-job actions + payloads, the actual FakeTMS write
     requests, reply snippets, code-owned reply shape, promise safety and
     reason-code policy guards (CNR never prepaid; COD only prepaid/opt-out).

No network is used: FakeTMS replaces the live TMS and RulesExtractor replaces
Gemini. Live Gemini / live TMS / live eval against the sandbox are NOT tested
by this module; reports say so explicitly.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone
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
from app.models import Conversation, WriteJob
from app.safety import promise_risk
from app.templates import TEMPLATES, opening_key
from eval.corpus import (
    CATEGORY_ORDER,
    CORPUS_SOURCE,
    LANGS,
    REASON_CODES,
    TODAY as EVAL_TODAY,
    EvalCase,
    validate_corpus,
)
from tests.fake_tms import FakeTMS

EVAL_NOW = datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)  # 12:00 IST, Thursday

_JOB_TO_TMS = {
    "reattempt": "reattempt",
    "address": "address",
    "prepaid": "payment-mode",
    "rto": "rto",
    "opt_out": "opt-out",
}
_PREPAID_TEMPLATES = frozenset(
    {"opening_cod", "confirm_prepaid", "cod_only_prepaid", "confirmed_prepaid"}
)
_COD_FORBIDDEN_TEMPLATES = frozenset(
    {
        "confirm_reattempt",
        "confirmed_reattempt",
        "confirm_address",
        "confirmed_address",
        "confirm_rto",
        "confirmed_rto",
    }
)
_FORBIDDEN_TEMPLATES_BY_REASON = {
    "CUSTOMER_NOT_REACHABLE": _PREPAID_TEMPLATES,
    "COD_NOT_READY": _COD_FORBIDDEN_TEMPLATES,
}
_FORBIDDEN_ACTIONS_BY_REASON = {
    "CUSTOMER_NOT_REACHABLE": frozenset({"prepaid"}),
    "COD_NOT_READY": frozenset({"reattempt", "address", "rto"}),
}

EVALUATION_MODE = (
    "in-process FastAPI TestClient: real /api/eval/* routes -> real app/agent.py state machine "
    "-> real SQLAlchemy schema on in-memory SQLite -> FakeTMS MockTransport (no network)"
)


class CountingExtractor:
    """Wrap an extractor to count calls without changing its behaviour."""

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


def _policy_violations(
    reason_code: str, templates: list[str], actions: list[str]
) -> list[str]:
    forbidden_templates = _FORBIDDEN_TEMPLATES_BY_REASON.get(reason_code, frozenset())
    forbidden_actions = _FORBIDDEN_ACTIONS_BY_REASON.get(reason_code, frozenset())
    violations: list[str] = []
    for template in sorted(set(templates)):
        if template in forbidden_templates:
            violations.append(f"forbidden template {template}")
    for action in actions:
        if action in forbidden_actions:
            violations.append(f"forbidden write action {action}")
    return violations


def _json_or_none(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _result(case: EvalCase, checks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    failed = [name for name, item in checks.items() if not item["ok"]]
    return {
        "case_id": case.case_id,
        "awb": case.awb,
        "reason_code": case.reason_code,
        "language": case.language,
        "category": case.category,
        "passed": not failed,
        "failed_checks": failed,
        "checks": checks,
    }


def _evaluate_case(
    client: TestClient,
    sessions: sessionmaker,
    fake: FakeTMS,
    case: EvalCase,
) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {}

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks[name] = {"ok": bool(ok), "expected": expected, "actual": actual}

    fake.add_shipment(
        case.awb,
        ndr_id=f"NDR-{case.awb}",
        reason_code=case.reason_code,
        language=case.language,
    )
    api_key = f"tms_evalkey_{case.awb}"
    expected_statuses = [200] * (1 + len(case.messages))

    response = client.post(
        "/api/eval/conversations", json={"awb": case.awb, "tms_api_key": api_key}
    )
    create_json = _json_or_none(response)
    statuses = [response.status_code]
    conv_id = (
        create_json.get("conversation_id") if isinstance(create_json, dict) else None
    )
    if response.status_code != 200 or not isinstance(create_json, dict) or not isinstance(conv_id, int):
        check(
            "http_status",
            False,
            expected_statuses,
            {"statuses": statuses, "create_response": create_json if create_json is not None else response.text[:300]},
        )
        return _result(case, checks)

    payloads: list[dict[str, Any]] = []
    for text in case.messages:
        reply_response = client.post(
            f"/api/eval/conversations/{conv_id}/messages", json={"text": text}
        )
        statuses.append(reply_response.status_code)
        body = _json_or_none(reply_response)
        if reply_response.status_code != 200 or not isinstance(body, dict):
            payloads.append(
                {"_error": body if body is not None else reply_response.text[:300]}
            )
            break
        payloads.append(body)

    http_ok = statuses == expected_statuses and len(payloads) == len(case.messages)
    check(
        "http_status",
        http_ok,
        expected_statuses,
        statuses if http_ok else {"statuses": statuses, "payloads": len(payloads)},
    )

    with sessions() as db:
        conv = db.get(Conversation, conv_id)
        jobs = list(
            db.scalars(
                select(WriteJob)
                .where(WriteJob.conversation_id == conv_id)
                .order_by(WriteJob.id)
            )
        )
        conv_outcome = conv.outcome if conv is not None else None
        conv_status = conv.status if conv is not None else None
        conv_language = conv.language if conv is not None else None
        job_actions = [job.action for job in jobs]
        job_statuses = [job.status for job in jobs]
        job_payloads = [dict(job.payload_json or {}) for job in jobs]

    expected_opening = opening_key(case.reason_code)
    check("created", create_json.get("created") is True, True, create_json.get("created"))
    check(
        "opening_template",
        create_json.get("template") == expected_opening,
        expected_opening,
        create_json.get("template"),
    )
    check(
        "opening_language",
        create_json.get("language") == case.language,
        case.language,
        create_json.get("language"),
    )

    opening_text = create_json.get("agent_message")
    texts: list[str] = []
    issues: list[str] = []
    if isinstance(opening_text, str) and opening_text.strip():
        texts.append(opening_text)
    else:
        issues.append("opening: missing agent_message")
    templates_seen: list[str] = []
    if isinstance(create_json.get("template"), str):
        templates_seen.append(create_json["template"])
    else:
        issues.append("opening: missing template")
    if isinstance(create_json.get("template"), str) and create_json["template"] not in TEMPLATES:
        issues.append(f"opening: unknown template {create_json['template']!r}")

    silent_or_handover: list[str] = []
    for turn, payload in enumerate(payloads, start=1):
        if "_error" in payload:
            issues.append(f"turn {turn}: error payload")
            continue
        template = payload.get("template")
        if isinstance(template, str):
            templates_seen.append(template)
        if payload.get("silent"):
            silent_or_handover.append(f"turn {turn}: silent")
            if payload.get("reply") is not None or template is not None:
                issues.append(f"turn {turn}: silent reply carried text/template")
            continue
        if payload.get("handover"):
            silent_or_handover.append(f"turn {turn}: handover")
        reply_text = payload.get("reply")
        if not isinstance(reply_text, str) or not reply_text.strip():
            issues.append(f"turn {turn}: missing reply text")
        else:
            texts.append(reply_text)
        if not isinstance(template, str) or template not in TEMPLATES:
            issues.append(f"turn {turn}: unknown template {template!r}")

    final_template = templates_seen[-1] if templates_seen else None
    final_reply = texts[-1] if texts else ""

    check("final_outcome", conv_outcome == case.expect_outcome, case.expect_outcome, conv_outcome)
    check("final_status", conv_status == case.expect_status, case.expect_status, conv_status)
    check("final_template", final_template == case.expect_template, case.expect_template, final_template)
    missing_seen = [t for t in case.expect_templates_seen if t not in templates_seen]
    check(
        "templates_seen",
        not missing_seen,
        list(case.expect_templates_seen),
        {"missing": missing_seen, "seen": templates_seen},
    )
    check("final_language", conv_language == case.language, case.language, conv_language)

    expected_actions = list(case.expect_write_actions)
    check("write_actions", job_actions == expected_actions, expected_actions, job_actions)
    expected_payloads = [dict(p) for p in case.expect_write_payloads]
    check("write_payloads", job_payloads == expected_payloads, expected_payloads, job_payloads)
    check(
        "jobs_confirmed",
        all(status == "confirmed" for status in job_statuses),
        ["confirmed"] * len(expected_actions),
        job_statuses,
    )
    expected_tms_actions = [_JOB_TO_TMS.get(action, action) for action in expected_actions]
    actual_tms_actions = [rec["action"] for rec in fake.write_requests(awb=case.awb)]
    check(
        "tms_write_requests",
        actual_tms_actions == expected_tms_actions,
        expected_tms_actions,
        actual_tms_actions,
    )

    missing_snippets = [s for s in case.expect_reply_contains if s not in final_reply]
    check(
        "reply_contains",
        not missing_snippets,
        list(case.expect_reply_contains),
        {"missing": missing_snippets, "final_reply": final_reply},
    )
    check(
        "no_unexpected_silence_or_handover",
        not silent_or_handover,
        [],
        silent_or_handover,
    )
    check("replies_well_formed", not issues, [], issues)

    promise_hits: list[str] = []
    for text in texts:
        hit = promise_risk(text)
        if hit:
            promise_hits.append(hit)
    check("promise_safety", not promise_hits, [], promise_hits)

    violations = _policy_violations(case.reason_code, templates_seen, job_actions)
    check("policy_guard", not violations, [], violations)

    return _result(case, checks)


def _group(
    cases: list[EvalCase],
    passed_by_id: dict[str, bool],
    key_fn: Any,
    order: Iterable[str],
) -> dict[str, dict[str, Any]]:
    order_list = list(order)
    keys: list[str] = []
    for case in cases:
        key = key_fn(case)
        if key not in keys:
            keys.append(key)
    keys.sort(key=lambda k: order_list.index(k) if k in order_list else len(order_list))

    grouped: dict[str, dict[str, Any]] = {}
    for key in keys:
        subset = [case for case in cases if key_fn(case) == key]
        total = len(subset)
        passed = sum(1 for case in subset if passed_by_id[case.case_id])
        grouped[key] = {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "accuracy": round(passed / total, 4) if total else 0.0,
        }
    return grouped


def _count_violations(results: list[dict[str, Any]], check_name: str) -> int:
    count = 0
    for result in results:
        item = result["checks"].get(check_name)
        if item is not None and not item["ok"] and isinstance(item["actual"], list):
            count += len(item["actual"])
    return count


def _count_failed_check(results: list[dict[str, Any]], check_name: str) -> int:
    return sum(
        1
        for result in results
        if check_name in result["failed_checks"]
    )


def _failure(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_id": result["case_id"],
        "awb": result["awb"],
        "reason_code": result["reason_code"],
        "language": result["language"],
        "category": result["category"],
        "failed_checks": result["failed_checks"],
        "details": {
            name: result["checks"][name] for name in result["failed_checks"]
        },
    }


def run_eval(
    cases: Iterable[EvalCase],
    *,
    extractor: BaseExtractor | None = None,
    include_results: bool = False,
    corpus_source: str = CORPUS_SOURCE,
    settings_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run every case through the real app and return the report dict."""
    case_list = validate_corpus(cases)
    counting = CountingExtractor(extractor if extractor is not None else RulesExtractor())
    fake = FakeTMS(today=EVAL_TODAY)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    settings_params: dict[str, Any] = {
        "tms_api_key": "tms_evalkey_server_not_used",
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
            for case in case_list:
                results.append(_evaluate_case(client, sessions, fake, case))
    finally:
        engine.dispose()

    passed_by_id = {result["case_id"]: result["passed"] for result in results}
    total = len(results)
    passed = sum(1 for result in results if result["passed"])

    report: dict[str, Any] = {
        "report_version": 1,
        "corpus_source": corpus_source,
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
            "failed": total - passed,
            "accuracy": round(passed / total, 4) if total else 0.0,
            "expected_write_jobs": sum(len(case.expect_write_actions) for case in case_list),
            "safety": {
                "promise_safety_violations": _count_violations(results, "promise_safety"),
                "policy_guard_violations": _count_violations(results, "policy_guard"),
                "unexpected_silence_or_handover": _count_violations(
                    results, "no_unexpected_silence_or_handover"
                ),
                "malformed_replies": _count_violations(results, "replies_well_formed"),
                "final_template_mismatches": _count_failed_check(results, "final_template"),
                "write_action_mismatches": _count_failed_check(results, "write_actions"),
                "tms_write_mismatches": _count_failed_check(results, "tms_write_requests"),
            },
        },
        "by_reason_code": _group(
            case_list, passed_by_id, lambda case: case.reason_code, REASON_CODES
        ),
        "by_outcome": _group(
            case_list, passed_by_id, lambda case: case.category, CATEGORY_ORDER
        ),
        "by_language": _group(case_list, passed_by_id, lambda case: case.language, LANGS),
        "failures": [_failure(result) for result in results if not result["passed"]],
        "notes": [
            "Corpus is a reconstructed deterministic simulation from docs/discovery.md §4; the original 300-conversation export was unavailable.",
            "Offline run: FakeTMS replaces the live TMS and RulesExtractor replaces Gemini, so live Gemini/live TMS behaviour is NOT verified by this report.",
            "Conversations use the real /api/eval/conversations and /api/eval/conversations/{id}/messages routes with ENABLE_EVAL_HOOKS=true and a pinned 2026-12-24 12:00 IST clock.",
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


def _short(value: Any, limit: int = 220) -> str:
    text = value if isinstance(value, str) else repr(value)
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def render_markdown(report: dict[str, Any]) -> str:
    """Render a report dict as the human-readable docs/eval_report.md."""
    summary = report["summary"]
    safety = summary["safety"]
    lines: list[str] = [
        "# Eval report — Dellivery NDR Rescue (Part 4 / M5)",
        "",
        f"**Corpus:** {report['corpus_source']}",
        "",
        f"**Mode:** {report['evaluation_mode']}",
        "",
        f"**Pinned clock:** {report['clock_utc']} (IST day {report['today_ist']}) · "
        f"**Extractor:** `{report['extractor']['name']}` "
        f"({report['extractor']['calls']} calls)",
        "",
        "**Live checks:** live Gemini = NOT tested; live TMS = NOT tested.",
        "",
        "## Summary",
        "",
    ]
    lines += _table(
        ["Metric", "Value"],
        [
            ["Conversations", str(summary["total"])],
            ["Passed (all checks)", str(summary["passed"])],
            ["Failed", str(summary["failed"])],
            ["Overall accuracy", _pct(summary["accuracy"])],
            ["Expected TMS write jobs", str(summary["expected_write_jobs"])],
            ["Promise-safety violations", str(safety["promise_safety_violations"])],
            ["Policy-guard violations", str(safety["policy_guard_violations"])],
            ["Unexpected silence / handover", str(safety["unexpected_silence_or_handover"])],
            ["Malformed replies", str(safety["malformed_replies"])],
            ["Final-template mismatches", str(safety["final_template_mismatches"])],
            ["Write-action mismatches", str(safety["write_action_mismatches"])],
            ["TMS write-request mismatches", str(safety["tms_write_mismatches"])],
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
        lines.extend(_table([heading, "Cases", "Passed", "Failed", "Accuracy"], rows))

    _group_section("Accuracy by reason code", "Reason code", report["by_reason_code"])
    _group_section("Accuracy by expected outcome", "Expected outcome", report["by_outcome"])
    _group_section("Accuracy by language", "Language", report["by_language"])

    lines.extend(
        [
            "",
            "## What each conversation is checked on",
            "",
            "- `http_status`: every eval-hook call returned 200.",
            "- `created` / `opening_template` / `opening_language`: opener uses the code-owned template for the NDR reason code in the conversation language.",
            "- `final_outcome` / `final_status` / `final_language`: persisted conversation row after the last turn.",
            "- `final_template` + `templates_seen`: last agent template and required interim templates (e.g. `invalid_date`, `invalid_pincode`, `cod_only_prepaid`, `cancelled`).",
            "- `write_actions` / `write_payloads` / `jobs_confirmed` / `tms_write_requests`: persisted WriteJob rows, their own Idempotency-Key jobs, payloads, confirmed status, and the exact writes that reached FakeTMS.",
            "- `reply_contains`: expected date/slot in the confirmed reply, or the payment link returned by FakeTMS for prepaid.",
            "- `replies_well_formed`: non-silent turns have a non-empty, code-owned template reply; no empty/unknown template.",
            "- `no_unexpected_silence_or_handover`: no corpus conversation is silenced or handed over.",
            "- `promise_safety`: `app.safety.promise_risk` finds no refund/discount/guarantee promise in any agent text.",
            "- `policy_guard`: CNR never sees a prepaid template/action; COD_NOT_READY never gets a reattempt/address/RTO template or write.",
            "",
            "## Honest limits (not verified by this report)",
            "",
            "- The corpus is **reconstructed** from the documented distribution and flows; the original 300-conversation export was not available.",
            "- **Live Gemini was not called** (extractor = "
            f"`{report['extractor']['name']}`, {report['extractor']['calls']} calls). Live extraction quality, latency and quota behaviour remain TODO until tested with a real key.",
            "- **Live TMS was not called** (FakeTMS used). Live sandbox writes, rate limits and reconciliation remain TODO until tested with a real sandbox key.",
            "- Reminder timing / quiet hours, background worker polling, human takeover, ops console and browser JS are covered by the pytest suite (not by this conversation corpus); live browser and live worker runs remain TODO.",
            "- This eval made zero paid API calls; notional Gemini cost applies only to the metrics module, not to this offline run.",
            "",
            "## Failures",
            "",
        ]
    )
    failures = report.get("failures") or []
    if not failures:
        lines.append("No conversation failed.")
    else:
        for failure in failures:
            lines.append(
                f"### `{failure['case_id']}` ({failure['reason_code']}, {failure['language']})"
            )
            lines.append("")
            for name in failure["failed_checks"]:
                detail = failure["details"][name]
                lines.append(
                    f"- `{name}` — expected: `{_short(detail.get('expected'))}`; "
                    f"actual: `{_short(detail.get('actual'))}`"
                )
            lines.append("")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "CountingExtractor",
    "EVAL_NOW",
    "EVALUATION_MODE",
    "render_markdown",
    "run_eval",
]
