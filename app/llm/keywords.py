"""Shared multilingual keyword lists for the rule extractor / prompts."""

from __future__ import annotations

HUMAN_WORDS: tuple[str, ...] = (
    "human", "human agent", "real person", "talk to someone", "agent", "representative",
    "customer care", "customer support", "operator", "insaan", "aadmi", "बात कराओ", "मानव",
    "इंसान", "ऑपरेटर", "கஸ்டமர் கேர்", "ஆபரேட்டர்", "மனிதர்", "நேரடியாக பேச",
)
PREPAID_WORDS: tuple[str, ...] = (
    "prepaid", "pre-paid", "online payment", "online pay", "pay online", "payment link",
    "pay link", "upi", "gpay", "phonepe", "paytm", "link bhej", "link bhejo",
    "प्रीपेड", "ऑनलाइन", "पेमेंट लिंक", "भुगतान", "लिंक भेज", "ப்ரீபெய்டு", "ஆன்லைன்",
    "பேமெண்ட் லிங்க்", "பணம் செலுத்த", "லிங்க் அனுப்ப",
)
RTO_WORDS: tuple[str, ...] = (
    "rto", "return", "send back", "send it back", "send the order back", "return to seller",
    "don't want the order", "dont want the order", "don't want it", "cancel the order",
    "cancel my order", "cancel order", "wapas bhej", "wapis bhej", "wapas kar", "wapas karo",
    "wapasi", "order wapas", "वापस भेज", "वापस कर", "वापसी", "ऑर्डर वापस", "रिटर्न",
    "ऑर्डर कैंसिल", "திருப்பி அனுப்ப", "திருப்பி கொடு", "திரும்ப அனுப்ப", "வாபஸ்",
    "ரிட்டர்ன்", "ஆர்டரை ரத்து",
)
ADDRESS_WORDS: tuple[str, ...] = (
    "address", "pata", "पता", "मुख्य पता", "मुखवा", "முகவரி", "அட்ரஸ்", "அட்ரெஸ்",
    "flat", "house", "plot", "apartment", "sector", "colony", "nagar", "landmark",
)
REATTEMPT_WORDS: tuple[str, ...] = (
    "deliver again", "try again", "reattempt", "re-attempt", "another attempt", "reschedule",
    "redeliver", "redelivery", "send again", "dobara", "phir se", "fir se", "nayi date",
    "new date", "change date", "date change", "दोबारा", "फिर से", "नई तारीख", "तारीख बदल",
    "மறுபடியும்", "மீண்டும்", "தேதி மாற்ற",
)
