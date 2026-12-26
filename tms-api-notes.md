# TMS sandbox — verified notes (live probes, Dec 2026)

These shapes were captured by calling the live sandbox (base URL
`https://d2fx6o52qv8n2b.cloudfront.net`) directly, because the separate Phase-2 output file was not
provided. Part 1's client and the test fake mirror these payloads. **No API keys live in this repo.**

## Auth and transport

- `Authorization: Bearer <key>` on every request; `Content-Type: application/json` on writes.
- Sandbox tenant creation: `POST /v1/sandbox/tenants {"name": "..."}` →
  `{"tenant_id", "api_key", "ndr_events"}`. Each tenant gets 2,000 open NDRs (attempted Dec 19–24).
- 30 req/min/key. Excess → `429` (honour `Retry-After`; no rate-limit headers observed on normal
  responses). Random `500 {"error":{"code":"INTERNAL","message":"Upstream timeout"}}` occurs.

## Reads

```
GET /v1/ndr?status=open&page=1&per_page=50
-> {"data":[NDR...], "page":1, "per_page":50, "total":2000, "next_page":2}   (next_page null on last page)
GET /v1/ndr?awb=DLV2607100001        -> {"data":[{..., "status":"open"}], "page":1, "per_page":1, "total":1, "next_page":null}
                                         unknown AWB -> {"data":[], ... "total":0}
GET /v1/ndr?status=closed            -> same envelope; items have no "status" field (status comes from the awb filter)
```

NDR object:

```json
{"ndr_id":"NDR...","awb":"DLV...","brand":"Wakefit","reason_code":"FUTURE_DELIVERY_REQUESTED",
 "courier_remark":"...","attempt_no":1,"attempted_at":"2026-12-21T09:54:24.701Z","payment_mode":"COD",
 "cod_amount":399,"customer":{"name":"...","phone":"...","preferred_language":null},
 "address":{"line1":"...","city":"...","pincode":"..."},
 "items":[{"sku":"...","name":"...","qty":1}]}
```

```
GET /v1/shipments/{awb}
-> {"awb","brand","status","payment_mode","cod_amount","address":{line1,city,pincode[,landmark]},
    "next_attempt":null|{"date","slot"},"opted_out":false,"timeline":[{"at","event","detail"}]
    [, "payment_link" after prepaid]}
404 -> {"error":{"code":"NOT_FOUND","message":"No such shipment"}}

GET /v1/pincodes/400013 -> {"pincode":"400013","valid":true,"serviceable":true}
GET /v1/pincodes/000000 -> {"pincode":"000000","valid":true,"serviceable":false}
GET /v1/pincodes/56009  -> 200 with valid:false, serviceable:false (5-digit input)
GET /v1/pincodes/abc    -> 404 NOT_FOUND
```

## Writes (all accept `Idempotency-Key`)

| Action | Request | 200 response highlights | Timeline / NDR effect |
|---|---|---|---|
| Re-attempt | `POST /v1/shipments/{awb}/reattempt {"date","slot","note"?}` | `status:"REATTEMPT_SCHEDULED"`, `next_attempt:{date,slot}` | `REATTEMPT_SCHEDULED` detail `"<date> <slot>: <note>"`; **NDR closes** |
| Address | `POST /v1/shipments/{awb}/address {"line1","landmark","city","pincode"}` | `status:"NDR"`, `address:{line1,landmark,city,pincode}` | `ADDRESS_UPDATED`; NDR stays open |
| Prepaid | `POST /v1/shipments/{awb}/payment-mode {"mode":"prepaid"}` | `status:"NDR"`, `payment_mode:"PREPAID_PENDING"`, `payment_link:"https://pay.dellivery.example/<awb>"` | `PAYMENT_LINK_SENT`; NDR stays open |
| RTO | `POST /v1/shipments/{awb}/rto {"reason"}` (`{}` also accepted) | `status:"RTO_CONFIRMED"` | `RTO_CONFIRMED`; **NDR closes** |
| Opt-out | `POST /v1/shipments/{awb}/opt-out {}` | `opted_out:true`, `status:"NDR"` | `CUSTOMER_OPTED_OUT`; NDR stays open |

Observed TMS semantics that shape our job model:

- **Same Idempotency-Key** → replayed 200, no second timeline entry, no duplicate change.
- **Different Idempotency-Key** on the same AWB and action → change is applied again (a newer
  re-attempt overwrites `next_attempt`, even after the NDR left the open list).
- Writes return the same shipment-shaped object on success (`awb, status, next_attempt, address,
  payment_mode, opted_out`; `payment_link` is present on prepaid and null/absent elsewhere).
- Contact details are not echoed in shipment payloads or write responses.

Validation errors (HTTP 422, shape `{"error":{"code","message"}}`):

| Code | When (observed message) |
|---|---|
| `SUNDAY` | re-attempt on Sunday — "No deliveries on Sunday" |
| `BAD_DATE` | date outside today..today+3 IST (e.g. "date must be between 2026-12-24 and 2026-12-27") or malformed |
| `BAD_SLOT` | slot not `morning` / `afternoon` / `evening` |
| `BAD_PINCODE` | address update pincode not 6 digits — "pincode must be 6 digits" |
| `NOT_SERVICEABLE` | address update pincode not in service area — "We do not deliver to this pincode" |
| `BAD_MODE` | payment-mode other than `prepaid` — "Only prepaid is supported" |

## Other endpoints

- `POST /v1/webhooks {"url": "..."}` → 200 `{"url": "..."}`; the payload shape is not documented, so
  our webhook handler only uses it as a **wake-up signal** and polls the feed.
- `POST /v1/sandbox/ndr {"reason_code", "language"?, "customer_name"?}` → 201 with a full NDR object
  (new `ndr_id` / `awb`); not idempotent, so our client sends it once without retry.
- Sandbox backlog dates: open NDRs attempted Dec 19–24, 2026; valid re-attempt dates observed on
  Dec 24 were Dec 24–27 (Dec 27 rejected as Sunday).
