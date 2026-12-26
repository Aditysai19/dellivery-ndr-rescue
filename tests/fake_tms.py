"""In-memory fake of the Dellivery TMS sandbox.

Response shapes, status codes and error codes mirror the live sandbox probes:
  page meta:            {"data":[...],"page":1,"per_page":50,"total":2000,"next_page":2}
  GET shipment:         {"awb","brand","status","payment_mode","cod_amount","address",
                         "next_attempt","opted_out","timeline"}
  write success:        {"awb","status","next_attempt","address","payment_mode",
                         "payment_link","opted_out"}
  errors:               {"error":{"code":"SUNDAY","message":"No deliveries on Sunday"}} (422)
                        {"error":{"code":"INTERNAL","message":"Upstream timeout"}}   (500)
  idempotent replay:    same Idempotency-Key -> same response, no second timeline entry
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

INTERNAL_ERROR = {"error": {"code": "INTERNAL", "message": "Upstream timeout"}}
NOT_FOUND_ROUTE = {"error": {"code": "NOT_FOUND", "message": "No such route"}}
WRITE_PATH_RE = re.compile(r"^/v1/shipments/([^/]+)/(reattempt|address|payment-mode|rto|opt-out)$")


def _err(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


class FakeTMS:
    def __init__(self, today: date | None = None) -> None:
        self.today = today or date(2026, 12, 24)  # Thursday
        self.shipments: dict[str, dict[str, Any]] = {}
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.ndr_status: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.faults: list[dict[str, Any]] = []
        self.idem: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {}
        self.webhooks: list[str] = []
        self.serviceable: set[str] = {
            "110001", "110016", "226010", "302018", "400013", "400021",
            "411021", "500032", "560038", "560076", "600020", "641012", "641080",
        }
        self._clock = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        self._seq = 0

    # ------------------------------------------------------------- fixtures
    def _tick(self) -> str:
        self._clock += timedelta(seconds=1)
        return self._clock.strftime("%Y-%m-%dT%H:%M:%S.") + f"{self._clock.microsecond // 1000:03d}Z"

    def add_ndr(
        self,
        awb: str,
        *,
        ndr_id: str | None = None,
        brand: str = "Wakefit",
        reason_code: str = "FUTURE_DELIVERY_REQUESTED",
        phone: str = "9167021521",
        name: str = "Kavya Sharma",
        language: str | None = None,
        line1: str = "108, Civil Lines",
        city: str = "Mumbai",
        pincode: str = "400013",
        cod_amount: int = 399,
        status: str = "open",
    ) -> dict[str, Any]:
        self._seq += 1
        ndr_id = ndr_id or f"NDR{self._seq:05d}"
        ndr = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": brand,
            "reason_code": reason_code,
            "courier_remark": "test fixture",
            "attempt_no": 1,
            "attempted_at": self._tick(),
            "payment_mode": "COD",
            "cod_amount": cod_amount,
            "customer": {"name": name, "phone": phone, "preferred_language": language},
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
        }
        self.ndrs[ndr_id] = ndr
        self.ndr_status[ndr_id] = status
        return ndr

    def add_shipment(
        self,
        awb: str,
        *,
        ndr_id: str | None = None,
        brand: str = "Wakefit",
        reason_code: str = "FUTURE_DELIVERY_REQUESTED",
        phone: str = "9167021521",
        name: str = "Kavya Sharma",
        language: str | None = None,
        line1: str = "108, Civil Lines",
        city: str = "Mumbai",
        pincode: str = "400013",
        cod_amount: int = 399,
        payment_mode: str = "COD",
        status: str = "NDR",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        ndr = self.add_ndr(
            awb, ndr_id=ndr_id, brand=brand, reason_code=reason_code, phone=phone,
            name=name, language=language, line1=line1, city=city, pincode=pincode,
            cod_amount=cod_amount,
        )
        shipment: dict[str, Any] = {
            "awb": awb,
            "brand": brand,
            "status": status,
            "payment_mode": payment_mode,
            "cod_amount": cod_amount,
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "next_attempt": None,
            "opted_out": False,
            "timeline": [{"at": self._tick(), "event": "DELIVERY_FAILED", "detail": reason_code}],
        }
        self.shipments[awb] = shipment
        return ndr, shipment

    def fault(
        self,
        method: str,
        path_contains: str,
        *,
        status: int = 500,
        times: int = 1,
        apply_first: bool = False,
        raise_: str | None = None,
        query: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        """Script a failure. apply_first=True lets the write land, then loses the response."""
        self.faults.append({
            "method": method, "path_contains": path_contains, "status": status,
            "times": times, "apply_first": apply_first, "raise": raise_,
            "query": query, "headers": headers or {}, "body": body,
        })

    # ------------------------------------------------------------- helpers
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _match_fault(self, method: str, path: str, query: dict[str, str]) -> dict[str, Any] | None:
        for fault in self.faults:
            if fault["times"] <= 0:
                continue
            if fault.get("method") and fault["method"] != method:
                continue
            if fault.get("path_contains") and fault["path_contains"] not in path:
                continue
            if fault.get("query"):
                if any(query.get(k) != str(v) for k, v in fault["query"].items()):
                    continue
            return fault
        return None

    def _fault_response(self, fault: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if fault.get("raise") == "timeout":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        status = int(fault.get("status") or 500)
        body = fault.get("body")
        if body is None:
            body = INTERNAL_ERROR if status >= 500 else _err("RATE_LIMITED", "Too many requests")
        return httpx.Response(status, json=body, headers=dict(fault.get("headers") or {}))

    def _public_shipment(self, s: dict[str, Any]) -> dict[str, Any]:
        public = {
            "awb": s["awb"], "brand": s["brand"], "status": s["status"],
            "payment_mode": s["payment_mode"], "cod_amount": s["cod_amount"],
            "address": copy.deepcopy(s["address"]), "next_attempt": copy.deepcopy(s["next_attempt"]),
            "opted_out": s["opted_out"], "timeline": copy.deepcopy(s["timeline"]),
        }
        if s.get("payment_link"):
            public["payment_link"] = s["payment_link"]
        return public

    def _write_body(self, s: dict[str, Any], include_payment_link: bool = True) -> dict[str, Any]:
        body: dict[str, Any] = {
            "awb": s["awb"], "status": s["status"],
            "next_attempt": copy.deepcopy(s["next_attempt"]),
            "address": copy.deepcopy(s["address"]),
            "payment_mode": s["payment_mode"],
            "opted_out": s["opted_out"],
        }
        if include_payment_link:
            body["payment_link"] = s.get("payment_link")
        return body

    def _close_ndrs(self, awb: str) -> None:
        for ndr in self.ndrs.values():
            if ndr["awb"] == awb:
                self.ndr_status[ndr["ndr_id"]] = "closed"

    # ------------------------------------------------------------ transport
    def handle(self, request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        rec = {
            "method": request.method,
            "path": request.url.path,
            "query": dict(request.url.params),
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "json": body,
        }
        self.requests.append(rec)

        fault = self._match_fault(rec["method"], rec["path"], rec["query"])
        if fault is not None:
            fault["times"] -= 1
            if fault.get("apply_first"):
                self._dispatch(rec)  # the write lands, but the client never sees the response
            return self._fault_response(fault, request)
        return self._dispatch(rec)

    def _dispatch(self, rec: dict[str, Any]) -> httpx.Response:
        method, path, query, body = rec["method"], rec["path"], rec["query"], rec["json"]

        if method == "GET" and path == "/v1/ndr":
            return self._get_ndr(query)
        if method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/v1/shipments/", 1)[1]
            s = self.shipments.get(awb)
            if s is None:
                return httpx.Response(404, json=_err("NOT_FOUND", "No such shipment"))
            return httpx.Response(200, json=self._public_shipment(s))
        if method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.split("/v1/pincodes/", 1)[1]
            if not pin.isdigit():
                return httpx.Response(404, json=NOT_FOUND_ROUTE)
            valid = len(pin) == 6
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid and pin in self.serviceable})
        if method == "POST" and path == "/v1/webhooks":
            url = (body or {}).get("url", "")
            self.webhooks.append(url)
            return httpx.Response(200, json={"url": url})
        if method == "POST" and path == "/v1/sandbox/ndr":
            return self._sandbox_create(body or {})
        if method == "POST":
            m = WRITE_PATH_RE.match(path)
            if m:
                awb, action = m.group(1), m.group(2)
                return self._write(awb, action, body or {}, rec["headers"].get("idempotency-key"))
        return httpx.Response(404, json=NOT_FOUND_ROUTE)

    def _get_ndr(self, query: dict[str, str]) -> httpx.Response:
        awb = query.get("awb")
        if awb is not None:
            items = []
            for ndr_id, ndr in self.ndrs.items():
                if ndr["awb"] == awb:
                    item = copy.deepcopy(ndr)
                    item["status"] = self.ndr_status[ndr_id]
                    items.append(item)
            return httpx.Response(200, json={"data": items, "page": 1, "per_page": 1, "total": len(items), "next_page": None})

        status = query.get("status", "open")
        all_items = [copy.deepcopy(n) for nid, n in self.ndrs.items() if self.ndr_status[nid] == status]
        page = max(1, int(query.get("page", 1)))
        per_page = max(1, int(query.get("per_page", 50)))
        start = (page - 1) * per_page
        chunk = all_items[start:start + per_page]
        nxt = page + 1 if start + per_page < len(all_items) else None
        return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per_page, "total": len(all_items), "next_page": nxt})

    def _sandbox_create(self, body: dict[str, Any]) -> httpx.Response:
        self._seq += 1
        nadr_id = f"NDRSB{self._seq:05d}"
        awb = f"DLVSD{self._seq:05d}"
        self.add_shipment(awb, ndr_id=nadr_id, reason_code=body.get("reason_code", "CUSTOMER_NOT_REACHABLE"), language=body.get("language"), name=body.get("customer_name", "Test User"))
        return httpx.Response(201, json=copy.deepcopy(self.ndrs[nadr_id]))

    def _write(self, awb: str, action: str, body: dict[str, Any], idem_key: str | None) -> httpx.Response:
        if idem_key and (awb, action, idem_key) in self.idem:
            status, stored = self.idem[(awb, action, idem_key)]
            return httpx.Response(status, json=copy.deepcopy(stored))

        s = self.shipments.get(awb)
        if s is None:
            return httpx.Response(404, json=_err("NOT_FOUND", "No such shipment"))

        if action == "reattempt":
            d_raw = str(body.get("date") or "")
            slot = str(body.get("slot") or "")
            if slot not in ("morning", "afternoon", "evening"):
                return httpx.Response(422, json=_err("BAD_SLOT", "slot must be morning, afternoon or evening"))
            try:
                d = date.fromisoformat(d_raw)
            except ValueError:
                return httpx.Response(422, json=_err("BAD_DATE", "date must be YYYY-MM-DD"))
            if d.weekday() == 6:
                return httpx.Response(422, json=_err("SUNDAY", "No deliveries on Sunday"))
            if not (self.today <= d <= self.today + timedelta(days=3)):
                return httpx.Response(422, json=_err("BAD_DATE", f"date must be between {self.today} and {self.today + timedelta(days=3)}"))
            s["status"] = "REATTEMPT_SCHEDULED"
            s["next_attempt"] = {"date": d_raw, "slot": slot}
            detail = f"{d_raw} {slot}"
            if body.get("note"):
                detail += f": {body['note']}"
            s["timeline"].append({"at": self._tick(), "event": "REATTEMPT_SCHEDULED", "detail": detail})
            self._close_ndrs(awb)
            result = self._write_body(s)
        elif action == "address":
            pin = str(body.get("pincode") or "")
            if not (pin.isdigit() and len(pin) == 6):
                return httpx.Response(422, json=_err("BAD_PINCODE", "pincode must be 6 digits"))
            if pin not in self.serviceable:
                return httpx.Response(422, json=_err("NOT_SERVICEABLE", "We do not deliver to this pincode"))
            s["address"] = {
                "line1": body.get("line1", ""), "landmark": body.get("landmark", ""),
                "city": body.get("city", ""), "pincode": pin,
            }
            s["timeline"].append({
                "at": self._tick(), "event": "ADDRESS_UPDATED",
                "detail": f"{body.get('line1', '')}, {pin}",
            })
            result = self._write_body(s)
        elif action == "payment-mode":
            if body.get("mode") != "prepaid":
                return httpx.Response(422, json=_err("BAD_MODE", "Only prepaid is supported"))
            s["payment_mode"] = "PREPAID_PENDING"
            s["payment_link"] = f"https://pay.dellivery.example/{awb}"
            s["timeline"].append({"at": self._tick(), "event": "PAYMENT_LINK_SENT", "detail": s["payment_link"]})
            result = self._write_body(s)
        elif action == "rto":
            s["status"] = "RTO_CONFIRMED"
            s["timeline"].append({"at": self._tick(), "event": "RTO_CONFIRMED", "detail": str(body.get("reason") or "")})
            self._close_ndrs(awb)
            result = self._write_body(s)
        elif action == "opt-out":
            s["opted_out"] = True
            s["timeline"].append({"at": self._tick(), "event": "CUSTOMER_OPTED_OUT", "detail": ""})
            result = self._write_body(s, include_payment_link=False)
        else:  # pragma: no cover
            return httpx.Response(404, json=NOT_FOUND_ROUTE)

        if idem_key:
            self.idem[(awb, action, idem_key)] = (200, copy.deepcopy(result))
        return httpx.Response(200, json=result)

    # ---------------------------------------------------------- assertions
    def write_requests(self, action: str | None = None, awb: str | None = None) -> list[dict[str, Any]]:
        out = []
        for rec in self.requests:
            m = WRITE_PATH_RE.match(rec["path"]) if rec["method"] == "POST" else None
            if not m:
                continue
            if action and m.group(2) != action:
                continue
            if awb and m.group(1) != awb:
                continue
            out.append({**rec, "action": m.group(2), "awb": m.group(1)})
        return out

    def get_requests(self, path_contains: str = "") -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "GET" and path_contains in r["path"]]
