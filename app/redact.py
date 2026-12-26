"""PII masking and log redaction helpers.

Customer phone numbers and addresses must not appear in logs or LLM prompts.
These helpers are used by the TMS client logging, the job timeline and tests.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re

# Indian mobile numbers: 10 digits starting 6-9, optional +91 / 0 prefix.
_PHONE_RE = re.compile(r"(?<![\d])(?:\+?91[\s-]?|0)?([6-9]\d{9})(?![\d])")
_TMS_KEY_RE = re.compile(r"\btms_[A-Za-z0-9_\-]{8,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _digits(value: str | int | None) -> str:
    return re.sub(r"\D", "", str(value or ""))


def mask_phone(phone: str | int | None) -> str:
    """Keep only the last two digits: 9167021521 -> ********21."""
    digits = _digits(phone)
    if not digits:
        return "*" * 6
    if len(digits) <= 2:
        return "*" * 6
    return "*" * (len(digits) - 2) + digits[-2:]


def mask_name(name: str | None) -> str:
    """Kavya Sharma -> K*** (first initial only)."""
    text = (name or "").strip()
    if not text:
        return "***"
    return text[0].upper() + "***"


def normalize_phone(phone: str | int | None) -> str:
    """Return the last 10 digits of an Indian mobile number ('' if none)."""
    digits = _digits(phone)
    return digits[-10:] if len(digits) >= 10 else digits


def phone_hash(phone: str | int | None, secret: str) -> str:
    """Keyed hash of a phone number for opt-out suppression without storing the number."""
    normalized = normalize_phone(phone)
    return hmac.new(secret.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def redact_phones(text: str) -> str:
    return _PHONE_RE.sub("[PHONE]", text)


def redact_secrets(text: str) -> str:
    text = _TMS_KEY_RE.sub("[REDACTED]", text)
    text = _GOOGLE_KEY_RE.sub("[REDACTED]", text)
    return _BEARER_RE.sub(r"\1[REDACTED]", text)


def redact_for_log(text: object) -> str:
    """Make arbitrary text safe for logs/timeline details."""
    return redact_secrets(redact_phones(str(text)))


class SafeLogFilter(logging.Filter):
    """Logging filter that redacts phone numbers, API keys and bearer tokens."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            message = str(record.msg)
        record.msg = redact_for_log(message)
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_for_log(record.exc_text)
        return True


def install_safe_log_filter(logger: logging.Logger | None = None) -> None:
    """Attach SafeLogFilter once to the ndr loggers (idempotent)."""
    target = logger or logging.getLogger("ndr")
    if any(isinstance(f, SafeLogFilter) for f in target.filters):
        return
    target.addFilter(SafeLogFilter())
