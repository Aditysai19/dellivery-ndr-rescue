"""Local (regex) intent scanning in English, Hinglish, Hindi and Tamil.

Everything here runs in code BEFORE any LLM call. The LLM is only asked for
`other` / free-form messages where these patterns find no actionable signal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from .parsing import AddressParse, ChoiceParse, parse_address, parse_choice, _contains_phrase


def _any(text: str, phrases: tuple[str, ...]) -> bool:
    return any(_contains_phrase(text, p) for p in phrases)


# --------------------------------------------------------------- yes / no
_YES_LATIN = {
    "yes", "yeah", "yep", "yup", "ya", "ok", "okay", "okey", "sure", "confirm",
    "confirmed", "correct", "haan", "han", "haa", "ha", "ji", "theek", "thik",
    "accha", "acha", "achha", "kardo", "proceed", "book", "chalo", "bilkul",
    "sahi", "done", "agreed", "definitely", "absolutely",
}
_NO_LATIN = {
    "no", "nope", "nah", "nahi", "nahin", "nhi", "nai", "na", "cancel", "mat",
    "rehne", "rahne", "chhodo", "chodo", "dont", "don't", "not", "never",
}
_NO_PAIRS = {
    ("ji", "nahi"), ("ji", "nahin"), ("ji", "nhi"), ("ji", "no"),
    ("haan", "nahi"), ("han", "nahi"), ("ha", "nahi"),
}
_YES_INDIC = ("हाँ", "हां", "जी हाँ", "जी हां", "जी", "ठीक", "सही", "हो गया", "कर दो", "बुक करो",
              "ஆமாம்", "ஆமா", "ஆம்", "சரி", "செய்யுங்கள்", "பதிவு செய்")
_NO_INDIC = ("जी नहीं", "जी नही", "नहीं", "नही", "ना ", "ना,", "ना।", "मत करो", "रहने दो", "छोड़ो", "रद्द", "कैंसिल", "बदल",
             "இல்லை", "இல்ல", "வேண்டாம்", "இரத்து", "செய்யாதீர்கள்", "மாற்று", "வேறு")


def detect_yes_no(text: str | None) -> str | None:
    """Return 'yes' | 'no' when the message is an affirmative/negative reply."""
    if not text:
        return None
    low = text.strip().lower().strip(" .,!?।;:\"'…-")
    if not low:
        return None
    for phrase in _NO_INDIC:
        if low.startswith(phrase):
            return "no"
    for phrase in _YES_INDIC:
        if low.startswith(phrase):
            return "yes"
    words = re.findall(r"[a-z']+", low)
    if not words:
        return None
    if len(words) >= 2 and (words[0], words[1]) in _NO_PAIRS:
        return "no"
    # "haan ji" / "ji haan" style: look at the first two meaningful tokens
    first = words[0]
    if first in _NO_LATIN:
        return "no"
    if first in _YES_LATIN:
        return "yes"
    if re.search(r"\b(?:confirm|book)\s+(?:it|karo|kar\s*do|karein|karo\s+please)\b", low):
        return "yes"
    if re.search(r"\b(?:go\s+ahead|send\s+it|do\s+it|book\s+it|kar\s+do|kardo|bhej\s+do|bhej\s+do|aage\s+badho)\b", low):
        return "yes"
    if re.search(r"\b(?:mat\s+karo|mat\s+kardo|rehne\s+do|rahne\s+do|chhod\s+do|chodo)\b", low):
        return "no"
    return None


# ------------------------------------------------------------- intent lists
_REFUND = (
    "refund", "money back", "moneyback", "cashback", "cash back", "discount", "coupon",
    "compensation", "compensate", "promo code", "free delivery", "free mein", "muft",
    "paise wapas", "paisa wapas", "paise return", "paisa return", "refund do", "refund chahiye",
    "रिफंड", "पैसे वापस", "पैसा वापस", "छूट", "डिस्काउंट", "कूपन", "कैशबैक", "मुफ़्त", "मुफ्त",
    "ரீஃபண்ட்", "ரிபண்ட்", "பணம் திரும்ப", "பணத்தை திரும்ப", "தள்ளுபடி", "கூப்பன்", "கேஷ்பேக்", "இலவசம்",
)
_REDIRECT = (
    "other order", "another order", "different order", "other product", "another product",
    "doosra order", "dusra order", "doosre order", "dusre order", "kisi aur order", "alag order",
    "doosra product", "dusra product", "दूसरा ऑर्डर", "दूसरे ऑर्डर", "अन्य ऑर्डर", "दूसरा प्रोडक्ट",
    "वेरा ஆர்டர்", "வேறு ஆர்டர்", "மற்ற ஆர்டர்", "வேறொரு ஆர்டர்", "வேறு பொருள்",
    "wrong product", "wrong item", "galat product", "galat item", "गलत प्रोडक्ट", "गलत आइटम",
    "தவறான பொருள்", "தவறான ப்ராடக்ட்", "wrong order", "galat order",
)

# Off-topic chatter (sports, weather, entertainment, shopping advice for other
# products). These carry no signal about *this* delivery, so they must be steered
# back before date parsing (e.g. "Aaj match kaun jeeta?" contains "aaj").
_OTHER_PRODUCTS = (
    r"phone|mobile|laptop|tablet|tv|television|camera|headphone|earphone|smartwatch|"
    r"car|bike|hotel|restaurant"
)
_OFFTOPIC_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:cricket|ipl|"
        r"match\s+(?:kaun|kisne|ka|ki|ke|mein|me|score|kab|kahan|jeeta|jeeto|jiita|who)|"
        r"(?:aaj|today|kal|yesterday|abhi)\s+(?:ka\s+|ki\s+)?match|"
        r"kaun\s+jeeta|kisne\s+jeeta|kon\s+jeeta|"
        r"(?:cricket|match)\s+score|score\s+(?:kya|what|today|aaj))\b",
        re.IGNORECASE,
    ),
    re.compile(r"क्रिकेट|मैच|स्कोर|कौन\s+जीता|किसने\s+जीता"),
    re.compile(r"கிரிக்கெட்|மேட்ச்|மாட்ச்|ஸ்கோர்|யார்\s+(?:ஜெயித்தார்|வென்றார்|ஜெயிப்பார்)|யார்\s+ஜெய்"),
    re.compile(
        rf"\b(?:recommend|suggest|suggestion)\b[^.?!\n]{{0,40}}\b(?:{_OTHER_PRODUCTS})\b"
        rf"|\b(?:batao|bata\s+do|bataiye|kaunsa|konsa)\b[^.?!\n]{{0,30}}\b(?:{_OTHER_PRODUCTS})\b"
        rf"|\b(?:{_OTHER_PRODUCTS})\s+(?:batao|bata\s+do|bataiye|suggest|recommend|kaunsa|konsa|which)\b"
        rf"|\b(?:good|best|accha|achha|acha|badhiya|nice)\s+(?:{_OTHER_PRODUCTS})\b"
        rf"|\b(?:which|kaunsa|konsa)\s+(?:is\s+)?(?:a\s+|the\s+)?(?:good\s+|best\s+)?(?:{_OTHER_PRODUCTS})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:फोन|मोबाइल|लैपटॉप|टीवी|कैमरा)[^।?!\n]{0,30}"
        r"(?:बताओ|बताइए|बताएं|सुझाव|सुझाओ|अच्छा|अच्छे|बेहतर|कौन\s*सा|कौनसा)"
        r"|(?:अच्छा|अच्छे|बेहतर|कौन\s*सा|कौनसा|सुझाओ|बताओ)\s+(?:फोन|मोबाइल|लैपटॉप|टीवी|कैमरा)"
    ),
    re.compile(
        r"(?:போன்|மொபைல்|லேப்டாப்|டிவி|கேமரா)[^.?!\n]{0,30}"
        r"(?:சொல்லுங்கள்|சொல்லு|பரிந்துரை|நல்ல|சிறந்த|எது)"
        r"|(?:நல்ல|சிறந்த|எந்த|பரிந்துரை|சொல்லுங்கள்)\s+(?:போன்|மொபைல்|லேப்டாப்|டிவி|கேமரா)"
    ),
    re.compile(
        r"\b(?:weather|forecast|mausam|movie|film|song|joke|chutkula|recipe|"
        r"stock\s+market|share\s+market|bitcoin|crypto|horoscope|rashifal|zodiac)\b",
        re.IGNORECASE,
    ),
    re.compile(r"मौसम|फिल्म|गाना|मजाक|चुटकुला|समाचार|रेसिपी|शेयर\s*बाजार|राशिफल"),
    re.compile(r"வானிலை|படம்|பாட்டு|நகைச்சுவை|செய்தி|சமையல்|பங்குச்\s*சந்தை|ராசிபலன்"),
)


def is_offtopic(text: str | None) -> bool:
    """True for small talk / unrelated asks that should be steered back to the delivery."""
    if not text:
        return False
    return any(rx.search(text) for rx in _OFFTOPIC_RES)


_RTO = (
    "rto", "return", "send back", "send it back", "send the order back", "send the parcel back",
    "return to seller", "return the order", "return it", "want a return", "refuse delivery",
    "reject the order", "take it back", "take the order back",
    "don't want the order", "dont want the order", "don't want it", "don't want this",
    "do not want the order", "do not want it", "no longer want", "never ordered",
    "didn't order", "did not order",
    "cancel the order", "cancel my order", "cancel order", "cancel it", "order cancel",
    "cancel kar", "cancel kardo", "cancel kar do", "cancel karna", "cancel karo",
    "cancel kar dena", "cancel kar dijiye", "order cancel karo",
    "wapas bhej", "wapis bhej", "wapas kar", "wapis kar", "wapas kardo", "wapas kar do",
    "wapasi", "wapas chahiye", "wapas bhejo", "wapas karna", "wapas karo", "order wapas",
    "vapas bhej", "vapas karo", "wapas le jao", "wapis le jao", "wapas le ja", "wapas le chalo",
    "wapas le jana", "wapas de do", "wapas dedo",
    "order nahi chahiye", "order nahin chahiye", "order nahi chaiye",
    "order nahi kiya", "order hi nahi kiya", "maine order nahi kiya",
    "वापस भेज", "वापस कर", "वापस ले जा", "वापस ले चल", "वापस दे दो", "वापसी", "ऑर्डर वापस",
    "रिटर्न", "ऑर्डर कैंसिल", "ऑर्डर रद्द", "कैंसिल कर", "रद्द कीजिए", "रद्द करो", "रद्द करें",
    "रद्द कर दो", "रद्द करना", "ऑर्डर नहीं किया", "ऑर्डर नही किया", "नहीं मंगाया",
    "ऑर्डर नहीं चाहिए", "ऑर्डर नही चाहिए",
    "திருப்பி அனுப்ப", "திருப்பி அனுப்பு", "திருப்பி கொடு", "திரும்ப அனுப்ப", "திரும்ப அனுப்பு",
    "திருப்பி அனுப்பவும்", "வாபஸ்", "ரிட்டர்ன்", "ஆர்டரை ரத்து", "ஆர்டர் ரத்து", "ஆர்டரை நிறுத்த",
    "ரத்து செய்", "ரத்து செய்ய", "ஆர்டர் செய்யவில்லை", "ஆர்டரை செய்யவில்லை",
    "நான் ஆர்டர் செய்யவில்லை", "ஆர்டர் வேண்டாம்", "ஆர்டர் தேவை இல்லை",
)
_PREPAID = (
    "prepaid", "pre-paid", "online payment", "online pay", "pay online", "payment link",
    "pay link", "online link", "upi", "gpay", "google pay", "phonepe", "paytm", "online",
    "link bhej", "link bhejo", "payment karna", "payment kar", "advance payment",
    "prepaid kar", "prepaid karna", "online kar", "online karna",
    "प्रीपेड", "ऑनलाइन", "पेमेंट लिंक", "पेमेंट", "भुगतान", "लिंक भेज", "यूपीआई", "पेटीएम",
    "ப்ரீபெய்டு", "ஆன்லைன்", "ஆன்லைனில்", "ஆன்லைனிலேயே", "ஆன்லைன் மூலம்", "இணையத்தில்",
    "பேமெண்ட் லிங்க்", "பேமெண்ட்", "பணம் செலுத்த", "செலுத்த", "பணம் கட்ட", "இணையம்", "லிங்க் அனுப்ப",
)
_ADDRESS_REQUEST = (
    "address change", "change address", "change my address", "change the address",
    "update address", "update my address", "update the address", "new address", "wrong address",
    "correct address", "address is wrong", "address galat", "address change", "address update",
    "address badal", "address badlo", "address change karna", "naya address", "nayi address",
    "pata badal", "pata change", "pata galat", "naya pata", "nayi pata", "pata update",
    "पता बदल", "पता गलत", "पता अपडेट", "नया पता", "नई पता", "सही पता", "पता सही",
    "முகவரி மாற்ற", "முகவரி மாற்று", "புதிய முகவரி", "முகவரி தவறு", "முகவரி சரி", "அட்ரஸ் மாற்ற",
    "முகவரி அனுப்ப", "முகவரி கொடு",
)
_CLOSE = (
    "no need", "no thanks", "no thank you", "not needed", "not required", "don't need",
    "do not need", "don't need it", "delivered already", "already delivered", "already received",
    "i received", "received the order", "received it", "got the order", "got my order",
    "not interested", "no longer needed", "no action needed", "leave it", "leave it now",
    "rehne do", "rahne do", "rehne dijiye", "zaroorat nahi", "jarurat nahi", "jaroorat nahi",
    "kuch nahi chahiye", "kuch nahi", "nahi chahiye", "nahin chahiye", "abhi nahi chahiye",
    "mat bhejo", "deliver ho gaya", "mil gaya", "order mil gaya", "ab need nahi",
    "जरूरत नहीं", "ज़रूरत नहीं", "कुछ नहीं चाहिए", "नहीं चाहिए", "नही चाहिए", "मिल गया",
    "डिलीवर हो गया", "रहने दो", "छोड़ दो", "अब जरूरत नहीं", "मत भेजो",
    "தேவை இல்லை", "தேவையில்லை", "எதுவும் வேண்டாம்", "ஒன்றும் வேண்டாம்", "வேண்டாம்",
    "கிடைத்துவிட்டது", "டெலிவரி ஆகிவிட்டது", "இருக்கட்டும்", "விட்டுவிடுங்கள்", "அனுப்ப வேண்டாம்",
    "no need to deliver", "order is delivered", "already got",
)
_HUMAN = (
    "human", "human agent", "real person", "talk to a person", "talk to someone", "agent",
    "representative", "customer care", "customer support", "operator", "insaan", "aadmi",
    "vyakti", "kisi se baat", "baat karni hai", "baat karaiye", "बात कराओ", "बात करनी है",
    "मानव", "इंसान", "ऑपरेटर", "कस्टमर केयर", "ग्राहक सेवा", "ஆபரேட்டர்", "மனிதர்",
    "நேரடியாக பேச", "வாடிக்கையாளர் சேவை", "யாரிடமாவது பேச",
)
_GREETING_WORDS = (
    "hi", "hii", "hiii", "hello", "helo", "hlo", "hey", "namaste", "namaskar", "vanakkam",
    "good morning", "good afternoon", "good evening", "hola", "हाय", "हेलो", "नमस्ते", "नमस्कार",
    "வணக்கம்", "வணக்கம",
    "there", "sir", "madam", "ji", "dear", "team", "everyone", "all", "जी",
)
_THANKS_WORDS = (
    "thanks", "thank you", "thankyou", "thx", "ty", "dhanyavad", "dhanyawad", "shukriya",
    "thanks a lot", "thanks so much", "thanks a ton", "thank you so much",
    "thank you very much", "lots of thanks", "bahut dhanyavad", "bohot dhanyavad",
    "bhut dhanyavad", "romba nandri", "mikka nandri",
    "धन्यवाद", "शुक्रिया", "நன்றி", "நன்றிகள்",
)


def _strip_words(text: str, words: tuple[str, ...]) -> str:
    out = text.strip().lower()
    for _ in range(3):
        before = out
        for w in sorted(words, key=len, reverse=True):
            if all(ord(ch) < 128 for ch in w):
                out = re.sub(rf"(?<![a-z]){re.escape(w)}(?![a-z])", " ", out)
            else:
                out = out.replace(w, " ")
        out = re.sub(r"[\s,.!?।;:\"'…\-]+", " ", out).strip()
        if out == before:
            break
    return out


def is_greeting_only(text: str | None) -> bool:
    return bool(text and text.strip() and not _strip_words(text, _GREETING_WORDS))


def is_thanks_only(text: str | None) -> bool:
    return bool(text and text.strip() and not _strip_words(text, _THANKS_WORDS))


@dataclass(frozen=True)
class IntentScan:
    yes_no: str | None = None
    choice: ChoiceParse = field(default_factory=ChoiceParse)
    address: AddressParse = field(default_factory=AddressParse)
    refund: bool = False
    redirect: bool = False
    rto: bool = False
    prepaid: bool = False
    address_request: bool = False
    close: bool = False
    human: bool = False
    greeting_only: bool = False
    thanks_only: bool = False

    # --- derived helpers ---------------------------------------------------
    @property
    def has_date_signal(self) -> bool:
        c = self.choice
        return bool(c.day_offset is not None or c.explicit_date is not None or c.ambiguous_date)

    @property
    def has_slot(self) -> bool:
        return self.choice.slot is not None

    @property
    def has_choice(self) -> bool:
        return self.has_date_signal or self.has_slot

    @property
    def has_address_fields(self) -> bool:
        return self.address.has_fields or self.address.raw_pincode is not None

    @property
    def action_intent(self) -> str | None:
        """A clear action or side-request detected locally (None = ask the LLM)."""
        if self.rto:
            return "rto"
        if self.prepaid:
            return "prepaid"
        if self.address_request:
            return "address"
        # Off-topic chatter (e.g. "aaj match kaun jeeta?") can carry a date word;
        # it must be steered back before any re-attempt date is considered.
        if self.redirect:
            return "redirect"
        if self.close:
            return "close"
        if self.human:
            return "human"
        # "good morning" / "hello there" carry a slot word ("morning") but are pure greetings.
        if self.greeting_only or self.thanks_only:
            return "greeting"
        if self.has_choice:
            return "reattempt"
        if self.has_address_fields:
            return "address"
        return None


def scan_intents(text: str | None, today: date, *, default_city: str | None = None) -> IntentScan:
    """Run every local regex/parser on a customer message."""
    raw = (text or "").strip()
    if not raw:
        return IntentScan(address=AddressParse(city=default_city))
    low = raw.lower()
    address = parse_address(raw, default_city=default_city)
    choice = parse_choice(raw, today)
    return IntentScan(
        yes_no=detect_yes_no(raw),
        choice=choice,
        address=address,
        refund=_any(low, _REFUND),
        redirect=_any(low, _REDIRECT) or is_offtopic(raw),
        rto=_any(low, _RTO),
        prepaid=_any(low, _PREPAID),
        address_request=_any(low, _ADDRESS_REQUEST),
        close=_any(low, _CLOSE),
        human=_any(low, _HUMAN),
        greeting_only=is_greeting_only(raw),
        thanks_only=is_thanks_only(raw),
    )
