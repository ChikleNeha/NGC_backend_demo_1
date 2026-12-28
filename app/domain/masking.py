"""Remove personal data from free text (spec 5.10). Pure code.

Not detected: names, and addresses beyond house numbers and pincodes.
"""

import re

_A = r"(?<![A-Za-z0-9])"
_Z = r"(?![A-Za-z0-9])"
_HOUSE_LABEL = (
    r"(?:(?:flat|house|plot|room|door)(?![A-Za-z])\s*(?:no\.?|number|#)?"
    r"|(?:घर|मकान|फ्लॅट|फ्लैट|प्लॉट)\s*(?:क्रमांक|क्र\.?|नंबर|नं\.?|संख्या)?)"
)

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


def mask_text(value: str) -> str:
    for pattern, replacement in _RULES:
        value = pattern.sub(replacement, value)
    return _PINCODE.sub("[PINCODE]", _NUMBER.sub(_number, value))
