"""Code-owned reply templates: every key exists in all 4 languages and formats."""

from __future__ import annotations

from datetime import date

import pytest

from app.safety import promise_risk
from app.templates import (
    LANGS,
    REQUIRED_KEYS,
    TEMPLATES,
    Rendered,
    format_address,
    format_date,
    format_slot,
    opening_key,
    render,
)

CTX = {
    "date": "Friday, 25 December 2026",
    "slot": "morning (9 AM - 12 PM)",
    "address": "Address: Flat 302\nLandmark: SBI ATM\nCity: Mumbai – 400021",
    "amount": "₹399",
    "link": "https://pay.dellivery.example/AWB1",
    "suggested": "Saturday, 26 December 2026",
    "pincode": "400021",
}

EXPECTED_KEYS = {
    "opening_generic", "opening_reattempt", "opening_address",
    "opening_not_reachable", "opening_refused", "opening_cod",
    "ask_date", "ask_slot", "ask_date_slot", "ambiguous_date", "invalid_date",
    "confirm_reattempt", "confirm_address", "confirm_prepaid", "confirm_rto",
    "cod_only_prepaid", "ask_address", "need_landmark", "need_pincode",
    "invalid_pincode", "unserviceable_pincode", "confirmed_reattempt",
    "confirmed_address", "confirmed_prepaid", "confirmed_rto", "confirmed_optout",
    "job_processing", "retry_ask", "refund_decline", "redirect", "close_politely",
    "hostile_close", "handover", "job_failed_handover", "reminder", "cancelled",
    "need_confirm",
}

OPENING_BY_REASON = {
    "FUTURE_DELIVERY_REQUESTED": "opening_reattempt",
    "ADDRESS_ISSUE": "opening_address",
    "COD_NOT_READY": "opening_cod",
    "CUSTOMER_NOT_REACHABLE": "opening_not_reachable",
    "CUSTOMER_REFUSED": "opening_refused",
}


def test_template_key_set_is_stable():
    assert set(REQUIRED_KEYS) == EXPECTED_KEYS
    assert set(TEMPLATES) == EXPECTED_KEYS


@pytest.mark.parametrize("key", sorted(EXPECTED_KEYS))
def test_every_key_has_four_non_empty_languages(key):
    assert set(TEMPLATES[key]) == set(LANGS)
    for lang in LANGS:
        text = TEMPLATES[key][lang]
        assert isinstance(text, str) and text.strip()
        rendered = render(key, lang, **CTX)
        assert isinstance(rendered, Rendered)
        assert rendered.template_id == key
        assert rendered.language == lang
        assert "{" not in rendered.text and "}" not in rendered.text


def test_unknown_template_or_missing_context_raises():
    with pytest.raises(KeyError):
        render("no_such_template", "en")
    with pytest.raises(ValueError):
        render("confirm_reattempt", "en", date="Friday")


@pytest.mark.parametrize("key", ["close_politely", "hostile_close"])
def test_closing_templates_offer_a_human_contact_in_every_language(key):
    markers = ("customer care", "कस्टमर केयर", "வாடிக்கையாளர் சேவை")
    for lang in LANGS:
        text = TEMPLATES[key][lang].lower()
        assert any(marker in text for marker in markers), (key, lang)


def test_unknown_language_falls_back_to_english():
    rendered = render("retry_ask", "fr")
    assert rendered.language == "en"
    assert rendered.template_id == "retry_ask"


def test_render_substitutes_context_values():
    rendered = render(
        "confirmed_reattempt", "en",
        date="Friday, 25 December 2026", slot="morning (9 AM - 12 PM)",
    )
    assert rendered.text == (
        "Done! Re-attempt booked for Friday, 25 December 2026, morning (9 AM - 12 PM)."
    )
    assert render("invalid_pincode", "en").text.startswith("A pincode must be 6 digits")


def test_language_variants_are_actually_different():
    for key in ("opening_generic", "retry_ask", "confirmed_reattempt", "handover", "reminder"):
        texts = {TEMPLATES[key][lang] for lang in LANGS}
        assert len(texts) == 4, key


def test_date_and_slot_formatters():
    d = date(2026, 12, 25)
    assert format_date(d, "en") == "Friday, 25 Dec 2026"
    assert "25 December 2026" in format_date(d, "hinglish")
    assert "शुक्रवार" in format_date(d, "hi") and "2026" in format_date(d, "hi")
    assert "வெள்ளிக்கிழமை" in format_date(d, "ta") and "2026" in format_date(d, "ta")
    assert "morning" in format_slot("morning", "en")
    assert "subah" in format_slot("morning", "hinglish")
    assert "सुबह" in format_slot("morning", "hi")
    assert "காலை" in format_slot("morning", "ta")


def test_address_formatter_labels_in_each_language():
    parts = {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "city": "Mumbai",
        "pincode": "400021",
    }
    for lang in LANGS:
        text = format_address(parts, lang)
        assert "Flat 302, Shanti Apartments, Sector 21" in text
        assert "SBI ATM" in text
        assert "Mumbai" in text and "400021" in text
        assert text.count("\n") == 2
    assert "Address:" in format_address(parts, "en")
    assert "पता:" in format_address(parts, "hi")
    assert "முகவரி:" in format_address(parts, "ta")


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("FUTURE_DELIVERY_REQUESTED", "opening_reattempt"),
        ("ADDRESS_ISSUE", "opening_address"),
        ("COD_NOT_READY", "opening_cod"),
        ("CUSTOMER_NOT_REACHABLE", "opening_not_reachable"),
        ("CUSTOMER_REFUSED", "opening_refused"),
        ("customer_not_reachable", "opening_not_reachable"),
        ("SOMETHING_ELSE", "opening_generic"),
        ("", "opening_generic"),
        (None, "opening_generic"),
    ],
)
def test_opening_key_by_reason(reason, expected):
    assert opening_key(reason) == expected


# ------------------------------------------------------- openings by reason code
@pytest.mark.parametrize("reason", sorted(OPENING_BY_REASON))
def test_each_reason_code_opening_renders_in_all_four_languages(reason):
    key = opening_key(reason)
    assert key == OPENING_BY_REASON[reason]
    for lang in LANGS:
        rendered = render(key, lang)
        assert rendered.template_id == key and rendered.language == lang
        assert rendered.text.strip() and rendered.text == TEMPLATES[key][lang]
        assert "{" not in rendered.text and "}" not in rendered.text
        assert promise_risk(rendered.text) is None, (reason, lang, rendered.text)


NOT_REACHABLE_CASES = [
    # lang, apology word, date word, time word
    ("en", "sorry", "date", "time slot"),
    ("hinglish", "maaf", "date", "time slot"),
    ("hi", "माफ़", "तारीख", "समय"),
    ("ta", "மன்னிக்கவும்", "தேதி", "நேர"),
]
NO_PREPAID_WORDS = (
    "prepaid", "payment", "pay online", "cash on delivery", "online payment",
    "ऑनलाइन", "भुगतान", "प्रीपेड", "कैश",
    "ஆன்லைன்", "பேமெண்ட்", "கேஷ்",
)


@pytest.mark.parametrize(("lang", "apology", "date_word", "time_word"), NOT_REACHABLE_CASES)
def test_not_reachable_opening_apologises_and_asks_new_date_and_slot_never_prepaid(
    lang, apology, date_word, time_word
):
    opening = render(opening_key("CUSTOMER_NOT_REACHABLE"), lang)
    assert opening.template_id == "opening_not_reachable"
    low = opening.text.lower()
    assert apology in low
    assert date_word in low and time_word in low
    for word in NO_PREPAID_WORDS:
        assert word not in low, (lang, word, opening.text)
    for other in ("opening_cod", "opening_generic", "opening_address", "opening_reattempt"):
        assert opening.text != TEMPLATES[other][lang], (lang, other)


REFUSED_CASES = [
    # lang, apology word, "why" word, keep-delivery phrase, RTO/cancel phrase
    ("en", "sorry", "why", "another delivery attempt", "returned to the seller (RTO)"),
    ("hinglish", "maaf", "kyun", "dobara delivery", "wapas (RTO)"),
    ("hi", "माफ़", "क्यों", "दोबारा डिलीवरी", "वापस (RTO)"),
    ("ta", "மன்னிக்கவும்", "ஏன்", "மீண்டும் டெலிவரி", "திருப்பி அனுப்பலாம் (RTO)"),
]
NO_REFUND_WORDS = (
    "refund", "discount", "cashback", "money back", "coupon",
    "रिफंड", "छूट", "कैशबैक",
    "ரீஃபண்ட்", "தள்ளுபடி",
)


@pytest.mark.parametrize(("lang", "apology", "why_word", "keep_word", "rto_word"), REFUSED_CASES)
def test_refused_opening_politely_asks_why_and_offers_keep_or_cancel_without_promises(
    lang, apology, why_word, keep_word, rto_word
):
    opening = render(opening_key("CUSTOMER_REFUSED"), lang)
    assert opening.template_id == "opening_refused"
    low = opening.text.lower()
    assert apology in low
    assert why_word in low
    assert keep_word.lower() in low
    assert rto_word.lower() in low
    for word in NO_REFUND_WORDS:
        assert word not in low, (lang, word, opening.text)
    for other in ("opening_cod", "opening_generic", "opening_not_reachable"):
        assert opening.text != TEMPLATES[other][lang], (lang, other)


@pytest.mark.parametrize(
    ("lang", "link_word"),
    [
        ("en", "payment link"),
        ("hinglish", "payment link"),
        ("hi", "पेमेंट लिंक"),
        ("ta", "பேமெண்ட் லிங்க்"),
    ],
)
def test_cod_not_ready_opening_keeps_prepaid_offer(lang, link_word):
    opening = render(opening_key("COD_NOT_READY"), lang)
    assert opening.template_id == "opening_cod"
    low = opening.text.lower()
    assert "prepaid" in low and link_word.lower() in low


@pytest.mark.parametrize(
    ("lang", "address_words", "reattempt_words"),
    [
        ("en", ("address", "landmark", "6-digit pincode"), ("date and time", "another delivery attempt")),
        ("hinglish", ("address", "landmark", "pincode"), ("date aur time", "dobara delivery")),
        ("hi", ("पता", "landmark", "पिनकोड"), ("तारीख और समय", "दोबारा डिलीवरी")),
        ("ta", ("முகவரி", "அடையாளம்", "பின்கோட"), ("தேதி மற்றும் நேர", "மறுபடியும் டெலிவரி")),
    ],
)
def test_address_issue_and_future_delivery_openings_unchanged(lang, address_words, reattempt_words):
    address = render(opening_key("ADDRESS_ISSUE"), lang)
    assert address.template_id == "opening_address"
    assert all(word in address.text for word in address_words), (lang, address.text)
    reattempt = render(opening_key("FUTURE_DELIVERY_REQUESTED"), lang)
    assert reattempt.template_id == "opening_reattempt"
    assert all(word in reattempt.text.lower() for word in reattempt_words), (lang, reattempt.text)
