"""Full state-machine flows played in English, Hinglish, Hindi and Tamil."""

from __future__ import annotations

from sqlalchemy import select

from app.models import Message, Reminder, TimelineEvent, WriteJob
from app.templates import LANGS, opening_key, render
from tests.part2_helpers import NOW0, make_client, make_conversation, make_settings, say, spy_extractor
from tests.fake_tms import FakeTMS

AWBS = iter(f"DLV260720{i:04d}" for i in range(1, 400))


def next_awb() -> str:
    return next(AWBS)


def new_conv(db, *, language=None, reason_code="FUTURE_DELIVERY_REQUESTED"):
    fake = FakeTMS()
    client = make_client(fake)
    awb = next_awb()
    ndr, conv = make_conversation(db, fake, awb, reason_code=reason_code, language=language)
    return fake, client, ndr, conv, awb


def agent_templates(db, conv):
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    ).all()
    return [m.template_id for m in rows]


def jobs(db, conv=None):
    stmt = select(WriteJob).order_by(WriteJob.id)
    if conv is not None:
        stmt = stmt.where(WriteJob.conversation_id == conv.id)
    return list(db.scalars(stmt).all())


def event_names(db, conv):
    rows = db.scalars(
        select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id).order_by(TimelineEvent.id)
    ).all()
    return [r.event for r in rows]


# --------------------------------------------------------------------- reattempt
REATTEMPT_CASES = [
    # lang, date+slot message, yes, formatted date, formatted slot
    ("en", "tomorrow morning", "yes", "Friday, 25 Dec 2026", "morning (9 AM – 12 PM)"),
    ("hinglish", "kal subah", "haan", "Friday, 25 December 2026", "subah (9 AM – 12 PM)"),
    ("hi", "कल सुबह", "हाँ", "शुक्रवार, 25 दिसंबर 2026", "सुबह (9 – 12)"),
    ("ta", "நாளை காலை", "ஆமாம்", "வெள்ளிக்கிழமை, 25 டிசம்பர் 2026", "காலை (9 – 12)"),
]


def test_reattempt_happy_path_in_each_language(db):
    for lang, choice_text, yes_text, date_label, slot_label in REATTEMPT_CASES:
        fake, client, _ndr, conv, awb = new_conv(db)
        assert conv.language == "en"

        reply = say(db, conv, choice_text, client)
        assert reply.template == "confirm_reattempt", (lang, reply)
        assert reply.language == lang and conv.language == lang
        assert date_label in reply.text and slot_label in reply.text, (lang, reply.text)
        assert conv.draft_json == {
            "kind": "reattempt", "date": "2026-12-25", "slot": "morning", "awaiting": "confirm",
        }
        assert fake.write_requests() == [] and jobs(db, conv) == []
        assert conv.status == "awaiting_customer" and reply.outcome is None

        reply = say(db, conv, yes_text, client)
        assert reply.template == "confirmed_reattempt", (lang, reply)
        assert reply.language == lang and conv.language == lang
        assert date_label in reply.text and slot_label in reply.text, (lang, reply.text)
        assert reply.status == "resolved" and reply.outcome == "reattempt"
        assert conv.status == "resolved" and conv.outcome == "reattempt" and conv.draft_json is None

        writes = fake.write_requests("reattempt", awb)
        assert len(writes) == 1, lang
        assert writes[0]["json"] == {"date": "2026-12-25", "slot": "morning"}
        assert fake.shipments[awb]["status"] == "REATTEMPT_SCHEDULED"
        assert fake.ndr_status[f"NDR-{awb}"] == "closed"

        # every stored agent message carries the language actually sent
        rows = db.scalars(
            select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
        ).all()
        assert [m.template_id for m in rows] == ["opening_reattempt", "confirm_reattempt", "confirmed_reattempt"]
        assert [m.language for m in rows] == ["en", lang, lang]
        # silence after resolution, in any language
        assert say(db, conv, yes_text, client).silent is True
        assert len(fake.write_requests("reattempt", awb)) == 1


DECLINE_CASES = [
    ("en", "tomorrow morning", "no"),
    ("hinglish", "kal subah", "nahi"),
    ("hi", "कल सुबह", "नहीं"),
    ("ta", "நாளை காலை", "இல்லை"),
]


def test_declining_confirmation_in_each_language_writes_nothing(db):
    for lang, choice_text, no_text in DECLINE_CASES:
        fake, client, _ndr, conv, _awb = new_conv(db)
        assert say(db, conv, choice_text, client).template == "confirm_reattempt"
        reply = say(db, conv, no_text, client)
        assert reply.template == "cancelled", (lang, reply)
        assert reply.language == lang
        assert conv.draft_json is None
        assert conv.status == "awaiting_customer" and conv.outcome is None
        assert fake.write_requests() == [] and jobs(db, conv) == []
        assert reply.text == render("cancelled", lang).text
        assert "draft.cancelled" in event_names(db, conv)


# -------------------------------------------------------------- date validation
SUNDAY_CASES = [
    ("en", "Sunday morning", "yes", "Saturday, 26 Dec 2026", "morning (9 AM – 12 PM)"),
    ("hinglish", "ravivar subah", "haan", "Saturday, 26 December 2026", "subah (9 AM – 12 PM)"),
    ("hi", "रविवार सुबह", "हाँ", "शनिवार, 26 दिसंबर 2026", "सुबह (9 – 12)"),
    ("ta", "ஞாயிறு காலை", "ஆமாம்", "சனிக்கிழமை, 26 டிசம்பர் 2026", "காலை (9 – 12)"),
]

OUT_OF_RANGE_CASES = [
    ("en", "30 December morning", "yes", "Saturday, 26 Dec 2026"),
    ("hinglish", "30 December subah", "haan", "Saturday, 26 December 2026"),
    ("hi", "30 दिसंबर सुबह", "हाँ", "शनिवार, 26 दिसंबर 2026"),
    ("ta", "30 டிசம்பர் காலை", "ஆமாம்", "சனிக்கிழமை, 26 டிசம்பர் 2026"),
]


def test_sunday_request_offers_saturday_and_yes_books_the_suggestion(db):
    for lang, text, yes_text, sat_label, slot_label in SUNDAY_CASES:
        fake, client, _ndr, conv, awb = new_conv(db)
        reply = say(db, conv, text, client)
        assert reply.template == "invalid_date", (lang, reply)
        assert reply.language == lang
        assert sat_label in reply.text and slot_label in reply.text, (lang, reply.text)
        assert conv.draft_json["date"] == "2026-12-26" and conv.draft_json["slot"] == "morning"
        assert conv.draft_json["awaiting"] == "confirm" and conv.draft_json["suggested"] is True
        assert conv.draft_json["reason"] == "SUNDAY" and conv.draft_json["requested"] == "2026-12-27"
        assert fake.write_requests() == [] and jobs(db, conv) == []
        ev = [e for e in db.scalars(select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id)).all()
              if e.event == "date.adjusted"]
        assert len(ev) == 1 and ev[0].meta_json["reason"] == "SUNDAY"

        reply = say(db, conv, yes_text, client)  # explicit confirmation of the offered day
        assert reply.template == "confirmed_reattempt", (lang, reply)
        assert reply.language == lang
        assert sat_label in reply.text, (lang, reply.text)
        writes = fake.write_requests("reattempt", awb)
        assert len(writes) == 1 and writes[0]["json"] == {"date": "2026-12-26", "slot": "morning"}
        assert conv.status == "resolved" and conv.outcome == "reattempt"
        assert fake.shipments[awb]["next_attempt"] == {"date": "2026-12-26", "slot": "morning"}


def test_out_of_range_date_offers_nearest_valid_day_and_confirm_books_it(db):
    for lang, text, yes_text, sat_label in OUT_OF_RANGE_CASES:
        fake, client, _ndr, conv, awb = new_conv(db)
        reply = say(db, conv, text, client)
        assert reply.template == "invalid_date", (lang, reply)
        assert reply.language == lang
        assert sat_label in reply.text, (lang, reply.text)
        assert conv.draft_json["date"] == "2026-12-26" and conv.draft_json["slot"] == "morning"
        assert conv.draft_json["reason"] == "OUT_OF_RANGE" and conv.draft_json["requested"] == "2026-12-30"
        assert fake.write_requests() == []

        # sending another invalid date does not book anything
        again = say(db, conv, "2027-01-05 morning", client)
        assert again.template == "invalid_date" and fake.write_requests() == []

        reply = say(db, conv, yes_text, client)
        assert reply.template == "confirmed_reattempt" and reply.language == lang
        assert sat_label in reply.text
        writes = fake.write_requests("reattempt", awb)
        assert len(writes) == 1 and writes[0]["json"] == {"date": "2026-12-26", "slot": "morning"}
        assert conv.draft_json is None


# ----------------------------------------------------------------------- address
ADDRESS_CASES = [
    # lang, request phrase, address text, expected line1/landmark/pincode, city labels
    (
        "en",
        "I want to change my address",
        "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021",
        "Flat 302, Shanti Apartments, Sector 21", "SBI ATM", "400021",
        ("Address:", "Landmark:", "City:"),
        "yes",
    ),
    (
        "hinglish",
        "address badlo",
        "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021",
        "Flat 302, Shanti Apartments, Sector 21", "SBI ATM", "400021",
        ("Address:", "Landmark:", "City:"),
        "haan",
    ),
    (
        "hi",
        "मेरा पता बदलना है",
        "पता: मकान 12, गली 4, मंदिर के पास, 110001",
        "मकान 12, गली 4", "मंदिर", "110001",
        ("पता:", "पास की जगह:", "शहर:"),
        "हाँ",
    ),
    (
        "ta",
        "முகவரி மாற்ற வேண்டும்",
        "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 600020",
        "12, அண்ணா தெரு", "கோவில்", "600020",
        ("முகவரி:", "அடையாளம்:", "நகரம்:"),
        "ஆமாம்",
    ),
]


def test_address_change_in_each_language(db):
    for lang, request_text, address_text, line1, landmark, pincode, labels, yes_text in ADDRESS_CASES:
        fake, client, _ndr, conv, awb = new_conv(db)

        reply = say(db, conv, request_text, client)
        assert reply.template == "ask_address", (lang, reply)
        assert reply.language == lang and conv.language == lang
        assert conv.draft_json == {"kind": "address", "awaiting": "fields"}
        assert fake.write_requests() == [] and fake.get_requests("/v1/pincodes/") == []

        reply = say(db, conv, address_text, client)
        assert reply.template == "confirm_address", (lang, reply)
        assert reply.language == lang
        for piece in (line1, landmark, pincode, *labels):
            assert piece in reply.text, (lang, piece, reply.text)
        draft = conv.draft_json
        assert draft["kind"] == "address" and draft["awaiting"] == "confirm"
        assert draft["line1"] == line1 and draft["landmark"] == landmark
        assert draft["city"] == "Mumbai" and draft["pincode"] == pincode  # city defaults to the NDR city
        assert len(fake.get_requests(f"/v1/pincodes/{pincode}")) == 1
        assert fake.write_requests() == [] and jobs(db, conv) == []

        reply = say(db, conv, yes_text, client)
        assert reply.template == "confirmed_address", (lang, reply)
        assert reply.language == lang
        assert reply.status == "resolved" and reply.outcome == "address_update"
        assert conv.status == "resolved" and conv.outcome == "address_update"
        writes = fake.write_requests("address", awb)
        assert len(writes) == 1, lang
        assert writes[0]["json"] == {"line1": line1, "landmark": landmark, "city": "Mumbai", "pincode": pincode}
        assert fake.shipments[awb]["address"] == writes[0]["json"]
        assert fake.shipments[awb]["status"] == "NDR"  # address change keeps the shipment in NDR
        assert fake.ndr_status[f"NDR-{awb}"] == "open"
        # after resolution the agent stays silent in that language
        assert say(db, conv, yes_text, client).silent is True
        assert fake.write_requests("address", awb) == writes


def test_address_multi_turn_in_hindi_and_tamil(db):
    # Hindi: line1+landmark first, then pincode
    fake, client, _ndr, conv, awb = new_conv(db)
    assert say(db, conv, "मेरा पता बदलना है", client).template == "ask_address"
    reply = say(db, conv, "मकान 12, गली 4, मंदिर के पास", client)
    assert reply.template == "need_pincode" and reply.language == "hi"
    assert conv.draft_json["line1"] == "मकान 12, गली 4"
    assert conv.draft_json["landmark"] == "मंदिर" and "pincode" not in conv.draft_json
    reply = say(db, conv, "110001", client)
    assert reply.template == "confirm_address" and reply.language == "hi"
    assert "मकान 12, गली 4" in reply.text and "पास की जगह: मंदिर" in reply.text and "110001" in reply.text
    reply = say(db, conv, "हाँ", client)
    assert reply.template == "confirmed_address"
    assert fake.write_requests("address", awb)[0]["json"] == {
        "line1": "मकान 12, गली 4", "landmark": "मंदिर", "city": "Mumbai", "pincode": "110001",
    }

    # Tamil: full address with a 5-digit pincode -> local rejection, then corrected pincode
    fake2, client2, _ndr2, conv2, awb2 = new_conv(db)
    assert say(db, conv2, "முகவரி மாற்ற வேண்டும்", client2).template == "ask_address"
    reply = say(db, conv2, "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 60002", client2)
    assert reply.template == "invalid_pincode" and reply.language == "ta"
    assert conv2.draft_json["line1"] == "12, அண்ணா தெரு" and conv2.draft_json["landmark"] == "கோவில்"
    assert "pincode" not in conv2.draft_json
    assert fake2.get_requests("/v1/pincodes/") == []  # never sent to TMS
    reply = say(db, conv2, "600020", client2)
    assert reply.template == "confirm_address" and reply.language == "ta"
    assert "முகவரி: 12, அண்ணா தெரு" in reply.text and "அடையாளம்: கோவில்" in reply.text
    reply = say(db, conv2, "ஆமாம்", client2)
    assert reply.template == "confirmed_address"
    assert fake2.write_requests("address", awb2)[0]["json"] == {
        "line1": "12, அண்ணா தெரு", "landmark": "கோவில்", "city": "Mumbai", "pincode": "600020",
    }


# ------------------------------------------------------------- prepaid and RTO
PREPAID_CASES = [
    ("en", "I want a payment link", "yes"),
    ("hinglish", "prepaid karna hai", "haan"),
    ("hi", "ऑनलाइन पेमेंट करना है", "हाँ"),
    ("ta", "ஆன்லைன் பேமெண்ட் செய்ய வேண்டும்", "ஆமாம்"),
]


def test_prepaid_switch_in_each_language(db):
    for lang, start_text, yes_text in PREPAID_CASES:
        fake, client, _ndr, conv, awb = new_conv(db)
        reply = say(db, conv, start_text, client)
        assert reply.template == "confirm_prepaid", (lang, reply)
        assert reply.language == lang and conv.language == lang
        assert "₹399" in reply.text and reply.outcome is None
        assert conv.draft_json == {"kind": "prepaid", "awaiting": "confirm"}
        assert fake.write_requests() == []

        reply = say(db, conv, yes_text, client)
        assert reply.template == "confirmed_prepaid", (lang, reply)
        assert reply.language == lang
        assert f"https://pay.dellivery.example/{awb}" in reply.text
        assert reply.status == "resolved" and reply.outcome == "prepaid"
        assert conv.status == "resolved" and conv.outcome == "prepaid"
        writes = fake.write_requests("payment-mode", awb)
        assert len(writes) == 1 and writes[0]["json"] == {"mode": "prepaid"}
        assert fake.shipments[awb]["payment_mode"] == "PREPAID_PENDING"
        assert say(db, conv, yes_text, client).silent is True
        assert len(fake.write_requests("payment-mode", awb)) == 1


RTO_CASES = [
    ("en", "cancel my order", "yes"),
    ("hinglish", "order wapas bhejo", "haan"),
    ("hi", "ऑर्डर वापस भेजो", "हाँ"),
    ("ta", "ஆர்டரை திருப்பி அனுப்புங்கள்", "ஆமாம்"),
]


def test_rto_in_each_language_requires_confirmation(db):
    for lang, start_text, yes_text in RTO_CASES:
        fake, client, _ndr, conv, awb = new_conv(db, reason_code="CUSTOMER_REFUSED")
        reply = say(db, conv, start_text, client)
        assert reply.template == "confirm_rto", (lang, reply)
        assert reply.language == lang and conv.language == lang
        assert conv.draft_json == {"kind": "rto", "awaiting": "confirm"}
        assert fake.write_requests() == [] and jobs(db, conv) == []
        assert fake.shipments[awb]["status"] == "NDR"

        reply = say(db, conv, yes_text, client)
        assert reply.template == "confirmed_rto", (lang, reply)
        assert reply.language == lang
        assert reply.status == "rto" and reply.outcome == "rto"
        assert conv.status == "rto" and conv.outcome == "rto"
        writes = fake.write_requests("rto", awb)
        assert len(writes) == 1, lang
        assert "Customer confirmed return in chat (CUSTOMER_REFUSED)" in writes[0]["json"]["reason"]
        assert fake.shipments[awb]["status"] == "RTO_CONFIRMED"
        assert fake.ndr_status[f"NDR-{awb}"] == "closed"
        assert say(db, conv, "hello", client).silent is True
        assert len(fake.write_requests("rto", awb)) == 1


# ------------------------------------------------------------------------- STOP
STOP_CASES = [
    ("en", "please stop messaging me"),
    ("hinglish", "mujhe message mat bhejo"),
    ("hi", "मुझे मैसेज मत भेजो"),
    ("ta", "இனி எனக்கு மெசேஜ் அனுப்ப வேண்டாம்"),
]


def test_stop_in_each_language_confirms_once_then_permanent_silence(db):
    for lang, stop_text in STOP_CASES:
        fake, client, ndr, conv, awb = new_conv(db)
        calls: list[dict] = []
        spy = spy_extractor(calls, intent="reattempt", day_offset=1, slot="morning")
        # a pending proposal must never be executed by a STOP
        assert say(db, conv, "tomorrow morning", client, extractor=spy).template == "confirm_reattempt"
        calls.clear()

        reply = say(db, conv, stop_text, client, extractor=spy)
        assert reply.template == "confirmed_optout", (lang, reply)
        assert reply.language == lang
        assert reply.text == render("confirmed_optout", lang).text
        assert reply.status == "opted_out" and reply.outcome == "opt_out"
        assert conv.status == "opted_out" and conv.outcome == "opt_out" and conv.draft_json is None
        assert calls == []  # handled in code: the LLM was never consulted
        assert fake.write_requests("reattempt", awb) == []
        assert len(fake.write_requests("opt-out", awb)) == 1
        assert fake.shipments[awb]["opted_out"] is True
        assert db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id)).status == "cancelled"
        assert "llm.extract" not in event_names(db, conv)
        assert agent_templates(db, conv) == ["opening_reattempt", "confirm_reattempt", "confirmed_optout"]
        # the inbound STOP text is still persisted (audit trail) with no LLM trace
        inbound = db.scalars(
            select(Message).where(Message.conversation_id == conv.id, Message.role == "customer").order_by(Message.id)
        ).all()
        assert inbound[-1].body == stop_text

        # repeated STOP or any later message: silent, no LLM, no write
        for text in (stop_text, "kal subah", "hello"):
            again = say(db, conv, text, client, extractor=spy)
            assert again.silent is True and again.text is None and again.template is None, (lang, text)
        assert calls == []
        assert len(fake.write_requests("opt-out", awb)) == 1
        assert agent_templates(db, conv).count("confirmed_optout") == 1


# ----------------------------------------------------------- language switching
def test_language_follows_script_hints_and_explicit_english_switches_back(db):
    fake, client, _ndr, conv, awb = new_conv(db)

    reply = say(db, conv, "कल सुबह", client)
    assert reply.language == "hi" and conv.language == "hi"
    assert reply.template == "confirm_reattempt" and "शुक्रवार, 25 दिसंबर 2026" in reply.text
    assert conv.draft_json["date"] == "2026-12-25" and conv.draft_json["slot"] == "morning"

    # an explicit English message moves the thread back to English and changes the slot
    reply = say(db, conv, "change to tomorrow evening", client)
    assert reply.language == "en" and conv.language == "en"
    assert reply.template == "confirm_reattempt"
    assert "Friday, 25 Dec 2026" in reply.text and "evening (4 – 8 PM)" in reply.text
    assert conv.draft_json == {
        "kind": "reattempt", "date": "2026-12-25", "slot": "evening", "awaiting": "confirm",
    }
    assert fake.write_requests() == []

    reply = say(db, conv, "yes", client)
    assert reply.language == "en" and reply.template == "confirmed_reattempt"
    assert fake.write_requests("reattempt", awb)[0]["json"] == {"date": "2026-12-25", "slot": "evening"}


def test_language_flips_between_english_and_hinglish_without_pinned_preference(db):
    fake, client, _ndr, conv, awb = new_conv(db)

    reply = say(db, conv, "kal subah", client)
    assert reply.language == "hinglish" and "subah (9 AM – 12 PM)" in reply.text
    # plain English words flip the thread back; details from the draft are kept
    reply = say(db, conv, "please make it tomorrow evening", client)
    assert reply.language == "en" and conv.language == "en"
    assert reply.template == "confirm_reattempt"
    assert "Friday, 25 Dec 2026" in reply.text and "evening (4 – 8 PM)" in reply.text
    # a Hinglish answer flips to Hinglish for the final confirmation
    reply = say(db, conv, "haan", client)
    assert reply.language == "hinglish" and reply.template == "confirmed_reattempt"
    assert "shaam (4 – 8 PM)" in reply.text
    assert fake.write_requests("reattempt", awb)[0]["json"] == {"date": "2026-12-25", "slot": "evening"}


def test_preferred_language_from_ndr_is_used_from_the_opening_and_not_flipped_by_english(db):
    fake, client, _ndr, conv, awb = new_conv(db, language="hinglish")
    assert conv.language == "hinglish"
    opening = db.scalar(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    )
    assert opening.template_id == "opening_reattempt" and opening.language == "hinglish"
    assert opening.body == render("opening_reattempt", "hinglish").text

    # English words do not flip a pinned Hinglish preference...
    reply = say(db, conv, "tomorrow morning", client)
    assert reply.language == "hinglish" and conv.language == "hinglish"
    assert "subah (9 AM – 12 PM)" in reply.text
    reply = say(db, conv, "yes", client)
    assert reply.language == "hinglish" and reply.template == "confirmed_reattempt"
    assert fake.write_requests("reattempt", awb)[0]["json"] == {"date": "2026-12-25", "slot": "morning"}

    # ...but Devanagari still wins over the pinned preference
    fake2, client2, _ndr2, conv2, awb2 = new_conv(db, language="hinglish")
    reply = say(db, conv2, "कल सुबह", client2)
    assert reply.language == "hi" and conv2.language == "hi"
    assert reply.template == "confirm_reattempt" and "शुक्रवार, 25 दिसंबर 2026" in reply.text
    reply = say(db, conv2, "हाँ", client2)
    assert reply.template == "confirmed_reattempt" and reply.language == "hi"
    assert fake2.write_requests("reattempt", awb2)[0]["json"] == {"date": "2026-12-25", "slot": "morning"}


def test_tamil_thread_stays_tamil_on_short_replies_and_english_switches_it(db):
    fake, client, _ndr, conv, awb = new_conv(db, language="ta")
    opening = db.scalar(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    )
    assert opening.language == "ta" and opening.body == render("opening_reattempt", "ta").text

    reply = say(db, conv, "நாளை மறுநாள் மாலை", client)
    assert reply.language == "ta" and conv.language == "ta"
    assert reply.template == "confirm_reattempt"
    assert "சனிக்கிழமை, 26 டிசம்பர் 2026" in reply.text and "மாலை (4 – 8)" in reply.text

    # "ok" is ambiguous but a plain English "yes please" switches the language
    reply = say(db, conv, "yes please", client)
    assert reply.language == "en" and conv.language == "en"
    assert reply.template == "confirmed_reattempt"
    assert "Saturday, 26 Dec 2026" in reply.text and "evening (4 – 8 PM)" in reply.text
    assert fake.write_requests("reattempt", awb)[0]["json"] == {"date": "2026-12-26", "slot": "evening"}


def test_every_reason_code_opens_with_its_own_message_in_all_four_languages(db):
    reasons = (
        "FUTURE_DELIVERY_REQUESTED",
        "ADDRESS_ISSUE",
        "COD_NOT_READY",
        "CUSTOMER_NOT_REACHABLE",
        "CUSTOMER_REFUSED",
    )
    for reason in reasons:
        key = opening_key(reason)
        for lang in LANGS:
            _fake, _client, _ndr, conv, _awb = new_conv(db, language=lang, reason_code=reason)
            opening = db.scalar(
                select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
            )
            assert opening.template_id == key, (reason, lang, opening.template_id)
            assert opening.language == lang and conv.language == lang, (reason, lang)
            assert opening.body == render(key, lang).text
            assert agent_templates(db, conv) == [key]
