"""TMS client tests against the in-memory fake (shapes mirror live sandbox)."""

from __future__ import annotations

import logging

import pytest

from app.tms import (
    KeyedRateLimiter,
    TmsClient,
    TmsNotFoundError,
    TmsProtocolError,
    TmsRateLimited,
    TmsServerError,
    TmsTransportError,
    TmsValidationError,
)
from tests.fake_tms import FakeTMS
from tests.helpers import TEST_API_KEY, FakeClock, make_client


def _fake_with_shipment(awb: str = "DLV2607100001") -> FakeTMS:
    fake = FakeTMS()
    fake.add_shipment(awb)
    return fake


# ------------------------------------------------------------------ auth/header
def test_requests_carry_bearer_token_and_repr_hides_it():
    fake = _fake_with_shipment()
    client = make_client(fake)
    client.get_shipment("DLV2607100001")
    auth = fake.requests[-1]["headers"]["authorization"]
    assert auth == f"Bearer {TEST_API_KEY}"
    assert TEST_API_KEY not in repr(client)
    assert "tms.test" in repr(client)


# ---------------------------------------------------------------- read retries
def test_get_retries_5xx_with_exponential_backoff_then_succeeds():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=2)
    client = make_client(fake, clock, max_retries=3)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 3
    assert clock.sleeps == [0.5, 1.0]
    assert all(r["method"] == "GET" for r in fake.requests)


def test_get_500_persistent_raises_server_error_with_code():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=10)
    client = make_client(fake, clock, max_retries=2)

    with pytest.raises(TmsServerError) as info:
        client.get_shipment("DLV2607100001")

    err = info.value
    assert err.status_code == 500
    assert err.code == "INTERNAL"
    assert err.retryable and err.ambiguous
    assert len(fake.requests) == 3  # 1 + 2 retries
    assert clock.sleeps == [0.5, 1.0]


def test_get_timeout_is_retried_and_raises_transport_error_when_exhausted():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", raise_="timeout", times=10)
    client = make_client(fake, clock, max_retries=1)

    with pytest.raises(TmsTransportError) as info:
        client.get_shipment("DLV2607100001")

    assert info.value.code == "TRANSPORT"
    assert info.value.ambiguous and info.value.retryable
    assert len(fake.requests) == 2


def test_get_with_unexpected_200_body_is_protocol_error_and_retried():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=200, times=1, body=["not", "a", "dict"])
    client = make_client(fake, clock, max_retries=1)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 2
    assert clock.sleeps == [0.5]


def test_broken_200_on_write_is_ambiguous_protocol_error():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=200, times=1, body="<html>oops</html>")
    client = make_client(fake, clock)

    with pytest.raises(TmsProtocolError) as info:
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-broken"
        )

    assert info.value.ambiguous and info.value.retryable
    assert len(fake.write_requests("reattempt")) == 1
    assert clock.sleeps == []


# --------------------------------------------------------------------- 429
def test_429_honours_retry_after_seconds_then_succeeds():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=429, times=2, headers={"Retry-After": "2"})
    client = make_client(fake, clock)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 3
    assert clock.sleeps == [2.0, 2.0]


def test_429_without_retry_after_falls_back_to_backoff_and_does_not_count_as_retry():
    fake = _fake_with_shipment()
    clock = FakeClock()
    # 429 six times: 5 rate-limit waits are allowed even though max_retries=0.
    fake.fault("GET", "/v1/shipments/", status=429, times=5)
    client = make_client(fake, clock, max_retries=0)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 6
    assert len(clock.sleeps) == 5 and all(s > 0 for s in clock.sleeps)


def test_429_persistent_raises_rate_limited_after_max_waits():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=429, times=20, headers={"Retry-After": "1"})
    client = make_client(fake, clock, max_rate_limit_waits=2)

    with pytest.raises(TmsRateLimited) as info:
        client.get_shipment("DLV2607100001")

    assert info.value.status_code == 429
    assert not info.value.ambiguous  # request was rejected, never processed
    assert len(fake.requests) == 3
    assert clock.sleeps == [1.0, 1.0]


def test_429_retry_after_http_date_is_understood():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault(
        "GET", "/v1/shipments/", status=429, times=1,
        headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},  # in the past -> 0 wait
    )
    client = make_client(fake, clock)
    assert client.get_shipment("DLV2607100001")["awb"] == "DLV2607100001"
    assert clock.sleeps == [] or clock.sleeps == [0.0]


def test_429_on_write_waits_then_reuses_the_same_idempotency_key():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=429, times=1, headers={"Retry-After": "3"})
    client = make_client(fake, clock)

    res = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="ndr-key-1"
    )

    assert res["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}
    assert clock.sleeps == [3.0]
    writes = fake.write_requests("reattempt")
    assert len(writes) == 2
    assert writes[0]["headers"]["idempotency-key"] == "ndr-key-1"
    assert writes[1]["headers"]["idempotency-key"] == "ndr-key-1"


# ----------------------------------------------------------- validation errors
@pytest.mark.parametrize(
    "kwargs,expected_code",
    [
        ({"date": "2026-12-27", "slot": "morning"}, "SUNDAY"),
        ({"date": "2026-12-22", "slot": "morning"}, "BAD_DATE"),
        ({"date": "2027-01-05", "slot": "morning"}, "BAD_DATE"),
        ({"date": "2026-12-25", "slot": "night"}, "BAD_SLOT"),
        ({"date": "not-a-date", "slot": "morning"}, "BAD_DATE"),
    ],
)
def test_reattempt_validation_errors_map_to_validation_error(kwargs, expected_code):
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(TmsValidationError) as info:
        client.create_reattempt("DLV2607100001", idempotency_key="k1", **kwargs)
    assert info.value.status_code == 422
    assert info.value.code == expected_code
    assert not info.value.retryable and not info.value.ambiguous
    assert len(fake.write_requests("reattempt")) == 1  # never retried


def test_address_pincode_errors():
    fake = _fake_with_shipment()
    client = make_client(fake)

    with pytest.raises(TmsValidationError) as bad:
        client.update_address(
            "DLV2607100001", line1="Flat 302", landmark="ATM", city="Mumbai",
            pincode="41102", idempotency_key="a1",
        )
    assert bad.value.code == "BAD_PINCODE"

    with pytest.raises(TmsValidationError) as unserviceable:
        client.update_address(
            "DLV2607100001", line1="Flat 302", landmark="ATM", city="Mumbai",
            pincode="999999", idempotency_key="a2",
        )
    assert unserviceable.value.code == "NOT_SERVICEABLE"


def test_unknown_awb_is_not_found_and_unknown_route_is_not_found():
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(TmsNotFoundError):
        client.get_shipment("DLV0000000000")
    with pytest.raises(TmsNotFoundError):
        client.create_reattempt(
            "DLV0000000000", "2026-12-25", "morning", idempotency_key="k"
        )


def test_pincode_lookup_shapes():
    fake = _fake_with_shipment()
    client = make_client(fake)
    assert client.get_pincode("400013") == {
        "pincode": "400013", "valid": True, "serviceable": True,
    }
    assert client.get_pincode("411021")["serviceable"] is True
    assert client.get_pincode("56009")["valid"] is False


def test_writes_require_an_idempotency_key():
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(ValueError):
        client.create_reattempt("DLV2607100001", "2026-12-25", "morning", idempotency_key="  ")
    assert fake.write_requests() == []


# ------------------------------------------------------------ write behaviour
def test_write_is_sent_once_without_retry_on_5xx():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    client = make_client(fake, clock, max_retries=5)

    with pytest.raises(TmsServerError) as info:
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-1"
        )

    assert info.value.ambiguous and info.value.retryable
    assert len(fake.write_requests("reattempt")) == 1
    assert clock.sleeps == []  # writes are reconciled by the job layer, not blind-retried
    assert fake.shipments["DLV2607100001"]["next_attempt"] is None


def test_write_timeout_is_ambiguous_and_not_retried_by_client():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", raise_="timeout", times=1, apply_first=True)
    client = make_client(fake, clock, max_retries=5)

    with pytest.raises(TmsTransportError):
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-1"
        )

    # The write DID land on the TMS even though the client saw a timeout.
    assert fake.shipments["DLV2607100001"]["next_attempt"] == {
        "date": "2026-12-25", "slot": "morning",
    }
    assert len(fake.write_requests("reattempt")) == 1


def test_same_idempotency_key_replays_without_second_timeline_entry():
    fake = _fake_with_shipment()
    client = make_client(fake)

    first = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="same-key"
    )
    timeline_len = len(fake.shipments["DLV2607100001"]["timeline"])
    second = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="same-key"
    )

    assert first == second
    assert len(fake.shipments["DLV2607100001"]["timeline"]) == timeline_len
    assert len(fake.write_requests("reattempt")) == 2  # both sent; TMS deduped


def test_authorization_header_is_not_in_any_error_message_or_log(caplog):
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=10)
    client = make_client(fake, clock, max_retries=0)
    with caplog.at_level(logging.WARNING, logger="ndr.tms"):
        with pytest.raises(TmsServerError) as info:
            client.get_shipment("DLV2607100001")
    assert TEST_API_KEY not in str(info.value)
    assert TEST_API_KEY not in caplog.text


# ------------------------------------------------------------------ pagination
def test_iter_ndr_follows_next_page_until_null():
    fake = FakeTMS()
    for i in range(120):
        fake.add_ndr(f"DLV2607{i:06d}")
    client = make_client(fake)

    pages = list(client.iter_ndr_pages(status="open", per_page=50))

    assert [len(p["data"]) for p in pages] == [50, 50, 20]
    assert [p["page"] for p in pages] == [1, 2, 3]
    assert pages[0]["total"] == 120
    assert pages[-1]["next_page"] is None
    assert len(list(client.iter_ndr(status="open", per_page=50))) == 120
    queries = [r["query"] for r in fake.requests]
    assert queries[0] == {"status": "open", "page": "1", "per_page": "50"}
    assert queries[2] == {"status": "open", "page": "3", "per_page": "50"}


def test_iter_ndr_detects_pagination_loop(monkeypatch):
    fake = FakeTMS()
    client = make_client(fake)
    payload = {"data": [], "page": 1, "per_page": 50, "total": 2000, "next_page": 1}
    monkeypatch.setattr(client, "list_ndr", lambda **kwargs: payload)
    with pytest.raises(TmsProtocolError):
        list(client.iter_ndr_pages())


def test_list_ndr_by_awb_returns_status_and_unknown_awb_is_empty():
    fake = _fake_with_shipment("DLV2607100001")
    client = make_client(fake)
    found = client.list_ndr(awb="DLV2607100001")
    assert found["total"] == 1 and found["data"][0]["status"] == "open"
    missing = client.list_ndr(awb="DLV0000000000")
    assert missing["data"] == [] and missing["total"] == 0
