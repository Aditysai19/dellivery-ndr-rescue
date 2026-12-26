from app.tms.ratelimit import KeyedRateLimiter
from tests.helpers import FakeClock


def _limiter(clock: FakeClock, limit: int = 30) -> KeyedRateLimiter:
    return KeyedRateLimiter(
        limit=limit, window_seconds=60.0,
        time_fn=clock.monotonic, sleep_fn=clock.sleep,
    )


def test_thirty_requests_pass_without_waiting_and_the_31st_waits_60s():
    clock = FakeClock()
    rl = _limiter(clock, 30)
    for _ in range(30):
        rl.acquire("key-a")
    assert clock.sleeps == []
    waited = rl.acquire("key-a")
    assert clock.sleeps == [60.0]
    assert waited == 60.0
    # The window has rolled: 30 more requests are allowed immediately.
    for _ in range(29):
        rl.acquire("key-a")
    assert clock.sleeps == [60.0]


def test_rate_limit_is_per_key():
    clock = FakeClock()
    rl = _limiter(clock, 2)
    rl.acquire("key-a")
    rl.acquire("key-a")
    rl.acquire("key-b")  # other key unaffected
    assert clock.sleeps == []
    rl.acquire("key-a")  # now key-a must wait
    assert clock.sleeps == [60.0]


def test_sliding_window_does_not_reset_on_a_fixed_boundary():
    clock = FakeClock()
    rl = _limiter(clock, 2)
    rl.acquire("k")          # t=0
    clock.now = 30.0
    rl.acquire("k")          # t=30
    clock.now = 59.0
    rl.acquire("k")          # must wait until t=60 (oldest + 60s)
    assert clock.sleeps == [1.0]
    assert clock.now == 60.0
