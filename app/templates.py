"""Code-owned customer-facing reply templates in en / hinglish / hi / ta.

Rules:
  * the LLM never writes customer-facing text; it only returns validated JSON;
  * every reply the agent sends comes from this module, so wording is reviewed
    once and can be covered by the promise-risk scanner;
  * templates only state what the TMS confirmed - no refunds, discounts or
    delivery guarantees.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

LANGS: tuple[str, ...] = ("en", "hinglish", "hi", "ta")

# ------------------------------------------------------------------ helpers

_WEEKDAYS: dict[str, tuple[str, ...]] = {
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "hinglish": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "hi": ("सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"),
    "ta": ("திங்கட்கிழமை", "செவ்வாய்க்கிழமை", "புதன்கிழமை", "வியாழக்கிழமை", "வெள்ளிக்கிழமை", "சனிக்கிழமை", "ஞாயிற்றுக்கிழமை"),
}
_MONTHS: dict[str, tuple[str, ...]] = {
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "hinglish": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"),
    "hi": ("जनवरी", "फरवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"),
    "ta": ("ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்"),
}
_SLOT_LABELS: dict[str, dict[str, str]] = {
    "en": {"morning": "morning (9 AM – 12 PM)", "afternoon": "afternoon (12 – 4 PM)", "evening": "evening (4 – 8 PM)"},
    "hinglish": {"morning": "subah (9 AM – 12 PM)", "afternoon": "dopahar (12 – 4 PM)", "evening": "shaam (4 – 8 PM)"},
    "hi": {"morning": "सुबह (9 – 12)", "afternoon": "दोपहर (12 – 4)", "evening": "शाम (4 – 8)"},
    "ta": {"morning": "காலை (9 – 12)", "afternoon": "மதியம் (12 – 4)", "evening": "மாலை (4 – 8)"},
}
_ADDRESS_LABELS: dict[str, tuple[str, str, str]] = {
    "en": ("Address", "Landmark", "City"),
    "hinglish": ("Address", "Landmark", "City"),
    "hi": ("पता", "पास की जगह", "शहर"),
    "ta": ("முகவரி", "அடையாளம்", "நகரம்"),
}


def _lang(lang: str | None) -> str:
    return lang if lang in LANGS else "en"


def format_date(d: date, lang: str = "en") -> str:
    lang = _lang(lang)
    weekday = _WEEKDAYS[lang][d.weekday()]
    month = _MONTHS[lang][d.month - 1]
    return f"{weekday}, {d.day} {month} {d.year}"


def format_slot(slot: str, lang: str = "en") -> str:
    lang = _lang(lang)
    return _SLOT_LABELS[lang].get(slot, slot)


def format_address(parts: dict[str, str], lang: str = "en") -> str:
    lang = _lang(lang)
    line_label, landmark_label, city_label = _ADDRESS_LABELS[lang]
    return (
        f"{line_label}: {parts.get('line1', '')}\n"
        f"{landmark_label}: {parts.get('landmark', '')}\n"
        f"{city_label}: {parts.get('city', '')} – {parts.get('pincode', '')}"
    )


# ----------------------------------------------------------------- templates
# Keys are template ids stored on outbound Message rows (`template_id`).

TEMPLATES: dict[str, dict[str, str]] = {
    "opening_generic": {
        "en": "Hello! Your delivery could not be completed. What would you like to do? 1) Pick a new delivery date, 2) Change the address, 3) Pay online (prepaid), 4) Return the order — reply in your own words (e.g. 'tomorrow morning').",
        "hinglish": "Namaste! Aapke order ki delivery nahi ho payi. Aap kya karna chahenge? 1) Delivery ki nayi date, 2) Address change, 3) Online payment (prepaid), 4) Order wapas bhejna — apni bhasha mein reply karein (jaise: 'kal subah').",
        "hi": "नमस्ते! आपके ऑर्डर की डिलीवरी नहीं हो पाई। आप क्या करना चाहेंगे? 1) दोबारा डिलीवरी की तारीख, 2) पता बदलना, 3) ऑनलाइन भुगतान (prepaid), 4) ऑर्डर वापस भेजना — किसी भी भाषा में जवाब दें (जैसे: 'कल सुबह')।",
        "ta": "வணக்கம்! உங்கள் ஆர்டர் டெலிவரி செய்யப்படவில்லை. நீங்கள் என்ன செய்ய விரும்புகிறீர்கள்? 1) புதிய டெலிவரி தேதி, 2) முகவரி மாற்றம், 3) ஆன்லைன் பேமெண்ட் (prepaid), 4) ஆர்டரை திருப்பி அனுப்புதல் — உங்கள் வார்த்தைகளில் பதிலளிக்கவும் (உதா: 'நாளை காலை').",
    },
    "opening_reattempt": {
        "en": "Hello! Your delivery could not be completed. Tell me a date and time for another delivery attempt (within 3 days from today, not Sunday). For example: 'tomorrow morning' or 'day after tomorrow evening'.",
        "hinglish": "Namaste! Aapke order ki delivery nahi ho payi. Dobara delivery ke liye date aur time batayein (aaj se 3 din ke andar, Sunday chhod kar). Jaise: 'kal subah' ya 'parso shaam'.",
        "hi": "नमस्ते! आपके ऑर्डर की डिलीवरी नहीं हो पाई। दोबारा डिलीवरी के लिए तारीख और समय बताएं (आज से 3 दिन के अंदर, रविवार छोड़कर)। जैसे: 'कल सुबह' या 'परसों शाम'।",
        "ta": "வணக்கம்! உங்கள் ஆர்டரை டெலிவரி செய்ய முடியவில்லை. மறுபடியும் டெலிவரிக்கு தேதி மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர). உதா: 'நாளை காலை' அல்லது 'நாளை மறுநாள் மாலை'.",
    },
    "opening_address": {
        "en": "Hello! The delivery address for your order needs a correction. Please send the new address, a nearby landmark and the 6-digit pincode.",
        "hinglish": "Namaste! Aapke order ki delivery ka address sahi nahi hai. Kripya naya address, paas ki jagah (landmark) aur 6 digit ka pincode bhejein.",
        "hi": "नमस्ते! आपके ऑर्डर की डिलीवरी का पता सही नहीं है। कृपया नया पता, पास की जगह (landmark) और 6 अंकों का पिनकोड भेजें।",
        "ta": "வணக்கம்! உங்கள் ஆர்டரை டெலிவரி செய்ய முகவரி சரியாக இல்லை. புதிய முகவரி, அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "opening_not_reachable": {
        "en": "Sorry we missed you — our courier could not reach you for this delivery. Would you like to try again? Please share a new date and time slot (within 3 days from today, not Sunday). For example: 'tomorrow morning'.",
        "hinglish": "Maaf kijiye, hum aap tak nahi pahunch paye — courier is delivery ke liye aapko reach nahi kar paya. Kya dobara delivery try karein? Kripya nayi date aur time slot batayein (aaj se 3 din ke andar, Sunday chhod kar). Jaise: 'kal subah'.",
        "hi": "माफ़ कीजिए, हम आप तक नहीं पहुँच पाए — कूरियर इस डिलीवरी के लिए आपको संपर्क नहीं कर पाया। क्या हम दोबारा डिलीवरी की कोशिश करें? कृपया नई तारीख और समय बताएं (आज से 3 दिन के अंदर, रविवार छोड़कर)। जैसे: 'कल सुबह'।",
        "ta": "மன்னிக்கவும், உங்களை அணுக முடியவில்லை — இந்த டெலிவரிக்காக கூரியர் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. மீண்டும் டெலிவரி முயற்சிக்கவா? தயவுசெய்து புதிய தேதி மற்றும் நேரத்தைச் சொல்லுங்கள் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர). உதா: 'நாளை காலை'.",
    },
    "opening_refused": {
        "en": "Sorry the delivery was not accepted. Could you tell us why? If you still want the order, we can arrange another delivery attempt; if you no longer want it, we can have it returned to the seller (RTO).",
        "hinglish": "Maaf kijiye, delivery accept nahi ki gayi. Kya aap bata sakte hain kyun? Agar order abhi bhi chahiye, toh hum dobara delivery ki koshish kar sakte hain; agar nahi chahiye, toh hum order seller ko wapas (RTO) bhej sakte hain.",
        "hi": "माफ़ कीजिए, डिलीवरी स्वीकार नहीं की गई। क्या आप बता सकते हैं कि क्यों? अगर ऑर्डर अभी भी चाहिए, तो हम दोबारा डिलीवरी की कोशिश कर सकते हैं; अगर नहीं चाहिए, तो हम ऑर्डर सेलर को वापस (RTO) भेज सकते हैं।",
        "ta": "மன்னிக்கவும், டெலிவரி ஏற்கப்படவில்லை. ஏன் என்று சொல்ல முடியுமா? ஆர்டர் இன்னும் வேண்டுமென்றால், மீண்டும் டெலிவரி முயற்சிக்கலாம்; வேண்டாம் என்றால், ஆர்டரை விற்பனையாளருக்கு திருப்பி அனுப்பலாம் (RTO).",
    },
    "opening_cod": {
        "en": "Hello! Cash on delivery isn't available for this order. You can still get it delivered by paying online (prepaid). Shall I send you a payment link?",
        "hinglish": "Namaste! Is order par cash on delivery available nahi hai. Online payment (prepaid) karke delivery phir bhi ho sakti hai. Kya main payment link bhejun?",
        "hi": "नमस्ते! इस ऑर्डर पर कैश ऑन डिलीवरी उपलब्ध नहीं है। ऑनलाइन भुगतान (prepaid) करके डिलीवरी फिर भी हो सकती है। क्या मैं पेमेंट लिंक भेजूँ?",
        "ta": "வணக்கம்! இந்த ஆர்டருக்கு கேஷ் ஆன் டெலிவரி கிடைக்காது. ஆன்லைன் பேமெண்ட் (prepaid) செய்தால் டெலிவரி இன்னும் கிடைக்கும். பேமெண்ட் லிங்க் அனுப்பட்டுமா?",
    },
    "ask_date": {
        "en": "Which date would you like the delivery on? Within 3 days from today, not Sunday. For example: 'tomorrow'.",
        "hinglish": "Kis date ko delivery chahiye? Aaj se 3 din ke andar, Sunday chhod kar. Jaise: 'kal'.",
        "hi": "किस तारीख को डिलीवरी चाहिए? आज से 3 दिन के अंदर, रविवार छोड़कर। जैसे: 'कल'।",
        "ta": "எந்த தேதியில் டெலிவரி வேண்டும்? இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர. உதா: 'நாளை'.",
    },
    "ask_slot": {
        "en": "Which time works best — morning, afternoon or evening?",
        "hinglish": "Kaunsa time theek rahega — subah, dopahar ya shaam?",
        "hi": "कौन सा समय ठीक रहेगा — सुबह, दोपहर या शाम?",
        "ta": "எந்த நேரம் வேண்டும் — காலை, மதியம் அல்லது மாலை?",
    },
    "ask_date_slot": {
        "en": "Which date and time would you like for the delivery? Within 3 days from today, not Sunday. For example: 'tomorrow morning'.",
        "hinglish": "Kis date aur time par delivery chahiye? Aaj se 3 din ke andar, Sunday chhod kar. Jaise: 'kal subah'.",
        "hi": "किस तारीख और समय पर डिलीवरी चाहिए? आज से 3 दिन के अंदर, रविवार छोड़कर। जैसे: 'कल सुबह'।",
        "ta": "எந்த தேதி மற்றும் நேரம் வேண்டும்? இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர. உதா: 'நாளை காலை'.",
    },
    "ambiguous_date": {
        "en": "Please pick one date — which day would you like the delivery?",
        "hinglish": "Kripya ek hi date batayein — kis din delivery chahiye?",
        "hi": "कृपया एक ही तारीख बताएं — किस दिन डिलीवरी चाहिए?",
        "ta": "தயவுசெய்து ஒரே ஒரு தேதியைச் சொல்லுங்கள் — எந்த நாள் டெலிவரி வேண்டும்?",
    },
    "invalid_date": {
        "en": "That date isn't available (no Sundays, and only up to 3 days ahead). Nearest valid day: {suggested}. Reply YES to book {suggested}, or send another date.",
        "hinglish": "Ye date available nahi hai (Sunday aur 3 din se aage ki date nahi). Sabse kareebi date: {suggested}. {suggested} par book karun? 'haan' likhein ya doosri date bhejein.",
        "hi": "यह तारीख उपलब्ध नहीं है (रविवार और 3 दिन से आगे की तारीखें नहीं हो सकतीं)। सबसे नज़दीकी तारीख: {suggested}। क्या {suggested} पर बुक करूं? 'हाँ' लिखें या दूसरी तारीख भेजें।",
        "ta": "அந்த தேதி கிடைக்கவில்லை (ஞாயிறு மற்றும் 3 நாட்களுக்கு மேல் இல்லை). அருகிலுள்ள தேதி: {suggested}. {suggested} அன்று பதிவு செய்யவா? 'ஆமாம்' என்று பதிலளிக்கவும் அல்லது வேறு தேதி அனுப்பவும்.",
    },
    "confirm_reattempt": {
        "en": "Please confirm: re-attempt on {date}, {slot}. Is that right? Reply YES or NO.",
        "hinglish": "Confirm karein: {date}, {slot} ko dobara delivery. Sahi hai? 'haan' ya 'nahi' likhein.",
        "hi": "कृपया पुष्टि करें: {date}, {slot} को दोबारा डिलीवरी। सही है? 'हाँ' या 'नहीं' लिखें।",
        "ta": "உறுதிப்படுத்தவும்: {date}, {slot} அன்று மறுபடியும் டெலிவரி. சரியா? 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
    "confirm_address": {
        "en": "Please confirm the new delivery address:\n{address}\nIs that right? Reply YES or NO.",
        "hinglish": "Confirm karein, naya delivery address:\n{address}\nSahi hai? 'haan' ya 'nahi' likhein.",
        "hi": "कृपया नए डिलीवरी पते की पुष्टि करें:\n{address}\nसही है? 'हाँ' या 'नहीं' लिखें।",
        "ta": "புதிய டெலிவரி முகவரியை உறுதிப்படுத்தவும்:\n{address}\nசரியா? 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
    "confirm_prepaid": {
        "en": "Switch to online payment (prepaid)? A payment link for {amount} will be sent. Reply YES or NO.",
        "hinglish": "Online payment (prepaid) par switch karun? {amount} ka payment link bheja jayega. 'haan' ya 'nahi' likhein.",
        "hi": "क्या ऑनलाइन भुगतान (prepaid) पर स्विच करूं? {amount} का पेमेंट लिंक भेजा जाएगा। 'हाँ' या 'नहीं' लिखें।",
        "ta": "ஆன்லைன் பேமெண்ட் (prepaid) ஆக மாற்றவா? {amount} க்கான பேமெண்ட் லிங்க் அனுப்பப்படும். 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
    "confirm_rto": {
        "en": "Please confirm you want the order returned to the seller (RTO). Reply YES or NO.",
        "hinglish": "Kya order wapas (RTO) bhejne ki confirm karte hain? 'haan' ya 'nahi' likhein.",
        "hi": "क्या ऑर्डर वापस (RTO) भेजने की पुष्टि करते हैं? 'हाँ' या 'नहीं' लिखें।",
        "ta": "ஆர்டரை திருப்பி அனுப்ப (RTO) உறுதிப்படுத்தவா? 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
    "cod_only_prepaid": {
        "en": "For this order, the courier can try delivery again only after online payment (prepaid). Shall I send a payment link for {amount}? Reply YES or NO.",
        "hinglish": "Is order ke liye courier dobara delivery sirf online payment (prepaid) ke baad kar sakta hai. Kya {amount} ka payment link bhejun? 'haan' ya 'nahi' likhein.",
        "hi": "इस ऑर्डर के लिए कूरियर दोबारा डिलीवरी सिर्फ़ ऑनलाइन भुगतान (prepaid) के बाद कर सकता है। क्या {amount} का पेमेंट लिंक भेजूं? 'हाँ' या 'नहीं' लिखें।",
        "ta": "இந்த ஆர்டருக்கு ஆன்லைன் பேமெண்ட் (prepaid) செய்த பிறகே கூரியர் மறுபடியும் டெலிவரி செய்ய முடியும். {amount} பேமெண்ட் லிங்க் அனுப்பவா? 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
    "ask_address": {
        "en": "Please send the full new address with a nearby landmark and the 6-digit pincode.",
        "hinglish": "Kripya poora naya address, paas ki jagah (landmark) aur 6 digit ka pincode bhejein.",
        "hi": "कृपया पूरा नया पता, पास की जगह (landmark) और 6 अंकों का पिनकोड भेजें।",
        "ta": "முழு புதிய முகவரி, அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "need_landmark": {
        "en": "Please share a nearby landmark (a shop, temple or school).",
        "hinglish": "Paas ki koi jagah (dukaan, mandir, school) batayein.",
        "hi": "पास की कोई जगह (दुकान, मंदिर, स्कूल) बताएं।",
        "ta": "அருகிலுள்ள ஒரு அடையாளத்தை (கடை, கோவில், பள்ளி) சொல்லுங்கள்.",
    },
    "need_pincode": {
        "en": "Please send the correct 6-digit pincode.",
        "hinglish": "Kripya sahi 6 digit ka pincode bhejein.",
        "hi": "कृपया सही 6 अंकों का पिनकोड भेजें।",
        "ta": "சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "invalid_pincode": {
        "en": "A pincode must be 6 digits. Please send the correct 6-digit pincode.",
        "hinglish": "Pincode 6 digit ka hona chahiye. Kripya sahi 6 digit ka pincode bhejein.",
        "hi": "पिनकोड 6 अंकों का होना चाहिए। कृपया सही 6 अंकों का पिनकोड भेजें।",
        "ta": "பின்கோடு 6 இலக்கங்களாக இருக்க வேண்டும். சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "unserviceable_pincode": {
        "en": "Sorry, we don't deliver to {pincode}. Please send another address/pincode or reply HUMAN.",
        "hinglish": "Maaf kijiye, {pincode} par delivery available nahi hai. Kripya doosra address/pincode bhejein ya 'HUMAN' likhein.",
        "hi": "माफ़ कीजिए, {pincode} पर डिलीवरी उपलब्ध नहीं है। कृपया दूसरा पता/पिनकोड भेजें या 'HUMAN' लिखें।",
        "ta": "மன்னிக்கவும், {pincode} பின்கோடுக்கு டெலிவரி இல்லை. வேறு முகவரி/பின்கோடு அனுப்பவும் அல்லது 'HUMAN' என்று பதிலளிக்கவும்.",
    },
    "confirmed_reattempt": {
        "en": "Done! Re-attempt booked for {date}, {slot}.",
        "hinglish": "Ho gaya! {date}, {slot} ko dobara delivery book kar di gayi hai.",
        "hi": "हो गया! {date}, {slot} को दोबारा डिलीवरी बुक कर दी गई है।",
        "ta": "முடிந்தது! {date}, {slot} அன்று மறுபடியும் டெலிவரி பதிவு செய்யப்பட்டது.",
    },
    "confirmed_address": {
        "en": "Done! The new address has been saved for this delivery.",
        "hinglish": "Ho gaya! Naya address update kar diya gaya hai.",
        "hi": "हो गया! नया पता अपडेट कर दिया गया है।",
        "ta": "முடிந்தது! புதிய முகவரி பதிவு செய்யப்பட்டது.",
    },
    "confirmed_prepaid": {
        "en": "Done! Online payment link: {link} — delivery will be attempted after payment.",
        "hinglish": "Ho gaya! Online payment link: {link} — payment ke baad delivery ki koshish ki jayegi.",
        "hi": "हो गया! ऑनलाइन भुगतान लिंक: {link} — भुगतान के बाद डिलीवरी की कोशिश की जाएगी।",
        "ta": "முடிந்தது! ஆன்லைன் பேமெண்ட் லிங்க்: {link} — பேமெண்ட் செய்த பிறகு டெலிவரி முயற்சிக்கப்படும்.",
    },
    "confirmed_rto": {
        "en": "Done! The order is confirmed for return (RTO).",
        "hinglish": "Ho gaya! Order wapas (RTO) bhejne ki confirm ho gayi hai.",
        "hi": "हो गया! ऑर्डर वापस (RTO) भेजने की पुष्टि हो गई है।",
        "ta": "முடிந்தது! ஆர்டர் திருப்பி அனுப்ப (RTO) பதிவு செய்யப்பட்டது.",
    },
    "confirmed_optout": {
        "en": "Okay, you won't get any more messages from us.",
        "hinglish": "Theek hai, ab hum aapko aur message nahi bhejenge.",
        "hi": "ठीक है, अब हम आपको और संदेश नहीं भेजेंगे।",
        "ta": "சரி, இனி உங்களுக்கு எந்த மெசேஜும் அனுப்ப மாட்டோம்.",
    },
    "job_processing": {
        "en": "We're still confirming this with the courier and will update you here.",
        "hinglish": "Hum abhi confirm kar rahe hain; poora hote hi yahin batayenge.",
        "hi": "हम अभी पुष्टि कर रहे हैं; पूरा होते ही यहीं बताएंगे।",
        "ta": "இன்னும் சரிபார்த்துக் கொண்டிருக்கிறோம்; முடிந்ததும் இங்கே தெரிவிக்கிறோம்.",
    },
    "retry_ask": {
        "en": "Sorry, I didn't get that. Would you like to change the date, change the address, pay online, or return the order?",
        "hinglish": "Maaf kijiye, samajh nahi aaya. Aap kya karna chahte hain — date badalna, address badalna, online payment, ya order wapas bhejna?",
        "hi": "माफ़ कीजिए, समझ नहीं आया। आप क्या करना चाहते हैं — तारीख बदलना, पता बदलना, ऑनलाइन भुगतान, या ऑर्डर वापस भेजना?",
        "ta": "மன்னிக்கவும், புரியவில்லை. நீங்கள் என்ன செய்ய விரும்புகிறீர்கள் — தேதி மாற்றம், முகவரி மாற்றம், ஆன்லைன் பேமெண்ட், அல்லது ஆர்டரை திருப்பி அனுப்புதல்?",
    },
    "refund_decline": {
        "en": "I can't offer a refund or discount from this chat. I can help with a new delivery date, an address change, online payment, or returning the order.",
        "hinglish": "Is chat se refund ya discount nahi diya ja sakta. Date badalna, address badalna, online payment ya order wapas bhejne mein main madad kar sakta hoon.",
        "hi": "इस चैट से रिफंड या छूट नहीं दी जा सकती। तारीख बदलना, पता बदलना, ऑनलाइन भुगतान या ऑर्डर वापस भेजने में मैं मदद कर सकता हूँ।",
        "ta": "இந்த சாட் வழியாக ரீஃபண்ட் அல்லது தள்ளுபடி வழங்க முடியாது. தேதி மாற்றம், முகவரி மாற்றம், ஆன்லைன் பேமெண்ட் அல்லது திருப்பி அனுப்புதல் — இவற்றில் உதவ முடியும்.",
    },
    "redirect": {
        "en": "For that, please contact the brand's app or customer care. For this delivery I can help with a new date, an address change, online payment, or returning the order.",
        "hinglish": "Iske liye brand ke app ya customer care se contact karein. Is delivery ke liye date badalna, address badalna, online payment ya wapas bhejne mein main madad kar sakta hoon.",
        "hi": "इसके लिए ब्रांड के ऐप या कस्टमर केयर से संपर्क करें। इस डिलीवरी के लिए तारीख बदलना, पता बदलना, ऑनलाइन भुगतान या वापस भेजने में मैं मदद कर सकता हूँ।",
        "ta": "இதற்கு பிராண்டின் ஆப் அல்லது வாடிக்கையாளர் சேவையை தொடர்பு கொள்ளவும். இந்த டெலிவரிக்கு தேதி மாற்றம், முகவரி மாற்றம், ஆன்லைன் பேமெண்ட், திருப்பி அனுப்புதல் — இவற்றில் நான் உதவ முடியும்.",
    },
    "close_politely": {
        "en": "Thanks for letting me know. No action is needed for this delivery. If you need help, our customer care team is here for you.",
        "hinglish": "Batane ke liye dhanyavad. Is delivery ke liye koi action zaroori nahi hai. Agar madad chahiye, toh hamari customer care team aapke liye yahan hai.",
        "hi": "बताने के लिए धन्यवाद। इस डिलीवरी के लिए कोई कार्रवाई ज़रूरी नहीं है। अगर मदद चाहिए, तो हमारी कस्टमर केयर टीम आपके लिए यहाँ है।",
        "ta": "தெரிவித்ததற்கு நன்றி. இந்த டெலிவரிக்கு எந்த நடவடிக்கையும் தேவையில்லை. உதவி தேவைப்பட்டால், எங்கள் வாடிக்கையாளர் சேவை குழு உங்களுக்காக உள்ளது.",
    },
    "hostile_close": {
        "en": "I'm sorry this has been frustrating. I won't keep messaging you about this delivery. If you'd like to speak with someone, our customer care team is here to help.",
        "hinglish": "Maaf kijiye, isse aapko pareshani hui. Main is delivery ke baare mein aapko aur message nahi karunga. Agar aap kisi se baat karna chahein, toh hamari customer care team madad ke liye yahan hai.",
        "hi": "माफ़ कीजिए, इससे आपको परेशानी हुई। मैं इस डिलीवरी के बारे में आपको और संदेश नहीं भेजूँगा। अगर आप किसी से बात करना चाहें, तो हमारी कस्टमर केयर टीम मदद के लिए यहाँ है।",
        "ta": "மன்னிக்கவும், இதனால் உங்களுக்கு தொந்தரவு ஏற்பட்டது. இந்த டெலிவரி பற்றி நான் இனி உங்களுக்கு மெசேஜ் அனுப்ப மாட்டேன். நீங்கள் யாரிடமாவது பேச விரும்பினால், எங்கள் வாடிக்கையாளர் சேவை குழு உதவ தயாராக உள்ளது.",
    },
    "handover": {
        "en": "I'm connecting you with a human agent. They'll reply here shortly. Please don't share OTPs or passwords.",
        "hinglish": "Main aapko ek human agent se jod raha hoon. Wo jald hi yahin reply karenge. Kripya OTP ya password share na karein.",
        "hi": "मैं आपको एक मानव सहायक से जोड़ रहा हूँ। वे जल्द ही यहीं जवाब देंगे। कृपया OTP या पासवर्ड साझा न करें।",
        "ta": "உங்களை ஒரு மனித பிரதிநிதியுடன் இணைக்கிறேன். அவர்கள் விரைவில் இங்கே பதிலளிப்பார்கள். OTP அல்லது கடவுச்சொல்லை பகிர வேண்டாம்.",
    },
    "job_failed_handover": {
        "en": "I couldn't complete that update right now. I'm connecting you with a human agent — they'll reply here shortly.",
        "hinglish": "Abhi ye update complete nahi ho paya. Main aapko human agent se jod raha hoon — wo jald hi yahin reply karenge.",
        "hi": "अभी यह अपडेट पूरा नहीं हो पाया। मैं आपको मानव सहायक से जोड़ रहा हूँ — वे जल्द ही यहीं जवाब देंगे।",
        "ta": "இந்த மாற்றத்தை இப்போது முடிக்க முடியவில்லை. உங்களை ஒரு மனித பிரதிநிதியுடன் இணைக்கிறேன் — அவர்கள் விரைவில் இங்கே பதிலளிப்பார்கள்.",
    },
    "reminder": {
        "en": "Reminder: would you like a new delivery date, an address change or online payment for your order? Reply here.",
        "hinglish": "Reminder: kya aapke order ke liye date badalni hai, address badalna hai ya online payment karna hai? Yahin reply karein.",
        "hi": "रिमाइंडर: क्या आपके ऑर्डर के लिए तारीख बदलनी है, पता बदलना है या ऑनलाइन भुगतान करना है? यहीं जवाब दें।",
        "ta": "நினைவூட்டல்: உங்கள் ஆர்டருக்கு தேதி மாற்றம், முகவரி மாற்றம் அல்லது ஆன்லைன் பேமெண்ட் தேவையா? இங்கே பதிலளிக்கவும்.",
    },
    "cancelled": {
        "en": "Okay, cancelled that. Anything else I can help with?",
        "hinglish": "Theek hai, cancel kar diya. Aur kuch madad chahiye?",
        "hi": "ठीक है, रद्द कर दिया। और कुछ मदद चाहिए?",
        "ta": "சரி, ரத்து செய்துவிட்டேன். வேறு ஏதாவது உதவி தேவையா?",
    },
    "need_confirm": {
        "en": "Please reply YES to confirm or NO to change.",
        "hinglish": "Kripya 'haan' ya 'nahi' likhein.",
        "hi": "कृपया 'हाँ' या 'नहीं' लिखें।",
        "ta": "தயவுசெய்து 'ஆமாம்' அல்லது 'இல்லை' என்று பதிலளிக்கவும்.",
    },
}

REQUIRED_KEYS: tuple[str, ...] = tuple(TEMPLATES.keys())


@dataclass(frozen=True)
class Rendered:
    template_id: str
    text: str
    language: str


def render(key: str, lang: str = "en", **ctx: object) -> Rendered:
    """Render a template in one of the 4 languages. Raises KeyError if unknown."""
    lang = _lang(lang)
    try:
        raw = TEMPLATES[key][lang]
    except KeyError as exc:  # pragma: no cover - programming error
        raise KeyError(f"unknown template {key!r} for language {lang!r}") from exc
    try:
        text = raw.format(**ctx) if ctx else raw
    except (KeyError, IndexError, ValueError) as exc:  # pragma: no cover
        raise ValueError(f"template {key!r} ({lang}) missing context: {exc}") from exc
    return Rendered(template_id=key, text=text, language=lang)


def opening_key(reason_code: str | None) -> str:
    code = (reason_code or "").upper()
    if code == "FUTURE_DELIVERY_REQUESTED":
        return "opening_reattempt"
    if code == "ADDRESS_ISSUE":
        return "opening_address"
    if code == "COD_NOT_READY":
        return "opening_cod"
    if code == "CUSTOMER_NOT_REACHABLE":
        return "opening_not_reachable"
    if code == "CUSTOMER_REFUSED":
        return "opening_refused"
    return "opening_generic"
