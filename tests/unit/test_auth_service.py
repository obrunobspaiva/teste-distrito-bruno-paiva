"""Unit tests for the password and token primitives in src/auth/service.py.

No database and no HTTP: these exercise the pure functions directly.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt

from src.auth.service import (
    create_access_token,
    hash_password,
    verify_password,
)
from src.config import settings


class TestPasswordHashing:
    def test_hash_is_not_the_plaintext(self):
        hashed = hash_password("correct horse battery staple")
        assert hashed != "correct horse battery staple"
        assert hashed.startswith("$2")

    def test_verify_accepts_the_right_password(self):
        hashed = hash_password("s3cret-password")
        assert verify_password("s3cret-password", hashed) is True

    def test_verify_rejects_the_wrong_password(self):
        hashed = hash_password("s3cret-password")
        assert verify_password("wrong-password", hashed) is False

    def test_same_password_hashes_differently_each_time(self):
        # bcrypt salts every hash, so two hashes of one password must differ.
        first = hash_password("same-password")
        second = hash_password("same-password")
        assert first != second
        assert verify_password("same-password", first)
        assert verify_password("same-password", second)


class TestAccessToken:
    def test_token_carries_the_user_id_as_subject(self):
        user_id = uuid.uuid4()
        token = create_access_token(user_id)

        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
        assert payload["sub"] == str(user_id)

    def test_token_expires_in_the_configured_window(self):
        token = create_access_token(uuid.uuid4())
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])

        expires_at = datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
        expected = datetime.now(timezone.utc) + timedelta(
            minutes=settings.access_token_expire_minutes
        )
        # A minute of slack absorbs the time spent inside the test itself.
        assert abs((expires_at - expected).total_seconds()) < 60

    def test_token_signed_with_another_key_is_rejected(self):
        token = create_access_token(uuid.uuid4())
        with pytest.raises(Exception):
            jwt.decode(token, "a-different-secret", algorithms=[settings.algorithm])

    def test_tampered_token_is_rejected(self):
        token = create_access_token(uuid.uuid4())
        header, payload, signature = token.split(".")

        # Flip the FIRST character of the signature, not the last. An HMAC-SHA256
        # signature is 32 bytes = 256 bits, and base64url packs 6 bits per
        # character — so the final character carries only 4 meaningful bits and
        # its low 2 bits are discarded padding. Changing it can leave the decoded
        # signature byte-identical, which made this test pass or fail depending
        # on the randomly generated subject.
        tampered_signature = ("B" if signature[0] != "B" else "C") + signature[1:]
        tampered = f"{header}.{payload}.{tampered_signature}"

        with pytest.raises(Exception):
            jwt.decode(tampered, settings.secret_key, algorithms=[settings.algorithm])

    def test_token_with_a_tampered_payload_is_rejected(self):
        # The signature covers the payload, so re-encoding a different subject
        # without re-signing must not validate.
        token = create_access_token(uuid.uuid4())
        header, _payload, signature = token.split(".")
        forged_payload = jwt.encode(
            {"sub": str(uuid.uuid4())}, "another-secret", algorithm=settings.algorithm
        ).split(".")[1]

        with pytest.raises(Exception):
            jwt.decode(
                f"{header}.{forged_payload}.{signature}",
                settings.secret_key,
                algorithms=[settings.algorithm],
            )
