"""TMS HTTP client for the Dellivery sandbox.

Shapes are taken from live sandbox responses (see docs / phase 2 probes):
  GET  /v1/ndr?status=open&page=1&per_page=50
       -> {"data":[...], "page":1, "per_page":50, "total":2000, "next_page":2|null}
  GET  /v1/shipments/{awb}
       -> {"awb","brand","status","payment_mode","cod_amount","address":{...},
           "next_attempt":null|{"date","slot"},"opted_out":bool,"timeline":[...]}
  errors -> {"error":{"code":"SUNDAY","message":"No deliveries on Sunday"}} (422)
            {"error":{"code":"INTERNAL","message":"Upstream timeout"}}   (500)
            {"error":{"code":"NOT_FOUND","message":"No such shipment"}}  (404)
  writes -> 200 with a shipment-like body (status / next_attempt / address /
            payment_mode / payment_link / opted_out).

Retry policy:
  * reads retry 5xx, timeouts and broken 200 bodies with exponential backoff;
  * 429 always waits Retry-After (the request was rejected, so this is safe);
  * writes are sent ONCE per call. The job layer reads the shipment before and
    after retrying a write, reusing the same Idempotency-Key.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator
from urllib.parse import quote

import httpx

from ..config import Settings
from .errors import (
    TmsAuthError,
    TmsError,
    TmsNotFoundError,
    TmsProtocolError,
    TmsRateLimited,
    TmsServerError,
    TmsTransportError,
    TmsValidationError,
)
from .ratelimit import KeyedRateLimiter

log = logging.getLogger("ndr.tms")


def _q(value: str) -> str:
    return quote(str(value), safe="")


def parse_retry_after(value: str | None, default: float) -> float:
    """Retry-After may be seconds ("2") or an HTTP date. Missing -> default."""
    if not value:
        return default
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return default


def _error_fields(response: httpx.Response) -> tuple[str | None, str]:
    try:
        body = response.json()
    except Exception:
        return None, (response.text or "")[:200]
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return err.get("code"), str(err.get("message") or "")
    return None, str(body)[:200]


class TmsClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        limiter: KeyedRateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
        max_rate_limit_waits: int = 5,
    ) -> None:
        if not base_url:
            raise ValueError("TMS base_url is required")
        if not api_key:
            raise ValueError("TMS API key is required")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._backoff_base = float(backoff_base)
        self._backoff_max = float(backoff_max)
        self._sleep = sleep_fn
        self._rand = rand_fn
        self._max_rate_limit_waits = max(0, int(max_rate_limit_waits))
        self._limiter = limiter or KeyedRateLimiter(
            limit=30, window_seconds=60.0, sleep_fn=sleep_fn
        )
        # Rate limiting is per API key; never keep the raw key in dicts/logs.
        self._limiter_key = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]
        self._http = httpx.Client(
            base_url=self._base_url,
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    # ------------------------------------------------------------------ core
    def _backoff_delay(self, attempt_index: int) -> float:
        """Exponential backoff with 50-100% jitter (attempt_index starts at 0)."""
        cap = self._backoff_base * (2 ** attempt_index)
        base = min(self._backoff_max, cap)
        return base * (0.5 + 0.5 * self._rand())

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        retry_budget = self._max_retries if retries is None else max(0, int(retries))
        retries_used = 0
        rate_limit_waits = 0

        headers: dict[str, str] = {"Authorization": f"Bearer {self._api_key}"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        while True:
            self._limiter.acquire(self._limiter_key)
            err: TmsError | None = None
            try:
                response = self._http.request(
                    method, path, params=params, json=json_body, headers=headers
                )
            except httpx.TimeoutException:
                err = TmsTransportError(f"{method} {path} timed out")
            except httpx.HTTPError as exc:
                err = TmsTransportError(
                    f"{method} {path} transport error ({type(exc).__name__})"
                )
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        data = response.json() if response.content else {}
                    except ValueError:
                        err = TmsProtocolError(
                            f"{method} {path} returned {status} with a non-JSON body",
                            status_code=status,
                        )
                    else:
                        if isinstance(data, dict):
                            return data
                        err = TmsProtocolError(
                            f"{method} {path} returned {status} with unexpected JSON",
                            status_code=status,
                        )
                elif status == 429:
                    wait = parse_retry_after(
                        response.headers.get("Retry-After"),
                        self._backoff_delay(rate_limit_waits),
                    )
                    if rate_limit_waits >= self._max_rate_limit_waits:
                        raise TmsRateLimited(
                            f"{method} {path} still rate limited after {rate_limit_waits} waits",
                            retry_after=wait,
                        )
                    rate_limit_waits += 1
                    log.warning(
                        "TMS 429 on %s %s; waiting %.2fs (Retry-After)",
                        method, path, wait,
                    )
                    if wait > 0:
                        self._sleep(wait)
                    continue
                else:
                    code, message = _error_fields(response)
                    text = message or f"HTTP {status}"
                    if status in (401, 403):
                        raise TmsAuthError(
                            f"{method} {path} -> {status} {code or 'AUTH'}: {text}",
                            status_code=status, code=code or "AUTH",
                        )
                    if status == 404:
                        raise TmsNotFoundError(
                            f"{method} {path} -> 404 {code or 'NOT_FOUND'}: {text}",
                            status_code=status, code=code or "NOT_FOUND",
                        )
                    if 400 <= status < 500:
                        raise TmsValidationError(
                            f"{method} {path} -> {status} {code or 'VALIDATION'}: {text}",
                            status_code=status, code=code or "VALIDATION",
                        )
                    err = TmsServerError(
                        f"{method} {path} -> {status} {code or 'SERVER'}: {text}",
                        status_code=status,
                        code=code or "SERVER",
                        retryable=True,
                        ambiguous=True,
                    )

            # Uniform retry path for 5xx, transport errors and broken bodies.
            if not err.retryable or retries_used >= retry_budget:
                raise err
            delay = self._backoff_delay(retries_used)
            retries_used += 1
            log.warning(
                "TMS %s on %s %s; retry %d/%d in %.2fs",
                err.code or type(err).__name__, method, path,
                retries_used, retry_budget, delay,
            )
            if delay > 0:
                self._sleep(delay)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request("GET", path, params=params)

    def _write(self, path: str, body: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        if not idempotency_key or not str(idempotency_key).strip():
            raise ValueError("idempotency_key is required for every TMS write")
        # One attempt per call: the job layer reconciles 5xx/timeouts by reading
        # the shipment and retrying with the same key. 429 is still retried here.
        return self._request(
            "POST", path, json_body=body, idempotency_key=str(idempotency_key), retries=0
        )

    # ----------------------------------------------------------------- reads
    def list_ndr(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        if awb is not None:
            params: dict[str, Any] = {"awb": awb}
        else:
            params = {"status": status, "page": int(page), "per_page": int(per_page)}
        return self._get("/v1/ndr", params=params)

    def iter_ndr_pages(self, *, status: str = "open", per_page: int = 50) -> Iterator[dict[str, Any]]:
        """Yield raw page payloads, following next_page until it is null."""
        page: int | None = 1
        seen: set[int] = set()
        while page is not None:
            if page in seen:
                raise TmsProtocolError(f"TMS pagination loop detected at page {page}")
            seen.add(page)
            payload = self.list_ndr(status=status, page=page, per_page=per_page)
            if not isinstance(payload.get("data"), list):
                raise TmsProtocolError("TMS NDR page has no 'data' list")
            yield payload
            nxt = payload.get("next_page")
            if nxt is None:
                break
            try:
                page = int(nxt)
            except (TypeError, ValueError) as exc:
                raise TmsProtocolError("TMS NDR page has an invalid next_page") from exc

    def iter_ndr(self, *, status: str = "open", per_page: int = 50) -> Iterator[dict[str, Any]]:
        for payload in self.iter_ndr_pages(status=status, per_page=per_page):
            for item in payload["data"]:
                yield item

    def get_shipment(self, awb: str) -> dict[str, Any]:
        return self._get(f"/v1/shipments/{_q(awb)}")

    def get_pincode(self, pincode: str) -> dict[str, Any]:
        return self._get(f"/v1/pincodes/{_q(pincode)}")

    # ---------------------------------------------------------------- writes
    def create_reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        note: str = "",
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"date": date, "slot": slot}
        if note:
            body["note"] = note
        return self._write(f"/v1/shipments/{_q(awb)}/reattempt", body, idempotency_key)

    def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return self._write(f"/v1/shipments/{_q(awb)}/address", body, idempotency_key)

    def set_prepaid(self, awb: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(
            f"/v1/shipments/{_q(awb)}/payment-mode", {"mode": "prepaid"}, idempotency_key
        )

    def mark_rto(self, awb: str, reason: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(f"/v1/shipments/{_q(awb)}/rto", {"reason": reason}, idempotency_key)

    def opt_out(self, awb: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(f"/v1/shipments/{_q(awb)}/opt-out", {}, idempotency_key)

    # ------------------------------------------------------ sandbox helpers
    def register_webhook(self, url: str) -> dict[str, Any]:
        return self._request("POST", "/v1/webhooks", json_body={"url": url})

    def create_sandbox_ndr(
        self,
        reason_code: str,
        *,
        language: str | None = None,
        customer_name: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"reason_code": reason_code}
        if language is not None:
            body["language"] = language
        if customer_name is not None:
            body["customer_name"] = customer_name
        # Not idempotent on the TMS side: send once so we never create duplicates.
        return self._request("POST", "/v1/sandbox/ndr", json_body=body, retries=0)

    # --------------------------------------------------------------- plumbing
    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        limiter: KeyedRateLimiter | None = None,
    ) -> "TmsClient":
        if limiter is None:
            limiter = KeyedRateLimiter(
                limit=settings.tms_rate_limit_per_minute, window_seconds=60.0
            )
        return cls(
            settings.tms_base_url,
            settings.tms_api_key.get_secret_value(),
            timeout=settings.tms_timeout_seconds,
            max_retries=settings.tms_max_retries,
            backoff_base=settings.tms_backoff_base_seconds,
            backoff_max=settings.tms_backoff_max_seconds,
            limiter=limiter,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TmsClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:  # never reveal the key
        return f"TmsClient(base_url={self._base_url!r})"
