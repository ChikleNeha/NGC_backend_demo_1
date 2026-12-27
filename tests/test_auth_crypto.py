import hashlib

import pytest
from pydantic import SecretStr

from app.auth.crypto import (
    DecryptionError,
    FieldCipher,
    constant_time_equals,
    csrf_token,
    keyed_hash,
    new_otp_code,
    new_token,
    token_hash,
)

OLD_KEY = bytes(range(32))
NEW_KEY = bytes(range(32, 64))
PHONE = "+919876543210"
CONTEXT = "citizens.phone:01ABC"
SECRET = SecretStr("s" * 40)


def test_keyed_hash_depends_on_secret_purpose_and_value() -> None:
    base = keyed_hash(SECRET, "phone", PHONE)
    assert base == keyed_hash(SECRET, "phone", PHONE)
    assert base != keyed_hash(SecretStr("t" * 40), "phone", PHONE)
    assert base != keyed_hash(SECRET, "email", PHONE)
    assert base != keyed_hash(SECRET, "phone", "+919876543211")
    assert PHONE not in base


def test_otp_code_is_six_digits() -> None:
    codes = [new_otp_code() for _ in range(200)]
    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(set(codes)) > 1


def test_tokens_are_unique_and_stored_as_sha256() -> None:
    first, second = new_token(), new_token()
    assert first != second
    assert len(first) >= 43
    assert token_hash(first) == hashlib.sha256(first.encode()).hexdigest()


def test_csrf_token_is_bound_to_the_session() -> None:
    assert csrf_token(SECRET, "a") != csrf_token(SECRET, "b")
    assert constant_time_equals(csrf_token(SECRET, "a"), csrf_token(SECRET, "a"))
    assert not constant_time_equals("a", "é")


def test_encrypt_round_trip_hides_the_value() -> None:
    cipher = FieldCipher({"k1": OLD_KEY})
    first = cipher.encrypt(PHONE, CONTEXT)
    second = cipher.encrypt(PHONE, CONTEXT)
    assert first.key_id == "k1"
    assert first.blob != second.blob
    assert PHONE.encode() not in first.blob
    assert cipher.decrypt(first.key_id, first.blob, CONTEXT) == PHONE


def test_rotation_reads_old_values_and_writes_with_the_new_key() -> None:
    old = FieldCipher({"k1": OLD_KEY}).encrypt(PHONE, CONTEXT)
    rotated = FieldCipher({"k2": NEW_KEY, "k1": OLD_KEY})
    assert rotated.decrypt(old.key_id, old.blob, CONTEXT) == PHONE
    assert rotated.encrypt(PHONE, CONTEXT).key_id == "k2"


@pytest.mark.parametrize("case", ["context", "key_id", "tampered", "short"])
def test_decrypt_rejects_bad_input(case: str) -> None:
    cipher = FieldCipher({"k1": OLD_KEY})
    value = cipher.encrypt(PHONE, CONTEXT)
    key_id, blob, context = value.key_id, value.blob, CONTEXT
    if case == "context":
        context = "citizens.phone:02XYZ"
    elif case == "key_id":
        key_id = "k9"
    elif case == "tampered":
        blob = blob[:-1] + bytes([blob[-1] ^ 1])
    else:
        blob = blob[:10]
    with pytest.raises(DecryptionError):
        cipher.decrypt(key_id, blob, context)
