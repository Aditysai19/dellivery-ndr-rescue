"""Local date/slot and address parsing in English, Hinglish, Hindi and Tamil."""

from __future__ import annotations

from datetime import date

import pytest

from app.parsing import parse_address, parse_choice

TODAY = date(2026, 12, 24)  # Thursday


@pytest.mark.parametrize(
    ("text", "offset", "slot"),
    [
        ("tomorrow morning", 1, "morning"),
        ("day after tomorrow evening", 2, "evening"),
        ("today afternoon", 0, "afternoon"),
        ("asap", 0, None),
        ("kal subah", 1, "morning"),
        ("parso shaam", 2, "evening"),
        ("aaj raat", 0, "evening"),
        ("कल सुबह", 1, "morning"),
        ("परसों शाम", 2, "evening"),
        ("நாளை காலை", 1, "morning"),
        ("நாளை மறுநாள் மாலை", 2, "evening"),
        ("நாளைக்கு மதியம்", 1, "afternoon"),
    ],
)
def test_relative_days_and_slots(text, offset, slot):
    choice = parse_choice(text, TODAY)
    assert choice.day_offset == offset
    assert choice.slot == slot
    assert choice.ambiguous_date is False
    assert choice.ambiguous_slot is False


@pytest.mark.parametrize(
    ("text", "iso", "slot"),
    [
        ("2026-12-26 afternoon", "2026-12-26", "afternoon"),
        ("25 December morning", "2026-12-25", "morning"),
        ("26-12-2026 evening", "2026-12-26", "evening"),
    ],
)
def test_explicit_dates(text, iso, slot):
    choice = parse_choice(text, TODAY)
    assert choice.explicit_date == date.fromisoformat(iso)
    assert choice.day_offset is None
    assert choice.slot == slot


def test_weekday_sunday_is_offset_three_from_thursday():
    choice = parse_choice("Sunday morning", TODAY)
    assert choice.day_offset == 3
    assert choice.slot == "morning"
    assert choice.explicit_date is None


def test_out_of_range_explicit_date_is_preserved_for_validation():
    choice = parse_choice("31 December morning", TODAY)
    assert choice.explicit_date == date(2026, 12, 31)
    assert choice.explicit_date > TODAY
    assert choice.slot == "morning"


def test_slot_only_messages():
    assert parse_choice("dopahar", TODAY).slot == "afternoon"
    assert parse_choice("subah", TODAY).day_offset is None
    assert parse_choice("evening", TODAY).slot == "evening"


@pytest.mark.parametrize("text", ["kal ya parso", "tomorrow or day after", "कल या परसों"])
def test_two_dates_in_one_message_are_ambiguous(text):
    choice = parse_choice(text, TODAY)
    assert choice.ambiguous_date is True
    assert choice.day_offset is None
    assert choice.explicit_date is None


def test_no_choice_signal():
    choice = parse_choice("where is my order", TODAY)
    assert choice.day_offset is None
    assert choice.explicit_date is None
    assert choice.slot is None
    assert choice.ambiguous_date is False
    assert not choice.slot and not choice.ambiguous_slot


def test_full_english_address():
    addr = parse_address(
        "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 400021",
        default_city="Mumbai",
    )
    assert addr.line1 == "Flat 302, Shanti Apartments, Sector 21"
    assert addr.landmark == "SBI ATM"
    assert addr.pincode == "400021"
    assert addr.raw_pincode is None
    assert addr.city == "Mumbai"
    assert addr.has_fields is True


def test_customer_supplied_city_wins_and_is_not_part_of_line1():
    addr = parse_address(
        "Flat 7, Lake View, near Metro Station, Pune, 411021", default_city="Mumbai"
    )
    assert addr.line1 == "Flat 7, Lake View"
    assert addr.landmark == "Metro Station"
    assert addr.city == "Pune"
    assert addr.pincode == "411021"


def test_city_after_pincode_and_city_marker():
    after = parse_address("Flat 7, Lake View, near Metro Station, 411021, Pune")
    assert after.city == "Pune"
    assert after.line1 == "Flat 7, Lake View"
    assert after.pincode == "411021"

    marked = parse_address("city: Pune, Flat 7, Lake View, near Metro, 411021")
    assert marked.city == "Pune"
    assert marked.line1 == "Flat 7, Lake View"
    assert "city" not in (marked.line1 or "").lower()


def test_missing_fields_are_left_empty_for_the_state_machine_to_ask():
    partial = parse_address("Flat 5, Green Residency", default_city="Mumbai")
    assert partial.line1 == "Flat 5, Green Residency"
    assert partial.landmark is None
    assert partial.pincode is None
    assert partial.has_fields is True

    landmark = parse_address("near temple", default_city="Mumbai")
    assert landmark.line1 is None
    assert landmark.landmark == "temple"
    assert landmark.has_fields is True

    pin = parse_address("400021", default_city="Mumbai")
    assert pin.line1 is None
    assert pin.pincode == "400021"


def test_bad_five_digit_pincode_is_rejected_locally():
    bad = parse_address("Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 41102")
    assert bad.pincode is None
    assert bad.raw_pincode == "41102"
    assert bad.bad_pincode is True
    assert bad.line1 == "Flat 302, Shanti Apartments, Sector 21"
    assert bad.landmark == "SBI ATM"

    bad_phrase = parse_address("pincode galat 41102 hai")
    assert bad_phrase.pincode is None
    assert bad_phrase.raw_pincode == "41102"


def test_hindi_address_with_postpositional_landmark():
    addr = parse_address(
        "पता: मकान 12, गली 4, मंदिर के पास, 110001", default_city="Mumbai"
    )
    assert addr.line1 == "मकान 12, गली 4"
    assert addr.landmark == "मंदिर"
    assert addr.pincode == "110001"


@pytest.mark.parametrize(
    "text",
    [
        "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 600020",
        "கோவில் அருகில், 12 அண்ணா தெரு, 600020",
    ],
)
def test_tamil_address_with_landmark(text):
    addr = parse_address(text, default_city="Chennai")
    assert addr.landmark == "கோவில்"
    assert addr.pincode == "600020"
    assert addr.line1 and "அண்ணா" in addr.line1
    assert "கோவில்" not in addr.line1


def test_plain_chat_is_not_treated_as_an_address():
    addr = parse_address("I want to change my address", default_city="Mumbai")
    assert addr.has_fields is False
    assert addr.line1 is None
    assert addr.pincode is None

    hello = parse_address("hello", default_city="Mumbai")
    assert hello.has_evidence is False
    assert hello.has_fields is False


@pytest.mark.parametrize(
    ("text", "line1", "landmark", "pincode", "city"),
    [
        (
            "The address is wrong. It is B-17, Green Park Extension, near SBI ATM, pincode 500032",
            "B-17, Green Park Extension", "SBI ATM", "500032", "Mumbai",
        ),
        (
            "Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 411021",
            "Flat 302, Shanti Apartments, Sector 21", "SBI ATM", "411021", "Mumbai",
        ),
        (
            "Ghar ka number missing tha. House 14, Lake View, near Metro Station, 400021",
            "House 14, Lake View", "Metro Station", "400021", "Mumbai",
        ),
        (
            "पता गलत है। Plot 9, Lane 4, Shivaji Colony, Government school के पास, पिनकोड 800012",
            "Plot 9, Lane 4, Shivaji Colony", "Government school", "800012", "Mumbai",
        ),
        (
            "முகவரி தவறு. Plot 9, Lane 4, Shivaji Colony, Government school அருகில், பின்கோடு 641012",
            "Plot 9, Lane 4, Shivaji Colony", "Government school", "641012", "Mumbai",
        ),
    ],
)
def test_leading_problem_sentence_is_not_part_of_line1(text, line1, landmark, pincode, city):
    addr = parse_address(text, default_city=city)
    assert addr.line1 == line1
    assert addr.landmark == landmark
    assert addr.pincode == pincode
    assert addr.raw_pincode is None


@pytest.mark.parametrize(
    ("text", "pincode"),
    [
        ("Sorry, 411021 hai", "411021"),
        ("Sorry, it is 400021", "400021"),
        ("Sorry, 400021 hai", "400021"),
        ("माफ़ कीजिए, 800012 है", "800012"),
        ("மன்னிக்கவும், 641012", "641012"),
    ],
)
def test_apology_correction_turn_only_supplies_the_pincode(text, pincode):
    # A correction such as "Sorry, 411021 hai" must not overwrite the line1 draft.
    addr = parse_address(text, default_city="Mumbai")
    assert addr.pincode == pincode
    assert addr.line1 is None
    assert addr.landmark is None
    assert addr.has_fields is True
