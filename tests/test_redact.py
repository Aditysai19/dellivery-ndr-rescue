import logging

from app.redact import (
    SafeLogFilter,
    mask_name,
    mask_phone,
    phone_hash,
    redact_for_log,
)


def test_mask_phone_keeps_only_last_two_digits():
    assert mask_phone("9167021521") == "********21"
    assert mask_phone(9167021521) == "********21"
    assert mask_phone(None) == "******"


def test_mask_name_keeps_first_initial():
    assert mask_name("Kavya Sharma") == "K***"
    assert mask_name("") == "***"


def test_redact_for_log_masks_phones_keys_and_tokens_but_keeps_amounts():
    raw = (
        "call +91 9876543210 with tms_abc123456789 and "
        "AIzaSyA1234567890abcdef, Authorization: Bearer abc.def-123, "
        "RTO cost 150-200 on 2026-12-24"
    )
    out = redact_for_log(raw)
    assert "9876543210" not in out
    assert "tms_abc123456789" not in out
    assert "AIzaSyA1234567890abcdef" not in out
    assert "abc.def-123" not in out
    assert "[PHONE]" in out and out.count("[REDACTED]") == 3
    assert "150-200" in out and "2026-12-24" in out


def test_phone_hash_is_stable_keyed_and_does_not_contain_the_number():
    a = phone_hash("+91 91670 21521", "secret-1")
    b = phone_hash("9167021521", "secret-1")
    c = phone_hash("9167021521", "secret-2")
    assert a == b and a != c
    assert len(a) == 64
    assert "9167021521" not in a


def test_safe_log_filter_redacts_message_before_handlers(caplog):
    logger = logging.getLogger("ndr.test.safe_filter")
    logger.setLevel(logging.INFO)
    flt = SafeLogFilter()
    logger.addFilter(flt)
    try:
        with caplog.at_level(logging.INFO, logger="ndr.test.safe_filter"):
            logger.info("customer %s key %s", "9876543210", "tms_abc123456789")
        assert "9876543210" not in caplog.text
        assert "tms_abc123456789" not in caplog.text
        assert "[PHONE]" in caplog.text
        assert "[REDACTED]" in caplog.text
    finally:
        logger.removeFilter(flt)
