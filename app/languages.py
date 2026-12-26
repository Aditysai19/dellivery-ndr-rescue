"""Language codes, preference normalization and cheap script-based detection.

Supported conversation languages: en, hinglish, hi (Devanagari), ta (Tamil).
The customer-facing reply templates are code-owned (see app/templates.py); the
language only selects which template set is used.
"""

from __future__ import annotations

import re

LANGS: tuple[str, ...] = ("en", "hinglish", "hi", "ta")
DEFAULT_LANG = "en"

_ALIASES = {
    "en": "en", "english": "en", "eng": "en",
    "hi": "hi", "hindi": "hi", "hin": "hi",
    "ta": "ta", "tamil": "ta", "tam": "ta",
    "hinglish": "hinglish", "hi-en": "hinglish", "roman-hindi": "hinglish",
    "romanhindi": "hinglish", "roman": "hinglish", "hindi-english": "hinglish",
}

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")
_LATIN_RE = re.compile(r"[A-Za-z]")

# Tokens that strongly indicate romanised Hindi (Hinglish). Kept free of words
# that are also ordinary English so an English "ok please schedule" stays "en".
_HINGLISH_MARKERS = {
    "kal", "parso", "parson", "aaj", "aj", "karo", "kardo", "karna", "karna", "kar",
    "kijiye", "dijiye", "chahiye", "nahi", "nahin", "nhi", "haan", "han", "hanji",
    "mera", "meri", "mujhe", "muje", "aap", "aapka", "aapki", "aapke", "kripya",
    "kirpya", "subah", "savere", "shaam", "sham", "dopahar", "dopehar", "bhejo",
    "bhejiye", "bhejna", "bhej", "wala", "wali", "wapis", "wapas", "paisa", "paise",
    "ghar", "mein", "theek", "thik", "accha", "acha", "achha", "mat", "abhi", "baad",
    "tum", "tumhara", "tumhari", "hoon", "hoga", "hogi", "kaise", "kyun", "kahan",
    "kab", "batao", "bataiye", "milega", "milegi", "karwana", "badalna", "badal",
    "badlo", "naya", "nayi", "purana", "jaldi", "thoda", "zara", "yaar", "bhai",
    "suniye", "suno", "dekho", "dijiye", "chalu", "chhod", "chhodo", "hum", "humein",
    "hume", "apna", "apni", "apne", "phir", "fir", "dobara", "wapasi", "dijiye",
    "pahunchna", "pahunch", "pahuncha", "dena", "dedo", "de", "do", "ho", "hai",
    "hain", "ka", "ki", "ke", "ko", "se", "pe", "par", "tak", "aur", "ya", "toh",
    "to", "bhi", "kuch", "koi", "sab", "log", "baat", "baar", "din", "samay",
    "time", "tarikh", "date", "pincode", "address", "pata", "link", "payment",
    "online", "prepaid", "cash", "courier", "delivery", "order", "cancel", "refund",
    "deliver", "ghar", "dukaan", "dukan", "mandir", "mandir", "school", "temple",
}
# Words above that also exist in English are only weak evidence; remove them.
_HINGLISH_MARKERS -= {
    "time", "date", "pincode", "address", "link", "payment", "online", "prepaid",
    "cash", "courier", "delivery", "order", "cancel", "refund", "deliver", "school",
    "temple", "do", "ho", "hai", "ka", "ki", "ke", "ko", "se", "pe", "par", "tak",
    "aur", "ya", "to", "bhi", "kuch", "koi", "sab", "log", "baat", "baar", "din",
    "kar", "par", "mat", "aaj", "kab",
}
# Very common Hinglish tokens that are unambiguous even when short.
_HINGLISH_STRONG = {
    "kal", "parso", "parson", "aaj", "karo", "kardo", "karna", "dijiye", "chahiye",
    "nahi", "nahin", "nhi", "haan", "hanji", "mujhe", "muje", "aapka", "aapki",
    "aapke", "kripya", "subah", "savere", "shaam", "sham", "dopahar", "bhejo",
    "bhejiye", "wapis", "wapas", "paise", "paisa", "ghar", "mein", "theek", "thik",
    "accha", "acha", "achha", "abhi", "tumhara", "tumhari", "hoon", "milega",
    "milegi", "batao", "bataiye", "badlo", "badalna", "karwana", "chhodo", "humein",
    "dobara", "pahunchna", "pahunch", "suniye", "dijiye", "han", "kijiye", "dedo",
    "hoga", "hogi", "kahan", "kyun", "jaldi", "yaar", "bhai", "naya", "nayi",
    "mera", "meri", "galat", "aayega", "aayegi",
}
# Plain English signals used only to switch a Hinglish thread back to English.
# Deliberately excludes short ambiguous replies like "ok", "yes", "no", "hi".
_ENGLISH_STRONG = {
    "the", "please", "want", "need", "my", "your", "is", "are", "was", "were",
    "can", "could", "would", "should", "tomorrow", "today", "morning", "afternoon",
    "evening", "what", "when", "where", "which", "how", "this", "that", "have",
    "has", "does", "don't", "dont", "already", "delivered", "received", "wrong",
    "kindly", "with", "and", "from", "about", "because",
}

_WORD_RE = re.compile(r"[A-Za-z]+")


def normalize_language(value: str | None) -> str | None:
    """Map a client-provided language code/name to one of LANGS (or None)."""
    if not value:
        return None
    key = str(value).strip().lower().replace("_", "-")
    if key in _ALIASES:
        return _ALIASES[key]
    base = key.split("-", 1)[0]
    return _ALIASES.get(base)


def has_devanagari(text: str) -> bool:
    return len(_DEVANAGARI_RE.findall(text or "")) >= 2


def has_tamil(text: str) -> bool:
    return len(_TAMIL_RE.findall(text or "")) >= 2


def detect_language_hint(text: str) -> str | None:
    """Cheap script/lexicon hint from the customer's message (None = keep current)."""
    if not text:
        return None
    if has_devanagari(text):
        return "hi"
    if has_tamil(text):
        return "ta"
    words = [w.lower() for w in _WORD_RE.findall(text)]
    if any(w in _HINGLISH_STRONG for w in words):
        return "hinglish"
    strong_count = sum(1 for w in words if w in _HINGLISH_MARKERS)
    if strong_count >= 2 and any(_LATIN_RE.match(w) for w in words):
        # e.g. "mera order kal aa sakta hai" style sentences made only of weak markers
        return "hinglish"
    if any(w in _ENGLISH_STRONG for w in words):
        return "en"
    return None


def choose_next_language(current: str, hint: str | None, *, preferred: bool) -> str:
    """Decide the conversation language after seeing a customer message.

    * Devanagari / Tamil script always wins (the customer clearly writes in it).
    * Hinglish hint switches en <-> hinglish unless the NDR explicitly pinned a
      language from the customer profile.
    * hi/ta never get downgraded by a Latin-script message.
    """
    if hint in ("hi", "ta"):
        return hint
    if hint == "hinglish":
        if preferred:
            return current
        if current in ("en", "hinglish"):
            return "hinglish"
        return current
    if hint == "en":
        # An explicit English message after Devanagari/Tamil switches back to English.
        if current in ("hi", "ta"):
            return "en"
        if preferred:
            return current
        if current in ("en", "hinglish"):
            return "en"
        return current
    return current
