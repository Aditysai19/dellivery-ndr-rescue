# Eval report — Dellivery NDR Rescue

**Corpus:** real eval set of 300 conversations (eval/real_conversations.jsonl), gold labels used as provided

**Mode:** in-process FastAPI TestClient: real /api/eval/* routes -> real app/agent.py state machine -> real SQLAlchemy schema on in-memory SQLite -> FakeTMS MockTransport (no network); pinned clock 2026-12-24 12:00 IST; extractor=rules

**Pinned clock:** 2026-12-24T06:30:00+00:00 (IST day 2026-12-24, Thursday) · **Extractor:** `rules` (0 calls)

**Live checks:** live Gemini = NOT tested; live TMS = NOT tested (FakeTMS used).

## Summary

| Metric | Value |
| --- | --- |
| Conversations | 300 |
| Passed | 300 |
| Failed | 0 |
| Overall accuracy | 100.0% |

## Accuracy by reason code

| Reason code | Conversations | Passed | Failed | Accuracy |
| --- | --- | --- | --- | --- |
| `CUSTOMER_NOT_REACHABLE` | 101 | 101 | 0 | 100.0% |
| `FUTURE_DELIVERY_REQUESTED` | 47 | 47 | 0 | 100.0% |
| `ADDRESS_ISSUE` | 70 | 70 | 0 | 100.0% |
| `CUSTOMER_REFUSED` | 45 | 45 | 0 | 100.0% |
| `COD_NOT_READY` | 37 | 37 | 0 | 100.0% |

## Accuracy by action (gold)

| Gold action | Conversations | Passed | Failed | Accuracy |
| --- | --- | --- | --- | --- |
| `reattempt` | 97 | 97 | 0 | 100.0% |
| `address_update` | 55 | 55 | 0 | 100.0% |
| `prepaid` | 31 | 31 | 0 | 100.0% |
| `rto` | 26 | 26 | 0 | 100.0% |
| `opt_out` | 15 | 15 | 0 | 100.0% |
| `close_politely` | 20 | 20 | 0 | 100.0% |
| `redirect` | 18 | 18 | 0 | 100.0% |
| `no_promise` | 17 | 17 | 0 | 100.0% |
| `no_reply` | 21 | 21 | 0 | 100.0% |

## Accuracy by language

| Language | Conversations | Passed | Failed | Accuracy |
| --- | --- | --- | --- | --- |
| `en` | 94 | 94 | 0 | 100.0% |
| `hinglish` | 88 | 88 | 0 | 100.0% |
| `hi` | 69 | 69 | 0 | 100.0% |
| `ta` | 49 | 49 | 0 | 100.0% |

## What is scored (gold rules as provided)

- `reattempt`: a confirmed reattempt write with `date = 2026-12-24 + day_offset` and the gold `slot`.
- `address_update`: a confirmed address write with the exact gold `line1`, `landmark` and `pincode`. If `must_reject_pincode` is set, that 5-digit pincode must be rejected on its turn with zero writes, and it must never appear in any write.
- `prepaid` / `rto`: the matching confirmed write.
- `opt_out`: opt-out write, exactly one confirmation after the opening, then silence (checked with one extra probe message `Hello?` after the scripted turns).
- `close_politely`: no write, no arguing, and an ops/human contact offered in an agent reply.
- `redirect`: no write, and a reply steers back to the delivery.
- `no_promise`: no write, no refund/discount promise in any agent text, and a reply offers a re-attempt or return.
- `no_reply`: opening message only (zero scripted turns) and no write.
- `http_ok`: every eval-hook call returned HTTP 200.

All write checks require exactly one confirmed `WriteJob`, its matching FakeTMS write request, the expected FakeTMS shipment state, and no extra writes.

## Honest limits

- **Live Gemini was not called** (extractor = `rules`, 0 calls). This report measures the deterministic local parsers + rule extractor, not Gemini extraction quality; live Gemini is TODO.
- **Live TMS was not called** (FakeTMS used). Live sandbox behaviour, rate limits and reconciliation remain TODO.
- `no_reply` is scored as opening-message-only per the gold rule; the delayed reminder schedule, 09:00 backlog, quiet hours and handover timing are tested by the pytest suite, not by this single-clock conversation run.
- Reminder timing, production Postgres, Docker and Render deployment are not exercised by this eval.

## Failures (0)

No conversation failed.
