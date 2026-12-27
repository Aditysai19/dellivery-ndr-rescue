# Architecture: Dellivery NDR Rescue

## Diagram

```mermaid
flowchart LR
    TMS[(TMS sandbox)] -- "poll open NDRs / webhook wake-up" --> ING[Ingest + dedupe by NDR id]
    ING --> DB[(Postgres on Neon)]
    CUST[Customer web chat] --> API[FastAPI app]
    EVAL[Eval hooks /api/eval/*] --> API
    API --> AGENT[Conversation state machine]
    AGENT --> SAFE[STOP / abuse / refund checks in code]
    AGENT --> LOCAL[Local rules: dates, slots, address, pincode]
    AGENT -. only if rules cannot tell .-> LLM[Gemini extractor, masked text, JSON only]
    AGENT --> TPL[Templates in 4 languages]
    AGENT --> JOBS[Write jobs with Idempotency-Key]
    JOBS --> CLIENT[TMS client: rate limit, retries, read-back]
    CLIENT --> TMS
    AGENT --> DB
    WORKER[Background worker: resume jobs, reminders, polling] --> JOBS
    WORKER --> DB
    OPS[Ops console] --> API
    API --> TL[Timeline + metrics from DB]
```

## How a message flows

1. A customer message arrives from the web chat or an eval hook.
2. **Code-only checks first:** STOP detection, abuse, refund or discount requests, off-topic chatter. No AI is called for these.
3. **Local parsing:** dates (today to +3 days, never Sunday), slots, pincode (6 digits), address and landmark.
4. **Gemini** is called only if the local rules cannot tell what the customer wants. It sees masked text and returns validated JSON; it never writes a reply.
5. The state machine decides the next step and replies with a **template** in the customer's language.
6. After an explicit "yes", the action is saved as a **write job** with its own Idempotency-Key, then sent to the TMS.
7. Everything is recorded as a timeline event.

## Data model (key tables)

| Table | What it holds |
|---|---|
| `ndr_events` | One row per NDR seen: NDR id, AWB, brand, reason code, customer language, first-seen time |
| `conversations` | One per NDR: status, outcome, language, draft of the pending choice, human takeover fields, handover reason, contact and resolve times |
| `messages` | Every inbound and outbound message: role, text, template id, language |
| `write_jobs` | One per confirmed action: action, payload, **idempotency key**, status, attempts, TMS response |
| `reminders` | At most one per conversation (unique constraint): due time, deadline, status |
| `timeline_events` | Per-AWB audit log: event name, actor, detail (no customer text) |
| `opt_outs` | A hash of the phone number, so STOP survives restarts |

## Key design decisions and trade-offs

- **Code owns the conversation; the AI only reads it.** Every customer-facing message is a template, so the agent cannot invent a refund, a discount or a date. Cost: less natural wording.
- **Rules first, Gemini second.** Rules are free, fast and auditable. Gemini covers wording the rules miss, with one retry and then a human handover. Risk: rule coverage of unseen wording is unmeasured; that is the first week-1 number.
- **Idempotent writes, with read-back.** Every confirmed action is a saved job with its own key. After a timeout or 5xx we read the shipment before any resend, because the TMS can lose the response to a write that succeeded. A changed choice makes a new job and a new key.
- **Poll first, webhook as a wake-up.** The webhook can drop events, so polling is the source of truth and NDRs are deduplicated by id.
- **PII stays local.** Addresses and phone numbers are parsed and masked by our code before any AI call; logs hold no customer text.
- **One process.** The API, worker and static UI run together on the free Render plan with Neon Postgres. Simple and cheap; the worker is a single thread, so run one instance per database.
- **Known gaps:** no reopen for resolved chats, one shared ops login, polling is off in the live deployment, live Gemini quality is unmeasured.
