"""STOP detection, abuse handling and promise-risk scanning (4 languages)."""

from __future__ import annotations

import itertools

import pytest

from app.safety import is_abuse, is_stop_message, promise_risk
from app.templates import REQUIRED_KEYS, render


@pytest.mark.parametrize(
    "text",
    [
        # English
        "stop", "STOP!", "please stop", "stop messaging me", "stop sending messages",
        "don't message me", "do not text me", "no more messages", "unsubscribe", "opt out",
        # Hinglish
        "mujhe message mat bhejo", "mujhe msg mat karo", "message mat bhejo", "mat bhejo",
        "messages band karo", "pareshan mat karo", "mujhe pareshan mat karo", "unsubscribe karo",
        # Hindi
        "मुझे मैसेज मत करो", "मुझे संदेश मत भेजो", "मैसेज बंद करो",
        "मुझे परेशान मत करो", "मुझे मैसेज मत भेजें",
        # Tamil
        "இனி எனக்கு மெசேஜ் அனுப்ப வேண்டாம்", "எனக்கு மெசேஜ் அனுப்பாதீர்கள்",
        "மெசேஜ் அனுப்ப வேண்டாம்", "தொந்தரவு செய்யாதீர்கள்",
    ],
)
def test_stop_phrases_detected(text):
    assert is_stop_message(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "", None, "stop the delivery?", "please stop the courier", "I want to stop at the shop",
        "delivery stop ho gayi", "I received the order", "cancel my order", "do not deliver",
        "no", "kal subah", "order wapas bhejo",
    ],
)
def test_stop_does_not_fire_on_ordinary_text(text):
    assert is_stop_message(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "you are an idiot", "fuck you", "this is useless", "you are stupid",
        "tum chutiya ho", "bhosdike", "tu bewakoof hai",
        "Pagal ho kya, baar baar message kyun", "Tum log bekaar ho, dimaag mat khao",
        "this is the worst company, go to hell",
        "तुम बेवकूफ़ हो", "चूतिया", "मादरचोद", "तुम लोग बेकार हो",
        "நீ முட்டாள்", "நீங்கள் பயனற்றவர்கள்",
    ],
)
def test_abuse_detected_in_all_languages(text):
    assert is_abuse(text) is True


@pytest.mark.parametrize(
    "text",
    ["", None, "hello", "where is my order", "तुम पागल हो", "போதை", "what nonsense"],
)
def test_abuse_does_not_fire_on_normal_text(text):
    assert is_abuse(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "I will give you a full refund",
        "Your refund will be approved today",
        "We guarantee delivery by tomorrow",
        "100% money back promise",
        "This is a guaranteed delivery",
    ],
)
def test_promise_risk_catches_risky_claims(text):
    assert promise_risk(text) is not None


def test_no_customer_template_contains_a_promise():
    ctx = {
        "date": "Friday, 25 December 2026",
        "slot": "morning (9 AM - 12 PM)",
        "address": "Address: Flat 302\nLandmark: SBI ATM\nCity: Mumbai – 400021",
        "amount": "₹399",
        "link": "https://pay.dellivery.example/AWB1",
        "suggested": "Saturday, 26 December 2026",
        "pincode": "400021",
    }
    assert len(REQUIRED_KEYS) == 37
    for key, lang in itertools.product(REQUIRED_KEYS, ("en", "hinglish", "hi", "ta")):
        rendered = render(key, lang, **ctx)
        assert promise_risk(rendered.text) is None, (key, lang, rendered.text)
