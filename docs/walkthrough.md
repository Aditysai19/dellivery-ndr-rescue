# Walkthrough notes: Dellivery NDR Rescue

My speaking notes for the walkthrough. Everything here is something I built or ran; anything I did not test is marked as such.

## What is running

- **Live app:** https://dellivery-ndr-rescue-hdb0.onrender.com, deployed on Render (free plan) from GitHub, with a Neon Postgres database.
- **One live test:** I started a conversation through the eval hooks on the live URL against the TMS sandbox. The opening message appeared; I sent "kal subah". Tomorrow was a Sunday, so the app offered Monday 28 December; I sent "haan"; the write-back was confirmed with outcome `reattempt`.
- **300-conversation eval:** 300/300 against the gold labels, but offline only: a fake TMS and the local rules, 0 Gemini calls, and only 152 distinct scripts. It does not prove live quality.
- **Not yet tested:** live Gemini reply quality on unseen wording, a Docker build on my own computer, the poller against the live TMS, and the "Take over" button on the live site.

## 1. Role-play: explaining a wrong reschedule to the Ops head

*Example: the customer wanted Tuesday, but the shipment was booked for Monday.*

**What I say.** "I'm sorry. Here is what happened and what I'm doing about it. Let me show you the evidence first, then the fix."

**What the customer saw.** Before any write, the agent sent a confirmation message with the exact date and slot, for example "Please confirm: re-attempt on Monday, 28 Dec, morning. Reply YES or NO." The booking happened only after the customer answered yes. So there are two possible causes: the customer said yes without reading the date, or the agent misread the date. I need the transcript to tell which.

**The evidence, in the ops console.** I open the conversation and look at three things:
1. The transcript, to see what the customer asked and what date we proposed.
2. The write job, which shows the date we sent, its Idempotency-Key and its status.
3. The shipment timeline, which shows when the TMS recorded the change.

**The fix.**
- The customer confirms the right date in the chat. That creates a new job with a new Idempotency-Key, and the TMS overwrites the earlier booking. I never retry the old job blindly, because the same key would replay the same wrong answer.
- If the customer is unhappy or confused, I take over the thread and reply as a human.
- **A limitation I will be honest about:** once a chat is resolved, the customer cannot message it again, and I have not built a "reopen" button. Today the desk would correct the booking in the TMS, as they do now. Reopening with a new confirmed job is my first follow-up.

**The apology to the customer.** "Sorry for the mix-up with your delivery date. I've booked Tuesday morning as you asked. You'll get no further changes unless you tell us."

**Prevention.**
- Every write needs an explicit confirmation turn, showing the date in words.
- Dates are validated in code: today to +3 days, never Sunday; otherwise we offer the nearest valid day and ask again.
- A human can take over any chat.
- In week 1 I will count wrong-reschedule complaints as a headline metric, and I will read every one of them.

## 2. Scoping trade-offs

**What I built in 5 days:** polling and ingest, a four-language web chat with a different opening for each failure reason, the conversation state machine, idempotent write-backs with read-back after timeouts, reminders and quiet hours, an ops console with takeover and metrics, STOP and safety handling, a brand config, an eval harness on the 300 conversations, and a live deployment.

**What I deferred, and why:**
- **Voice calls and real WhatsApp:** a bonus and an integration I could not finish safely; the web chat shows the same logic.
- **Multiple ops users and roles:** one shared login is enough for a pilot, but I would add real accounts before a rollout.
- **A scored evaluation against live Gemini:** I had the free tier and limited time; the offline eval proves the code paths, not the wording coverage.
- **Native-script replies tested live:** the Hindi and Tamil templates exist and pass tests, but I have not exercised them on the live site.
- **A "reopen" button** for resolved chats (see above).

**The biggest risk I accepted:** the local rules were tuned on the 300 samples, so unseen wording is the main unknown. That is why Gemini sits behind the rules as a fallback, with one retry and then a human, and why I would measure the fallback rate first.

## 3. What I would measure in week 1

1. **Contact within 30 minutes** of the failed attempt: it is the client's own target.
2. **Reply rate:** the share of contacted customers who answer.
3. **Rescue rate by reason code:** it shows which failure types the agent helps with.
4. **Wrong-reschedule complaints:** my safety metric; the target is zero.
5. **Handover rate:** the share of chats that need a human, and why.
6. **Time to resolve:** median and p90, against the 2-hour target.
7. **Cost per rescued shipment**, against the ₹10 ceiling.
8. **Share of messages that needed Gemini**, to see how well the local rules cover real wording.

I would also agree with the client what the 31% RTO rate and the 18% failure rate are measured over, so we compare like with like.

## 4. Likely questions and honest answers

**What if the TMS loses the response to a write?** Every confirmed action is saved as a job with its own Idempotency-Key. After a timeout I read the shipment back; if the change is already there, I mark the job confirmed and do not resend. If not, I resend with the same key, so a reschedule can never be applied twice.

**How do you stop it promising refunds?** Every customer-facing message is a template, written in advance, in all four languages. The AI only extracts what the customer wants; it never writes the reply. A refund or discount request gets a fixed answer that offers a new date, an address change, online payment or a return.

**How does personal data stay away from the AI?** Addresses and pincodes are parsed by local code, and customer text is masked before it reaches Gemini. Logs record event types and ids, not message text.

**What happens on STOP?** It is detected in code before any AI call. The app writes an opt-out to the TMS, sends one confirmation, and then stays silent. The brief says to send nothing further, but the sample conversations show one confirmation, so I did that and flagged it as an open question.

**Why rules first and Gemini second?** Rules are fast, free, predictable and easy to audit. Gemini handles wording the rules do not recognise, with a masked prompt, one retry, and then a human handover.

**What if Render sleeps or restarts?** Jobs and reminders live in the database, and the worker resumes pending writes on startup. A free uptime monitor keeps the app awake, but cold starts can still happen; the paid plan would remove that.

**How accurate is it?** 300/300 on the provided samples, offline. Those contain 152 distinct scripts, so that number is a regression check, not a promise about real customers. The week-1 fallback rate and complaint count are the real measures.

**What would you do with two more weeks?** Test live Gemini on real wording and measure the fallback rate; add a reopen button and real operator accounts; run the poller against the live TMS with proper rate-limit monitoring; and test Hindi and Tamil script replies end to end.
