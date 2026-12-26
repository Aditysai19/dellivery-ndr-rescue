"""Per-key TMS client pool.

Production conversations use TMS_API_KEY from the environment. Eval
conversations bring their own sandbox tenant key (POST /api/eval/conversations),
which is stored on the conversation row and used for every TMS call about that
conversation - never logged, never echoed, never mixed with other keys.
"""

from __future__ import annotations

import hashlib
import threading

import httpx

from .config import Settings
from .models import Conversation
from .tms.client import TmsClient
from .tms.ratelimit import KeyedRateLimiter


class ClientPool:
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._lock = threading.Lock()
        self._clients: dict[str, TmsClient] = {}
        # One limiter shared by all clients: it keys buckets by sha256(api_key),
        # so each key still gets its own 30 req/min budget.
        self._limiter = KeyedRateLimiter(
            limit=settings.tms_rate_limit_per_minute, window_seconds=60.0
        )

    def for_key(self, api_key: str | None) -> TmsClient | None:
        key = (api_key or "").strip()
        if not key:
            return None
        cache_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        with self._lock:
            client = self._clients.get(cache_key)
            if client is None:
                s = self._settings
                client = TmsClient(
                    s.tms_base_url,
                    key,
                    timeout=s.tms_timeout_seconds,
                    max_retries=s.tms_max_retries,
                    backoff_base=s.tms_backoff_base_seconds,
                    backoff_max=s.tms_backoff_max_seconds,
                    limiter=self._limiter,
                    transport=self._transport,
                )
                self._clients[cache_key] = client
            return client

    def for_conversation(self, conv: Conversation | None) -> TmsClient | None:
        key = (conv.tms_api_key or "").strip() if conv is not None else ""
        if not key:
            key = self._settings.tms_api_key.get_secret_value()
        return self.for_key(key)

    def close(self) -> None:
        with self._lock:
            for client in self._clients.values():
                try:
                    client.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            self._clients.clear()
