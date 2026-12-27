"""Hashing, tokens and field encryption (spec 5.2, 5.5, 5.10)."""

import hashlib
import hmac
import os
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from app.config import Settings, parse_field_keys

OTP_DIGITS = 6
TOKEN_BYTES = 32  # 256 bits
NONCE_BYTES = 12
DATA_KEY_BYTES = 32
TAG_BYTES = 16
WRAPPED_KEY_BYTES = DATA_KEY_BYTES + TAG_BYTES

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid() -> str:
    """Sortable id (D15): 48 bit millisecond time, then 80 random bits."""
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    return "".join(CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))


def keyed_hash(secret: SecretStr, purpose: str, value: str) -> str:
    """HMAC-SHA256. `purpose` keeps hashes made for one use from matching another."""
    message = f"{purpose}\x00{value}".encode()
    return hmac.new(secret.get_secret_value().encode(), message, hashlib.sha256).hexdigest()


def email_hash(pepper: SecretStr, email: str) -> str:
    return keyed_hash(pepper, "email", email.strip().lower())


def new_otp_code() -> str:
    return f"{secrets.randbelow(10**OTP_DIGITS):0{OTP_DIGITS}d}"


def new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_hash(token: str) -> str:
    """Only this is stored for a session token."""
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(session_secret: SecretStr, session_token: str) -> str:
    """Signed double submit: the CSRF value is tied to one session."""
    return keyed_hash(session_secret, "csrf", session_token)


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


class DecryptionError(Exception):
    """The value cannot be decrypted. The message never contains data."""


@dataclass(frozen=True)
class Encrypted:
    key_id: str
    blob: bytes


class FieldCipher:
    """AES-256-GCM envelope encryption.

    Each value gets its own data key, which is wrapped by a master key.
    `context` (for example "citizens.phone:<id>") must match on decrypt,
    so a value copied to another row or column is rejected.
    """

    def __init__(self, keys: Mapping[str, bytes]) -> None:
        if not keys:
            raise ValueError("at least one key is required")
        self._keys = {key_id: AESGCM(key) for key_id, key in keys.items()}
        self.active_key_id = next(iter(keys))

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(parse_field_keys(settings.field_encryption_keys.get_secret_value()))

    def encrypt(self, plaintext: str, context: str) -> Encrypted:
        key_id = self.active_key_id
        data_key = os.urandom(DATA_KEY_BYTES)
        wrap_nonce = os.urandom(NONCE_BYTES)
        data_nonce = os.urandom(NONCE_BYTES)
        wrapped = self._keys[key_id].encrypt(wrap_nonce, data_key, f"{key_id}|{context}".encode())
        sealed = AESGCM(data_key).encrypt(data_nonce, plaintext.encode(), context.encode())
        return Encrypted(key_id, wrap_nonce + wrapped + data_nonce + sealed)

    def decrypt(self, key_id: str, blob: bytes, context: str) -> str:
        master = self._keys.get(key_id)
        if master is None:
            raise DecryptionError("unknown key id")
        wrapped_end = NONCE_BYTES + WRAPPED_KEY_BYTES
        data_start = wrapped_end + NONCE_BYTES
        if len(blob) < data_start + TAG_BYTES:
            raise DecryptionError("value is too short")
        try:
            data_key = master.decrypt(
                blob[:NONCE_BYTES],
                blob[NONCE_BYTES:wrapped_end],
                f"{key_id}|{context}".encode(),
            )
            plaintext = AESGCM(data_key).decrypt(
                blob[wrapped_end:data_start], blob[data_start:], context.encode()
            )
        except InvalidTag:
            raise DecryptionError("value failed authentication") from None
        return plaintext.decode()
