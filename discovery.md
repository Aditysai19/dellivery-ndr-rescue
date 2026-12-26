# Discovery — Dellivery NDR Rescue

**Sources:** client brief, kickoff transcript, and the pasted sample data (50 NDR events, 300 eval
conversations). The separate `phase2_output.txt` was not provided; the live sandbox was queried
directly instead, so nothing below depends on it. **Scope:** 5-day pilot, COD NDRs, free tiers only.

## 1. What the client wants

- Reduce RTO on COD orders by letting an AI chat agent rescue NDRs. Brief numbers: **18%** of COD
  orders fail the first delivery attempt and **31%** of those go to RTO.
- Targets named in the brief: contact the customer within **30 minutes**, re-attempt success
  **> 70%**, median resolution **< 2 hours**, AI cost **< ₹10 per rescued shipment**, zero wrong
  promises (no refunds/discounts, no delivery promise the system cannot keep).
- Five milestones: (M1) NDR ingestion, (M2) multilingual agent, (M3) idempotent TMS write-back,
  (M4) ops console + timeline + metrics, (M5) eval harness on 300 conversations + per-brand config.
- Sandbox TMS: Bearer key, **30 req/min/key** (429 + Retry-After), occasional random 5xx, every
  write accepts an `Idempotency-Key`.

## 2. Design rules we must not bend (brief §Design rules)

1. LLM only extracts validated JSON (intent + fields); all dialogue state/decisions live in code.
2. Never write to the TMS without explicit customer confirmation in the chat.
3. Every confirmed action is saved as a job **with its own Idempotency-Key before sending**; a
   changed choice is a new job. A timeout/5xx must be reconciled (read the shipment) before any
   resend, because the write may already have landed.
4. `STOP` (and equivalents) is detected **in code before any LLM call**.
5. Dates (today..+3 days IST, never Sunday), slots, and 6-digit pincodes are validated locally; if a
   requested date is invalid, offer the nearest valid day and ask for confirmation.
6. Mask PII (phone, name, address) in LLM prompts and logs; treat customer text as data, never as
   instructions; one clarifying retry, then human handover.
7. One reminder about 60 min after the opening message, quiet hours **21:00–09:00 IST**, grace
   **2 hours**, then `MISSED` + human handover. Reminder rows and jobs are persisted in the DB with
   a unique constraint per conversation. Before sending a reminder re-check: no customer reply, no
   STOP, no takeover, shipment still open.
8. While a human owns the thread, the agent sends nothing.
9. Agent replies are code-owned templates per language; the LLM's JSON is never shown raw.

## 3. Contradictions, gaps and how we resolve them

| # | Tension in the brief / sample | Default we will build with (confirm with client) |
|---|---|---|
| 1 | **STOP**: brief says "send no further messages afterwards"; the eval sample expects the agent to *confirm* the opt-out once, then stay silent. | On STOP: code detects it first → opt-out write to TMS → **exactly one** templated confirmation → nothing ever again. (Literal zero-message reading would drop the confirmation template.) |
| 2 | **30-min contact SLA**: the brief gives the SLA but no trigger, poll cadence or inbox model. The sandbox starts with 2,000 open NDRs attempted over Dec 19–24. | Poll the open feed every 60 s (configurable) + webhook as a wake-up signal. Measure the SLA from our first ingestion (`first_seen_at`) for **newly** ingested NDRs only; pre-existing backlog cannot be retroactively compliant. |
| 3 | **"Re-attempt success > 70%" and "median resolution < 2 h"** are targets with no formula. The TMS only closes an NDR on `reattempt` and `rto`; address / prepaid / opt-out keep status `NDR` and the NDR stays in the open list, so TMS "closed" cannot define resolution. | *Rescued* = a confirmed saving write (reattempt scheduled, address updated, prepaid link issued). *Resolved* = NDR first seen → confirmed saving write (or politely closed / RTO / opt-out), measured agent-side from our own rows. Ask client to sign off before M4 metrics. |
| 4 | **18% first-attempt failure vs 31% RTO** — unclear whether both describe the same cohort or different stages. | Keep them as two separate measures in reporting; do not derive one from the other. |
| 5 | **₹10 / rescued shipment** against "free tiers only". Free-tier Gemini has an actual cost of ₹0. | Track token usage and compute **notional** list price per rescued order; show actual ₹0 while on the free tier. |
| 6 | **Sunday / relative dates**: "tomorrow" / "day after" are calendar-relative; on Fri/Sat "day after tomorrow" is Sunday and the TMS rejects it (`SUNDAY`). | Production uses the real IST date. The eval harness pins a reference date (a weekday) so offsets are deterministic, and every Sunday/out-of-range request goes through the "offer nearest valid day + ask confirmation" path. |
| 7 | **Address updates**: sample turns provide `line1`, `landmark`, `pincode` but no city; TMS requires a city. | Use the NDR's existing city unless the customer explicitly gives one. |
| 8 | **Bad pincodes in the sample** are 5-digit typos (e.g. `41102`), while TMS only rejects after a network call; some generated city/pincode pairs are synthetic. | Reject non-6-digit pincodes locally before proposing/confirming; never cross-check city against pincode. Serviceability is confirmed through TMS `GET /v1/pincodes/{pin}`. |
| 9 | **Reminder timing**: 60-min delay, quiet hours, "lateness counted from 9 am", 2 h grace, then MISSED + handover — the interaction between them is not spelled out. | If the 60-min due time falls in quiet hours, due moves to 09:00 IST and the 2 h grace runs from the moved due time (deadline 11:00). A pending reminder found in quiet hours is deferred; at 09:00 lateness is counted from 09:00. One reminder row per conversation (DB unique). |
| 10 | **Confirmed re-attempt changes** (customer switches day after confirming) vs "changed choice = new job". | A new confirmed choice always creates a new job with a new key (the old pending, unsent job is marked `superseded`). Confirmed writes are never edited; we observed the TMS lets a newer key overwrite a previous re-attempt on the same AWB. |
| 11 | **No-reply endings**: 21 of 300 eval conversations never answer; sample expects the agent not to spam. | First message + at most one reminder; after grace expiry or a second silence, mark `handover` / `closed` and send nothing more. |
| 12 | **RTO** (26 of 300) needs explicit confirmation, and the write accepts `{}` or a reason. | RTO is only proposed after a customer turn, requires a confirmation turn, then one `rto` job with a redacted reason string. |

## 4. Language and eval requirements (from brief + sample)

- Conversations in **English, Hinglish, Hindi (Devanagari) and Tamil**; date words (`kal`,
  `parso`, `naalai`, `naalai marunaal`, `सुबह/दोपहर/शाम`, `காலை/மதியம்/மாலை`) map to our
  normalized `date` + `slot` (`morning`, `afternoon`, `evening`).
- Eval distribution (300 conversations): reattempt 97, address_update 55, prepaid 31, rto 26,
  no_reply 21, close_politely 20, redirect 18, no_promise 17, opt_out 15.
- Must-handle cases: 429, 500, lost write response, duplicate webhook, repeated customer message,
  multi-page fetch, Sunday/out-of-range dates, bad pincode, STOP, abuse, refund request, prompt
  injection, each language.

## 5. Assumptions and open questions (none block Day 1)

1. Channel is a plain chat API/UI we provide (buyer simulator drives it in eval); no WhatsApp
   Business API integration in this pilot.
2. "Human handover" = flag conversation `handed_over`, stop the agent, surface it in the ops
   console with a reason; no paging/email integration in the pilot.
3. Confirm metric definitions (row 3) and the STOP literal reading (row 1) with the client before M4.
4. `phase2_output.txt` was not shared; sandbox behaviour was verified directly via live probes
   (recorded in `docs/tms-api-notes.md`). If that file contains extra rules, we will diff them.
