"""Mask PII before any customer text is sent to an LLM.

Order matters: address spans are located with the local parser BEFORE digits
are masked, so the model sees `[ADDRESS]`, `[LANDMARK]`, `[PINCODE]`, `[PHONE]`,
`[EMAIL]`, `[NAME]` placeholders and never the raw personal data.
"""

from __future__ import annotations

import re

from .parsing import parse_address

_PHONE_SPACED_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)")
_PHONE_10_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{4,}(?!\d)")
_NAME_STOPWORDS = {
    "the", "and", "for", "you", "your", "please", "sir", "madam", "mr", "mrs", "ms",
    "kumar", "devi", "singh", "test", "user", "customer",
}


def _flex_phrase_re(needle: str) -> re.Pattern[str]:
    segments = [seg.strip() for seg in needle.split(",") if seg.strip()]
    parts = [r"\s+".join(re.escape(tok) for tok in seg.split()) for seg in segments]
    return re.compile(r"\s*,\s*".join(parts), re.IGNORECASE)


def _replace_span(text: str, needle: str | None, token: str) -> str:
    if not needle or len(needle.strip()) < 3:
        return text
    try:
        return _flex_phrase_re(needle.strip()).sub(token, text, count=1)
    except re.error:  # pragma: no cover - defensive
        return text


def mask_for_llm(
    text: str | None,
    *,
    customer_name: str | None = None,
    phone: str | None = None,
    default_city: str | None = None,
) -> str:
    """Return `text` with phones, names, emails and postal address details masked."""
    if not text:
        return ""
    out = text

    # 1) Address spans found by the local parser (line1, landmark, pincode).
    try:
        parsed = parse_address(text, default_city=default_city)
    except Exception:  # pragma: no cover - masking must never crash the turn
        parsed = None
    if parsed is not None:
        out = _replace_span(out, parsed.line1, "[ADDRESS]")
        out = _replace_span(out, parsed.landmark, "[LANDMARK]")
        if parsed.pincode:
            out = re.sub(rf"(?<!\d){re.escape(parsed.pincode)}(?!\d)", "[PINCODE]", out)
        if parsed.raw_pincode:
            out = re.sub(rf"(?<!\d){re.escape(parsed.raw_pincode)}(?!\d)", "[PINCODE]", out)

    # 2) Phones, emails.
    out = _PHONE_SPACED_RE.sub("[PHONE]", out)
    out = _PHONE_10_RE.sub("[PHONE]", out)
    if phone:
        digits = re.sub(r"\D", "", str(phone))[-10:]
        if len(digits) == 10:
            out = re.sub(rf"(?<!\d){re.escape(digits)}(?!\d)", "[PHONE]", out)
    out = _EMAIL_RE.sub("[EMAIL]", out)

    # 3) Customer name (full name, then individual name tokens).
    if customer_name:
        name = " ".join(str(customer_name).split())
        if len(name) >= 3:
            out = _replace_span(out, name, "[NAME]")
        for token in name.split():
            clean = token.strip(".,")
            if (
                len(clean) >= 3
                and clean.lower() not in _NAME_STOPWORDS
                and re.search(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]", clean)
            ):
                out = re.sub(
                    rf"(?<![\w]){re.escape(clean)}(?![\w])", "[NAME]", out,
                    flags=re.IGNORECASE,
                )

    # 4) Any remaining long digit run (house numbers, dates, amounts, pins).
    out = _DIGIT_RUN_RE.sub("[NUM]", out)
    return out
