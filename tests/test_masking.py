"""PII masking before any LLM call."""

from __future__ import annotations

from app.masking import mask_for_llm


def test_masks_full_address_landmark_and_pincode():
    text = (
        "Please deliver to Flat 302, Shanti Apartments, Sector 21, near SBI ATM, "
        "pincode 400021"
    )
    masked = mask_for_llm(text, default_city="Mumbai")
    assert "[ADDRESS]" in masked
    assert "[LANDMARK]" in masked
    assert "[PINCODE]" in masked
    for raw in ("Flat 302", "Shanti Apartments", "SBI ATM", "400021"):
        assert raw not in masked


def test_masks_name_phone_email_and_any_long_digit_runs():
    text = (
        "Hi, I am Kavya Sharma, call me on 9876543210 or +91 98765 43210, "
        "email kavya.sharma@example.com, house number 123456"
    )
    masked = mask_for_llm(text, customer_name="Kavya Sharma", phone="9876543210")
    assert "[NAME]" in masked
    assert "[PHONE]" in masked
    assert "[EMAIL]" in masked
    for raw in ("Kavya", "Sharma", "9876543210", "98765", "kavya.sharma@example.com", "123456"):
        assert raw not in masked


def test_masks_devanagari_name_and_tamil_address_details():
    hindi = "मेरा नाम काव्या शर्मा है, फ़ोन 9167021521, मकान 12, गली 4, मंदिर के पास, 110001"
    masked_hi = mask_for_llm(hindi, customer_name="काव्या शर्मा", phone="9167021521")
    assert "[NAME]" in masked_hi
    assert "[PHONE]" in masked_hi
    assert "[ADDRESS]" in masked_hi
    assert "[LANDMARK]" in masked_hi
    assert "[PINCODE]" in masked_hi
    for raw in ("काव्या", "शर्मा", "9167021521", "110001"):
        assert raw not in masked_hi

    tamil = "என் பெயர் கவ்யா, முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 600020"
    masked_ta = mask_for_llm(tamil, customer_name="கவ்யா", phone="9167021521", default_city="Chennai")
    assert "[NAME]" in masked_ta
    assert "[ADDRESS]" in masked_ta
    assert "[LANDMARK]" in masked_ta
    assert "[PINCODE]" in masked_ta
    for raw in ("கவ்யா", "12, அண்ணா", "கோவில்", "600020"):
        assert raw not in masked_ta


def test_mask_is_stable_for_empty_or_plain_text():
    assert mask_for_llm(None) == ""
    assert mask_for_llm("") == ""
    assert mask_for_llm("kal subah delivery chahiye") == "kal subah delivery chahiye"


def test_masked_text_keeps_the_intent_readable():
    masked = mask_for_llm(
        "Tomorrow morning please deliver to Flat 302, Shanti Apartments, Sector 21, "
        "near SBI ATM, 400021",
        customer_name="Kavya Sharma",
        phone="9167021521",
        default_city="Mumbai",
    )
    assert "Tomorrow morning" in masked
    assert "[ADDRESS]" in masked
    assert "[LANDMARK]" in masked
    assert "[PINCODE]" in masked
