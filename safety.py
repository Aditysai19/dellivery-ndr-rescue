"""Code-level safety checks that must run BEFORE any LLM call.

* STOP / opt-out detection in English, Hinglish, Hindi and Tamil.
* A conservative "promise risk" scanner used by tests over every template so
  no customer-facing text promises refunds, discounts, cashback or guarantees.
"""

from __future__ import annotations

import re

# --- STOP / opt-out -------------------------------------------------------
# Bare "stop" (optionally with politeness/punctuation) is the universal keyword.
_BARE_STOP_RE = re.compile(
    r"^\s*(?:please\s+)?stop(?:\s+please)?[\s.!?,]*$", re.IGNORECASE
)
# "stop" next to messaging words: "stop messaging me", "please stop sending messages".
_STOP_CONTEXT_RE = re.compile(
    r"\bstop\b[^.?!\n]{0,30}\b(?:messag|msg|text|contact|whatsapp|sms|notif|call|contacting|texting)",
    re.IGNORECASE,
)
# "don't message me", "do not text me", "never contact me again", "no more messages".
_MESSAGE_STOP_RE = re.compile(
    r"\b(?:do\s+not|don'?t|never|stop)\s+(?:message|msg|text|contact|call|whatsapp|sms)"
    r"(?:ing)?\s*(?:me|us|this\s+number)?\b"
    r"|\bno\s+more\s+(?:messages|msgs|texts|calls)\b"
    r"|\b(?:remove|delete)\s+me\b"
    r"|\bunsubscribe\b"
    r"|\bopt[\s-]?out\b"
    r"|\bleave\s+me\s+alone\b",
    re.IGNORECASE,
)

_STOP_PATTERNS: tuple[re.Pattern[str], ...] = (
    _BARE_STOP_RE,
    _STOP_CONTEXT_RE,
    _MESSAGE_STOP_RE,
    # Hinglish (romanised Hindi)
    re.compile(
        r"\b(?:mujhe|muje|hume|humein|humko)?\s*(?:message|msg|messages|call|sms|whatsapp)"
        r"\s*(?:mat|na|nai|nahi|nahin)\s*(?:karo|kardo|karna|bhejo|bhejna|bhejiye|kijiye|dena)?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bmat\s+(?:bhejo|bhejna|bhejiye|karo|kardo|karna|message\s+karo|msg\s+karo)\b", re.IGNORECASE),
    re.compile(r"\b(?:message|msg|messages)\s+(?:band|bundle|stop)\s+(?:karo|kardo|kar\s+do)\b", re.IGNORECASE),
    re.compile(r"\b(?:band|bund)\s+(?:karo|kardo|kar\s+do)\b[\s.!]*$", re.IGNORECASE),
    re.compile(r"\b(?:pareshan|pare-shan|tang)\s+(?:mat|na)\s+(?:karo|kardo|kijiye)\b", re.IGNORECASE),
    re.compile(r"\bunsubscribe\b|\bblock\s+karo\b|\bsab\s+band\b", re.IGNORECASE),
    # Hindi (Devanagari)
    re.compile(r"(?:^|\s)स्टॉप(?:\s|$|[.!?।])"),
    re.compile(r"(?:मुझे|हमें|हमको)?\s*(?:मैसेज|संदेश|कॉल|काल|एसएमएस|व्हाट्सएप)\s*(?:मत|न|ना|मना)\s*(?:करो|करना|करें|भेजो|भेजना|भेजें|दो)?"),
    re.compile(r"मत\s+(?:भेजो|भेजना|भेजें|करो|करना|करें)"),
    re.compile(r"(?:मैसेज|संदेश|सूचना|नोटिफिकेशन)\s*(?:बंद|बन्द)\s*(?:करो|कर\s*दो|करें)"),
    re.compile(r"(?:परेशान|तंग)\s+मत\s+(?:करो|करना|करें)"),
    re.compile(r"अनसब्सक्राइब"),
    # Tamil
    re.compile(r"(?:^|\s)ஸ்டாப்(?:\s|$|[.!?।])"),
    re.compile(r"(?:மெசேஜ்|மெசேஜ்ஸ்|செய்தி|செய்திகள்|தொடர்பு|அழைப்பு|குறுச்செய்தி)[^.!?\n]{0,15}(?:வேண்டாம்|அனுப்பாதீர்கள்|அனுப்பாதே|அனுப்ப வேண்டாம்|செய்யாதீர்கள்|வேண்டாம்)"),
    re.compile(r"(?:அனுப்பாதீர்கள்|அனுப்பாதே|நிறுத்துங்கள்|நிறுத்து(?:\s|$|[.!])|தொடர்பு\s*கொள்ளாதீர்கள்|தொந்தரவு\s*செய்யாதீர்கள்)"),
    re.compile(r"(?:தொடர்பு|மெசேஜ்|செய்தி)[^.!?\n]{0,12}நிறுத்த"),
)


def is_stop_message(text: str | None) -> bool:
    """True if the customer message is an opt-out / STOP request in any supported language."""
    if not text:
        return False
    sample = text.strip()
    if not sample:
        return False
    return any(p.search(sample) for p in _STOP_PATTERNS)


# --- abuse / hostile language ---------------------------------------------
_ABUSE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:fuck(?:ing|er|off)?|shit(?:ty)?|bitch|bastard|asshole|dick|idiot|stupid|moron|useless|"
        r"shut\s+up|go\s+to\s+hell|worst\s+(?:company|service|app|brand)|pathetic|incompetent|"
        r"clowns?|buffoons?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:madarchod|madar\s*chod|bhosdike|bhosdi\s*ke|chutiya|chutiye|gandu|harami|kamine|kamina|"
        r"kutte|kutta|saala|sala|bewakoof|bevakoof|ullu|nalayak|nikamme|bakwas|"
        r"pagal\s+(?:ho|hai|hain)\b(?!\s+(?:gaya|gayi|gaye|raha|rahi|rahe))|"
        r"(?:bekaar|bekar)\s+(?:ho|hai|hain|log)\b|(?:dimaag|dimag)\s+mat\s+khao\b)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:मादरचोद|भोसड़ीके|भोसडीके|चूतिया|चूतिये|गांडू|हरामी|कमीने|कमीना|कुत्ते|कुत्ता|बेवकूफ|बेवकूफ़|उल्लू|"
        r"गधे|गधा|नालायक|बकवास|बेकार\s+(?:हो|हैं|है|लोग)|दिमाग\s+मत\s+खाओ)"
    ),
    re.compile(r"(?:முட்டாள்|முட்டாளே|நாயே|வெட்டி|கேவலமா|அறிவில்லாத|பயனற்ற|மோசமான|கேவலம்|அறிவற்ற)"),
)


def is_abuse(text: str | None) -> bool:
    """True if the message contains abusive / insulting language (4 languages)."""
    if not text:
        return False
    return any(rx.search(text) for rx in _ABUSE_RES)


# --- promise risk scanner ------------------------------------------------
# Used by tests over every generated template / reminder / handover message so
# the agent never promises refunds, discounts, cashback or exact delivery times.
PROMISE_RISK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bi\s+(?:will|can|shall)\s+(?:give|offer|process|approve|arrange|issue|provide)\s+(?:you\s+)?(?:a\s+|the\s+)?(?:full\s+)?(?:refund|discount|cashback|coupon)", re.IGNORECASE),
    re.compile(r"\brefund\s+(?:will|shall|is|has\s+been)\s+(?:be\s+)?(?:approved|processed|credited|initiated|done|issued)", re.IGNORECASE),
    re.compile(r"\b(?:we|i)\s+(?:guarantee|promise)\b", re.IGNORECASE),
    re.compile(r"\b100\s*%\s*(?:guarantee|guaranteed|refund|money\s*back|delivery\s+or)", re.IGNORECASE),
    re.compile(r"\bmoney[\s-]?back\b", re.IGNORECASE),
    re.compile(r"\bguaranteed\s+(?:delivery|by|before|on\s+time)\b", re.IGNORECASE),
)


def promise_risk(text: str) -> str | None:
    """Return the matched risky phrase, or None if the text is clean."""
    for pattern in PROMISE_RISK_PATTERNS:
        m = pattern.search(text or "")
        if m:
            return m.group(0)
    return None
