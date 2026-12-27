# Dellivery NDR Rescue

An AI chat agent that rescues Cash-on-Delivery (COD) failed deliveries (NDRs). It talks to the customer in English, Hinglish, Hindi or Tamil on a WhatsApp-style web chat, confirms a new delivery slot, an address correction or a switch to prepaid, and writes the confirmed result back to the transport system (TMS). Ops staff watch every conversation in a console and can take over.

- **Live app:** https://dellivery-ndr-rescue-hdb0.onrender.com (free Render plan: it sleeps when idle, and a free uptime monitor calls `/health` every 5 minutes to keep it awake; the first request after a long idle can take about a minute)
- **Code:** https://github.com/Aditysai19/dellivery-ndr-rescue
- **Discovery note:** [docs/discovery.md](docs/discovery.md)
- **Stack:** Python, FastAPI, SQLAlchemy (SQLite locally, Neon Postgres when deployed), plain HTML/CSS/JS, pytest, Docker, Render. LLM: Gemini free tier (`gemini-3.5-flash-lite`) behind one swappable interface, with a local rules extractor as the first pass and fallback. Free tiers only.

## Verification status (read this first)

| Area | Status | What was actually run |
|---|---|---|
| Rules, parsing, safety, jobs/idempotency, reminders, worker tick, state machine, 4-language templates | Verified locally | `pytest`: 598 passed, 1 warning (in-memory SQLite, fake TMS, fake clock) |
| Chat API, ops console API/auth, eval hooks, metrics, brand config | Verified locally | pytest with `TestClient` |
| Deployed on Render from this repo with `render.yaml`, using a Neon Postgres `DATABASE_URL` | Verified live | `/health` returns ok; ops console login works on the live URL |
| Eval hooks against the live TMS sandbox | Verified live | One conversation on the live URL: opening message, "kal subah" (tomorrow was Sunday, so the agent offered Monday 28 Dec), "haan", write-back confirmed with outcome `reattempt` |
| Chat and ops console used by hand | Verified locally | Started chats by AWB, rescheduled, STOP, a refund request, an off-topic message, and typing "human" (handover) |
| Uptime monitor | Set up | Free monitor calling `/health` every 5 minutes |
| 300-conversation eval set | Verified offline only | 300/300 against the gold labels with a fake TMS and the local rules extractor (0 Gemini calls). See below for limits |
| Live Gemini quality | **TODO** | `/health` shows the Gemini provider is active, but reply quality and fallback rate on unseen wording were not measured |
| Ops "Take over" button and human reply, on the live site | **TODO** | Covered by tests; not clicked by hand yet |
| Background poller against the live TMS | **TODO** | Polling is switched off in this deployment; tested with the fake TMS only |
| Eval run against live Gemini or the live TMS | **TODO** | The 300-conversation eval is offline only |
| Docker build on my own computer, clean `pip install` in a fresh environment | **TODO** | Render built the image successfully; not repeated locally |
| Voice call (bonus) | Not attempted | |

## How to test the two eval hooks

The hooks are on in this deployment (`ENABLE_EVAL_HOOKS=true`). Each call carries its own TMS key, so the app only reads shipments with the key the caller sends.

```bash
BASE=https://dellivery-ndr-rescue-hdb0.onrender.com

# 1. start the conversation for a shipment's NDR
curl -s -X POST $BASE/api/eval/conversations \
  -H "Content-Type: application/json" \
  -d '{"awb":"<AWB>","tms_api_key":"<TMS_SANDBOX_KEY>"}'
# -> {"conversation_id": ..., "agent_message": "...", ...}

# 2. send one customer message; the reply returns after any TMS write-back finished
curl -s -X POST $BASE/api/eval/conversations/<conversation_id>/messages \
  -H "Content-Type: application/json" \
  -d '{"text":"kal subah"}'
# -> {"reply": "...", "status": "...", "outcome": "...", ...}
```

A sandbox key and AWBs come from `POST /v1/sandbox/tenants` on the TMS sandbox.

## What the system does

- **Code owns the conversation.** The LLM only extracts a small validated JSON intent from masked customer text. Every customer-facing message comes from a template in the customer's language, so it cannot invent a promise.
- **STOP is handled in code before any LLM call:** one confirmation, an opt-out write to the TMS, then silence.
- **No TMS write without an explicit confirmation turn.** Each confirmed action is saved as a job with its own `Idempotency-Key` before it is sent. After a timeout or 5xx the shipment is read back before any resend, so a lost response never causes a double reschedule. A changed choice makes a new job.
- **Local validation:** dates must be today to +3 days (IST) and never Sunday (otherwise the nearest valid day is offered); slots are morning/afternoon/evening; pincodes must be 6 digits and are checked with the TMS before an address is proposed.
- **No refunds, discounts or guarantees.** Refund and discount requests are declined and steered to a re-attempt, address change, prepaid or return; off-topic chatter is redirected; abusive messages get one polite close with a customer-care contact.
- **Per failure reason:** `CUSTOMER_NOT_REACHABLE` asks for a new slot and never mentions prepaid; `CUSTOMER_REFUSED` asks why and offers keep or cancel; `COD_NOT_READY` offers a prepaid link only.
- **Reminders:** one after 60 minutes, quiet hours 21:00 to 09:00 IST, a 2-hour grace window, then a handover to the desk. Jobs and reminders are stored in the database, so they survive a restart.
- **Privacy:** phone numbers, names and addresses are masked before any LLM call; addresses are parsed by local code; logs hold no customer text.

## Pilot metrics

Shown in the ops console and at `GET /api/ops/metrics` (login required), computed from our own database.

| Metric | Definition |
|---|---|
| Contacted | Conversations whose opening message was sent |
| Contact within 30 minutes | Opening sent within 30 minutes of when we first saw the NDR (old backlog cannot meet this) |
| Rescued | Confirmed saving writes: re-attempt, address update or prepaid; shown as a share of contacted |
| Resolved | Rescued outcomes plus RTO, opt-out and polite close |
| Time to resolve | Median, p90 and average, from first seen to the final confirmed write |
| Cost per rescued shipment | Gemini token use at list price ÷ rescued; actual free-tier cost is ₹0 |

## Run locally (Windows)

```bat
py -m pip install -r requirements.txt
py -X utf8 -m pytest --disable-warnings
py -X utf8 -m eval.run_eval
copy .env.example .env
py -X utf8 -m uvicorn app.main:app --reload
```

Then open `http://127.0.0.1:8000/health` and `http://127.0.0.1:8000/ops`. Without a `.env` the dev login is `ops` / `change-me`; change it for any real deployment.

## Settings

All settings are in `.env.example`. Never commit `.env` or real keys. Key ones:

| Variable | Notes |
|---|---|
| `DATABASE_URL` | SQLite by default; a Neon/Postgres URL is normalised to `postgresql+psycopg://` with `sslmode=require` |
| `TMS_API_KEY` | Key used by chats started from the console (eval-hook calls bring their own) |
| `GEMINI_API_KEY` | Enables Gemini; empty means local rules only |
| `ENABLE_EVAL_HOOKS` | Must be `true` for the two eval endpoints to exist; otherwise they return 404 |
| `OPS_USERNAME`, `OPS_PASSWORD`, `SESSION_SECRET` | Ops console login and cookie signing; set strong values |
| `BACKGROUND_WORKER_ENABLED` | Runs retries, reminders and pending-write recovery in the app process |
| `TMS_POLL_ENABLED`, `AUTO_START_CONVERSATIONS` | Off in this deployment; turn on to ingest NDRs automatically |
| `BRAND_CONFIG_DIR` | Per-brand JSON (display name, default language, support label); no secrets |

## The 300-conversation eval

`python -m eval.run_eval` replays the 300 provided conversations through the real eval hooks with a fake TMS, a pinned clock (Thursday 24 Dec 2026) and the local rules extractor, and scores each against its gold label: the confirmed write and its date, slot or address, the rejected 5-digit pincodes, opt-out then silence, no write and no promise for hostile, off-topic and discount requests, and the opening message only when there is no reply.

Result: **300/300**; by reason code, 101/101 not reachable, 47/47 future delivery, 70/70 address, 45/45 refused, 37/37 COD not ready. Details are in [docs/eval_report.md](docs/eval_report.md).

Honest limits:

- It is offline: a fake TMS and the local rules extractor, with no Gemini calls.
- The 300 records contain only 152 distinct scripts, and we fixed the general bugs they exposed. 100% here does not guarantee arbitrary customer wording.
- Reminder timing, quiet hours and handovers are covered by pytest, not by this run.

## Project layout

```
app/        agent (state machine), templates, intents, parsing, safety, jobs, tms client,
            reminders, worker, ops console API, metrics, brand config, llm extractors, static UI
config/     per-brand JSON
eval/       real 300-conversation set, scorer, runner
tests/      598 tests with a fake TMS
docs/       discovery note, TMS API notes, eval report, walkthrough
```

## Test logins

- Live ops console: https://dellivery-ndr-rescue-hdb0.onrender.com/ops
- Username: admin  Password: admin
(Demo credentials for reviewers only. The console only shows sandbox data.)

**Tools**
- DeepSeek (V4.1 Flash, through a coding agent) wrote most of the code, one part at a time, with pytest tests.
- Claude helped me plan the scope, write the prompts, review results and deploy.
- Gemini (gemini-3.5-flash-lite) is part of the product: it is called only when the local rules cannot parse a message, returns JSON only, and never writes a reply.

**What I did myself**
- Set the scope, the order of work and the architecture choices: code-owned state machine and templates, rules first with Gemini as fallback, polling instead of relying on the webhook, polling switched off in the live deployment.
- Wrote and ran the build prompts in four parts, and installed, tested and ran every part on my machine (598 tests).
- Replaced an early self-made evaluation with the provided 300 conversations, so the accuracy numbers come from the real gold labels, and I report their limits (offline, 152 distinct scripts).
- Tested the app by hand: Sunday and out-of-range dates, wrong pincodes, STOP, refund requests, off-topic and abusive messages, human takeover, and found that the opening message was wrong for the "customer not reachable" case.
- Created the GitHub repo, the Neon database and the Render service, fixed the deployment errors (Docker start command, repository folder structure), set the environment variables and the uptime monitor.
- Tested the live eval hooks against the TMS sandbox, found that replies did not match the required `messages` format, and got it fixed and re-tested on the live site.
- Cut scope on purpose: no voice call, no real WhatsApp, one shared ops login.

## Known limitations

- One shared ops login; no roles or per-operator audit beyond the name stored on takeover.
- The in-process worker is a single thread: run one app instance per database.
- Handover is a flag in the ops console, with no paging or email.
- The free Render plan sleeps when idle; the uptime monitor reduces but does not remove cold starts.
- The original 50-event sample was not available to the project.

See [docs/walkthrough.md](docs/walkthrough.md) for the walkthrough notes and [DEPLOY.md](DEPLOY.md) for deployment steps.
