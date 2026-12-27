Dellivery NDR Rescue

Information comes from both the client document and initial call. All further information is either an assumption or question.

Problem and users

Around 18% of cash on delivery (COD) orders do not successfully complete initial deliveries (NDR). A 40-strong NDR team calls customers based on a list – and typically does so after the delivery courier has returned the item for re-delivery. Brands are also exiting due to RTO rates.

User requirements
Ops head
View and take control of all chats. Know how many orders have been successfully ‘rescued’ and the associated cost per order.
NDR team
Access a chat. Professionally manage aggressive customers. After one prompt, pass to NDR team.
COD customer
Receive a response (in English, Hinglish, Hindi or Tamil) at convenient times.
TMS engineer
Avoid duplicate re-deliveries. Respect 30 re-delivery requests per minute. Ensure idempotent writes.
Legal

No customer phone or address details stored by external AIs. STOP recognised.
Current process
1. Initial delivery fails and a TMS NDR (with reason) is created.
2. Customers are called by the NDR team using a list.
3. Team manually updates TMS (to re-deliver and/or amend address) and/or sets off an RTO.
4. Courier makes further delivery attempt(s) or returns item to seller.
Success criteria

As specified in the client document:
Reduce RTO rate to <24% from 31%. Achieve >70% re-delivery success. Achieve median time to resolution < 2 hours. Contact customer within 30 minutes of initial failed delivery. AI cost per rescued order < = ₹10 (from call).
Separately, around 18% of initial deliveries fail. As mentioned, the client does not specify over what period the 31% RTO rate is analysed – see questions.
Later we will agree on the following definitions:

Rescued – a successful TMS write (re-delivery arranged, address amended and/or pre-paid link provided).
Resolved – either rescued or RTO/opt out/amicable closure – confirmed in our system.
Time to resolve – from first seeing an NDR to successful TMS write.
Contact time – from first seeing an NDR. Previous NDRs cannot be made to comply with 30 minute contact time.
Cost – number of tokens used, charged at Gemini rates. On the free plan cost is zero.
Scope and out of scope
Within 5 days we will:
Poll TMS for NDRs (webhook to prompt poll). Provide a 4-language web chat with appropriate introductory message for each NDR reason. Allow re-scheduling, address amendment (with pin-check), landmark, pre-paid and RTO – plus STOP. Perform TMS write-backs using idempotency keys. Provide a time-line per order and an operations interface to take control and view statistics. Send one prompt after 60 mins and pass to NDR team.
Outside scope:
Actual WhatsApp and/or Twilio. Phone. More than one operator (one log-in for all). Live testing against both Gemini and TMS. Providing refunds or offers – these are never provided by NDR operators.
Risks and solutions
Risk Solution
TMS webhook does not receive events Poll NDRs list (webhook simply prompts this) and de-duplicate by NDR id.
TMS does not receive/loses response to successful TMS write All successful operations are saved as jobs with unique Idempotency Keys. After a set time-out we re-query the relevant order and re-send. Same key is used on re-sending.
Incorrect re-schedule No automatic writes unless customer confirms. Dates checked (between today and +3 days – no Sundays). Operators can intervene.
Customer details passed to 3rd party AIs Addresses analysed by local code. AI does not see customer details. No customer information is stored in AI logs.
Opt-out not recognised STOP recognised before any AI interaction. One confirmation followed by no further action.
Free server goes to sleep A free server pings /health every 5 minutes.
Text eludes local checks AI is used as back-up with one re-check and then passing to a person. To be tested during the pilot.
Questions for client
What period(s) are used to calculate both the 31% RTO and 18% initial delivery failure rates – all orders, just COD orders and specific brands? We will agree this prior to starting the pilot.
How is re-delivery success recognised – successful second delivery or customer confirming a new delivery slot? Our assumption is that confirmation and TMS successful write indicate early success. Successful delivery is final success.
Although the brief states that no further messages should be sent following a customer pressing STOP, sample chats show one confirmation message being sent. We do send one confirmation and then remain silent.
