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
