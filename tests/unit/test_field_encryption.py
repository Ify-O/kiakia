"""Field encryption and blind indexes (adapters/crypto, ADR 0014), and log redaction (SEC-10)."""

import logging

import pytest

from kiakia.adapters.crypto.fields import PREFIX, AesGcmFieldCipher, normalize
from kiakia.adapters.crypto.keys import decode_master_key
from kiakia.config import ConfigError
from kiakia.domain.errors import StorageUnavailable
from kiakia.infrastructure.logs import RedactingFormatter, redact

KEY1, KEY2 = b"\x01" * 32, b"\x02" * 32


def test_round_trip_with_fresh_nonces():
    c = AesGcmFieldCipher({1: KEY1})
    a, b = c.encrypt("phone", "+234 802 555 0123"), c.encrypt("phone", "+234 802 555 0123")
    assert a.startswith(PREFIX + "1:") and a != b  # same value, different ciphertext
    assert "802" not in a
    assert c.decrypt("phone", a) == "+234 802 555 0123"
    assert c.encrypt("phone", None) is None and c.decrypt("phone", None) is None


def test_a_value_moved_to_another_column_or_tampered_with_does_not_decrypt():
    c = AesGcmFieldCipher({1: KEY1})
    phone = c.encrypt("phone", "+2348025550123")
    with pytest.raises(StorageUnavailable, match="email") as exc:
        c.decrypt("email", phone)
    assert "234" not in str(exc.value)  # never echoes data
    tampered = phone[:-2] + ("A" if phone[-2] != "A" else "B") + phone[-1]
    with pytest.raises(StorageUnavailable):
        c.decrypt("phone", tampered)


def test_old_values_still_read_after_a_new_key_and_plain_legacy_values_pass_through():
    old = AesGcmFieldCipher({1: KEY1}).encrypt("email", "ada@example.com")
    both = AesGcmFieldCipher({1: KEY1, 2: KEY2})
    assert both.decrypt("email", old) == "ada@example.com"
    assert both.encrypt("email", "x@y.z").startswith(PREFIX + "2:")  # new values: newest key
    assert both.decrypt("email", "plain@example.com") == "plain@example.com"  # before encrypt-data


def test_blind_index_matches_formatting_variants_and_is_keyed():
    c = AesGcmFieldCipher({1: KEY1})
    assert c.blind_index("phone", "+234 802 555 0123") == c.blind_index("phone", "08025550123")
    assert c.blind_index("email", " Ada@Example.com ") == c.blind_index("email", "ada@example.com")
    assert c.blind_index("phone", "08025550123") != c.blind_index("email", "08025550123")
    assert c.blind_index("phone", "abc") is None
    other = AesGcmFieldCipher({1: KEY2})
    assert other.blind_index("phone", "08025550123") != c.blind_index("phone", "08025550123")
    # A new data key doesn't change the index, so lookups keep working after rotation.
    assert AesGcmFieldCipher({1: KEY1, 2: KEY2}).blind_index("phone", "08025550123") == c.blind_index(
        "phone", "08025550123"
    )
    assert normalize("phone", "+234 (802) 555-0123") == "8025550123"


def test_fingerprints_are_keyed():
    assert AesGcmFieldCipher({1: KEY1}).fingerprint("ok") != AesGcmFieldCipher({1: KEY2}).fingerprint("ok")


def test_master_key_must_be_32_bytes():
    assert decode_master_key("AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE") == KEY1
    for bad in ("", "short", "!!!!"):
        with pytest.raises(ConfigError, match="32 random bytes"):
            decode_master_key(bad)


def test_logs_never_carry_customer_details():
    line = redact(
        "duplicate key value violates unique constraint DETAIL: Key (external_id)=(+2348025550123) already "
        "exists. from ada@example.com via https://api.telegram.org/bot123456:" + "A" * 35 + "/getUpdates"
    )
    assert "2348025550123" not in line and "ada@example.com" not in line and "AAAA" not in line
    assert "Key (external_id)=(…)" in line and "<email>" in line
    assert redact("conversation 42 at 2026-12-05 10:00") == "conversation 42 at 2026-12-05 10:00"


def test_formatter_redacts_tracebacks_too():
    try:
        raise ValueError("bad phone +234 802 555 0123")
    except ValueError:
        record = logging.LogRecord(
            "t", logging.ERROR, __file__, 1, "failed for %s", ("ada@example.com",), None
        )
        import sys

        record.exc_info = sys.exc_info()
    out = RedactingFormatter().format(record)
    assert "ada@example.com" not in out and "555 0123" not in out and "ValueError" in out
