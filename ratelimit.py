"""Per-key sliding-window rate limiter (TMS allows 30 requests / minute / key)."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class KeyedRateLimiter:
    """At most `limit` acquisitions per key in any rolling `window_seconds`.

    The clock and sleep are injectable so tests run instantly.
    """

    def __init__(
        self,
        limit: int = 30,
        window_seconds: float = 60.0,
        *,
        time_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._limit = int(limit)
        self._window = float(window_seconds)
        self._time = time_fn
        self._sleep = sleep_fn
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_seconds(self) -> float:
        return self._window

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._events.setdefault(key, deque())
        cutoff = now - self._window
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def acquire(self, key: str) -> float:
        """Block until a slot is free for `key`. Returns total seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._time()
                q = self._prune(key, now)
                if len(q) < self._limit:
                    q.append(now)
                    return waited
                wait = max(0.0, q[0] + self._window - now)
            # Sleep without holding the lock so other keys are not blocked.
            self._sleep(wait)
            waited += wait

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                self._events.pop(key, None)
