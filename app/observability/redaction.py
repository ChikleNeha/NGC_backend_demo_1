"""Secret redaction shared by LLM errors, logs and test tracebacks.

Only removes credentials (provider keys, Authorization headers). Personal data masking
stays in masking.py. Never log the original value before it passes through here.
"""

import re
from collections.abc import Mapping

REDACTED = "[REDACTED]"

_AUTH_HEADER = re.compile(
    r"(?i)\b((?:proxy-)?authorization['\"]?\s*[:=]\s*['\"]?)"
    r"(?:[a-z]+\s+)?[^\s'\",;}]+"
)
_API_KEY_HEADER = re.compile(r"(?i)\b((?:x[-_])?api[-_]?key['\"]?\s*[:=]\s*['\"]?)[^\s'\",;}]+")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{4,}")
_KEY_SHAPES = (
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bxai-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"),
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|apikey)"
    r"(['\"]?\s*[:=]\s*['\"]?)[^\s&'\",;}]+"
)


def redact_secrets(text: str) -> str:
    """Replace credentials and Authorization header values with [REDACTED]."""
    text = _AUTH_HEADER.sub(rf"\1{REDACTED}", text)
    text = _API_KEY_HEADER.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(rf"\1 {REDACTED}", text)
    for pattern in _KEY_SHAPES:
        text = pattern.sub(REDACTED, text)
    return _SECRET_ASSIGNMENT.sub(rf"\1\2{REDACTED}", text)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy safe to log or show; Authorization and API key headers are masked."""
    result: dict[str, str] = {}
    for key, value in headers.items():
        normalized = key.lower().replace("_", "-")
        if (
            normalized in {"authorization", "proxy-authorization", "x-api-key", "api-key"}
            or "token" in normalized
            or "secret" in normalized
        ):
            result[key] = REDACTED
        else:
            result[key] = redact_secrets(value)
    return result
