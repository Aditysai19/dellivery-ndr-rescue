# Dellivery NDR Rescue

An AI chat agent that rescues **Cash-on-Delivery (COD) NDRs** ("customer not available" failed
deliveries) by talking to the customer in **English, Hinglish, Hindi or Tamil**, confirming a new
delivery attempt, an address update or a prepaid conversion, and writing the confirmed choice back
to the TMS.

This is the 5-day pilot build described in [`docs/discovery.md`](docs/discovery.md).
**App version:** `0.4.0` (Part 4 / M5). **Stack:** Python, FastAPI, SQLAlchemy (SQLite locally,
Postgres target), plain HTML/CSS/JS, pytest, Docker files for deployment. One swappable LLM
interface: Gemini free tier (`gemini-3.5-flash-lite`) or the built-in local rules extractor.
Free tiers only.

---

## Verification status (read this first)

Nothing below is claimed as live-verified unless it says so. Items marked **TODO** have code,
mocks or documentation but have **not been run against the real service/browser/environment**.

| Area | Status | What was actually run |
|---|---|---|
| Core rules, parsing, safety, job/idempotency logic, reminders, worker tick, state machine, templates in 4 languages | **Verified locally** | `py -X utf8 -m pytest --disable-warnings` → **598 passed, 1 warning** (in-memory SQLite, FakeTMS, fake clock; includes new DB-URL and deployment-config tests) |
| FastAPI routes: chat API, ops console API/auth, eval hooks, brand endpoint, metrics endpoint | **Verified locally** | pytest with `TestClient`; the real eval drives the real `/api/eval/*` routes |
| Opening-message fix per reason code in all 4 languages | **Verified locally** | Template tests + agent tests + 4-language tests; CNR openings never mention prepaid |
| Per-brand JSON config (`config/brands/*.json`) | **Verified locally** | `tests/test_brands.py`; unknown brand falls back to `default`; invalid files are skipped |
| Real eval on the 300-conversation dataset | **Verified offline only** | `py -X utf8 -m eval.run_eval` → **300/300 (100.0%)** against each record's `gold` using **FakeTMS** and **RulesExtractor** (0 extractor calls), pinned 2026-12-24. See [`docs/eval_report.md`](docs/eval_report.md) |
| Static chat/ops UI assets | **Partial** | Served by the app, HTML/CSP/route tests, `node --check` JS syntax. **TODO:** real browser click-through has not been done |
| Live Gemini extraction | **TODO — not tested** | Gemini client tests use a mock transport. No real Gemini API call was made |
| Live TMS calls from the app | **TODO — not tested** | Client and job tests use FakeTMS modelled on the live sandbox probes in [`docs/tms-api-notes.md`](docs/tms-api-notes.md). No app-driven live sandbox write was run |
| Eval against live Gemini / live sandbox TMS | **TODO — not tested / not implemented** | The real eval is offline-only; there is no live-mode flag |
| `DATABASE_URL` startup path (SQLite) | **Verified locally** | App created with `DATABASE_URL=sqlite:///…` through `Settings` → `make_engine` → `SessionLocal` → startup `init_db()`; `/health` OK and all tables created |
| Postgres / Neon | **TODO — live not tested** | `tests/test_db.py` checks `postgres://` / `postgresql://` → `postgresql+psycopg://`, query preservation and `sslmode=require` for remote hosts. No live Neon/Postgres server has been connected; `psycopg[binary]` is in `requirements.txt` |
| `pip install -r requirements.txt` | **Partial** | Installed into this machine's existing Python 3.14.7 environment (`psycopg[binary]` 3.3.11 added). A clean virtualenv / fresh-machine install is still **TODO** |
| Docker image build/run | **TODO — not tested** | `Dockerfile` and `.dockerignore` are provided only; Docker is not installed on this machine |
| Render blueprint / deployment | **TODO — not tested** | `render.yaml` and [`DEPLOY.md`](DEPLOY.md) are starting points; `tests/test_deploy_config.py` checks the blueprint/Dockerfile/ignore rules statically |
| Background worker against the live TMS | **TODO — not tested** | Worker ticks, polling, reminder sending and job resume are tested with FakeTMS + fake clock |
| 300-conversation eval set | **Available & used** | `eval/real_conversations.jsonl`: 300 records copied unmodified from the product owner's file (SHA-256 `1680220d…`), gold labels used as provided |

The one pytest warning is Starlette's `TestClient`/`httpx` deprecation notice, not a failure.
The offline eval is **not** evidence of live TMS or Gemini quality; it checks the code-owned state
machine, templates, guards, jobs and fake TMS write requests against the provided gold labels.

---

## What the system does

- **Code owns the conversation.** The LLM (when enabled) only extracts a small validated JSON
  intent/fields from PII-masked customer text. All state, validation, decisions and every
  customer-facing character come from `app/agent.py` + `app/templates.py` (37 templates × 4
  languages). The LLM's JSON is never shown raw.
- **STOP is handled in code before any LLM call.** One confirmation reply, an `opt_out` TMS write,
  then permanent silence. A hostile outburst that merely contains a "stop bothering me" complaint is
  handled as a polite close with an ops contact offer instead, with no write (and still no LLM call).
- **No TMS write without an explicit customer confirmation turn.** Each confirmed action is
  persisted as a `WriteJob` with its own `Idempotency-Key` before sending. A changed choice creates
  a new job and supersedes the old unsent one. Timeouts/5xx reads the shipment back to reconcile
  before any resend.
- **Local validation before anything is promised.** Dates must be today..today+3 IST and never
  Sunday; if Sunday/out of range the agent offers the nearest valid day and asks for confirmation.
  Slots are `morning` / `afternoon` / `evening`. Pincodes must be 6 digits locally; serviceability
  is checked with `GET /v1/pincodes/{pin}` before proposing an address.
- **No refunds, discounts, cashback or delivery guarantees.** Refund/discount requests get
  `refund_decline`; out-of-scope requests (another order, wrong item) and off-topic chatter
  (cricket scores, phone advice, weather…) get `redirect` and no write; "delivered already / no need"
  gets a polite close; hostile or abusive messages get `hostile_close` (no argument, customer-care
  contact offered, no write) and the chat ends.
- **COD_NOT_READY is gated.** The only saving action offered is a prepaid payment link. Asking for
  a reattempt, address change or RTO on a COD_NOT_READY NDR is answered with `cod_only_prepaid`.
- **CUSTOMER_NOT_REACHABLE never sees prepaid.** Its opening (`opening_not_reachable`) apologises
  for the missed customer and asks for a new date/time; it never offers or mentions prepaid.
- **CUSTOMER_REFUSED** opens with `opening_refused`: politely asks why, offers keeping the delivery
  or cancelling/RTO, and never promises refunds/discounts.
- **Reminders are persisted.** One reminder about 60 minutes after the opening, quiet hours
  21:00–09:00 IST, 2-hour grace; due time deferred to 09:00 if it lands in quiet hours; lateness
  counted from 09:00; at 11:00 a still-unanswered reminder becomes `MISSED` + human handover.
  A DB unique constraint enforces one reminder row per conversation, and conditions are re-checked
  before sending.
- **Human takeover silences the agent.** While a human owns a thread, agent replies are suppressed;
  the ops console surfaces handover conversations.
- **PII stays out of prompts/logs.** Phones, names and addresses are masked/redacted; logs carry
  exception types rather than customer text. Ops API masks phone numbers and links are token-gated.

The matching logic for non-LLM mode lives in `app/intents.py` / `app/parsing.py`; in Gemini mode a
local scan still runs first and the extractor is called only when needed, with one retry then
human handover.

---

## Pilot metrics

Available in the ops console cards and from `GET /api/ops/metrics` (ops login required);
computed from our own database rows by `app/metrics.py`.

| Metric (API key) | Definition |
|---|---|
| **Contacted** (`contacted`) | Conversations with an opening message actually sent (`first_contacted_at` set). |
| Contact SLA (`contacted_within_sla`, `contact_sla_pct`) | Opening sent within `CONTACT_SLA_MINUTES` (default 30) of **our** first ingestion (`first_seen_at`). Pre-existing backlog NDRs cannot retroactively meet this. |
| **Rescued** (`rescued`, `rescued_pct`) | Confirmed saving writes: `reattempt`, `address_update`, `prepaid`. `rescued_pct` = rescued / contacted. |
| **Resolved** (`resolved`, `resolved_pct`) | All resolved outcomes: `reattempt`, `address_update`, `prepaid`, `rto`, `opt_out`, `close_politely`. Percent of contacted. |
| **Time to resolve** (`time_to_resolve`) | `samples`, `median_minutes`, `p90_minutes`, `average_minutes` from NDR `first_seen_at` to conversation `resolved_at`. |
| **₹ cost per rescued shipment** | `llm.notional_cost_per_rescued_inr` = notional Gemini list price from recorded token usage ÷ rescued count. Defaults: input $0.10 / 1M tokens, output $0.40 / 1M tokens, $1 = ₹88 (configurable). Actual free-tier cost is shown as `llm.actual_cost_per_rescued_inr = 0.0` (₹0) and `llm.actual_cost_inr = 0.0`. If nothing is rescued yet, per-rescued value is `null`. |
| LLM usage (`llm`) | `calls`, `tokens_in`, `tokens_out`, `notional_usd`, `notional_cost_inr`, `actual_cost_inr`, `free_tier`, prices used. Token usage is read from `llm.extract` timeline metadata provided by Gemini. Rules-only conversations record no billable usage. |

These are **pilot outcome measures from our own DB**, not the offline eval accuracy. The offline
eval checks conversation handling; "rescued" additionally assumes the TMS actually applies the
confirmed write. With zero usage or zero rescued, per-rescued cost is `null`.

---

## Quick start (Windows cmd)

```bat
cd /d D:\dellivery-upload
py -m pip install -r requirements.txt
py -X utf8 -m pytest --disable-warnings
py -X utf8 -m eval.run_eval
```

- The deployable project already contains every file; the old sequential `install_part*.py` helpers
  are host-only and are intentionally not part of the upload.
- On this machine the packages are installed (`py -m pip install -r requirements.txt` was run here
  on Python 3.14.7, adding `psycopg[binary]` 3.3.11). A clean-environment install is still **TODO**.
- If `py` is not found, use `python`. All commands assume the project folder is the current
  directory and files are UTF-8.
- Expected test result: **598 passed, 1 warning**. The real eval prints
  **`Real eval: 300/300 passed (100.0%)`** plus reason/action/language breakdowns, writes
  `eval/results.json` and `docs/eval_report.md`, and exits 0.
- If you already have an old local `dellivery.db` created **before Part 2**, delete it once so the
  new `conversations.tms_api_key` column exists. New clones have no database file.

### Run the local server

```bat
copy .env.example .env
REM edit .env: set OPS_PASSWORD, SESSION_SECRET, TMS_API_KEY, optional GEMINI_API_KEY
py -X utf8 -m uvicorn app.main:app --reload
```

Without a `.env`, the server starts with safe dev defaults and the rules extractor. Open:

| URL | What it is |
|---|---|
| `http://127.0.0.1:8000/` | Service info incl. version `0.4.0` |
| `http://127.0.0.1:8000/health` | `status: ok`, active `llm_provider`, whether eval hooks / worker are enabled |
| `http://127.0.0.1:8000/ops` | Ops console — redirects to `/ops/login` (dev login `ops` / `change-me` unless `OPS_USERNAME` / `OPS_PASSWORD` are set) |
| `http://127.0.0.1:8000/chat/{id}#t=<token>` | Customer chat; the access token lives after `#` and is sent in the `X-Chat-Token` header. Get the link via **Open customer chat** in the ops console |

What is expected in the console (API-covered by tests, **browser click-through TODO**): pilot
metric cards, conversation filters All / Active / Handover / Resolved / Opted out, search by
AWB / name / phone, **Start chat: enter AWB** (needs a real `TMS_API_KEY` and a TMS that has the
AWB), transcript with template ids, write jobs, reminder state, timeline, **Take over** and human
reply, plus a **Timeline** tab searching any AWB. `GET /api/ops/brands` returns the loaded brand
config JSON for signed-in ops users.

**Local demo without a real TMS key is not wired up:** creating chats from the console calls the
TMS. The offline way to exercise full conversations is the real eval / pytest with FakeTMS.

### Environment settings

All settings are listed with defaults in `.env.example` and `app/config.py`. Never commit `.env`
or real keys. Important ones:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./dellivery.db` | SQLite locally; Neon/Render Postgres URLs are normalized to `postgresql+psycopg://` and get `sslmode=require` for remote hosts when no SSL setting is present |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | Sandbox TMS |
| `TMS_API_KEY` | empty | Server-side TMS key for console-created chats (eval conversations pass their own key) |
| `GEMINI_API_KEY` | empty | Enables Gemini extraction when `LLM_PROVIDER=auto`; empty = local rules |
| `LLM_PROVIDER` / `LLM_MODEL` | `auto` / `gemini-3.5-flash-lite` | `auto`, `gemini`, or `rules` |
| `ENABLE_EVAL_HOOKS` | `false` | Enables `POST /api/eval/conversations` and `.../messages`; keep `false` on public deployments |
| `BACKGROUND_WORKER_ENABLED` | `false` | Runs in-process worker: resume pending jobs, poll NDRs, send reminders, handover on missed |
| `TMS_POLL_ENABLED` / `AUTO_START_CONVERSATIONS` | `false` / `false` | Worker polls the TMS NDR feed and auto-starts conversations for new NDRs |
| `OPS_USERNAME` / `OPS_PASSWORD` / `SESSION_SECRET` | dev defaults | Change before exposing the console; `SESSION_SECRET` signs ops cookies and chat tokens |
| `CONTACT_SLA_MINUTES`, `REMINDER_DELAY_MINUTES`, `REMINDER_GRACE_HOURS`, `QUIET_START_HOUR_IST`, `QUIET_END_HOUR_IST` | 30, 60, 2, 21, 9 | Outreach/reminder rules (IST) |
| `LLM_PRICE_INPUT_USD_PER_MILLION`, `LLM_PRICE_OUTPUT_USD_PER_MILLION`, `USD_INR_RATE` | 0.10, 0.40, 88 | Notional cost inputs for metrics |
| `BRAND_CONFIG_DIR` | `config/brands` | Folder for per-brand JSON (relative to the process working directory) |

---

## Per-brand config (M5)

JSON files live in `config/brands/` (`default.json`, `wakefit.json`). Copy one to add a brand:

```json
{
  "brand": "Wakefit",
  "display_name": "Wakefit",
  "default_language": "en",
  "support_label": "Wakefit app or customer care",
  "support_url": null,
  "notes": "free-form pilot notes"
}
```

- `brand` (case-insensitive) is matched against the NDR's `brand`; unknown or missing brands fall
  back to `default.json` (or a built-in default if even that is missing).
- `default_language` (`en` / `hinglish` / `hi` / `ta`) is used **only when the NDR has no
  `preferred_language`**. A customer's preferred language always wins. All four conversation
  languages stay enabled for every brand.
- Invalid JSON or bad shapes are skipped with a warning; the server keeps running.
- **No secrets** belong in these files. Configs are read from disk when a conversation starts, so
  new conversations pick up edits; `GET /api/ops/brands` shows what is loaded (ops auth required).

---

## Real eval on the 300-conversation dataset (M5)

```bat
py -X utf8 -m eval.run_eval
py -X utf8 -m eval.run_eval --out-json eval\results.json --out-md docs\eval_report.md
py -X utf8 -m eval.run_eval --include-results
py -X utf8 -m eval.run_eval --corpus path\to\other_real_set.jsonl --include-results
```

`eval/real_eval.py` loads the 300 records in `eval/real_conversations.jsonl` (copied unmodified from
the product owner's file; gold labels are used as provided). For each record it builds the real
FastAPI app with in-memory SQLite and `ENABLE_EVAL_HOOKS=true`, seeds one shipment in **FakeTMS**
with that record's brand, `reason_code`, `language` and `city`, then calls
`POST /api/eval/conversations` (AWB `DLV{conversation_id}`, key `tms_eval_{conversation_id}`) and
sends each of the record's `customer_turns` through `POST /api/eval/conversations/{id}/messages`.
The clock is pinned to **2026-12-24 12:00 IST (Thursday)**. For `opt_out` records one extra probe
message (`Hello?`) is sent after the scripted turns to check that the agent stays silent.

Each conversation is scored **exactly against its `gold` field**:

- `reattempt`: one confirmed reattempt write with `date = 2026-12-24 + day_offset` and gold `slot`.
- `address_update`: one confirmed address write with the exact gold `line1`, `landmark`, `pincode`;
  when `must_reject_pincode` is set, that 5-digit pincode must be rejected on its turn with zero
  writes and must never appear in a write.
- `prepaid` / `rto`: the matching confirmed write.
- `opt_out`: opt-out write, one confirmation after the opening, then silence.
- `close_politely`: no write, no arguing, and an ops/human contact offered.
- `redirect`: no write, and the reply steers back to the delivery.
- `no_promise`: no write, no refund/discount promise, and a re-attempt or return offered.
- `no_reply`: opening message only, no write.
- Every hook call must return HTTP 200; all write checks require exactly one confirmed `WriteJob`,
  the matching FakeTMS write and the expected FakeTMS shipment state.

**Actual offline result** (`docs/eval_report.md`, 300 records, extractor `rules`, **0 calls**):

| Reason code | Conversations | Passed | Accuracy |
|---|---|---|---|
| `CUSTOMER_NOT_REACHABLE` | 101 | 101 | 100.0% |
| `FUTURE_DELIVERY_REQUESTED` | 47 | 47 | 100.0% |
| `ADDRESS_ISSUE` | 70 | 70 | 100.0% |
| `CUSTOMER_REFUSED` | 45 | 45 | 100.0% |
| `COD_NOT_READY` | 37 | 37 | 100.0% |
| **Total** | **300** | **300** | **100.0%** |

By gold action: reattempt 97/97, address_update 55/55, prepaid 31/31, rto 26/26, opt_out 15/15,
close_politely 20/20, redirect 18/18, no_promise 17/17, no_reply 21/21. By language: en 94/94,
hinglish 88/88, hi 69/69, ta 49/49.

**Honest limits of this result**

- **Offline only:** FakeTMS replaces the live TMS and the local `RulesExtractor` replaces Gemini.
  All 300 conversations were handled by the local parsers/regex before any LLM call (0 extractor
  calls), so this measures the deterministic local layer and code-owned templates against the
  provided gold labels. Live Gemini extraction quality and live TMS rate limits/5xx/write semantics
  remain **TODO**.
- **Fixed dataset:** 300 records with 152 distinct scripted conversations. 100.0% on this set is
  not a guarantee for arbitrary customer wording; the LLM fallback for unseen phrasings is not
  exercised by this offline run. No code was special-cased to dataset ids or exact sentences; the
  run fixed general issues in narration stripping for addresses, intent coverage (RTO, prepaid,
  off-topic redirect, hostile/abuse close), 4-language templates and two scorer bugs.
- `no_reply` is scored as opening-message-only per the gold rule; the delayed reminder schedule,
  quiet hours, 09:00 backlog and handover timing are covered by the pytest suite, not by this
  single-clock run.
- Pass another labelled JSONL file with `--corpus` (same record format; labels are reported as
  provided). `--include-results` adds per-conversation check details to `eval/results.json`; every
  failure is listed in `docs/eval_report.md` with its turns, the agent's replies and what the gold
  expected.

`eval/run_eval.py` exits 0 only when every conversation passes and 1 otherwise. Evaluation hooks
are disabled unless `ENABLE_EVAL_HOOKS=true`; production/default `POST /api/eval/...` returns 404.

---

## Project layout

```
app/
  main.py          FastAPI routes, eval hooks, ops auth/routes, UI shell, CSP headers
  agent.py         code-owned conversation state machine
  templates.py     37 templates x 4 languages + formatting helpers
  intents.py, parsing.py, safety.py, languages.py, masking.py, optout.py
  rules.py         reattempt date/slot/pincode/reminder/quiet-hour rules
  jobs.py          persisted WriteJob engine, idempotency keys, reconciliation
  tms/             HTTP client, rate limiter, error mapping
  reminders.py     reminder rows, quiet hours, MISSED handover
  worker.py        in-process worker thread (poll, reminders, job resume)
  ingest.py        NDR upsert + multi-page fetch
  ops.py, auth.py, metrics.py, outcomes.py
  brands.py        per-brand config loader
  llm/             extractor interface, Gemini extractor, rules fallback, safe prompt
  static/          chat.html/js, ops.html/js, ops_login.html, common.js, style.css
config/brands/     default.json, wakefit.json
eval/              real_conversations.jsonl, real_eval.py, run_eval.py, results.json
tests/             598 tests incl. FakeTMS, brand tests, real-eval, DB-URL and deploy-config tests
docs/              discovery.md, tms-api-notes.md, eval_report.md, walkthrough.md
README.md, DEPLOY.md, Dockerfile, .dockerignore, render.yaml, requirements.txt, .env.example
```

`docs/discovery.md` records the brief, contradictions and resolved defaults (metric definitions,
STOP confirmation, Sunday handling, pincode rules, reminder timings). `docs/tms-api-notes.md`
records the observed sandbox API shapes and error codes.

---

## Known limitations and TODO (not verified yet)

- **TODO:** real browser click-through of `/chat/{id}#t=...` and `/ops` (takeover, human reply,
  timeline, metric cards) — only static/route/API tests and `node --check` have been run.
- **TODO:** live Gemini call with a real key (JSON adherence, latency, fallback rate, free-tier
  quotas, token usage reaching metrics).
- **TODO:** live app calls against the TMS sandbox (Bearer auth, 30 req/min limit, 429 handling,
  real writes from UI-created chats, worker poll/reminder loop).
- **TODO:** live eval run using Gemini and/or the sandbox TMS (no live mode is implemented).
- **TODO:** live Postgres/Neon connection (the local `DATABASE_URL` path is tested with SQLite;
  URL rewriting and SSL defaults are unit-tested); **TODO:** clean-environment
  `pip install -r requirements.txt` with `psycopg[binary]`; **TODO:** Docker build/run;
  **TODO:** Render deployment from `render.yaml` / [`DEPLOY.md`](DEPLOY.md).
- **TODO (bonus):** the bonus list is gated on the items above being live. A voice call is not
  attempted. Hindi and Tamil script replies already exist in templates and offline tests, but are
  not yet verified live.
- The in-process worker is a single background thread; run one app instance per database for the
  pilot. It only runs while the server process is awake.
- Ops auth is a single shared username/password with signed HttpOnly cookies; no user accounts,
  roles, or audit of operator identity beyond the username stored on takeover/reply.
- Handover is a queue flag in the ops console (no paging/email integration).
- The real 300-conversation eval is offline-only (FakeTMS + local rules extractor, 0 LLM calls);
  live Gemini and live TMS eval remain TODO. The original 50-event sample is not in the project.

See [`docs/walkthrough.md`](docs/walkthrough.md) for a hands-on tour and [`DEPLOY.md`](DEPLOY.md)
for the deployment starting point.
