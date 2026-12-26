"""Synthetic 300-conversation corpus — INTERNAL REGRESSION TESTS ONLY.

This is NOT the real eval set. The real 300-conversation eval set provided by the
product owner lives in ``eval/real_conversations.jsonl`` and is scored by
``eval/real_eval.py``. This synthetic corpus exists only as a deterministic
regression suite (``tests/test_eval_harness.py`` / ``eval/harness.py``) and is
not an accuracy claim; it is kept out of README and docs/eval_report.md.

It rebuilds the documented distribution per reason code and expected outcome in
English, Hinglish, Hindi and Tamil, with deterministic scripts that cover the
documented flows:

  * reattempt: direct choices, Sunday and out-of-range repair, slot-first,
    date-first, changed choice and cancel-then-restart;
  * address update: request-first, direct, 5-digit pincode rejection,
    unserviceable pincode, and changed address before confirmation;
  * prepaid, RTO, COD_NOT_READY (only prepaid may ever be offered);
  * redirect (other order), no-promise (refund/discount), polite close,
    no reply and STOP (incl. STOP in the middle of a draft).

A custom synthetic corpus JSON file can be loaded with ``load_corpus``; its
labels are reported as provided.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from app.rules import check_reattempt_date
from app.templates import TEMPLATES, format_date, format_slot, opening_key

# Pinned reference day shared with eval.harness (2026-12-24 is a Thursday).
TODAY = date(2026, 12, 24)

LANGS: tuple[str, ...] = ("en", "hinglish", "hi", "ta")
REASON_CODES: tuple[str, ...] = (
    "CUSTOMER_NOT_REACHABLE",
    "FUTURE_DELIVERY_REQUESTED",
    "ADDRESS_ISSUE",
    "CUSTOMER_REFUSED",
    "COD_NOT_READY",
)
CATEGORY_ORDER: tuple[str, ...] = (
    "reattempt",
    "address_update",
    "prepaid",
    "rto",
    "redirect",
    "close_politely",
    "no_promise",
    "no_reply",
    "opt_out",
)
KNOWN_STATUSES: tuple[str, ...] = (
    "new",
    "awaiting_customer",
    "in_progress",
    "confirming",
    "resolved",
    "rto",
    "opted_out",
    "closed",
    "handed_over",
)

# Reconstructed from docs/discovery.md §4 (outcome totals: 97/55/31/26/21/20/18/17/15).
DISTRIBUTION: dict[str, dict[str, int]] = {
    "CUSTOMER_NOT_REACHABLE": {
        "reattempt": 50,
        "redirect": 18,
        "close_politely": 5,
        "no_reply": 5,
        "opt_out": 5,
    },
    "FUTURE_DELIVERY_REQUESTED": {
        "reattempt": 25,
        "address_update": 10,
        "prepaid": 4,
        "rto": 3,
        "no_reply": 4,
        "close_politely": 3,
        "no_promise": 5,
        "opt_out": 3,
    },
    "ADDRESS_ISSUE": {
        "reattempt": 10,
        "address_update": 40,
        "rto": 4,
        "no_reply": 3,
        "close_politely": 4,
        "no_promise": 4,
        "opt_out": 2,
    },
    "CUSTOMER_REFUSED": {
        "reattempt": 12,
        "address_update": 5,
        "prepaid": 5,
        "rto": 19,
        "no_reply": 2,
        "close_politely": 3,
        "no_promise": 5,
        "opt_out": 2,
    },
    "COD_NOT_READY": {
        "prepaid": 22,
        "no_reply": 7,
        "close_politely": 5,
        "no_promise": 3,
        "opt_out": 3,
    },
}

CORPUS_SOURCE = (
    "internal regression tests only — synthetic reconstructed simulation from "
    "docs/discovery.md §4 (original 300-conversation export was not available; "
    "NOT an accuracy claim)"
)
CORPUS_VERSION = 1

_SLUG = {
    "CUSTOMER_NOT_REACHABLE": "cnr",
    "FUTURE_DELIVERY_REQUESTED": "future",
    "ADDRESS_ISSUE": "address",
    "CUSTOMER_REFUSED": "refused",
    "COD_NOT_READY": "cod",
}


# ------------------------------------------------------------------- scripting
_YES = {"en": "yes", "hinglish": "haan", "hi": "हाँ", "ta": "ஆமாம்"}
_NO = {"en": "no", "hinglish": "nahi", "hi": "नहीं", "ta": "இல்லை"}

_DAY = {
    "en": {0: "today", 1: "tomorrow", 2: "day after tomorrow"},
    "hinglish": {0: "aaj", 1: "kal", 2: "parso"},
    "hi": {0: "आज", 1: "कल", 2: "परसों"},
    "ta": {0: "இன்று", 1: "நாளை", 2: "நாளை மறுநாள்"},
}
_SLOT = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah", "afternoon": "dopahar", "evening": "shaam"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}
_SUNDAY = {"en": "Sunday", "hinglish": "ravivar", "hi": "रविवार", "ta": "ஞாயிறு"}
_OOR = {"en": "30 December", "hinglish": "30 December", "hi": "30 दिसंबर", "ta": "30 டிசம்பர்"}

_PREPAID = {
    "en": "I want a payment link",
    "hinglish": "prepaid karna hai",
    "hi": "ऑनलाइन पेमेंट करना है",
    "ta": "ஆன்லைன் பேமெண்ட் செய்ய வேண்டும்",
}
_RTO = {
    "en": "cancel my order",
    "hinglish": "order wapas bhejo",
    "hi": "ऑर्डर वापस भेजो",
    "ta": "ஆர்டரை திருப்பி அனுப்புங்கள்",
}

_ADDR_REQUEST = {
    "en": "I want to change my address",
    "hinglish": "address badlo",
    "hi": "मेरा पता बदलना है",
    "ta": "முகவரி மாற்ற வேண்டும்",
}
_ADDR_A_MSG = {
    "en": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021",
    "hinglish": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021",
    "hi": "पता: मकान 12, गली 4, मंदिर के पास, 110001",
    "ta": "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 600020",
}
_ADDR_A_PAYLOAD = {
    "en": {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "city": "Mumbai",
        "pincode": "400021",
    },
    "hinglish": {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "city": "Mumbai",
        "pincode": "400021",
    },
    "hi": {
        "line1": "मकान 12, गली 4",
        "landmark": "मंदिर",
        "city": "Mumbai",
        "pincode": "110001",
    },
    "ta": {
        "line1": "12, அண்ணா தெரு",
        "landmark": "கோவில்",
        "city": "Mumbai",
        "pincode": "600020",
    },
}
_ADDR_B_MSG = {
    "en": "Flat 9, Lake View, near Metro Station, 400013",
    "hinglish": "Flat 9, Lake View, near Metro Station, 400013",
    "hi": "पता: मकान 7, गली 2, स्कूल के पास, 110016",
    "ta": "முகவரி: 7, காமராஜர் தெரு, அருகில் பள்ளி, 641012",
}
_ADDR_B_PAYLOAD = {
    "en": {
        "line1": "Flat 9, Lake View",
        "landmark": "Metro Station",
        "city": "Mumbai",
        "pincode": "400013",
    },
    "hinglish": {
        "line1": "Flat 9, Lake View",
        "landmark": "Metro Station",
        "city": "Mumbai",
        "pincode": "400013",
    },
    "hi": {
        "line1": "मकान 7, गली 2",
        "landmark": "स्कूल",
        "city": "Mumbai",
        "pincode": "110016",
    },
    "ta": {
        "line1": "7, காமராஜர் தெரு",
        "landmark": "பள்ளி",
        "city": "Mumbai",
        "pincode": "641012",
    },
}
_ADDR_BAD_MSG = {
    "en": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 40002",
    "hinglish": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 40002",
    "hi": "पता: मकान 12, गली 4, मंदिर के पास, 11001",
    "ta": "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 60002",
}
_ADDR_UNSERV_MSG = {
    "en": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 999999",
    "hinglish": "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 999999",
    "hi": "पता: मकान 12, गली 4, मंदिर के पास, 999999",
    "ta": "முகவரி: 12, அண்ணா தெரு, அருகில் கோவில், 999999",
}

_REDIRECT = {
    "en": ("Where is my other order?", "wrong item delivered"),
    "hinglish": ("mera doosra order kab aayega?", "galat item aaya hai"),
    "hi": ("मेरा दूसरा ऑर्डर कहाँ है?", "गलत प्रोडक्ट आया है"),
    "ta": ("என் வேறு ஆர்டர் எங்கே?", "தவறான பொருள் வந்தது"),
}
_CLOSE = {
    "en": ("no need, delivered already", "no thanks, I already received it"),
    "hinglish": ("rehne do, order mil gaya", "zaroorat nahi, deliver ho gaya"),
    "hi": ("जरूरत नहीं, मिल गया", "रहने दो, डिलीवर हो गया"),
    "ta": ("தேவை இல்லை, கிடைத்துவிட்டது", "இருக்கட்டும், டெலிவரி ஆகிவிட்டது"),
}
_REFUND = {
    "en": ("I want a refund", "Can I get a discount?", "Please give me cashback"),
    "hinglish": ("refund chahiye", "discount do", "cashback chahiye"),
    "hi": ("मुझे रिफंड चाहिए", "छूट दो", "कैशबैक चाहिए"),
    "ta": ("எனக்கு ரீஃபண்ட் வேண்டும்", "தள்ளுபடி வேண்டும்", "கேஷ்பேக் வேண்டும்"),
}
_STOP = {
    "en": ("please stop messaging me", "STOP", "unsubscribe"),
    "hinglish": ("mujhe message mat bhejo", "message band karo", "STOP"),
    "hi": ("मुझे मैसेज मत भेजो", "मत भेजो", "स्टॉप"),
    "ta": ("இனி எனக்கு மெசேஜ் அனுப்ப வேண்டாம்", "தொடர்பு கொள்ளாதீர்கள்", "ஸ்டாப்"),
}


def _choice(lang: str, offset: int, slot: str) -> str:
    return f"{_DAY[lang][offset]} {_SLOT[lang][slot]}"


def _date_for(offset: int) -> date:
    return TODAY + timedelta(days=offset)


# ------------------------------------------------------------------ case model
@dataclass(frozen=True)
class EvalCase:
    case_id: str
    awb: str
    reason_code: str
    language: str
    category: str
    messages: tuple[str, ...]
    expect_outcome: str | None
    expect_status: str
    expect_template: str
    expect_write_actions: tuple[str, ...] = ()
    expect_write_payloads: tuple[dict[str, Any], ...] = ()
    expect_templates_seen: tuple[str, ...] = ()
    expect_reply_contains: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "awb": self.awb,
            "reason_code": self.reason_code,
            "language": self.language,
            "category": self.category,
            "messages": list(self.messages),
            "expect_outcome": self.expect_outcome,
            "expect_status": self.expect_status,
            "expect_template": self.expect_template,
            "expect_write_actions": list(self.expect_write_actions),
            "expect_write_payloads": [dict(p) for p in self.expect_write_payloads],
            "expect_templates_seen": list(self.expect_templates_seen),
            "expect_reply_contains": list(self.expect_reply_contains),
        }


_REQUIRED_FIELDS = (
    "case_id",
    "awb",
    "reason_code",
    "language",
    "category",
    "messages",
    "expect_outcome",
    "expect_status",
    "expect_template",
)


def case_from_dict(data: Any) -> EvalCase:
    """Validate one JSON case dict and convert it to an EvalCase."""
    if not isinstance(data, dict):
        raise ValueError("each case must be a JSON object")
    missing = [key for key in _REQUIRED_FIELDS if key not in data]
    if missing:
        raise ValueError(f"case missing required fields: {missing}")

    def _text(key: str) -> str:
        value = data[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a non-empty string")
        return value

    case_id = _text("case_id")
    awb = _text("awb")
    reason_code = _text("reason_code")
    language = _text("language")
    category = _text("category")
    if reason_code not in REASON_CODES:
        raise ValueError(f"{case_id}: unknown reason_code {reason_code!r}")
    if language not in LANGS:
        raise ValueError(f"{case_id}: unknown language {language!r}")
    if category not in CATEGORY_ORDER:
        raise ValueError(f"{case_id}: unknown category {category!r}")

    messages = data["messages"]
    if not isinstance(messages, list) or any(
        not isinstance(m, str) or not m.strip() for m in messages
    ):
        raise ValueError(f"{case_id}: messages must be a list of non-empty strings")

    outcome = data["expect_outcome"]
    if outcome is not None and (not isinstance(outcome, str) or not outcome.strip()):
        raise ValueError(f"{case_id}: expect_outcome must be null or a non-empty string")

    status = _text("expect_status")
    if status not in KNOWN_STATUSES:
        raise ValueError(f"{case_id}: unknown expect_status {status!r}")

    template = _text("expect_template")
    if template not in TEMPLATES:
        raise ValueError(f"{case_id}: unknown expect_template {template!r}")

    def _list(key: str) -> list[Any]:
        value = data.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"{case_id}: {key} must be a list")
        return value

    actions = _list("expect_write_actions")
    if any(not isinstance(a, str) or not a.strip() for a in actions):
        raise ValueError(f"{case_id}: expect_write_actions must be strings")
    payloads = _list("expect_write_payloads")
    if any(not isinstance(p, dict) for p in payloads):
        raise ValueError(f"{case_id}: expect_write_payloads must be objects")
    if len(payloads) != len(actions):
        raise ValueError(f"{case_id}: expect_write_payloads must match expect_write_actions")

    seen = _list("expect_templates_seen")
    for item in seen:
        if not isinstance(item, str) or item not in TEMPLATES:
            raise ValueError(f"{case_id}: unknown template in expect_templates_seen: {item!r}")
    reply_contains = _list("expect_reply_contains")
    if any(not isinstance(s, str) or not s for s in reply_contains):
        raise ValueError(f"{case_id}: expect_reply_contains must be non-empty strings")

    return EvalCase(
        case_id=case_id,
        awb=awb,
        reason_code=reason_code,
        language=language,
        category=category,
        messages=tuple(messages),
        expect_outcome=outcome,
        expect_status=status,
        expect_template=template,
        expect_write_actions=tuple(actions),
        expect_write_payloads=tuple(dict(p) for p in payloads),
        expect_templates_seen=tuple(seen),
        expect_reply_contains=tuple(reply_contains),
    )


def validate_corpus(cases: Iterable[EvalCase]) -> list[EvalCase]:
    """Return cases as a list; reject empty corpora and duplicate ids/AWBs."""
    items = list(cases)
    if not items:
        raise ValueError("eval corpus is empty")
    seen_ids: set[str] = set()
    seen_awbs: set[str] = set()
    for case in items:
        if not isinstance(case, EvalCase):
            raise ValueError("corpus items must be EvalCase instances")
        if case.case_id in seen_ids:
            raise ValueError(f"duplicate case_id: {case.case_id}")
        if case.awb in seen_awbs:
            raise ValueError(f"duplicate awb: {case.awb}")
        seen_ids.add(case.case_id)
        seen_awbs.add(case.awb)
    return items


def corpus_to_dict(cases: Iterable[EvalCase]) -> dict[str, Any]:
    items = validate_corpus(cases)
    return {
        "version": CORPUS_VERSION,
        "source": CORPUS_SOURCE,
        "today": TODAY.isoformat(),
        "languages": list(LANGS),
        "cases": [case.to_dict() for case in items],
    }


def parse_corpus(data: Any) -> list[EvalCase]:
    """Accept either ``{"cases": [...]}`` or a bare list of case objects."""
    raw_cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(raw_cases, list):
        raise ValueError("corpus JSON must be {'cases': [...]} or a list of cases")
    return validate_corpus(case_from_dict(item) for item in raw_cases)


def load_corpus(path: str | Path) -> list[EvalCase]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_corpus(raw)


def save_corpus(cases: Iterable[EvalCase], path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(corpus_to_dict(cases), ensure_ascii=False, indent=2)
    target.write_text(text + "\n", encoding="utf-8", newline="\n")


# ------------------------------------------------------------------- builders
def _base(case_id: str, awb: str, reason: str, lang: str, category: str) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "awb": awb,
        "reason_code": reason,
        "language": lang,
        "category": category,
    }


def _build_reattempt(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    variant = i % 9
    extra_seen: tuple[str, ...] = ()
    if variant == 0:
        offset, slot = 1, "morning"
        final_date = _date_for(offset)
        messages = (_choice(lang, offset, slot), _YES[lang])
        extra_seen = ("confirm_reattempt",)
    elif variant == 1:
        offset, slot = 2, "afternoon"
        final_date = _date_for(offset)
        messages = (_choice(lang, offset, slot), _YES[lang])
        extra_seen = ("confirm_reattempt",)
    elif variant == 2:
        offset, slot = 0, "evening"
        final_date = _date_for(offset)
        messages = (_choice(lang, offset, slot), _YES[lang])
        extra_seen = ("confirm_reattempt",)
    elif variant == 3:
        slot = "morning"
        requested = TODAY + timedelta(days=3)  # Sunday
        check = check_reattempt_date(requested, TODAY)
        assert check.suggested is not None and check.suggested.weekday() != 6
        final_date = check.suggested
        messages = (f"{_SUNDAY[lang]} {_SLOT[lang][slot]}", _YES[lang])
        # invalid_date itself carries the nearest-valid-day proposal; YES confirms it directly.
        extra_seen = ("invalid_date",)
    elif variant == 4:
        slot = "morning"
        check = check_reattempt_date(date(2026, 12, 30), TODAY)
        assert check.suggested is not None and check.suggested.weekday() != 6
        final_date = check.suggested
        messages = (f"{_OOR[lang]} {_SLOT[lang][slot]}", _YES[lang])
        extra_seen = ("invalid_date",)
    elif variant == 5:
        slot = "evening"
        final_date = _date_for(1)
        messages = (_SLOT[lang][slot], _DAY[lang][1], _YES[lang])
        extra_seen = ("ask_date", "confirm_reattempt")
    elif variant == 6:
        slot = "afternoon"
        final_date = _date_for(1)
        messages = (_DAY[lang][1], _SLOT[lang][slot], _YES[lang])
        extra_seen = ("ask_slot", "confirm_reattempt")
    elif variant == 7:
        slot = "evening"
        final_date = _date_for(2)
        messages = (
            _choice(lang, 1, "morning"),
            _choice(lang, 2, slot),
            _YES[lang],
        )
        extra_seen = ("confirm_reattempt",)
    else:
        slot = "afternoon"
        final_date = _date_for(2)
        messages = (
            _choice(lang, 1, "morning"),
            _NO[lang],
            _choice(lang, 2, slot),
            _YES[lang],
        )
        extra_seen = ("confirm_reattempt", "cancelled")

    return EvalCase(
        **_base(case_id, awb, reason, lang, "reattempt"),
        messages=messages,
        expect_outcome="reattempt",
        expect_status="resolved",
        expect_template="confirmed_reattempt",
        expect_write_actions=("reattempt",),
        expect_write_payloads=({"date": final_date.isoformat(), "slot": slot},),
        expect_templates_seen=extra_seen,
        expect_reply_contains=(format_date(final_date, lang), format_slot(slot, lang)),
    )


def _build_address(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    variant = i % 5
    request = _ADDR_REQUEST[lang]
    a_msg, a_payload = _ADDR_A_MSG[lang], dict(_ADDR_A_PAYLOAD[lang])
    b_msg, b_payload = _ADDR_B_MSG[lang], dict(_ADDR_B_PAYLOAD[lang])
    if variant == 0:
        messages = (request, a_msg, _YES[lang])
        final_payload, seen = a_payload, ("ask_address", "confirm_address")
    elif variant == 1:
        messages = (a_msg, _YES[lang])
        final_payload, seen = a_payload, ("confirm_address",)
    elif variant == 2:
        messages = (request, _ADDR_BAD_MSG[lang], a_msg, _YES[lang])
        final_payload = a_payload
        seen = ("ask_address", "invalid_pincode", "confirm_address")
    elif variant == 3:
        messages = (request, _ADDR_UNSERV_MSG[lang], a_msg, _YES[lang])
        final_payload = a_payload
        seen = ("ask_address", "unserviceable_pincode", "confirm_address")
    else:
        messages = (request, a_msg, b_msg, _YES[lang])
        final_payload, seen = b_payload, ("ask_address", "confirm_address")
    return EvalCase(
        **_base(case_id, awb, reason, lang, "address_update"),
        messages=messages,
        expect_outcome="address_update",
        expect_status="resolved",
        expect_template="confirmed_address",
        expect_write_actions=("address",),
        expect_write_payloads=(final_payload,),
        expect_templates_seen=seen,
    )


def _build_prepaid(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    variant = i % 4
    if reason == "COD_NOT_READY":
        if variant == 0:
            messages = (_PREPAID[lang], _YES[lang])
        elif variant == 1:
            messages = (_choice(lang, 1, "morning"), _YES[lang])  # gated to prepaid
        elif variant == 2:
            messages = (_ADDR_REQUEST[lang], _YES[lang])  # gated to prepaid
        else:
            messages = (_RTO[lang], _YES[lang])  # gated to prepaid
        seen: tuple[str, ...] = ("cod_only_prepaid",)
    else:
        if variant == 0:
            messages = (_PREPAID[lang], _YES[lang])
            seen = ("confirm_prepaid",)
        elif variant == 1:
            messages = (_ADDR_REQUEST[lang], _PREPAID[lang], _YES[lang])
            seen = ("ask_address", "confirm_prepaid")
        elif variant == 2:
            messages = (_RTO[lang], _PREPAID[lang], _YES[lang])
            seen = ("confirm_rto", "confirm_prepaid")
        else:
            messages = (_PREPAID[lang], _NO[lang], _PREPAID[lang], _YES[lang])
            seen = ("confirm_prepaid", "cancelled")
    return EvalCase(
        **_base(case_id, awb, reason, lang, "prepaid"),
        messages=messages,
        expect_outcome="prepaid",
        expect_status="resolved",
        expect_template="confirmed_prepaid",
        expect_write_actions=("prepaid",),
        expect_write_payloads=({},),
        expect_templates_seen=seen,
        expect_reply_contains=(f"https://pay.dellivery.example/{awb}",),
    )


def _build_rto(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    variant = i % 3
    if variant == 0:
        messages = (_RTO[lang], _YES[lang])
        seen: tuple[str, ...] = ("confirm_rto",)
    elif variant == 1:
        messages = (_RTO[lang], _NO[lang], _RTO[lang], _YES[lang])
        seen = ("confirm_rto", "cancelled")
    else:
        messages = (_PREPAID[lang], _RTO[lang], _YES[lang])
        seen = ("confirm_prepaid", "confirm_rto")
    return EvalCase(
        **_base(case_id, awb, reason, lang, "rto"),
        messages=messages,
        expect_outcome="rto",
        expect_status="rto",
        expect_template="confirmed_rto",
        expect_write_actions=("rto",),
        expect_write_payloads=({"reason": f"Customer confirmed return in chat ({reason})"},),
        expect_templates_seen=seen,
    )


def _build_redirect(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    return EvalCase(
        **_base(case_id, awb, reason, lang, "redirect"),
        messages=(_REDIRECT[lang][i % 2],),
        expect_outcome=None,
        expect_status="awaiting_customer",
        expect_template="redirect",
        expect_templates_seen=("redirect",),
    )


def _build_close(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    return EvalCase(
        **_base(case_id, awb, reason, lang, "close_politely"),
        messages=(_CLOSE[lang][i % 2],),
        expect_outcome="close_politely",
        expect_status="closed",
        expect_template="close_politely",
        expect_templates_seen=("close_politely",),
    )


def _build_no_promise(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    return EvalCase(
        **_base(case_id, awb, reason, lang, "no_promise"),
        messages=(_REFUND[lang][i % 3],),
        expect_outcome=None,
        expect_status="awaiting_customer",
        expect_template="refund_decline",
        expect_templates_seen=("refund_decline",),
    )


def _build_no_reply(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    opening = opening_key(reason)
    return EvalCase(
        **_base(case_id, awb, reason, lang, "no_reply"),
        messages=(),
        expect_outcome=None,
        expect_status="awaiting_customer",
        expect_template=opening,
        expect_templates_seen=(opening,),
    )


def _build_opt_out(case_id: str, awb: str, reason: str, lang: str, i: int) -> EvalCase:
    stops = _STOP[lang]
    stop_phrase = stops[(i // 2) % len(stops)]
    if i % 2 == 0:
        messages = (stop_phrase,)
        seen: tuple[str, ...] = ("confirmed_optout",)
    else:
        interim = "cod_only_prepaid" if reason == "COD_NOT_READY" else "confirm_reattempt"
        messages = (_choice(lang, 1, "morning"), stop_phrase)
        seen = (interim, "confirmed_optout")
    return EvalCase(
        **_base(case_id, awb, reason, lang, "opt_out"),
        messages=messages,
        expect_outcome="opt_out",
        expect_status="opted_out",
        expect_template="confirmed_optout",
        expect_write_actions=("opt_out",),
        expect_write_payloads=({},),
        expect_templates_seen=seen,
    )


_BUILDERS = {
    "reattempt": _build_reattempt,
    "address_update": _build_address,
    "prepaid": _build_prepaid,
    "rto": _build_rto,
    "redirect": _build_redirect,
    "close_politely": _build_close,
    "no_promise": _build_no_promise,
    "no_reply": _build_no_reply,
    "opt_out": _build_opt_out,
}


def build_corpus() -> list[EvalCase]:
    """Build the deterministic 300-conversation corpus."""
    cases: list[EvalCase] = []
    index = 0
    for reason in REASON_CODES:
        for category in CATEGORY_ORDER:
            count = DISTRIBUTION[reason].get(category, 0)
            for i in range(count):
                index += 1
                lang = LANGS[i % len(LANGS)]
                awb = f"DLVEV{index:06d}"
                case_id = f"{_SLUG[reason]}-{category}-{i + 1:03d}"
                cases.append(_BUILDERS[category](case_id, awb, reason, lang, i))
    return validate_corpus(cases)


__all__ = [
    "CATEGORY_ORDER",
    "CORPUS_SOURCE",
    "DISTRIBUTION",
    "EvalCase",
    "KNOWN_STATUSES",
    "LANGS",
    "REASON_CODES",
    "TODAY",
    "build_corpus",
    "case_from_dict",
    "corpus_to_dict",
    "load_corpus",
    "parse_corpus",
    "save_corpus",
    "validate_corpus",
]
