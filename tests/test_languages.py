"""Language normalization, script hints and switching rules."""

from __future__ import annotations

import pytest

from app.languages import (
    LANGS,
    choose_next_language,
    detect_language_hint,
    has_devanagari,
    has_tamil,
    normalize_language,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("en", "en"), ("English", "en"), ("eng", "en"),
        ("hi", "hi"), ("Hindi", "hi"), ("hin", "hi"),
        ("ta", "ta"), ("Tamil", "ta"), ("tam", "ta"),
        ("hinglish", "hinglish"), ("Hinglish", "hinglish"), ("hi-en", "hinglish"),
        ("roman-hindi", "hinglish"), ("hi_EN", "hinglish"),
        ("", None), (None, None), ("fr", None), ("klingon", None),
    ],
)
def test_normalize_language(raw, expected):
    assert normalize_language(raw) == expected


def test_supported_languages():
    assert LANGS == ("en", "hinglish", "hi", "ta")


@pytest.mark.parametrize(
    ("text", "hint"),
    [
        ("tomorrow morning", "en"),
        ("I want to change my address", "en"),
        ("please send the payment link", "en"),
        ("kal subah", "hinglish"),
        ("parso shaam", "hinglish"),
        ("mera address galat hai", "hinglish"),
        ("please address change karo", "hinglish"),
        ("haan", "hinglish"),
        ("कल सुबह", "hi"),
        ("मेरा पता गलत है", "hi"),
        ("நாளை காலை", "ta"),
        ("என் முகவரி தவறு", "ta"),
    ],
)
def test_detect_language_hint(text, hint):
    assert detect_language_hint(text) == hint


@pytest.mark.parametrize("text", ["", "ok", "yes", "hello", "thanks", "12345"])
def test_short_or_neutral_text_gives_no_hint(text):
    assert detect_language_hint(text) is None


def test_script_helpers():
    assert has_devanagari("कल सुबह")
    assert not has_devanagari("kal subah")
    assert has_tamil("நாளை காலை")
    assert not has_tamil("kal subah")


def test_hinglish_flips_from_english_and_back_when_not_pinned():
    assert choose_next_language("en", "hinglish", preferred=False) == "hinglish"
    assert choose_next_language("hinglish", "en", preferred=False) == "en"
    assert choose_next_language("en", "en", preferred=False) == "en"
    assert choose_next_language("hinglish", "hinglish", preferred=False) == "hinglish"


def test_pinned_language_does_not_flip_between_en_and_hinglish():
    assert choose_next_language("en", "hinglish", preferred=True) == "en"
    assert choose_next_language("hinglish", "en", preferred=True) == "hinglish"


def test_devanagari_and_tamil_always_win():
    assert choose_next_language("en", "hi", preferred=True) == "hi"
    assert choose_next_language("hinglish", "hi", preferred=False) == "hi"
    assert choose_next_language("en", "ta", preferred=True) == "ta"
    assert choose_next_language("hi", "ta", preferred=False) == "ta"
    assert choose_next_language("en", "hi", preferred=False) == "hi"


def test_hi_and_ta_are_not_downgraded_by_roman_text_but_explicit_english_returns():
    assert choose_next_language("hi", "hinglish", preferred=False) == "hi"
    assert choose_next_language("ta", "hinglish", preferred=False) == "ta"
    assert choose_next_language("hi", None, preferred=False) == "hi"
    assert choose_next_language("ta", "en", preferred=False) == "en"
    assert choose_next_language("hi", "en", preferred=True) == "en"


def test_no_hint_keeps_current_language():
    for current in LANGS:
        assert choose_next_language(current, None, preferred=False) == current
