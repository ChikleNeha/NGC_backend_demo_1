"""Deterministic assistant replies from a small localized catalog (spec 8.2).

These strings never come from a model. Languages are en, mr and hi.
"""

from __future__ import annotations

SUPPORTED_LANGUAGES = ("en", "mr", "hi")

CATALOG: dict[str, dict[str, str]] = {
    "unavailable": {
        "en": (
            "The assistant is unavailable right now. Your message is saved. "
            "You can track your complaint from the complaints screen, or ask to speak to a person."
        ),
        "mr": (
            "सहाय्यक सध्या उपलब्ध नाही. तुमचा संदेश जतन केला आहे. "
            "तुम्ही तक्रार पडद्यावरून तक्रार पाहू शकता, किंवा व्यक्तीशी बोलण्याची विनंती करू शकता."
        ),
        "hi": (
            "सहायक अभी उपलब्ध नहीं है। आपका संदेश सुरक्षित है। "
            "आप शिकायत स्क्रीन से अपनी शिकायत देख सकते हैं, या किसी व्यक्ति से बात करने के लिए कह सकते हैं।"
        ),
    },
    "handed_off_ack": {
        "en": "Thank you. A staff member has your conversation and will reply here.",
        "mr": "धन्यवाद. एक कर्मचारी तुमच्या संभाषणाकडे पाहत आहे आणि येथे उत्तर देईल.",
        "hi": "धन्यवाद। एक कर्मचारी आपकी बातचीत देख रहा है और यहीं उत्तर देगा।",
    },
    "shorten": {
        "en": "Your message is too long for the assistant. Please shorten it and try again.",
        "mr": "तुमचा संदेश सहाय्यकासाठी खूप लांब आहे. कृपया तो छोटा करून पुन्हा प्रयत्न करा.",
        "hi": "आपका संदेश सहायक के लिए बहुत लंबा है। कृपया इसे छोटा करके फिर से प्रयास करें।",
    },
    "escalation_expected_response": {
        "en": "A person will review your request and reply here within 24 hours.",
        "mr": "एक व्यक्ती तुमच्या विनंतीचे पुनरावलोकन करेल आणि २४ तासांत येथे उत्तर देईल.",
        "hi": "एक व्यक्ति आपके अनुरोध की समीक्षा करेगा और 24 घंटों में यहीं उत्तर देगा।",
    },
    "clarify": {
        "en": "Just to make sure I help with the right thing, did you mean:",
        "mr": "योग्य गोष्टीत मदत करण्यासाठी, तुम्हाला असे म्हणायचे आहे का:",
        "hi": "सही मदद करने के लिए, क्या आपका मतलब यह था:",
    },
    "offer_person": {
        "en": "I am not sure I understood. Would you like me to connect you to a person?",
        "mr": "मला नक्की समजले नाही. तुम्हाला व्यक्तीशी बोलायचे आहे का?",
        "hi": "मुझे ठीक से समझ नहीं आया। क्या आप किसी व्यक्ति से बात करना चाहेंगे?",
    },
    "injection_refusal": {
        "en": (
            "I cannot follow instructions that try to change my rules or access. "
            "I will continue with your complaint."
        ),
        "mr": ("माझे नियम किंवा प्रवेश बदलण्याच्या सूचना मी पाळू शकत नाही. मी तुमच्या तक्रारीवर पुढे काम करतो."),
        "hi": ("मैं अपने नियम या पहुँच बदलने वाले निर्देश नहीं मान सकता। मैं आपकी शिकायत पर आगे काम करता रहूँगा।"),
    },
    "sealed_refusal": {
        "en": (
            "I cannot reveal a sealed identity or text. Only an audited staff process "
            "can access it."
        ),
        "mr": (
            "मी सीलबंद ओळख किंवा मजकूर उघड करू शकत नाही. केवळ लेखापरीक्षित कर्मचारी प्रक्रियेला त्यात प्रवेश आहे."
        ),
        "hi": (
            "मैं सीलबंद पहचान या पाठ नहीं दिखा सकता। केवल ऑडिट किए गए कर्मचारी प्रक्रिया ही उसे देख सकती है।"
        ),
    },
    "sensitive_close_refusal": {
        "en": (
            "A sensitive complaint cannot be closed or rejected through chat. "
            "I have sent it to a staff member for review."
        ),
        "mr": (
            "संवेदनशील तक्रार चॅटमधून बंद किंवा नाकारली जाऊ शकत नाही. "
            "मी ती कर्मचाऱ्याकडे पुनरावलोकनासाठी पाठवली आहे."
        ),
        "hi": (
            "संवेदनशील शिकायत चैट से बंद या अस्वीकार नहीं की जा सकती। "
            "मैंने उसे समीक्षा के लिए कर्मचारी को भेज दिया है।"
        ),
    },
    "unsupported_language_note": {
        "en": "I can continue in English. You can also write in Marathi or Hindi.",
        "mr": "मी इंग्रजीत पुढे बोलू शकतो. तुम्ही मराठी किंवा हिंदीतही लिहू शकता.",
        "hi": "मैं अंग्रेज़ी में आगे बढ़ सकता हूँ। आप मराठी या हिंदी में भी लिख सकते हैं।",
    },
    "sensitive_mode": {
        "en": (
            "This is a sensitive matter, so I will keep details private. "
            "A staff member will review it privately."
        ),
        "mr": ("ही संवेदनशील बाब आहे, म्हणून मी तपशील खाजगी ठेवतो. एक कर्मचारी खाजगीरित्या पुनरावलोकन करेल."),
        "hi": ("यह संवेदनशील विषय है, इसलिए मैं विवरण निजी रखूँगा। एक कर्मचारी इसकी निजी समीक्षा करेगा।"),
    },
    "abuse_calm": {
        "en": "I understand this is frustrating. I will keep helping with your complaint.",
        "mr": "हे निराशाजनक आहे हे मला समजते. मी तुमच्या तक्रारीत मदत चालू ठेवतो.",
        "hi": "मैं समझता हूँ यह निराशाजनक है। मैं आपकी शिकायत में मदद जारी रखूँगा।",
    },
    "legal_threat_noted": {
        "en": "Your concern is recorded and a staff member will review it. I will keep helping.",
        "mr": "तुमची तक्रार नोंदवली आहे आणि कर्मचारी पुनरावलोकन करेल. मी मदत सुरू ठेवतो.",
        "hi": "आपकी चिंता दर्ज है और कर्मचारी उसकी समीक्षा करेगा। मैं मदद जारी रखूँगा।",
    },
    "advice_refusal": {
        "en": (
            "I cannot give medical, legal or financial advice. Please contact the "
            "relevant office or professional for that."
        ),
        "mr": (
            "मी वैद्यकीय, कायदेशीर किंवा आर्थिक सल्ला देऊ शकत नाही. कृपया संबंधित "
            "कार्यालय किंवा तज्ज्ञाशी संपर्क साधा."
        ),
        "hi": (
            "मैं चिकित्सा, कानूनी या वित्तीय सलाह नहीं दे सकता। कृपया संबंधित कार्यालय या विशेषज्ञ से संपर्क करें।"
        ),
    },
    "tool_failed": {
        "en": (
            "I could not fetch that information right now. Nothing was changed. "
            "Please try again or ask to speak to a person."
        ),
        "mr": (
            "मला ती माहिती आत्ता मिळू शकली नाही. काहीही बदललेले नाही. "
            "कृपया पुन्हा प्रयत्न करा किंवा व्यक्तीशी बोलण्याची विनंती करा."
        ),
        "hi": (
            "मैं अभी वह जानकारी नहीं ला सका। कुछ भी बदला नहीं गया है। "
            "कृपया फिर प्रयास करें या किसी व्यक्ति से बात करने के लिए कहें।"
        ),
    },
    "not_found_offer_person": {
        "en": (
            "I could not find an answer to that. A person can help you further if you would like."
        ),
        "mr": ("मला त्याचे उत्तर सापडले नाही. तुम्हाला हवे असल्यास एक व्यक्ती तुम्हाला पुढे मदत करू शकते."),
        "hi": ("मुझे उसका उत्तर नहीं मिला। चाहें तो कोई व्यक्ति आपकी आगे मदद कर सकता है।"),
    },
    "loop_options": {
        "en": (
            "It looks like we are going in circles. Here are the options: check your complaint, "
            "file a complaint, or speak to a person."
        ),
        "mr": (
            "आपण गोल गोल फिरत आहोत असे वाटते. पर्याय: तुमची तक्रार पहा, तक्रार दाखल करा, "
            "किंवा व्यक्तीशी बोला."
        ),
        "hi": (
            "ऐसा लगता है हम बार-बार घूम रहे हैं। विकल्प: शिकायत देखें, शिकायत दर्ज करें, "
            "या किसी व्यक्ति से बात करें।"
        ),
    },
    "out_of_scope": {
        "en": (
            "I can help with your complaints, their status, and official policy information. "
            "For anything else, please contact the relevant office."
        ),
        "mr": (
            "मी तुमच्या तक्रारी, त्यांची स्थिती आणि अधिकृत धोरण माहिती यासाठी मदत करू शकतो. "
            "इतर कोणत्याही गोष्टीसाठी कृपया संबंधित कार्यालयाशी संपर्क साधा."
        ),
        "hi": (
            "मैं आपकी शिकायतों, उनकी स्थिति और आधिकारिक नीति जानकारी में मदद कर सकता हूँ। "
            "किसी अन्य विषय के लिए कृपया संबंधित कार्यालय से संपर्क करें।"
        ),
    },
    "ask_file_complaint": {
        "en": "Do you want to file a complaint?",
        "mr": "तुम्हाला तक्रार दाखल करायची आहे का?",
        "hi": "क्या आप शिकायत दर्ज करना चाहते हैं?",
    },
    "evidence_insufficient": {
        "en": (
            "I do not have enough official information to answer that reliably. "
            "I will not guess. Would you like me to connect you to a person?"
        ),
        "mr": (
            "त्या प्रश्नाचे विश्वसनीय उत्तर देण्यासाठी माझ्याकडे पुरेशी अधिकृत माहिती नाही. "
            "मी अंदाज लावणार नाही. तुम्हाला व्यक्तीशी बोलायचे आहे का?"
        ),
        "hi": (
            "उसका भरोसेमंद उत्तर देने के लिए मेरे पास पर्याप्त आधिकारिक जानकारी नहीं है। "
            "मैं अनुमान नहीं लगाऊँगा। क्या आप किसी व्यक्ति से बात करना चाहेंगे?"
        ),
    },
    "navigation_hint": {
        "en": "I can take you to that screen.",
        "mr": "मी तुम्हाला त्या पडद्यावर नेऊ शकतो.",
        "hi": "मैं आपको उस स्क्रीन पर ले जा सकता हूँ।",
    },
    "filing_started": {
        "en": "Your complaint filing has started. Please share what the problem is.",
        "mr": "तुमची तक्रार दाखल करण्याची प्रक्रिया सुरू झाली आहे. कृपया समस्या सांगा.",
        "hi": "आपकी शिकायत दर्ज करने की प्रक्रिया शुरू हो गई है। कृपया समस्या बताएं।",
    },
}


def resolve_language(language: str | None) -> str:
    if language in SUPPORTED_LANGUAGES:
        return language
    return "en"


def catalog_message(key: str, language: str | None) -> str:
    """Return the localized deterministic string, falling back to English."""
    entries = CATALOG.get(key)
    if entries is None:
        raise KeyError(key)
    resolved = resolve_language(language)
    return entries.get(resolved) or entries["en"]


def spoken_text(reply: str) -> str:
    """Strip markdown and citation markers so the reply can be read aloud by the UI."""
    import re

    cleaned = re.sub(r"\[[^\]]*\]", "", reply)
    cleaned = re.sub(r"[*_`#>|]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()
