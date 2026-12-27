# Discovery: Dellivery NDR Rescue

Sources: the client brief and the kick-off call transcript. Anything not in them is listed as an assumption or open question.

## 1. Problem and users

About 18% of cash-on-delivery (COD) orders fail the first delivery attempt (an NDR). A 40-person NDR desk phones customers from a spreadsheet and reaches about 35% of them, usually after the courier has already marked the parcel for return. Each return (RTO) costs the brand ₹150 to ₹200, and brands are leaving over RTO rates.

| User | What they need |
|---|---|
| Ops head | See every conversation, take over any of them, know the rescued count and the cost per rescued shipment |
| NDR desk agents | One place to jump into a chat; abusive customers handled politely; one reminder only, then a handover to the desk |
| COD customer | A reply in their own language (English, Hinglish, Hindi or Tamil), at a time that suits them |
| TMS engineer | No double-booked re-attempts; the 30 requests per minute limit respected; idempotent writes |
| Legal | No phone numbers or addresses in third-party AI logs; STOP honoured |

## 2. Today's process

1. The first attempt fails and the TMS raises an NDR with a reason code.
2. The desk calls the customer from a spreadsheet.
3. The desk updates the TMS by hand (reschedule, address) or marks RTO.
4. The courier re-attempts, or the parcel goes back to the seller.

## 3. Success metrics

Targets, exactly as the brief states them:

- RTO rate from 31% to below 24%.
- Re-attempt success above 70%.
- Median time to resolve under 2 hours.
- Customer contacted within 30 minutes of the failed attempt.
- AI cost per rescued shipment: ₹10 ceiling (from the call).

The 18% first-attempt failure rate is a separate baseline. The brief does not say what the 31% is measured over (see open questions).

Definitions we will report, agreed with the client later:

- **Rescued:** a confirmed saving write in the TMS (re-attempt scheduled, address updated, or prepaid link sent).
- **Resolved:** a rescued outcome, or an RTO, opt-out or polite close, confirmed in our records.
- **Time to resolve:** NDR first seen to the final confirmed write.
- **Contact time:** measured from when we first see the NDR. Old backlog cannot meet 30 minutes retroactively.
- **Cost:** token usage at Gemini list price. The free tier makes the actual cost ₹0.

## 4. Scope and non-scope

**In scope (5 days):**

- Poll the TMS for NDRs, with the webhook only as a wake-up.
- A WhatsApp-style web chat in four languages, with an opening message for each failure reason.
- Actions: new slot, corrected address (with pincode check), landmark, prepaid, RTO, and STOP.
- Write-back with idempotency keys, a per-shipment timeline, and an ops console with takeover and metrics.
- One reminder after 60 minutes, then handover to the desk.

**Not in scope:**

- Real WhatsApp or Twilio integration.
- Voice calls.
- Multiple ops users and roles (one shared login).
- A scored evaluation against live Gemini (the live TMS sandbox was tested by hand on one conversation).
- Refunds and discounts: never offered by the agent.

## 5. Risks and mitigations

| Risk | Mitigation |
|---|---|
| The TMS webhook drops events | Poll the open NDR list as the main source; the webhook only triggers a poll; deduplicate by NDR id |
| The TMS fails or loses the response to a successful write | Every confirmed action is a saved job with its own Idempotency-Key; after a timeout we read the shipment before resending; the same key is reused on retry |
| Wrong reschedule | No write without an explicit confirmation turn; dates validated locally (today to +3 days, never Sunday); a human can take over |
| Customer phone or address reaches a third-party AI | Addresses are parsed by local code; the AI only sees masked text; logs hold no customer text |
| Opt-out ignored | STOP is detected in code before any AI call: one confirmation, then silence |
| Free server sleeps | A free uptime monitor calls `/health` every 5 minutes |
| Unseen wording defeats the local rules | The AI extractor is the fallback, with one retry and then a human handover; to be measured in the pilot |

## 6. Open questions for the client

1. What are the 31% RTO rate and the 18% first-attempt failure rate measured over (all orders, COD only, pilot brands)? We will agree the denominator before the pilot.
2. How is "re-attempt success" defined: the new delivery succeeds, or the customer confirms the new slot? Our assumption: confirmation plus a confirmed TMS write is the early signal, and delivery outcome is the final one.
3. The brief says to send no further messages after STOP, but the sample conversations expect one confirmation. We send one confirmation and then stay silent.
