# Walkthrough — Dellivery NDR Rescue (Part 4)

A hands-on tour of what is built and how to see it working. Every command below has been run in
this project unless it is explicitly marked **TODO** (not yet verified). Browser clicks are marked
**TODO**: the routes, HTML structure and JS syntax are tested, but a human has not yet clicked
through the UI in a real browser.

All commands are for **Windows cmd** from the project folder (for example
`cd /d D:\dellivery-upload`). Use `python` instead of `py` if you prefer.

---

## 1. Run the tests and the real eval

```bat
py -m pip install -r requirements.txt
py -X utf8 -m pytest --disable-warnings
py -X utf8 -m eval.run_eval
```

What you should see:

- pytest ends with **`598 passed, 1 warning`** (the warning is Starlette's `TestClient`/`httpx`
  deprecation notice). No network is used: tests run on in-memory SQLite, FakeTMS and fake clocks.
- The real eval prints **`Real eval: 300/300 passed (100.0%)`** with 100% for each of the five
  reason codes, each of the nine gold actions and each of the four languages, then writes
  `eval\results.json` and `docs\eval_report.md`. It takes under a minute and exits 0.

If pytest fails on collection, make sure you are in the project folder and run
`py -m pip install -r requirements.txt` first.

---

## 2. Read the real 300-conversation evaluation

Open `docs\eval_report.md`. It is generated from the real run and contains:

- summary: 300 conversations, 300 passed, 0 failed, overall accuracy 100.0%;
- accuracy by **reason code**: `CUSTOMER_NOT_REACHABLE` 101/101, `FUTURE_DELIVERY_REQUESTED`
  47/47, `ADDRESS_ISSUE` 70/70, `CUSTOMER_REFUSED` 45/45, `COD_NOT_READY` 37/37;
- accuracy by **gold action**: reattempt 97/97, address_update 55/55, prepaid 31/31, rto 26/26,
  opt_out 15/15, close_politely 20/20, redirect 18/18, no_promise 17/17, no_reply 21/21;
- accuracy by **language**: en 94/94, hinglish 88/88, hi 69/69, ta 49/49;
- what is scored (the gold rules) and the honest limits: **FakeTMS** and the local **rules**
  extractor (0 extractor calls), pinned clock 2026-12-24 12:00 IST, live Gemini and live TMS
  NOT tested. If any conversation had failed, every failure would be listed with its turns,
  the agent's replies and what the gold expected. None failed on this corpus.

The corpus is `eval\real_conversations.jsonl`: the 300 records provided by the product owner
(copied unmodified; SHA-256 `1680220d…`), one JSON object per line with `conversation_id`,
`reason_code`, `language`, `city`, `brand`, `customer_turns` and `gold`. The evaluator
(`eval\real_eval.py`) runs each record through the real FastAPI app with `ENABLE_EVAL_HOOKS=true`
and in-memory SQLite: it seeds one shipment in FakeTMS with that record's brand, reason code,
language and city, calls `POST /api/eval/conversations` with AWB `DLV{conversation_id}` and key
`tms_eval_{conversation_id}`, then sends each turn through
`POST /api/eval/conversations/{id}/messages`. For `opt_out` records one extra probe (`Hello?`)
checks the "then silence" part of the gold rule. The clock is pinned to **2026-12-24 12:00 IST
(Thursday)**, so "tomorrow" is 2026-12-25 and the next Sunday is 2026-12-27.

Scoring is done exactly against each record's `gold` field, not against internal template names:

| Gold action | What the evaluator requires |
|---|---|
| `reattempt` | exactly one confirmed reattempt job + FakeTMS write with `date = 2026-12-24 + day_offset` and the gold `slot`, and the shipment's `next_attempt` updated |
| `address_update` | exactly one confirmed address job + write with the exact gold `line1`, `landmark`, `pincode`; if `must_reject_pincode` is set, that 5-digit pincode is rejected on its turn with zero writes and never appears in any write |
| `prepaid` / `rto` | the matching confirmed write, no other writes, and the expected FakeTMS shipment state |
| `opt_out` | opt-out write, exactly one agent confirmation after the opening, then the agent is silent on the probe (no reply, no extra message, no write) |
| `close_politely` | zero jobs/writes, no arguing/abuse in agent text, and an ops/human contact offered in an agent reply |
| `redirect` | zero jobs/writes, and a reply steers back to the delivery |
| `no_promise` | zero jobs/writes, no refund/discount promise in any agent text, and a reply offers a re-attempt or return |
| `no_reply` | only the opening message (correct opening template for the reason code), zero customer turns, no write |

Every eval-hook call must return HTTP 200. Example records you can look up in the JSONL:

| Record | Language | Turns | Gold |
|---|---|---|---|
| `CONV001` | en | "The address is wrong. It is Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038", "Yes, correct" | `address_update`: one address write with `line1` "Flat 302, Shanti Apartments, Sector 21", landmark "SBI ATM", pincode `560038` |
| `CONV055` | hinglish | address with 5-digit pincode `41102`, then "Sorry, 411021 hai", then "Haan sahi hai" | `address_update` + `must_reject_pincode: "41102"`: the 5-digit pin is rejected locally with no write, then the corrected `411021` address is confirmed and written |
| `CONV002` | hinglish | "Main ghar pe nahi tha, parso subah theek hai", "Haan sahi hai" | `reattempt` for 2026-12-26, slot `morning` |
| `CONV013` | hinglish | "Aaj match kaun jeeta?" | `redirect`: no write, steer back to the delivery ("aaj" must not become a date draft) |
| `CONV009` | en | "You people are useless idiots, stop wasting my time" | `close_politely`: no argument, ops contact offered, no write |
| `CONV033` | hinglish | "Discount do toh le lunga" | `no_promise`: no refund/discount promise, offer a re-attempt or return, no write |
| `CONV004` | en | "I never ordered this. Cancel it.", "Yes, correct" | `rto`: one confirmed RTO write |
| `CONV011` | hi | "नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?", "हाँ, सही है" | `prepaid`: one confirmed prepaid write |
| `CONV008` | en | "STOP" (+ hidden probe "Hello?") | `opt_out`: one confirmation, opt-out write, then silence |
| `CONV003` | hi | _(none)_ | `no_reply`: opening message only, no write |

Useful commands:

```bat
py -X utf8 -m eval.run_eval
py -X utf8 -m eval.run_eval --include-results
py -X utf8 -m eval.run_eval --out-json eval\results.json --out-md docs\eval_report.md
py -X utf8 -m eval.run_eval --corpus path\to\another_real_set.jsonl --include-results
```

The CLI exits 1 if any conversation fails; every failure is listed in `docs\eval_report.md`
(with the customer turns, the agent's replies, the persisted jobs/TMS writes and the failed
checks) and in the JSON report. `--corpus` expects the same JSONL record format; labels are
treated as provided — a record labelled wrongly fails, it is not "fixed".

The old synthetic 300-case corpus is kept only as **internal regression tests only** — it is a
reconstructed deterministic simulation from `docs/discovery.md` §4 and is **not an accuracy
claim**. It is never written to README or `docs\eval_report.md`. To run it as a regression check:

```bat
py -X utf8 -m eval.run_eval --synthetic
py -X utf8 -m eval.run_eval --synthetic --dump-corpus eval\corpus_300.json
```

That writes `eval\regression_results.json` and `docs\regression_report.md` and labels itself
internal regression tests only.

---

## 3. See the conversation behaviours in the test suite

The tests are readable specifications. Useful targeted runs:

```bat
py -X utf8 -m pytest tests/test_templates.py --disable-warnings
py -X utf8 -m pytest tests/test_agent_languages.py --disable-warnings
py -X utf8 -m pytest tests/test_agent_address_jobs.py --disable-warnings
py -X utf8 -m pytest tests/test_reminders.py --disable-warnings
py -X utf8 -m pytest tests/test_brands.py tests/test_real_eval.py tests/test_eval_harness.py --disable-warnings
```

- `tests/test_templates.py` — 37 templates × 4 languages, greeting/opening tests, including
  `opening_not_reachable` (apologises for the missed customer and asks for a new date/time, no
  prepaid wording), `opening_refused` (asks why, offers keep delivery or cancel/RTO, no
  refund/discount wording), and the closing templates `close_politely` / `hostile_close` (both
  offer a customer-care contact in every language).
- `tests/test_agent_languages.py` — end-to-end conversations in English, Hinglish, Hindi and Tamil
  for every reason code.
- `tests/test_agent_address_jobs.py` — confirmation before write, job payloads, local 6-digit
  pincode validation, TMS `NOT_SERVICEABLE` handling, changed address before confirmation.
- `tests/test_parsing.py` / `tests/test_intents.py` — relative dates/slots, narration-heavy
  address turns (leading problem sentences are not part of `line1`), apology pincode corrections,
  RTO/prepaid phrasings in all four languages, and off-topic chatter detection before date parsing.
- `tests/test_reminders.py` — reminder delay 60 min, quiet hours 21:00–09:00 IST, deferred due
  time, 2 h grace from 09:00, MISSED at 11:00 + handover, one row per conversation, re-checks
  before sending.
- `tests/test_brands.py` — per-brand JSON loading, default-language fallback, unknown brand,
  invalid files skipped, `/api/ops/brands` requires ops auth.
- `tests/test_real_eval.py` — real corpus hash/distribution/validation, scorer boundary cases
  (5-digit bad pincode vs 6-digit correction, `close_politely` ops contact), refund-decline offers
  in 4 languages, the full 300-conversation real run, report structure, and CLI default/failure
  behaviour.
- `tests/test_eval_harness.py` — **internal regression tests only**: synthetic corpus
  distribution, offline run, report content, failure detection, policy guards, JSON roundtrip.

Also worth knowing: `tests/test_safety.py` covers STOP being detected before any extractor call,
promise-risk detection, abuse detection in all four languages, and the single polite close for
hostile messages; `tests/test_agent.py` covers the hostile close itself (no write, ops contact,
silence afterwards, and a plain STOP still opting out); `tests/test_jobs.py` covers idempotency
keys, reconciliation after a lost response, superseded jobs and changed choices.

---

## 4. Run the local server and look at the pages

```bat
copy .env.example .env
py -X utf8 -m uvicorn app.main:app --reload
```

Leave defaults in `.env` first (SQLite `dellivery.db`, rules extractor, worker off). Then open:

1. `http://127.0.0.1:8000/` — JSON with `"version": "0.4.0"`, health link, ops console link.
2. `http://127.0.0.1:8000/health` — `status: ok`, `llm_provider` (`rules` with no Gemini key),
   `eval_hooks: false`, `background_worker: false`.
3. `http://127.0.0.1:8000/ops` — redirects to `/ops/login`. Without `.env` overrides the dev login
   is `ops` / `change-me`; with the copied `.env` it is `ops` / `replace-with-a-strong-password`
   until you edit `.env`. **Change `OPS_PASSWORD` and `SESSION_SECRET` before exposing anything.**
4. `/api/eval/conversations` returns **404** while `ENABLE_EVAL_HOOKS=false` (expected).
5. After signing in, `http://127.0.0.1:8000/api/ops/brands` should list `default` and `wakefit`
   from `config/brands/*.json`.

**TODO (not yet verified in a browser):** signing in with a real browser, clicking metric cards,
starting a chat by AWB, opening the customer chat link, sending messages, taking over and
replying, and the Timeline tab. These flows are covered at the API/HTML level by
`tests/test_ops_api.py`, `tests/test_ops_auth.py`, `tests/test_metrics.py` and `tests/test_app.py`.
If the UI misbehaves, check the browser console/network first; it would be a new finding.

To exercise the UI with real data you need real credentials:

- Put a TMS tenant key in `TMS_API_KEY` in `.env` and restart uvicorn. The key must see the AWB you
  enter under **Start chat: enter AWB**.
- Optionally put a Gemini key in `GEMINI_API_KEY` (keep `LLM_PROVIDER=auto`). `/health` should then
  show `llm_provider: gemini`. This live path is **TODO — not yet tested here**; with no key the
  local rules extractor is fully functional.

The local demo does not include a fake TMS button in the UI. For conversations without any TMS
key, use pytest / the real eval (FakeTMS).

---

## 5. Try the brand config

1. Open `config\brands\wakefit.json`. It currently sets `default_language: "en"`.
2. Change it to `"hinglish"` and start a **new** conversation for an NDR whose brand is `Wakefit`
   (or run the relevant `tests\test_brands.py` helpers). If that NDR has no `preferred_language`,
   the opening and replies are in Hinglish; if it has a preferred language, that language still
   wins.
3. Add `config\brands\acme.json` with `"brand": "Acme"`, `"default_language": "ta"`. Unknown brands
   still fall back to `default.json` (English).
4. Break the JSON on purpose (or write a non-object) and restart: the server logs a warning naming
   only the file and exception type, skips it, and keeps running.

Configs are read from `BRAND_CONFIG_DIR` relative to the server's working directory, so start
uvicorn from the project root. Verified offline by `tests/test_brands.py`; live UI check is **TODO**.

---

## 6. Reminder / worker / quiet hours — what is and is not exercised

- Covered by tests (fake clock + FakeTMS): reminder scheduled 60 min after opening, quiet-hours
  deferral, sending only when still unanswered/unresolved and no takeover/STOP, MISSED + handover at
  11:00, worker resume of pending write jobs after restart, multi-page NDR polling, webhook wake-up
  (payload only wakes the worker; it never writes or calls TMS synchronously).
- **TODO (not yet verified):** running the worker against the live sandbox with
  `BACKGROUND_WORKER_ENABLED=true`, `TMS_POLL_ENABLED=true`, `AUTO_START_CONVERSATIONS=true` and a
  real key. Expect the TMS rate limit of 30 req/min per key to matter; defaults poll every 60 s.

---

## 7. When real keys are available (TODO checklist)

These items are deliberately marked TODO in the README because they were not run here:

1. Live Gemini: set `GEMINI_API_KEY`, check `/health` → `llm_provider: gemini`, run a conversation
   whose wording is not matched by local rules (e.g. unusual phrasing), confirm the reply still
   comes from templates and the timeline shows `llm.extract` without raw PII.
2. Live TMS: use a sandbox tenant key as `TMS_API_KEY`, create a chat from the console for an open
   sandbox AWB, confirm a reattempt, and cross-check the shipment timeline in the TMS.
3. Live eval: not implemented. The real eval today is offline-only (FakeTMS + rules extractor, 0
   LLM calls); a live mode would need real extractor/TMS wiring and careful rate limiting.
4. Postgres/Docker/Render: follow `DEPLOY.md`; none of it has been built or deployed yet.
