"""Remove personal data from free text (spec 5.10, Ext2). Pure code.

Phone, email, ID and address labels are always masked. Name/address phrases are
conservative: they require an explicit label such as "my name is", "मेरा नाम",
"माझे नाव", "address:", "पता:" or "पत्ता:". Landmarks are masked only when the
caller flags them. Ordinary complaint content is left alone when in doubt.
"""

import re

_A = r"(?<![A-Za-z0-9])"
_Z = r"(?![A-Za-z0-9])"
_HOUSE_LABEL = (
    r"(?:(?:flat|house|plot|room|door)(?![A-Za-z])\s*(?:no\.?|number|#)?"
    r"|(?:घर|मकान|फ्लॅट|फ्लैट|प्लॉट)\s*(?:क्रमांक|क्र\.?|नंबर|नं\.?|संख्या)?)"
)

# Stop words end a captured name/address so the rest of the complaint survives.
_NAME_STOP_WORDS = (
    "and|aur|or|but|lekin|please|is|are|was|were|hai|hain|ho|me|my|i|we|the|a|an|to|for|of|"
    "from|at|in|on|with|no|not|complaint|water|"
    "है|हैं|आहे|आहेत|आहोत|नाही|नहीं|आणि|और|पण|परंतु|कृपया"
)
_ADDR_STOP_WORDS = (
    "and|aur|or|but|lekin|please|is|are|was|were|hai|hain|ho|no|not|complaint|"
    "call|phone|mobile|contact|email|"
    "है|हैं|आहे|आहेत|आहोत|नाही|नहीं|आणि|और|पण|परंतु|कृपया"
)
_NAME_STOP = rf"(?!(?:{_NAME_STOP_WORDS})(?![A-Za-z\u0900-\u097F]))"
_ADDR_STOP = rf"(?!(?:{_ADDR_STOP_WORDS})(?![A-Za-z\u0900-\u097F]))"
_NAME_TOKEN = rf"{_NAME_STOP}[A-Za-z\u0900-\u097F][A-Za-z\u0900-\u097F'\u2019\-]*"
_NAME_SEQ = rf"{_NAME_TOKEN}(?:\s+{_NAME_TOKEN}){{0,3}}"
_ADDR_TOKEN = rf"{_ADDR_STOP}[A-Za-z0-9\u0900-\u097F][A-Za-z0-9\u0900-\u097F/#'\u2019\-]*"
_ADDR_SEQ = rf"{_ADDR_TOKEN}(?:(?:\s*,\s*|\s+){_ADDR_TOKEN}){{0,15}}"

_NAME_RULES = [
    re.compile(
        rf"(?P<label>\b(?:my\s+name\s+is|my\s+name'?s|myself(?:\s+is)?|"
        rf"mera\s+naam(?:\s+is)?|mera\s+nam(?:\s+is)?|meri\s+naam(?:\s+is)?|"
        rf"name\s+is)\b\s*[:\uff1a\-]?\s*)(?P<name>{_NAME_SEQ})",
        re.I,
    ),
    re.compile(rf"(?P<label>\bname\s*[:\uff1a\-]\s*)(?P<name>{_NAME_SEQ})", re.I),
    re.compile(
        rf"(?P<label>(?:मेरा\s+नाम|माझे\s+नाव|माझं\s+नाव|माझे\s+नाम)\s*[:\uff1a\-]?\s*)"
        rf"(?P<name>{_NAME_SEQ})"
    ),
    re.compile(rf"(?P<label>(?:नाम|नाव)\s*[:\uff1a\-]\s*)(?P<name>{_NAME_SEQ})"),
]

_ADDRESS_RULES = [
    re.compile(
        rf"(?P<label>\b(?:my\s+(?:home\s+|residential\s+)?address(?:\s+is)?|"
        rf"(?:home|residential)\s+address(?:\s+is)?|address\s+is|"
        rf"i\s+live\s+at|i\s+am\s+living\s+at|living\s+at|residing\s+at|"
        rf"reside\s+at|stay\s+at)\b\s*[:\uff1a\-]?\s*)(?P<addr>{_ADDR_SEQ})",
        re.I,
    ),
    re.compile(rf"(?P<label>\baddress\s*[:\uff1a\-]\s*)(?P<addr>{_ADDR_SEQ})", re.I),
    re.compile(
        rf"(?P<label>(?:मेरा\s+पता|माझा\s+पत्ता|माझं\s+पत्ता)\s*[:\uff1a\-]?\s*)"
        rf"(?P<addr>{_ADDR_SEQ})"
    ),
    re.compile(rf"(?P<label>(?:पता|पत्ता)\s*[:\uff1a\-]\s*)(?P<addr>{_ADDR_SEQ})"),
]

_LANDMARK_RULES = [
    re.compile(
        rf"(?P<label>\b(?:near\s+landmark|landmark)\s*[:\uff1a\-]?\s*)(?P<addr>{_ADDR_SEQ})",
        re.I,
    ),
    re.compile(rf"(?P<label>(?:लँडमार्क|लैंडमार्क|संदर्भस्थळ)\s*[:\uff1a\-]?\s*)(?P<addr>{_ADDR_SEQ})"),
]

_RULES = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"[\w.-]{2,}@[A-Za-z][A-Za-z0-9]+"), "[UPI]"),
    (re.compile(_A + r"[A-Z]{5}\d{4}[A-Z]" + _Z, re.I), "[PAN]"),
    (re.compile(_A + r"[A-Z]{4}0[A-Z0-9]{6}" + _Z, re.I), "[BANK]"),
    (
        re.compile(
            r"(?<![A-Za-z])(" + _HOUSE_LABEL + r"\s*[:-]?\s*)\d+(?:[/-][\dA-Za-z]+)*",
            re.I,
        ),
        r"\1[HOUSE]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z])((?:pin(?:\s*code)?|पिन(?:\s*कोड)?)\s*[:-]?\s*)"
            r"\d{3}\s?\d{3}(?!\d)",
            re.I,
        ),
        r"\1[PINCODE]",
    ),
]
# \d also matches Devanagari digits.
_NUMBER = re.compile(r"(?<!\d)\+?\d(?:[ .-]{0,3}\d){8,}(?!\d)")
_PINCODE = re.compile(r"(?<!\d)[4४][0-4०-४]\d\s?\d{3}(?!\d)")  # Maharashtra  # noqa: RUF001


def _name(match: re.Match[str]) -> str:
    return f"{match.group('label')}[NAME]"


def _address(match: re.Match[str]) -> str:
    return f"{match.group('label')}[ADDRESS]"


def _landmark(match: re.Match[str]) -> str:
    return f"{match.group('label')}[LANDMARK]"


def mask_names_and_addresses(value: str, *, mask_landmarks: bool = False) -> str:
    """Mask explicitly labelled names and addresses in en/hi/mr/Hinglish."""
    for pattern in _NAME_RULES:
        value = pattern.sub(_name, value)
    for pattern in _ADDRESS_RULES:
        value = pattern.sub(_address, value)
    if mask_landmarks:
        for pattern in _LANDMARK_RULES:
            value = pattern.sub(_landmark, value)
    return value


def _number(match: re.Match[str]) -> str:
    found = match.group()
    digits = "".join(str(int(c)) for c in found if c.isdecimal())
    size = len(digits)
    if (
        found.startswith("+")
        or size == 10
        or (size == 11 and digits.startswith("0"))
        or (size == 12 and digits.startswith("91"))
    ):
        return "[PHONE]"
    return "[ID_NUMBER]" if size == 12 else "[ACCOUNT]"


def mask_text(value: str, *, mask_landmarks: bool = False) -> str:
    value = mask_names_and_addresses(value, mask_landmarks=mask_landmarks)
    for pattern, replacement in _RULES:
        value = pattern.sub(replacement, value)
    return _PINCODE.sub("[PINCODE]", _NUMBER.sub(_number, value))


def mask_for_model(value: str, *, sealed: bool = False, mask_landmarks: bool = False) -> str | None:
    """Text safe for an external model/log/trace. Sealed text is withheld, never sent."""
    if sealed:
        return None
    return mask_text(value, mask_landmarks=mask_landmarks)
