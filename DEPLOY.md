# Deploying Dellivery NDR Rescue (Part 4)

**Status: prepared for deployment; the live deployment has NOT been run yet (TODO).**
`Dockerfile`, `render.yaml`, `.dockerignore` and this guide are starting points. Docker, Render,
Neon Postgres, live TMS and live Gemini have not been exercised in this project yet. Check the
current Render/Neon dashboards for free-tier limits and button names before relying on them.

What **was** checked locally before this guide was written:

- `py -X utf8 -m pytest --disable-warnings` → **598 passed, 1 warning** (Starlette `TestClient`
  deprecation notice), including URL-normalization and blueprint/Dockerfile/ignore-rule tests.
- The app was started with `DATABASE_URL=sqlite:///...` through `app/config.py` → `app/db.py` →
  `SessionLocal` → startup `init_db()`; `/health` returned `status: ok` and all tables were created.
- `app/db.py` turns `postgres://` and `postgresql://` URLs into `postgresql+psycopg://`, preserves
  query parameters, and adds `sslmode=require` for remote hosts (including Neon) when no
  `sslmode`/`ssl` setting is present. Existing explicit SSL choices are kept.
- `requirements.txt` contains `psycopg[binary]`.
- `tests/test_app.py` shows each eval conversation uses its own supplied TMS key for every TMS call.
- No real secret was found in the project files; `.env.example` contains only placeholders.

Not yet run (**TODO**): installing `requirements.txt` in a clean environment (including `psycopg`),
building/running the Docker image, connecting to Neon/Render, live TMS/Gemini calls, and the
live checks in section 5.

Target shape:

```
Render Web Service (Docker, 1 instance)  --->  Neon Postgres (DATABASE_URL, SSL)
   |  FastAPI + static UI + in-process worker       all state persisted
   +---> TMS sandbox (https://d2fx6o52qv8n2b.cloudfront.net, Bearer key, 30 req/min)
   +---> Gemini API (optional; GEMINI_API_KEY, free tier)
```

---

## 1. What belongs on GitHub

The clean upload folder on this machine is `D:\dellivery-upload` (includes `.gitignore`).
Never commit `.env`, `*.db`, `install_part*.py`, `getkey.py`, `checkkey.py`, `__pycache__/` or
`.pytest_cache/`; they are excluded by `.gitignore` and `.dockerignore`.

Real values for these settings belong **only in the Render dashboard** (or a local `.env` file
that is never committed): `DATABASE_URL`, `ENABLE_EVAL_HOOKS`, `OPS_USERNAME`, `OPS_PASSWORD`,
`SESSION_SECRET`, `TMS_API_KEY`, `GEMINI_API_KEY`.

---

## 2. Create the Neon Postgres database (TODO — not yet connected)

1. Sign in at Neon and create a project. Pick a region close to your Render region (for example
   Singapore if offered).
2. Open the project's **Connect** panel and copy the Postgres connection string. It typically
   looks like `postgresql://USER:PASSWORD@HOST/DBNAME?sslmode=require`; a `postgres://` form also
   works. The direct (non-pooled) string is fine for one Render instance.
3. Treat the whole string as a secret. It becomes `DATABASE_URL` in Render. Do not paste it into
   chats, tickets or repository files.
4. No manual SQL is needed for a fresh database: the app runs `init_db()` at startup (inside the
   FastAPI lifespan), which calls SQLAlchemy `create_all` for all tables. There is no migration
   tool; a future schema change needs a manual migration plan.

`app/db.py` reads `DATABASE_URL` via `app/config.py`, rewrites `postgres://` /
`postgresql://` to `postgresql+psycopg://`, and adds `sslmode=require` for remote Postgres hosts
when neither `sslmode` nor `ssl` is present. Neon URLs that already include `sslmode=require` are
left with that setting.

---

## 3. Deploy on Render (TODO — not yet deployed)

`render.yaml` defines one Docker web service (`dellivery-ndr-rescue`) with:

- `runtime: docker`, `dockerfilePath: ./Dockerfile`, `plan: free`, `region: singapore`, one instance,
- `healthCheckPath: /health`,
- `startCommand: uvicorn app.main:app --host 0.0.0.0 --port $PORT` (Render injects `PORT`),
- `autoDeploy: true`,
- non-secret runtime values: `APP_ENV=production`, `LLM_PROVIDER=auto`,
  `LLM_MODEL=gemini-3.5-flash-lite`, `BACKGROUND_WORKER_ENABLED=true`,
  `TMS_POLL_ENABLED=true`, `AUTO_START_CONVERSATIONS=true`,
- entries marked `sync: false` for every dashboard-only setting. Their values are **not** in the
  file; Render prompts for them when you create the Blueprint.

The Dockerfile `CMD` is
`sh -c "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"`, so local Docker runs default to
port 8000 while Render uses the injected `PORT`.

### Environment variables

Enter these in the Render dashboard (Blueprint prompts for the `sync: false` ones):

| Key | Secret? | Value to enter in Render |
|---|---|---|
| `DATABASE_URL` | **Yes** (contains DB password) | Neon connection string from section 2 |
| `TMS_API_KEY` | **Yes** | sandbox TMS tenant API key |
| `GEMINI_API_KEY` | **Yes** (optional) | Gemini API key; leave empty to use the local rules extractor |
| `OPS_USERNAME` | No, but still dashboard-only | your chosen ops-console username |
| `OPS_PASSWORD` | **Yes** | strong password for the ops console |
| `SESSION_SECRET` | **Yes** | long random string (signs ops cookies and chat link tokens) |
| `ENABLE_EVAL_HOOKS` | No, but still dashboard-only | `false` normally; set `true` only while testing the eval hooks, then set it back to `false` |

`APP_ENV`, `LLM_PROVIDER`, `LLM_MODEL`, `BACKGROUND_WORKER_ENABLED`, `TMS_POLL_ENABLED` and
`AUTO_START_CONVERSATIONS` are already set in `render.yaml`. Other tunables are documented in
`.env.example` and `app/config.py`; leave `BRAND_CONFIG_DIR` at `config/brands`.

You can generate `SESSION_SECRET` (and optionally `OPS_PASSWORD`) locally in PowerShell and copy
it to the clipboard, then paste it only into the Render dashboard:

```powershell
$b = New-Object byte[] 48
$rng = [Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($b)
[Convert]::ToBase64String($b) | Set-Clipboard
```

### Option A — Blueprint using `render.yaml`

1. Push the clean upload folder to a GitHub repository (public is fine; no secrets are in it).
2. In Render: **New + → Blueprint**, connect the repository, and apply.
3. When prompted for the `sync: false` variables, enter the values from the table above. For
   `ENABLE_EVAL_HOOKS`, enter `false` for normal operation.
4. Check the Render events/logs for a successful health check at `/health`.

### Option B — Manual web service

1. Render dashboard → **New + → Web Service** → connect the repository.
2. Runtime **Docker**; root directory `.`; Dockerfile `./Dockerfile`; health check path `/health`;
   one instance; plan/region per current Render offerings.
3. Add the environment variables from the table above, plus the non-secret ones from
   `render.yaml` if you want the worker and Gemini auto-selection enabled.
4. Deploy and watch the logs until `/health` passes.

### Worker notes (read before enabling)

- The worker is an **in-process background thread** started only when
  `BACKGROUND_WORKER_ENABLED=true`. It resumes pending write jobs, polls NDRs, starts new chats and
  sends reminders. It runs only while the web process is awake.
- **Run exactly one instance** for the pilot. Multiple replicas would each start a worker and poll
  the TMS with the same key, competing for the 30 req/min limit.
- **Free-instance sleep:** Render free web services can sleep after inactivity. While asleep, no
  polling or reminders run, so the 30-minute contact SLA and reminder timings cannot be guaranteed
  on a sleeping instance. An uptime monitor (section 6) can keep a free instance warm, but check
  Render's current free-hours rules; for a real SLA use an always-awake instance or a separate
  always-on worker.
- TMS allows 30 requests/minute/key. Defaults poll every 60 s with up to 5 pages and 25 new NDRs
  per tick; watch logs and 429 handling during the first live run.

---

## 4. Local Docker check (TODO — Docker is not installed on this machine)

From the project/upload folder (`.dockerignore` keeps `.env`, databases, caches and host-only
scripts out of the build context):

```bat
docker build -t dellivery-ndr-rescue .
docker run --rm -p 8000:8000 --env-file .env dellivery-ndr-rescue
```

Then open `http://127.0.0.1:8000/health`.

- With the default SQLite `DATABASE_URL`, data lives inside the container and is lost when the
  container is removed. Use a Postgres `DATABASE_URL` for anything you care about.
- The image installs `requirements.txt` on `python:3.12-slim`; that install has not been run yet
  (**TODO**). If pip fails on a package, read the error before deploying.
- The image copies `tests/`, `eval/`, `docs/` and `.env.example` so the offline eval and tests can
  run in the image: `docker run --rm dellivery-ndr-rescue python -m eval.run_eval` (**TODO —
  untested**).

---

## 5. Post-deploy verification (TODO until actually run)

Replace `<host>` with your Render URL. `https://<host>/` should return the service info with
`"version": "0.4.0"`; `https://<host>/health` should return `"status": "ok"` and show
`llm_provider` (`gemini` if `GEMINI_API_KEY` is set, otherwise `rules`), `eval_hooks` and
`background_worker`.

### Ops console

1. Open `https://<host>/ops` (redirects to `/ops/login` over HTTPS).
2. Sign in with the `OPS_USERNAME` / `OPS_PASSWORD` you entered in Render.
3. Confirm the console loads and `/api/ops/brands` lists `default` and `wakefit` after login.
4. If login fails, check the Environment tab in Render for typos and redeploy.

### Test both eval hooks on the live URL

**Security:** when `ENABLE_EVAL_HOOKS=true`, anyone who knows the URL can create eval conversations
with an arbitrary TMS key. Enable it **only temporarily** for this test, then set
`ENABLE_EVAL_HOOKS=false` in Render, save, and confirm the endpoints return 404 again.

1. In Render → Environment, temporarily set `ENABLE_EVAL_HOOKS=true` and save/restart. `/health`
   must show `"eval_hooks": true`.
2. In a local PowerShell window, run this (use any open-NDR AWB that exists in the TMS sandbox;
   the script asks for the TMS key locally and never puts it in the command):

```powershell
$base = "https://<host>"
$awb = "YOUR_SANDBOX_AWB"
$tmsKey = Read-Host "TMS sandbox key"
$body = @{ awb = $awb; tms_api_key = $tmsKey } | ConvertTo-Json
$created = Invoke-RestMethod -Method Post -Uri "$base/api/eval/conversations" `
  -ContentType "application/json" -Body $body
$created | ConvertTo-Json -Depth 5
$cid = $created.conversation_id
$msg = @{ text = "tomorrow morning" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$base/api/eval/conversations/$cid/messages" `
  -ContentType "application/json" -Body $msg | ConvertTo-Json -Depth 5
```

Expected: the first call returns `conversation_id`, `ndr_id`, `awb`, `status`, `language`,
`created`, `agent_message`, `template` and `chat_url`; the second returns the agent reply for that
conversation (for a reachable/re-attempt NDR, "tomorrow morning" should ask for confirmation, not
write yet). Run the first call twice to verify idempotent creation. If you call it again with a
different TMS key for a different conversation, that conversation's TMS calls must carry that key
(covered by `tests/test_app.py::test_eval_message_flow_reattempt_and_key_isolation_between_conversations`).

Equivalent `curl.exe` (cmd/PowerShell; this puts the key on the command line, so prefer the
PowerShell `Read-Host` version above):

```bat
curl.exe -s -X POST "https://<host>/api/eval/conversations" -H "Content-Type: application/json" -d "{\"awb\":\"YOUR_SANDBOX_AWB\",\"tms_api_key\":\"YOUR_TMS_KEY\"}"
curl.exe -s -X POST "https://<host>/api/eval/conversations/CONVERSATION_ID/messages" -H "Content-Type: application/json" -d "{\"text\":\"tomorrow morning\"}"
```

Common responses: `404` means `ENABLE_EVAL_HOOKS` is still false (or the service was not restarted);
`401` means TMS rejected the supplied key; `404` with "No NDR found for this AWB" means use another
open-NDR AWB; `502` means TMS was unavailable while looking up the AWB.

3. After testing, set `ENABLE_EVAL_HOOKS=false` in Render again, save/restart, and verify
   `POST https://<host>/api/eval/conversations` returns **404**.

---

## 6. Free uptime monitor on `/health`

1. Create a free account at an uptime service such as UptimeRobot (or cron-job.org).
2. Add a new **HTTP(s)** monitor.
3. Name it `Dellivery NDR Rescue`; URL `https://<host>/health`.
4. Set the interval to **5 minutes** (or 10 minutes if the free plan offers that granularity).
5. Save/create the monitor. Uptime checks shorter than Render's inactivity timeout help keep a
   free instance from sleeping; check Render's current free-hours limit before relying on this for
   production.

---

## 7. Security checklist

- `.env` is git-ignored and docker-ignored; real secrets live only in Render/Neon (or a local
  `.env` that is never committed). `.env.example` contains placeholders only.
- `APP_ENV=production` sets the ops cookie `Secure` + `HttpOnly` + `SameSite=Lax`; serve only over
  HTTPS.
- `OPS_PASSWORD` is strong and unique; `SESSION_SECRET` is long and random and signs both ops
  cookies and per-chat link tokens. Changing `SESSION_SECRET` invalidates existing logins/links.
- `ENABLE_EVAL_HOOKS=false` on any public service. Eval hooks let a caller create conversations
  with an arbitrary TMS key; enable them only temporarily on a service you control.
- Chat links carry their access token in the URL fragment (`#t=...`); share them like secrets.
  Ops APIs never return raw phone numbers.
- Rotate TMS/Gemini keys if they are ever pasted into a ticket, chat, log or commit. The app reads
  keys from environment variables at startup; restart after rotating.

---

## 8. Deployment TODO list (nothing below has been run yet)

1. [ ] `pip install -r requirements.txt` in a clean virtualenv (including `psycopg[binary]`).
2. [ ] `docker build` and `docker run` locally; `/health` reachable.
3. [ ] Create Neon Postgres, set `DATABASE_URL`, confirm tables are created on first boot and rows
       persist across a restart.
4. [ ] Deploy via `render.yaml` or manual Render web service; confirm the `/health` check passes.
5. [ ] Run the post-deploy checks in section 5.
6. [ ] Live smoke test with a real sandbox TMS key from the ops console (chat, confirm a reattempt,
       check the TMS timeline).
7. [ ] Live smoke test with `GEMINI_API_KEY` (health shows `gemini`; extraction works; usage reaches
       metrics).
8. [ ] Enable and observe the worker against the sandbox; confirm reminder/quiet-hour behaviour on
       real timestamps.
9. [ ] Set up the uptime monitor and confirm it stays green.
10. [ ] Only then consider the bonus items (voice call; Hindi/Tamil replies are implemented and
        offline-tested but not yet live-verified).
