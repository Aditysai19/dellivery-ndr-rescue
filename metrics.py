"""Pilot metrics (M4): contacted, SLA, rescued/resolved, time to resolve, AI cost.

Definitions (agreed in docs/discovery.md):
  * contacted      - conversations with an opening message (`first_contacted_at`).
  * contact SLA    - opening message within `contact_sla_minutes` of the NDR's
                     `first_seen_at` (our own first ingestion). Backlog NDRs
                     cannot retroactively meet the SLA; this is measured from
                     when we first saw the row.
  * rescued        - confirmed saving writes: reattempt, address update, prepaid.
  * rescued_pct    - rescued / contacted.
  * resolved       - resolved outcomes: rescued ones plus RTO, opt-out and
                     politely closed.
  * time to resolve- minutes from NDR first_seen_at to resolved_at; median + p90.
  * AI cost        - notional Gemini list price from recorded token usage;
                     actual cost is Rs 0 on the free tier. Cost per rescued
                     shipment divides total notional cost by rescued count.
"""

from __future__ import annotations

import math
from datetime import datetime
from statistics import median
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .clock import ensure_utc, now_utc
from .config import Settings
from .models import Conversation, NdrEvent, TimelineEvent
from .outcomes import RESCUED_OUTCOMES, RESOLVED_OUTCOMES

_USAGE_TOKEN_KEYS = (
    "promptTokenCount",
    "candidatesTokenCount",
    "thoughtsTokenCount",
    "totalTokenCount",
)


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _minutes_between(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    delta = (ensure_utc(end) - ensure_utc(start)).total_seconds() / 60.0
    return max(0.0, delta)


def _percent(part: int, whole: int) -> float:
    return round((part / whole) * 100.0, 2) if whole else 0.0


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return round(ordered[index], 2)


def _duration_stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"samples": 0, "median_minutes": None, "p90_minutes": None, "average_minutes": None}
    return {
        "samples": len(values),
        "median_minutes": round(float(median(values)), 2),
        "p90_minutes": _percentile(values, 0.90),
        "average_minutes": round(sum(values) / len(values), 2),
    }


def _llm_usage(db: Session) -> tuple[int, int, int]:
    """(usage-bearing calls, input tokens, output tokens) from timeline meta."""
    calls = 0
    tokens_in = 0
    tokens_out = 0
    rows = db.execute(
        select(TimelineEvent.meta_json).where(TimelineEvent.event == "llm.extract")
    ).all()
    for (meta,) in rows:
        if not isinstance(meta, dict):
            continue
        usage = meta.get("usage")
        if not isinstance(usage, dict):
            continue
        if not any(k in usage for k in _USAGE_TOKEN_KEYS):
            continue  # empty / unrelated metadata is not a billable call
        prompt = _as_int(usage.get("promptTokenCount"))
        candidates = _as_int(usage.get("candidatesTokenCount"))
        thoughts = _as_int(usage.get("thoughtsTokenCount"))
        # A response with a usage payload is one billable model call.
        calls += 1
        tokens_in += prompt
        outputs = candidates + thoughts
        if outputs == 0 and usage.get("totalTokenCount") is not None:
            outputs = max(0, _as_int(usage.get("totalTokenCount")) - prompt)
        tokens_out += outputs
    return calls, tokens_in, tokens_out


def _cost_inr(
    tokens_in: int, tokens_out: int, settings: Settings
) -> tuple[float, float]:
    usd = (
        tokens_in / 1_000_000.0 * float(settings.llm_price_input_usd_per_million)
        + tokens_out / 1_000_000.0 * float(settings.llm_price_output_usd_per_million)
    )
    return usd, usd * float(settings.usd_inr_rate)


def compute_metrics(
    db: Session, settings: Settings, *, now: datetime | None = None
) -> dict[str, Any]:
    """Compute the pilot dashboard metrics from our own database rows."""
    _ = ensure_utc(now or now_utc())  # accepted for API symmetry / future windows
    rows = db.execute(
        select(Conversation, NdrEvent.first_seen_at)
        .join(NdrEvent, NdrEvent.ndr_id == Conversation.ndr_id, isouter=True)
        .order_by(Conversation.id.asc())
    ).all()

    total = len(rows)
    contacted = 0
    within_sla = 0
    resolved = 0
    rescued = 0
    handed_over = 0
    by_outcome: dict[str, int] = {}
    contact_times: list[float] = []
    resolve_times: list[float] = []

    for conv, first_seen_at in rows:
        if conv.outcome:
            by_outcome[conv.outcome] = by_outcome.get(conv.outcome, 0) + 1
        if conv.human_takeover or conv.outcome == "handover":
            handed_over += 1
        if conv.first_contacted_at is not None:
            contacted += 1
            latency = _minutes_between(first_seen_at, conv.first_contacted_at)
            if latency is not None:
                contact_times.append(latency)
                if latency <= float(settings.contact_sla_minutes):
                    within_sla += 1
        if conv.outcome in RESCUED_OUTCOMES:
            rescued += 1
        if conv.outcome in RESOLVED_OUTCOMES:
            resolved += 1
            resolve_minutes = _minutes_between(first_seen_at, conv.resolved_at)
            if resolve_minutes is not None:
                resolve_times.append(resolve_minutes)

    calls, tokens_in, tokens_out = _llm_usage(db)
    notional_usd, notional_inr = _cost_inr(tokens_in, tokens_out, settings)
    notional_per_rescue = (notional_inr / rescued) if rescued else None
    actual_per_rescue = 0.0 if rescued else None

    return {
        "generated_at": ensure_utc(now or now_utc()).isoformat().replace("+00:00", "Z"),
        "total_conversations": total,
        "contacted": contacted,
        "contacted_within_sla": within_sla,
        "contact_sla_pct": _percent(within_sla, contacted),
        "contact_sla_target_minutes": int(settings.contact_sla_minutes),
        "rescued": rescued,
        "rescued_pct": _percent(rescued, contacted),
        "resolved": resolved,
        "resolved_pct": _percent(resolved, contacted),
        "handed_over": handed_over,
        "by_outcome": dict(sorted(by_outcome.items())),
        "time_to_resolve": _duration_stats(resolve_times),
        "time_to_contact": _duration_stats(contact_times),
        "llm": {
            "calls": calls,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "notional_usd": round(notional_usd, 6),
            "notional_cost_inr": round(notional_inr, 6),
            "actual_cost_inr": 0.0,
            "notional_cost_per_rescued_inr": (
                round(notional_per_rescue, 6) if notional_per_rescue is not None else None
            ),
            "actual_cost_per_rescued_inr": actual_per_rescue,
            "free_tier": True,
            "price_input_usd_per_million": float(settings.llm_price_input_usd_per_million),
            "price_output_usd_per_million": float(settings.llm_price_output_usd_per_million),
            "usd_inr_rate": float(settings.usd_inr_rate),
        },
        "definitions": {
            "contacted": "Conversations with an opening message sent.",
            "contact_sla": (
                f"Opening message within {int(settings.contact_sla_minutes)} min of our first "
                "ingestion (first_seen_at) of the NDR."
            ),
            "rescued": "Confirmed saving writes: reattempt, address update or prepaid link.",
            "rescued_pct": "rescued / contacted.",
            "resolved": (
                "Resolved outcomes: reattempt, address_update, prepaid, rto, opt_out, close_politely."
            ),
            "time_to_resolve": "Median minutes from NDR first_seen_at to resolved_at.",
            "cost": (
                "Notional Gemini list price from recorded token usage; actual cost is Rs 0 "
                "on the free tier. Per rescued shipment = total notional cost / rescued count."
            ),
        },
    }


__all__ = ["compute_metrics"]
