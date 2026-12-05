"""Field encryption for the personal details customers give us (ADR 0014, review SEC-5).

    contacts.full_name, phone, email   AES-256-GCM, a fresh 96-bit nonce per value
    contacts.phone_hash, email_hash    HMAC-SHA256 "blind indexes", for exact lookups

A value is stored as `enc:v1:<key id>:<base64url(nonce || ciphertext || tag)>`. The column name
and key id are bound in as associated data, so a value copied into another column or under
another key fails to decrypt instead of being read as something else.

Data keys (DEKs) are random 32-byte keys kept in the `encryption_keys` table, each wrapped
(encrypted) with the master key (KEK), which never touches the database (keys.py). A stolen
database dump or Docker volume therefore holds only ciphertext and wrapped keys.

The blind-index and fingerprint keys are derived from the data key with HKDF, so one secret
serves three purposes without the outputs being related.
"""

import base64
import hashlib
import hmac
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from kiakia.domain.errors import StorageUnavailable

PREFIX = "enc:v1:"
_NONCE = 12


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _derive(key: bytes, purpose: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"kiakia:" + purpose).derive(key)


def normalize(kind: str, value: str) -> str:
    """What counts as "the same" phone or email, so lookups survive formatting.
    Phones: the last 10 digits ("+234 802 555 0123" = "08025550123"). Emails: lower case."""
    if kind == "phone":
        return re.sub(r"\D", "", value)[-10:]
    return value.strip().lower()


class AesGcmFieldCipher:
    def __init__(self, keys: dict[int, bytes]):
        if not keys or any(len(k) != 32 for k in keys.values()):
            raise ValueError("need at least one 32-byte data key")
        self.keys = dict(keys)
        self.current = max(keys)  # new values use the newest key; old ones still decrypt
        self._index_key = _derive(keys[min(keys)], b"blind-index-v1")  # stable across new keys
        self._fingerprint_key = _derive(keys[min(keys)], b"fingerprint-v1")

    def encrypt(self, field: str, value: str | None) -> str | None:
        if value is None:
            return None
        nonce = os.urandom(_NONCE)
        sealed = AESGCM(self.keys[self.current]).encrypt(
            nonce, value.encode(), self._aad(field, self.current)
        )
        return f"{PREFIX}{self.current}:{_b64(nonce + sealed)}"

    def decrypt(self, field: str, value: str | None) -> str | None:
        if value is None or not value.startswith(PREFIX):
            return value  # not encrypted yet (rows from before ADR 0014, until `encrypt-data` runs)
        try:
            key_id_text, payload = value[len(PREFIX) :].split(":", 1)
            key_id = int(key_id_text)
            raw = _unb64(payload)
            return (
                AESGCM(self.keys[key_id])
                .decrypt(raw[:_NONCE], raw[_NONCE:], self._aad(field, key_id))
                .decode()
            )
        except (ValueError, KeyError, InvalidTag) as exc:
            # Never include the value: it is ciphertext of personal data.
            raise StorageUnavailable(
                f"A stored {field} couldn't be decrypted (wrong key or damaged)."
            ) from exc

    def blind_index(self, kind: str, value: str | None) -> str | None:
        if value is None or not normalize(kind, value):
            return None
        return hmac.new(
            self._index_key, f"{kind}:{normalize(kind, value)}".encode(), hashlib.sha256
        ).hexdigest()

    def fingerprint(self, data: str) -> str:
        """A keyed hash (HMAC-SHA256): unlike plain SHA-256, it can't be reversed by guessing the
        text, which matters for short replies like "ok" (review SEC-7)."""
        return hmac.new(self._fingerprint_key, data.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _aad(field: str, key_id: int) -> bytes:
        return f"kiakia:{field}:{key_id}".encode()


class UnencryptedForTests:
    """Stores values as they are. ONLY for unit and storage tests that don't test encryption;
    bootstrap always uses AesGcmFieldCipher (tests/integration/test_encryption.py checks that)."""

    _key = b"\x00" * 32

    def encrypt(self, field: str, value: str | None) -> str | None:
        return value

    def decrypt(self, field: str, value: str | None) -> str | None:
        return value

    def blind_index(self, kind: str, value: str | None) -> str | None:
        if value is None or not normalize(kind, value):
            return None
        return hmac.new(self._key, f"{kind}:{normalize(kind, value)}".encode(), hashlib.sha256).hexdigest()

    def fingerprint(self, data: str) -> str:
        return hmac.new(self._key, data.encode(), hashlib.sha256).hexdigest()
