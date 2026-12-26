"""Local regex/parser intent scanning in English, Hinglish, Hindi and Tamil."""

from __future__ import annotations

from datetime import date

import pytest

from app.intents import (
    detect_yes_no,
    is_greeting_only,
    is_thanks_only,
    scan_intents,
)

TODAY = date(2026, 12, 24)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("yes", "yes"), ("ok", "yes"), ("haan", "yes"), ("haan ji", "yes"),
        ("ji haan", "yes"), ("bilkul", "yes"), ("please go ahead", "yes"),
        ("book it", "yes"), ("kardo", "yes"),
        ("no", "no"), ("nahi", "no"), ("nahin", "no"), ("ji nahi", "no"),
        ("mat karo", "no"), ("cancel", "no"), ("rehne do", "no"),
        ("हाँ", "yes"), ("हाँ जी", "yes"), ("नहीं", "no"), ("जी नहीं", "no"),
        ("ஆமாம்", "yes"), ("இல்லை", "no"), ("வேண்டாம்", "no"), ("சரி", "yes"),
    ],
)
def test_yes_no_detection(text, expected):
    assert detect_yes_no(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", None, "where is my order", "that works for me", "maybe later", "change to parso"],
)
def test_yes_no_returns_none_when_unclear(text):
    assert detect_yes_no(text) is None


def test_greeting_and_thanks_only():
    assert is_greeting_only("hello")
    assert is_greeting_only("Good morning!")
    assert is_greeting_only("hello there")
    assert is_greeting_only("नमस्ते जी")
    assert is_greeting_only("வணக்கம்")
    assert not is_greeting_only("hello, kal subah")
    assert not is_greeting_only("where is my order")

    assert is_thanks_only("thanks!")
    assert is_thanks_only("thank you so much")
    assert is_thanks_only("dhanyavad")
    assert is_thanks_only("धन्यवाद")
    assert is_thanks_only("நன்றி")
    assert not is_thanks_only("thanks, change my address")


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("order wapas bhejo", "rto"),
        ("send the order back", "rto"),
        ("cancel my order", "rto"),
        ("order cancel karna hai", "rto"),
        ("मुझे ऑर्डर वापस नहीं चाहिए", "rto"),
        ("ஆர்டரை திருப்பி அனுப்புங்கள்", "rto"),
        ("prepaid kar do", "prepaid"),
        ("link bhejo", "prepaid"),
        ("I want a payment link", "prepaid"),
        ("ऑनलाइन पेमेंट करना है", "prepaid"),
        ("ஆன்லைன் பேமெண்ட் செய்ய வேண்டும்", "prepaid"),
        ("change my address", "address"),
        ("मेरा पता बदलना है", "address"),
        ("முகவரி மாற்ற வேண்டும்", "address"),
        ("delivered already", "close"),
        ("no need", "close"),
        ("मुझे कुछ नहीं चाहिए", "close"),
        ("வேண்டாம்", "close"),
        ("human se baat karni hai", "human"),
        ("I want to talk to a human", "human"),
        ("कस्टमर केयर से बात कराओ", "human"),
        ("வாடிக்கையாளர் சேவை", "human"),
        ("kal subah", "reattempt"),
        ("कल सुबह", "reattempt"),
        ("நாளை காலை", "reattempt"),
        ("hello", "greeting"),
        ("good morning", "greeting"),
        ("thanks a lot", "greeting"),
        ("where is my order", None),
    ],
)
def test_action_intents(text, intent):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.action_intent == intent


@pytest.mark.parametrize(
    "text",
    [
        "refund chahiye", "discount do", "cashback chahiye", "coupon code galat hai",
        "रिफंड चाहिए", "ரீஃபண்ட் வேண்டும்",
    ],
)
def test_refund_or_discount_requests_are_flagged(text):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.refund is True
    assert scan.action_intent is None


@pytest.mark.parametrize(
    "text",
    [
        "wrong item delivered", "doosra order kahan hai", "doosre order ka kya hua",
        "दूसरा ऑर्डर कहाँ है", "வேறு ஆர்டர் எங்கே",
    ],
)
def test_other_order_or_wrong_item_is_redirected(text):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.redirect is True
    assert not scan.rto


@pytest.mark.parametrize(
    "text",
    [
        "Aaj match kaun jeeta?", "What is the cricket score today?", "आज मैच कौन जीता?",
        "இன்று மேட்ச் யார் ஜெயித்தார்?", "Can you recommend a good phone?",
        "Ek accha phone batao",
    ],
)
def test_off_topic_chatter_is_flagged_as_redirect_before_reattempt(text):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.redirect is True
    assert scan.action_intent == "redirect"


@pytest.mark.parametrize(
    "text",
    [
        "I never ordered this. Cancel it.",
        "Maine order hi nahi kiya. Cancel karo",
        "Nahi chahiye ab, wapas le jao",
        "अब नहीं चाहिए, वापस ले जाइए।",
        "मैंने यह ऑर्डर नहीं किया। रद्द कीजिए।",
        "இனி வேண்டாம், திருப்பி அனுப்புங்கள்.",
        "நான் இதை ஆர்டர் செய்யவில்லை. ரத்து செய்யுங்கள்.",
    ],
)
def test_rto_phrasings_in_all_languages_win_over_close(text):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.rto is True
    assert scan.action_intent == "rto"


@pytest.mark.parametrize(
    "text",
    [
        "Cash nahi tha. Online pay kar sakta hoon kya?",
        "Send me a UPI link, I will pay now",
        "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?",
    ],
)
def test_prepaid_phrasings_including_tamil_inflections(text):
    scan = scan_intents(text, TODAY, default_city="Mumbai")
    assert scan.prepaid is True
    assert scan.action_intent == "prepaid"


def test_additive_precedence_rto_wins_over_close_and_prepaid():
    scan = scan_intents(
        "cancel my order, refund chahiye, prepaid link bhejo", TODAY, default_city="Mumbai"
    )
    assert scan.rto and scan.prepaid and scan.refund
    assert scan.action_intent == "rto"


def test_address_fields_feed_action_intent():
    scan = scan_intents(
        "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021",
        TODAY, default_city="Mumbai",
    )
    assert scan.has_address_fields is True
    assert scan.action_intent == "address"
    assert scan.address.pincode == "400021"


def test_choice_flags_and_ambiguous_slot():
    scan = scan_intents("kal subah", TODAY)
    assert scan.has_choice and scan.has_slot and scan.has_date_signal
    amb = scan_intents("morning or evening", TODAY)
    assert amb.choice.slot is None
    assert amb.choice.ambiguous_slot is True
