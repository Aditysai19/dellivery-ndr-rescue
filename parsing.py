"""Deterministic local parsing: dates/slots in 4 languages and postal addresses.

These regexes are the code-owned safety net:
* the LLM may return day_offset / slot, but these parsers also read the raw text
  ("kal", "parso", "subah", "शाम", "நாளை", "25 Dec", ...) and the agent trusts
  the local result for calendar arithmetic;
* addresses are always parsed locally (line1, landmark, pincode, optional city)
  so the LLM never has to see or reproduce address text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .languages import normalize_language  # noqa: F401  (re-export convenience)
from .rules import is_valid_slot
from .safety import is_stop_message  # noqa: F401  (re-export convenience)

# --------------------------------------------------------------------------
# Date / slot vocabularies
# --------------------------------------------------------------------------

_DAY_AFTER_PHRASES = (
    "day after tomorrow", "naalai marunaal", "naalai marunal", "naalaikku marunaal",
    "நாளை மறுநாள்", "நாளைமறுநாள்", "நாளை மறு நாள்",
    "parso", "parson", "परसों",
)
_TOMORROW_PHRASES = (
    "tomorrow", "naalaikku", "naalai", "nalai", "நாளைக்கு", "நாளை", "कल", "kal",
)
_TODAY_PHRASES = (
    "today", "inniki", "innaiku", "இன்னைக்கு", "இன்றே", "இன்று", "आज", "aaj", "aj",
)
_NEXT_WEEK_PHRASES = (
    "next week", "agle hafte", "agle hafta", "अगले हफ्ते", "अगले सप्ताह",
    "அடுத்த வாரம்", "அடுத்தவாரம்",
)
_DAYS_AHEAD_RES = (
    re.compile(r"\bin\s+(\d{1,2})\s+days?\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s+days?\s+(?:from\s+now|later|baad|after)\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s+din\s+(?:baad|mein|me)\b", re.IGNORECASE),
    re.compile(r"(\d{1,2})\s+दिन\s+(?:बाद|में)"),
    re.compile(r"(\d{1,2})\s+நாட்களில்|(\d{1,2})\s+நாள்\s*(?:கழித்து|பிறகு)"),
)

_SLOT_WORDS: dict[str, tuple[str, ...]] = {
    "morning": (
        "morning", "subah", "subeh", "savere", "sawere", "सुबह", "सवेरे",
        "காலை", "காலையில்", "காலைப்", "am",
    ),
    "afternoon": (
        "afternoon", "dopahar", "dopehar", "dopahr", "दोपहर", "மதியம்",
        "மத்தியானம்", "pm",
    ),
    "evening": (
        "evening", "shaam", "sham", "shyaam", "सायं", "शाम", "மாலை",
        "சாயங்காலம்", "சாயந்திரம்", "night", "tonight", "raat", "रात", "இரவு",
    ),
}

_ASAP_PHRASES = (
    "as soon as possible", "asap", "at the earliest", "jaldi se", "jaldi", "जल्दी",
    "जल्द से जल्द", "சீக்கிரம்", "விரைவில்",
)

# Delivery slots have no night option: "night" is treated as a request for the
# evening slot (mapped above), so customers are never asked twice.

_WEEKDAYS: dict[int, tuple[str, ...]] = {
    0: ("monday", "somvar", "somwar", "सोमवार", "திங்கட்கிழமை", "திங்கள்"),
    1: ("tuesday", "mangalvar", "mangalwar", "मंगलवार", "செவ்வாய்க்கிழமை", "செவ்வாய்"),
    2: ("wednesday", "budhvar", "budhwar", "बुधवार", "புதன்கிழமை", "புதன்"),
    3: ("thursday", "guruvar", "guruwar", "veeravar", "गुरुवार", "बृहस्पतिवार", "வியாழக்கிழமை", "வியாழன்"),
    4: ("friday", "shukravar", "shukrawar", "शुक्रवार", "வெள்ளிக்கிழமை", "வெள்ளி"),
    5: ("saturday", "shanivar", "shanivaar", "शनिवार", "சனிக்கிழமை", "சனி"),
    6: ("sunday", "ravivar", "raviwar", "इतवार", "रविवार", "ஞாயிற்றுக்கிழமை", "ஞாயிறு"),
}

_MONTHS: dict[int, tuple[str, ...]] = {
    1: ("january", "jan", "जनवरी", "ஜனவரி"),
    2: ("february", "feb", "फरवरी", "பிப்ரவரி"),
    3: ("march", "mar", "मार्च", "மார்ச்"),
    4: ("april", "apr", "अप्रैल", "ஏப்ரல்"),
    5: ("may", "मई", "மே"),
    6: ("june", "jun", "जून", "ஜூன்"),
    7: ("july", "jul", "जुलाई", "ஜூலை"),
    8: ("august", "aug", "अगस्त", "ஆகஸ்ட்"),
    9: ("september", "sep", "sept", "सितंबर", "செப்டம்பர்"),
    10: ("october", "oct", "अक्टूबर", "அக்டோபர்"),
    11: ("november", "nov", "नवंबर", "நவம்பர்"),
    12: ("december", "dec", "दिसंबर", "திசம்பர்", "டிசம்பர்"),
}


def _is_latin_phrase(phrase: str) -> bool:
    return all(ord(ch) < 128 for ch in phrase)


def _contains_phrase(text: str, phrase: str) -> bool:
    """Word-boundary match for Latin phrases, substring match for Indic scripts."""
    if _is_latin_phrase(phrase):
        return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None
    return phrase in text


def _blank_phrase(text: str, phrase: str) -> str:
    """Remove a matched phrase so longer phrases are not double-counted."""
    if _is_latin_phrase(phrase):
        return re.sub(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", " ", text)
    return text.replace(phrase, " ")


@dataclass(frozen=True)
class ChoiceParse:
    day_offset: int | None = None
    explicit_date: date | None = None
    slot: str | None = None
    ambiguous_date: bool = False
    ambiguous_slot: bool = False

    def offset_from(self, today: date) -> int | None:
        if self.explicit_date is not None:
            return (self.explicit_date - today).days
        return self.day_offset


def _parse_explicit_date(lower: str, today: date) -> date | None:
    # ISO: 2026-12-25
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", lower)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    # DD/MM/YYYY or DD-MM-YYYY or DD.MM.YYYY
    m = re.search(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b", lower)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, mo, d)
        except ValueError:
            pass
    # DD/MM (current year, or next year if clearly in the past)
    m = re.search(r"\b(\d{1,2})[/\-](\d{1,2})\b", lower)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        if 1 <= d <= 31 and 1 <= mo <= 12:
            try:
                candidate = date(today.year, mo, d)
            except ValueError:
                candidate = None
            if candidate is not None:
                if (candidate - today).days < -60:
                    try:
                        candidate = date(today.year + 1, mo, d)
                    except ValueError:
                        candidate = None
                if candidate is not None:
                    return candidate
    # "25 December" / "December 25" / "25 दिसंबर" / "25 டிசம்பர்"
    for month, names in _MONTHS.items():
        for name in names:
            if _is_latin_phrase(name):
                pat_before = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{re.escape(name)}\b", lower)
                pat_after = re.search(rf"\b{re.escape(name)}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", lower)
            else:
                pat_before = re.search(rf"(\d{{1,2}})\s*(?:तारीख|तारीख़)?\s*{re.escape(name)}", lower) \
                    if not any("\u0B80" <= ch <= "\u0BFF" for ch in name) else None
                pat_after = None
                if pat_before is None:
                    # Indic month names: number adjacent to month name in either order
                    m2 = re.search(rf"(\d{{1,2}})[^\d]{{0,6}}{re.escape(name)}|{re.escape(name)}[^\d]{{0,6}}(\d{{1,2}})", lower)
                    day_num = (m2.group(1) or m2.group(2)) if m2 else None
                    if day_num:
                        try:
                            candidate = date(today.year, month, int(day_num))
                        except ValueError:
                            candidate = None
                        if candidate is not None:
                            if (candidate - today).days < -60:
                                candidate = date(today.year + 1, month, int(day_num))
                            return candidate
                    continue
            m = pat_before or pat_after
            if m:
                try:
                    candidate = date(today.year, month, int(m.group(1)))
                except ValueError:
                    candidate = None
                if candidate is not None:
                    if (candidate - today).days < -60:
                        try:
                            candidate = date(today.year + 1, month, int(m.group(1)))
                        except ValueError:
                            candidate = None
                    if candidate is not None:
                        return candidate
    return None


def parse_choice(text: str | None, today: date) -> ChoiceParse:
    """Extract a requested delivery day (as offset from `today`) and/or a slot."""
    if not text:
        return ChoiceParse()
    raw = text.strip()
    lower = raw.lower()

    # --- slot candidates ---------------------------------------------------
    slot_hits: list[str] = []
    for slot, words in _SLOT_WORDS.items():
        for w in words:
            if _is_latin_phrase(w):
                # "am"/"pm" must be attached to a number ("10 am"), other words standalone
                if w in ("am", "pm"):
                    hit = re.search(rf"\b\d{{1,2}}(?::\d{{2}})?\s*{w}\b", lower) is not None
                else:
                    hit = _contains_phrase(lower, w)
            else:
                hit = w in raw
            if hit:
                slot_hits.append(slot)
                break
    distinct_slots = sorted(set(slot_hits))
    slot: str | None = distinct_slots[0] if len(distinct_slots) == 1 else None
    ambiguous_slot = len(distinct_slots) > 1
    if slot and not is_valid_slot(slot):  # pragma: no cover - defensive
        slot = None

    # --- explicit dates ------------------------------------------------------
    explicit = _parse_explicit_date(lower, today)
    if explicit is not None:
        return ChoiceParse(
            explicit_date=explicit, slot=slot, ambiguous_slot=ambiguous_slot,
            day_offset=None,
        )

    # --- relative day words --------------------------------------------------
    offsets: set[int] = set()
    work = lower
    for phrase in _DAY_AFTER_PHRASES:
        if _contains_phrase(work, phrase):
            offsets.add(2)
            work = _blank_phrase(work, phrase)
    if re.search(r"\bday\s+after\b", work):
        offsets.add(2)
    for phrase in _TOMORROW_PHRASES:
        if _contains_phrase(work, phrase):
            offsets.add(1)
            work = _blank_phrase(work, phrase)
    for phrase in _TODAY_PHRASES:
        if _contains_phrase(work, phrase):
            offsets.add(0)
            work = _blank_phrase(work, phrase)
    for phrase in _NEXT_WEEK_PHRASES:
        if _contains_phrase(work, phrase):
            offsets.add(7)
    for rx in _DAYS_AHEAD_RES:
        m = rx.search(lower)
        if m:
            num = next((g for g in m.groups() if g), None)
            if num is not None:
                offsets.add(int(num))
    for weekday, names in _WEEKDAYS.items():
        if any(_contains_phrase(lower, n) for n in names):
            offsets.add((weekday - today.weekday()) % 7)
    if not offsets and any(_contains_phrase(lower, p) for p in _ASAP_PHRASES):
        offsets.add(0)

    if len(offsets) == 1:
        return ChoiceParse(day_offset=next(iter(offsets)), slot=slot, ambiguous_slot=ambiguous_slot)
    if len(offsets) > 1:
        return ChoiceParse(ambiguous_date=True, slot=slot, ambiguous_slot=ambiguous_slot)
    return ChoiceParse(slot=slot, ambiguous_slot=ambiguous_slot)


def offset_to_date(offset: int, today: date) -> date:
    return today + timedelta(days=offset)


# --------------------------------------------------------------------------
# Address parsing
# --------------------------------------------------------------------------

_PIN_CONTEXT_RE = re.compile(
    r"(?:pin\s*code|pincode|pin\s*no\.?|pin|zip\s*code|postal\s*code|पिन\s*कोड|पिनकोड|पिन|அஞ்சல்\s*குறியீடு|பின்கோடு|பின்\s*கோடு)"
    r"\s*(?:is|hai|number|no\.?|:|-|–)?\s*(\d{4,8})\b",
    re.IGNORECASE,
)
_STANDALONE_6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_STANDALONE_5_RE = re.compile(r"(?<!\d)(\d{5})(?!\d)")
_STANDALONE_7PLUS_RE = re.compile(r"(?<!\d)(\d{7,12})(?!\d)")

_LANDMARK_PRE = (
    "near", "opposite", "opp", "behind", "beside", "next to", "adjacent to",
    "close to", "in front of", "across from", "landmark", "land mark",
    "लैंडमार्क", "நில அடையாளம்", "அருகில்", "அருகே", "பக்கத்தில்", "எதிரில்", "எதிரே",
)
_LANDMARK_POST = (
    "ke paas", "ke pas", "ke paas mein", "ke samne", "ke saamne", "ke bagal mein",
    "ke bagal", "ke nazdeek", "ke qareeb", "ke paas hi",
    "के पास", "के सामने", "के बगल में", "के बगल", "के नज़दीक", "के नजदीक", "के करीब",
    "அருகில்", "அருகே", "எதிரே", "எதிரில்", "பக்கத்தில்",
)

_ADDRESS_KEYWORDS = (
    "address", "pata", "पता", "मुख्य पता", "मுகவரி", "முகவரி", "flat", "house", "plot",
    "apartment", "apartments", "apt", "building", "floor", "lane", "street", "road",
    "sector", "colony", "nagar", "enclave", "extension", "vihar", "layout", "cross",
    "block", "phase", "tower", "residency", "heights", "gali", "mohalla", "makaan",
    "ghar ka pata", "फ्लैट", "मकान", "प्लॉट", "गली", "सेक्टर", "कॉलोनी", "நகர்",
    "வீதி", "தெரு", "வீடு", "அடுக்குமாடி", "பிளாட்",
)

_INTRO_PATTERNS = (
    r"(?:hi|hello|hey|namaste|namaskar|vanakkam|हैलो|नमस्ते|வணக்கம்)[\s,!.]*",
    # "The address is wrong. It is <line1>" / "This is <line1>" lead-ins.
    r"(?:it\s+is|it's|this\s+is|that\s+is|these\s+are)\s+",
    r"(?:ye|yeh|yah|vah|woh)\s+(?:hai|h)\s+",
    r"(?:यह|ये|वह|वो)\s+(?:है|हैं)\s+",
    r"(?:இது|அது|இவை)\s+",
    r"(?:i\s+(?:want|would\s+like|need)\s+to\s+)?(?:please\s+|kindly\s+)?(?:deliver|send|ship)\s+"
    r"(?:it\s+|my\s+(?:order|parcel|package|shipment)\s+|the\s+(?:order|parcel|package|shipment)\s+)?(?:to|at)\s+",
    r"(?:i\s+(?:want|would\s+like|need)\s+to\s+)?(?:please\s+|kindly\s+)?(?:change|update|modify|correct)\s+"
    r"(?:my\s+|the\s+)?(?:delivery\s+)?address\s*(?:to|is|with)?\s*:?\s*",
    r"(?:my\s+|mera\s+|meri\s+)?(?:new\s+|naya\s+|nayi\s+)?(?:delivery\s+)?address\s*(?:is|hai|:|-)\s*",
    r"(?:naya|nayi|new)\s+(?:address|pata)\s*(?:is|hai|:)?\s*",
    r"(?:mera|meri|hamara|hamari)\s+(?:naya\s+|nayi\s+|new\s+)?(?:address|pata)\s*(?:is|hai|:)?\s*",
    r"(?:yahan|yahaan|yaha)\s+(?:deliver|bhej\s*do|bhejo)\s*:?\s*",
    r"(?:मेरा|मेरी|हमारा|हमारी)\s+(?:नया\s+|नई\s+)?(?:पता|मुख्य\s+पता)\s*(?:है|:)?\s*",
    r"(?:नया\s+|मुख्य\s+)?(?:पता|पते)\s*(?:है|:|-)?\s*",
    r"(?:कृपया\s+)?(?:यहाँ|यहां|यहा)?\s*(?:डिलीवरी|ऑर्डर|सामान)\s*(?:का\s+)?(?:पता|पते)?\s*(?:यहाँ|यहां)?\s*:?\s*",
    r"(?:என்|என்னுடைய)\s*(?:புதிய\s+)?(?:முகவரி|அட்ரஸ்)\s*(?::|என்று)?\s*",
    r"(?:புதிய\s+)?(?:முகவரி|அட்ரஸ்)\s*(?::|என்று)?\s*",
    r"(?:தயவுசெய்து\s+)?(?:இங்கே|இங்கு)\s*(?:டெலிவரி\s*)?(?:செய்யுங்கள்|அனுப்புங்கள்|கொடுங்கள்)\s*:?\s*",
)
_INTRO_RES = tuple(re.compile(r"^\s*(?:" + p + r")", re.IGNORECASE) for p in _INTRO_PATTERNS)
# The address can start mid-sentence after small talk: "என் பெயர் கவ்யா,
# முகவரி: 12, அண்ணா தெரு..." or "Hi, I am Kavya, my address is Flat 302...".
_MID_INTRO_RE = re.compile(
    r"(?:my\s+|mera\s+|meri\s+|naya\s+|nayi\s+|new\s+|मेरा\s+|मेरी\s+|नया\s+|नई\s+|என்\s+|என்னுடைய\s+|புதிய\s+)?"
    r"(?:delivery\s+)?(?:address|pata|पता|मुख्य\s+पता|मेरा\s+पता|முகவரி|அட்ரஸ்)"
    r"\s*(?::|is|hai|என்று)\s*",
    re.IGNORECASE,
)

_AFFIRM_PREFIX_RE = re.compile(
    r"^(?:yes|yeah|yep|ok|okay|sure|haan|han|ha|ji|ji\s+haan|theek|thik|accha|acha|"
    r"हाँ|हां|जी|ठीक|ஆமாம்|ஆமா|சரி)\s*[,!:.\-]+\s*",
    re.IGNORECASE,
)
_TRAILING_FILLER_RE = re.compile(
    r"(?:[\s,;.\-–]*)(?:please|pls|plz|thank\s*you|thanks|thankyou|dhanyavad|dhanyawad|shukriya|"
    r"कृपया|धन्यवाद|शुक्रिया|நன்றி|தயவுசெய்து|india|bharat|भारत|இந்தியா)(?:[\s.!।]*)$",
    re.IGNORECASE,
)
_PIN_PHRASE_STRIP_RE = re.compile(
    r"(?:pin\s*code|pincode|pin\s*no\.?|pin|zip\s*code|postal\s*code|पिन\s*कोड|पिनकोड|पिन|அஞ்சல்\s*குறியீடு|பின்கோடு|பின்கோட்)"
    r"\s*(?:is|hai|number|no\.?|:|-|–)?\s*\d{4,8}",
    re.IGNORECASE,
)
_CITY_RE = re.compile(
    r"(?:city|शहर|நகரம்)\s*(?:is|:|-)?\s*([A-Za-z\u0900-\u097F\u0B80-\u0BFF]+(?:\s+[A-Za-z\u0900-\u097F\u0B80-\u0BFF]+){0,2})",
    re.IGNORECASE,
)
# Common Indian cities (canonical spelling) + spelling variants. Used to pull a
# customer-supplied city out of "..., Pune, 411021" style addresses.
_KNOWN_CITY_ALIASES: dict[str, str] = {
    "mumbai": "Mumbai", "navi mumbai": "Navi Mumbai", "thane": "Thane", "pune": "Pune",
    "nagpur": "Nagpur", "nashik": "Nashik", "aurangabad": "Aurangabad", "solapur": "Solapur",
    "kolhapur": "Kolhapur", "amravati": "Amravati", "nanded": "Nanded", "jalgaon": "Jalgaon",
    "akola": "Akola", "latur": "Latur", "dhule": "Dhule", "delhi": "Delhi",
    "new delhi": "New Delhi", "noida": "Noida", "ghaziabad": "Ghaziabad",
    "faridabad": "Faridabad", "gurugram": "Gurugram", "gurgaon": "Gurugram",
    "bengaluru": "Bengaluru", "bangalore": "Bengaluru", "mysuru": "Mysuru",
    "mysore": "Mysuru", "mangaluru": "Mangaluru", "mangalore": "Mangaluru",
    "hubballi": "Hubballi", "belagavi": "Belagavi", "belgaum": "Belagavi",
    "chennai": "Chennai", "coimbatore": "Coimbatore", "madurai": "Madurai",
    "tiruchirappalli": "Tiruchirappalli", "trichy": "Tiruchirappalli", "salem": "Salem",
    "tiruppur": "Tiruppur", "tirunelveli": "Tirunelveli", "vellore": "Vellore",
    "erode": "Erode", "thoothukudi": "Thoothukudi", "tirupati": "Tirupati",
    "hyderabad": "Hyderabad", "secunderabad": "Secunderabad", "warangal": "Warangal",
    "vijayawada": "Vijayawada", "visakhapatnam": "Visakhapatnam", "vizag": "Visakhapatnam",
    "guntur": "Guntur", "nellore": "Nellore", "kurnool": "Kurnool",
    "kolkata": "Kolkata", "howrah": "Howrah", "durgapur": "Durgapur", "asansol": "Asansol",
    "siliguri": "Siliguri", "bhubaneswar": "Bhubaneswar", "cuttack": "Cuttack",
    "patna": "Patna", "gaya": "Gaya", "ranchi": "Ranchi", "jamshedpur": "Jamshedpur",
    "guwahati": "Guwahati", "bhopal": "Bhopal", "indore": "Indore", "gwalior": "Gwalior",
    "jabalpur": "Jabalpur", "ujjain": "Ujjain", "raipur": "Raipur", "bhilai": "Bhilai",
    "jaipur": "Jaipur", "jodhpur": "Jodhpur", "udaipur": "Udaipur", "kota": "Kota",
    "ajmer": "Ajmer", "bikaner": "Bikaner", "lucknow": "Lucknow", "kanpur": "Kanpur",
    "varanasi": "Varanasi", "prayagraj": "Prayagraj", "allahabad": "Prayagraj",
    "agra": "Agra", "meerut": "Meerut", "bareilly": "Bareilly", "aligarh": "Aligarh",
    "moradabad": "Moradabad", "saharanpur": "Saharanpur", "gorakhpur": "Gorakhpur",
    "jhansi": "Jhansi", "muzaffarnagar": "Muzaffarnagar", "ahmedabad": "Ahmedabad",
    "surat": "Surat", "vadodara": "Vadodara", "baroda": "Vadodara", "rajkot": "Rajkot",
    "bhavnagar": "Bhavnagar", "jamnagar": "Jamnagar", "chandigarh": "Chandigarh",
    "ludhiana": "Ludhiana", "amritsar": "Amritsar", "jalandhar": "Jalandhar",
    "patiala": "Patiala", "jammu": "Jammu", "srinagar": "Srinagar", "dehradun": "Dehradun",
    "kochi": "Kochi", "cochin": "Kochi", "kozhikode": "Kozhikode", "calicut": "Kozhikode",
    "thiruvananthapuram": "Thiruvananthapuram", "trivandrum": "Thiruvananthapuram",
    "kollam": "Kollam", "thrissur": "Thrissur",
}
_LEADING_SEPARATORS = " \t\n,;:-–—./|"
_TRAILING_SEPARATORS = " \t\n,;:-–—./|"
_PHONE_IN_TEXT_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)|(?<!\d)\d{10}(?!\d)"
)
_EMAIL_IN_TEXT_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# Unanchored address intro ("call me on ..., my new address is Flat 302...").
_ANY_ADDRESS_INTRO_RE = re.compile(
    r"(?is)^.*?\b(?:(?:i\s+(?:want|would\s+like|need)\s+to\s+)?(?:please\s+|kindly\s+)?"
    r"(?:change|update|modify|correct)\s+(?:my\s+|the\s+)?(?:delivery\s+)?address\s*(?:to|is|with)?"
    r"|(?:my\s+|mera\s+|meri\s+|hamara\s+|hamari\s+)?(?:new\s+|naya\s+|nayi\s+)?"
    r"(?:delivery\s+)?address\s*(?:is|hai|:|-)?"
    r"|(?:naya|nayi|new)\s+(?:address|pata)\s*(?:is|hai|:)?"
    r"|(?:mera|meri|hamara|hamari)\s+(?:naya\s+|nayi\s+|new\s+)?(?:address|pata)\s*(?:is|hai|:)?)\s*"
)
# Words that describe the *request* or are too generic to be a house/street line
# by themselves ("my address is wrong", "please change my address", "my house").
_GENERIC_LINE1_WORDS = {
    "a", "an", "the", "i", "me", "my", "mine", "we", "our", "you", "your", "is", "are",
    "am", "was", "were", "be", "been", "it", "this", "that", "these", "those", "here",
    "there", "wrong", "incorrect", "correct", "right", "change", "changed", "update",
    "updated", "new", "old", "address", "delivery", "deliver", "deliveries", "order",
    "parcel", "package", "please", "pls", "plz", "kindly", "want", "need", "help",
    "with", "to", "at", "for", "of", "and", "or", "on", "in", "by", "from", "tomorrow",
    "today", "tonight", "morning", "afternoon", "evening", "slot", "time", "date",
    "house", "home", "flat", "plot", "apartment", "apartments", "residency", "heights",
    "building", "floor", "sector", "colony", "nagar", "enclave", "extension", "vihar",
    "layout", "cross", "block", "phase", "tower", "lane", "street", "road", "gali",
    "number", "no", "not", "do", "does", "did", "can", "could", "would", "should",
    "will", "shall", "have", "has", "had", "same", "different", "another", "other",
    "also", "just", "only", "ok", "okay", "yes", "hi", "hello", "hey", "call", "phone",
    "mobile", "whatsapp", "email", "mail", "contact", "sms", "name",
    # Hinglish / Hindi
    "hai", "hain", "ho", "hoon", "hun", "mera", "meri", "mere", "mujhe", "muje", "hum",
    "humein", "aap", "aapka", "aapki", "aapke", "apna", "apni", "apne", "kripya",
    "galat", "sahi", "theek", "thik", "accha", "acha", "achha", "badalna", "badlo",
    "badle", "badal", "karna", "karo", "kardo", "karein", "kar", "do", "dijiye",
    "chahiye", "nahi", "nahin", "nhi", "haan", "han", "ji", "kal", "parso", "parson",
    "aaj", "subah", "savere", "dopahar", "shaam", "sham", "raat", "pata", "ghar", "ke",
    "ka", "ki", "ko", "mein", "me", "par", "se", "aur", "ya", "bhi", "toh", "to",
    "kuch", "koi", "sab", "log", "baat", "madad", "नहीं", "हाँ", "हां", "जी", "है",
    "हैं", "मेरा", "मेरी", "मेरे", "मुझे", "कृपया", "पता", "नया", "नई", "गलत", "सही",
    "बदलना", "बदलो", "बदलें", "करना", "करो", "करें", "कर", "दीजिए", "चाहिए", "कल",
    "आज", "परसों", "सुबह", "दोपहर", "शाम", "रात", "ऑर्डर", "डिलीवरी", "मदद", "का",
    "की", "के", "को", "में", "पर", "से", "और", "या", "भी", "तो", "यह", "वह", "कुछ",
    "कोई", "என்", "என்னுடைய", "நான்", "எனக்கு", "முகவரி", "புதிய", "பழைய", "தவறு",
    "சரி", "மாற்ற", "மாற்றம்", "வேண்டும்", "வேண்டாம்", "இல்லை", "ஆம்", "ஆமாம்",
    "காலை", "மதியம்", "மாலை", "இரவு", "இன்று", "நாளை", "நாளைக்கு", "மறுநாள்",
    "ஆர்டர்", "டெலிவரி", "உதவி", "தயவுசெய்து", "ஒரு", "இந்த", "அந்த", "என்ன",
    "எங்கே", "எப்படி", "ஆனால்", "மற்றும்", "அல்லது", "அனுப்ப", "அனுப்புங்கள்",
    # Problem/narration and apology words: never a house/street line by themselves.
    "missing", "incomplete", "problem", "issue", "mistake", "error", "typo",
    "sorry", "apology", "apologize", "apologise", "maaf", "kijiye", "kijie",
    "tha", "thee", "were", "had", "did", "does",
    "माफ", "माफ़", "कीजिए", "था", "थी", "थे", "गायब", "अधूरा", "अधूरी", "गलती",
    "समस्या", "दिक्कत", "कमी", "தவறாக", "மன்னிக்கவும்", "மன்னிக்க", "இல்லாத",
    "குறை", "பிரச்சனை", "வீட்டு", "எண்",
}


def _looks_like_line1(candidate: str) -> bool:
    """Reject bare request/date sentences so they are never stored as an address line."""
    if not candidate:
        return False
    low = candidate.lower()
    tokens = re.findall(r"[a-z\u0900-\u097F\u0B80-\u0BFF]+|\d+", low)
    if not tokens:
        return False
    has_digit = any(tok.isdigit() for tok in tokens)
    meaningful = [
        tok for tok in tokens
        if not tok.isdigit() and tok not in _GENERIC_LINE1_WORDS
    ]
    if meaningful:
        return True
    # Only address keywords + numbers left, e.g. "Flat 302" / "Sector 5" / "House 12":
    # not enough to deliver to, so ask again rather than storing a bare fragment.
    return False


_SENTENCE_BOUNDARY_RE = re.compile(r"[.!?।]+(?=\s|$)|\n+")


def _is_narration_clause(clause: str) -> bool:
    """True for a leading sentence that only describes the problem/request.

    Examples (en / hinglish / hi / ta):
      "The address is wrong." | "Address galat hai." | "Ghar ka number missing tha."
      "पता गलत है।" | "முகவரி தவறு." | "Sorry, my address is wrong."
    Such a sentence has no digits and consists only of generic request/problem
    words; a real address sentence always carries a name or number that is not
    in the generic vocabulary.
    """
    tokens = _prefix_tokens(clause)
    if not tokens or any(tok.isdigit() for tok in tokens):
        return False
    return all(tok in _GENERIC_LINE1_WORDS for tok in tokens)


def _strip_leading_narration(text: str) -> str:
    """Drop leading problem-statement sentences before the real address line."""
    current = text.strip()
    for _ in range(3):
        match = _SENTENCE_BOUNDARY_RE.search(current)
        if match is None:
            break
        clause = current[: match.start()].strip()
        rest = current[match.end():].strip(_LEADING_SEPARATORS)
        if not rest or not _is_narration_clause(clause):
            break
        current = rest
    return current


# Address anchors: when one of these appears after chat/date words, the line1
# really starts at the anchor ("Tomorrow morning please deliver to Flat 302...",
# "Hi, I am Kavya, house number 12, ...").
_LINE1_ANCHOR_RE = re.compile(
    r"(?i)(?<![\w])(?:"
    r"flat|house|h\.?\s*no\.?|plot|apartment|apartments|apt|building|bldg|tower|residency|"
    r"heights|enclave|colony|nagar|vihar|layout|sector|block|phase|floor|lane|street|road|"
    r"gali|mohalla|makaan|kothi|villa|bungalow|mansion|chambers|arcade|plaza|complex|"
    r"door\s*no\.?|d\.?\s*no\.?|"
    r"मकान|फ्लैट|प्लॉट|गली|सेक्टर|कॉलोनी|भवन|टावर|अपार्टमेंट|नगर|विहार|मोहल्ला|मार्ग|रोड|"
    r"வீடு|பிளாட்|மனை|தெரு|வீதி|நகர்|குடியிருப்பு|அடுக்குமாடி|கட்டிடம்|மாடி|பகுதி"
    r")(?![\w])"
)
# Words that can appear in the chat/date/request prefix before a line1 anchor.
_LINE1_PREFIX_FILLER = {
    "hi", "hii", "hello", "hey", "namaste", "vanakkam", "please", "pls", "plz", "kindly",
    "deliver", "send", "ship", "to", "at", "my", "new", "the", "address", "is", "hai",
    "change", "update", "correct", "i", "want", "would", "like", "need", "it", "order",
    "parcel", "package", "here", "naya", "nayi", "pata", "mera", "meri", "kripya",
    "tomorrow", "today", "tonight", "morning", "afternoon", "evening", "night", "asap",
    "kal", "parso", "parson", "aaj", "subah", "savere", "dopahar", "shaam", "sham", "raat",
    "day", "after", "next", "week", "on", "by", "and", "also", "sir", "madam", "ji",
    "good", "evening", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "jan", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
    "कल", "परसों", "आज", "सुबह", "दोपहर", "शाम", "रात", "कृपया", "नया", "नई", "पता",
    "मेरा", "मेरी", "को", "पर", "डिलीवर", "भेज", "बदल", "कर", "दो",
    "நாளை", "இன்று", "காலை", "மதியம்", "மாலை", "இரவு", "தயவுசெய்து", "என்", "புதிய",
    "முகவரி", "அனுப்ப", "மாற்ற", "வீடு",
    "call", "phone", "mobile", "email", "mail", "name", "i", "am", "we", "are", "you",
    "your", "can", "could", "will", "just", "also", "am", "me", "my", "mine", "house",
    "actually", "sorry", "instead", "rather", "only", "but", "so", "well", "ok", "okay",
    "oh", "mean", "different", "another",
}
# Words that signal the text before an anchor is chat/request wording (not a
# proper name like "Shanti Apartments" or a street name "Anna Street").
_LINE1_PREFIX_STRONG = {
    "hi", "hii", "hello", "hey", "namaste", "vanakkam", "please", "pls", "plz", "kindly",
    "deliver", "send", "ship", "want", "would", "like", "need", "change", "update",
    "correct", "call", "phone", "mobile", "email", "mail", "name", "tomorrow", "today",
    "tonight", "morning", "afternoon", "evening", "asap", "kal", "parso", "parson",
    "aaj", "subah", "dopahar", "shaam", "raat", "कल", "परसों", "आज", "सुबह", "शाम",
    "நாளை", "இன்று", "காலை", "மாலை", "मुझे", "मेरा", "मेरी", "मेरे",
}


def _prefix_tokens(text: str) -> list[str]:
    return re.findall(r"[a-z\u0900-\u097F\u0B80-\u0BFF']+|\d+", text.lower())


def _strip_line1_prefix(candidate: str) -> str:
    """Cut a chat/date prefix sitting before the first address anchor."""
    for m in _LINE1_ANCHOR_RE.finditer(candidate):
        start = m.start()
        if start == 0:
            return candidate
        seg_start = max(candidate.rfind(ch, 0, start) for ch in ",\n;") + 1
        seg_prefix = candidate[seg_start:start]
        ptoks = _prefix_tokens(seg_prefix)
        if seg_prefix.strip():
            # "Tomorrow morning please deliver to | Flat 302" -> cut.
            # "12, Anna | Street" / "Shanti | Apartments" -> the anchor is part
            # of a name, leave it alone.
            if any(tok in _LINE1_PREFIX_FILLER for tok in ptoks) and all(
                tok in _LINE1_PREFIX_FILLER or tok.isdigit() for tok in ptoks
            ):
                cut = candidate[start:].strip(_LEADING_SEPARATORS)
                if cut:
                    return cut
            continue
        # Anchor at the start of a segment: cut earlier small-talk segments
        # ("Hi, I am Kavya, | Flat 302") but keep named buildings
        # ("Shanti Apartments, | Sector 21").
        whole = _prefix_tokens(candidate[:start])
        if any(tok in _LINE1_PREFIX_STRONG for tok in whole):
            cut = candidate[start:].strip(_LEADING_SEPARATORS)
            if cut:
                return cut
        return candidate
    return candidate


def _phrase_positions(text: str, phrase: str) -> list[tuple[int, int]]:
    if _is_latin_phrase(phrase):
        rx = re.compile(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", re.IGNORECASE)
        return [(m.start(), m.end()) for m in rx.finditer(text)]
    out: list[tuple[int, int]] = []
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx < 0:
            break
        out.append((idx, idx + len(phrase)))
        start = idx + len(phrase)
    return out


def _trim_landmark(value: str) -> str | None:
    value = value.strip(_LEADING_SEPARATORS + "\"'()[]")
    value = value.strip(_TRAILING_SEPARATORS + "\"'()[]")
    # cut if a sentence continues after whitespace + "please"/"thank"
    value = re.split(r"[.!?\n;]", value, maxsplit=1)[0].strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
    value = re.sub(r"\s{2,}", " ", value)
    cleaned = value.strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
    if len(cleaned) < 2:
        return None
    if not re.search(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]", cleaned):
        return None
    if cleaned.lower() in {
        "me", "us", "you", "here", "there", "it", "this", "that", "my house", "my home",
        "home", "house", "yahan", "yaha", "idhar", "यहाँ", "यहां", "इधर", "இங்கே", "இங்கு",
    }:
        return None
    return cleaned


def _extract_landmark(text: str) -> tuple[str | None, list[tuple[int, int]]]:
    """Return (landmark, spans_to_remove). Handles prepositional and postpositional forms."""
    for phrase in sorted(_LANDMARK_PRE, key=len, reverse=True):
        for start, end in _phrase_positions(text, phrase):
            tail = text[end:]
            # stop at clause boundary / pin phrase / end of text
            cut = re.search(
                r"[,.;\n]|\b(?:pincode|pin\s*code|pin|zip|landmark|please|thanks?|ke\s+paas|ke\s+pas|ke\s+samne|ke\s+saamne)\b|"
                r"पिनकोड|पिन\s*कोड|அஞ்சல்|பின்கோடு|[।]|के\s+पास|के\s+सामने|அருகில்|எதிரில்",
                tail,
                re.IGNORECASE,
            )
            piece = tail[: cut.start()] if cut else tail
            landmark = _trim_landmark(piece)
            if landmark:
                span_end = end + (cut.start() if cut else len(tail))
                return landmark, [(start, span_end)]
    for phrase in sorted(_LANDMARK_POST, key=len, reverse=True):
        for start, end in _phrase_positions(text, phrase):
            # swallow trailing modifiers like "mein", "hi", "में"
            m_mod = re.match(r"\s*(?:mein|me|hi|hain|में|ही|மட்டும்)\b", text[end:])
            span_end = end + (m_mod.end() if m_mod else 0)
            head = text[:start]
            # look back to the nearest clause delimiter
            cut_idx = max(head.rfind(c) for c in ",;\n.!?।|")
            piece = head[cut_idx + 1 :]
            landmark = _trim_landmark(piece)
            if landmark:
                landmark = _AFFIRM_PREFIX_RE.sub("", landmark).strip()
                if len(landmark) >= 2:
                    return landmark, [(cut_idx + 1, span_end)]
    return None, []


def parse_address(
    text: str | None,
    *,
    default_city: str | None = None,
) -> "AddressParse":
    """Parse a postal address from free-form customer text in en/hinglish/hi/ta."""
    if not text or not text.strip():
        return AddressParse(city=default_city)
    raw = text.strip()
    lower = raw.lower()
    keyword_hit = any(
        _contains_phrase(lower, kw)
        for kw in (
            "address", "pata", "पता", "मुख्य पता", "முகவரி", "அட்ரஸ்", "flat", "house",
            "plot", "apartment", "apartments", "sector", "colony", "nagar", "street",
            "lane", "road", "gali", "फ्लैट", "मकान", "प्लॉट", "गली", "நகர்", "வீதி",
            "தெரு", "வீடு", "அடுக்குமாடி", "பிளாட்",
        )
    )

    # --- pincode -----------------------------------------------------------
    pincode: str | None = None
    raw_pincode: str | None = None
    pincode_spans: list[tuple[int, int]] = []

    ctx_spans_6: list[tuple[int, int, str]] = []
    ctx_bad: list[tuple[int, int, str]] = []
    for m in _PIN_CONTEXT_RE.finditer(raw):
        digits = m.group(1)
        if len(digits) == 6:
            ctx_spans_6.append((m.start(), m.end(), digits))
        else:
            ctx_bad.append((m.start(), m.end(), digits))
    if ctx_spans_6:
        pincode = ctx_spans_6[0][2]
        pincode_spans.append((ctx_spans_6[0][0], ctx_spans_6[0][1]))
    else:
        m6 = _STANDALONE_6_RE.search(raw)
        if m6:
            pincode = m6.group(1)
            pincode_spans.append((m6.start(), m6.end()))
    if pincode is None:
        if ctx_bad:
            raw_pincode = ctx_bad[0][2]
            pincode_spans.append((ctx_bad[0][0], ctx_bad[0][1]))
        else:
            m5 = _STANDALONE_5_RE.search(raw)
            if m5:
                raw_pincode = m5.group(1)
                pincode_spans.append((m5.start(), m5.end()))

    # phone numbers (10+ digits) are never pincodes; ignore them as raw_pincode
    if raw_pincode and len(raw_pincode) > 8:
        raw_pincode = None

    city = default_city
    city_span: tuple[int, int] | None = None
    mcity = _CITY_RE.search(raw)
    if mcity:
        cand = mcity.group(1).strip(" .,-")
        if cand and not cand.isdigit():
            city = cand
            city_span = (mcity.start(), mcity.end())
    if city_span is None:
        pin_start = min((a for a, _b in pincode_spans), default=None)
        alias_rx = re.compile(
            r"(?<![A-Za-z])("
            + "|".join(re.escape(k) for k in sorted(_KNOWN_CITY_ALIASES, key=len, reverse=True))
            + r")(?![A-Za-z])",
            re.IGNORECASE,
        )
        candidates: list[tuple[int, int, str]] = []
        for m in alias_rx.finditer(raw):
            if pin_start is not None and m.start() > pin_start:
                continue
            candidates.append((m.start(), m.end(), _KNOWN_CITY_ALIASES[m.group(1).lower()]))
        if not candidates and pin_start is not None:
            # City written after the pincode: "..., 411021, Pune".
            for m in alias_rx.finditer(raw):
                candidates.append((m.start(), m.end(), _KNOWN_CITY_ALIASES[m.group(1).lower()]))
        if candidates:
            start, end, canonical = max(candidates, key=lambda c: c[0])
            city = canonical
            city_span = (start, end)

    # --- landmark ------------------------------------------------------------
    work = raw
    landmark, lm_spans = _extract_landmark(work)

    # Without any address signal this is an ordinary chat message, not an
    # address: never treat the whole sentence as `line1`.
    if not (pincode or raw_pincode or landmark or keyword_hit):
        return AddressParse(city=city, has_evidence=False)

    # --- line1 -------------------------------------------------------------
    # Remove landmark span, pincode spans, pin phrases and pincode digits by
    # masking characters (keeps indexes stable across the removals).
    chars = list(work)

    def blank(a: int, b: int) -> None:
        for i in range(max(0, a), min(len(chars), b)):
            if chars[i] not in "\n":
                chars[i] = " "

    for a, b in lm_spans:
        blank(a, b)
    for rx in (_PIN_PHRASE_STRIP_RE,):
        for m in rx.finditer(work):
            blank(m.start(), m.end())
    for a, b in pincode_spans:
        blank(a, b)
    # any leftover city phrase ("city: Pune" or "..., Pune, 411021") is not part of line1
    if city_span:
        blank(city_span[0], city_span[1])
    residual = "".join(chars)

    # Drop intro phrases like "please deliver to", "my new address is:".
    residual = _AFFIRM_PREFIX_RE.sub("", residual.strip())
    m_mid = _MID_INTRO_RE.search(residual)
    if m_mid and residual[m_mid.end():].strip():
        residual = residual[m_mid.end():].strip()
    for _ in range(4):
        before = residual
        for rx in _INTRO_RES:
            residual = rx.sub("", residual, count=1).strip()
        residual = _AFFIRM_PREFIX_RE.sub("", residual.strip())
        # "The address is wrong. It is Flat 302..." / "Ghar ka number missing tha.
        # House 14..." / "पता गलत है। Plot 9..." / "முகவரி தவறு. B-17..." - drop the
        # leading problem sentence(s) so only the actual address line remains.
        residual = _strip_leading_narration(residual)
        if residual == before:
            break

    # Normalise whitespace / join lines / clean punctuation.
    residual = re.sub(r"\r", "\n", residual)
    parts = [p.strip(_LEADING_SEPARATORS) for p in re.split(r"\n+", residual) if p.strip(_LEADING_SEPARATORS)]
    residual = ", ".join(parts) if parts else ""
    residual = re.sub(r"\s+", " ", residual)
    residual = re.sub(r"\s*,\s*", ", ", residual)
    residual = re.sub(r"(?:,\s*){2,}", ", ", residual)
    residual = residual.strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
    # strip trailing fillers repeatedly ("..., India. Thank you")
    for _ in range(3):
        new = _TRAILING_FILLER_RE.sub("", residual).strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
        if new == residual:
            break
        residual = new
    # drop default/parsed city at the tail (e.g. "... Sector 21, Mumbai")
    for c in {default_city, city}:
        if c:
            residual = re.sub(rf",?\s*\b{re.escape(c)}\b\s*(?:,?\s*(?:india))?\s*$", "", residual, flags=re.IGNORECASE)
            residual = residual.strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
    # drop stray leading connectors
    residual = re.sub(r"^(?:to|at|is|hai|:|-)\s+", "", residual, flags=re.IGNORECASE).strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)

    line1: str | None = residual or None
    if line1:
        line1 = _strip_line1_prefix(line1).strip(_LEADING_SEPARATORS + _TRAILING_SEPARATORS)
        line1 = line1 or None
    if line1:
        # must contain at least one letter and not be a pure keyword sentence
        if not re.search(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]", line1):
            line1 = None
        elif is_stop_message(line1):
            line1 = None
        elif len(line1) < 2:
            line1 = None
        elif not _looks_like_line1(line1):
            line1 = None

    return AddressParse(
        line1=line1, landmark=landmark, pincode=pincode, raw_pincode=raw_pincode,
        city=city, has_evidence=True,
    )


@dataclass(frozen=True)
class AddressParse:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None       # exactly 6 digits
    raw_pincode: str | None = None   # present but wrong length (e.g. 41102)
    city: str | None = None
    has_evidence: bool = False

    @property
    def has_fields(self) -> bool:
        return any(v is not None for v in (self.line1, self.landmark, self.pincode))

    @property
    def bad_pincode(self) -> bool:
        return self.raw_pincode is not None and self.pincode is None
