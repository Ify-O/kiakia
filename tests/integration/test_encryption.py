"""Encryption at rest, end to end against the test database (ADR 0014, SEC-5, SEC-7)."""

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from kiakia.adapters.crypto.fields import AesGcmFieldCipher
from kiakia.adapters.postgres.repository import PostgresStore
from kiakia.bootstrap import app
from kiakia.domain.models import (
    Channel,
    ConsentChange,
    ConsentKind,
    ConsentStatus,
    CustomerDetailsInput,
    CustomerFilter,
    Direction,
    Message,
    MessageKind,
    Sender,
)
from tests.conftest import TEST_DB

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ADA = Sender("9001", "Ada Test", "ada_test")


def _seed(store):
    store.save_messages(
        [Message(Channel.TELEGRAM, "9001", "1", Direction.IN, MessageKind.TEXT, NOW, ADA, "hello")]
    )
    customer = store.list_customers(CustomerFilter(), 10, None)[0]
    store.record_consent(
        ConsentChange(
            customer.id,
            ConsentKind.DETAILS,
            ConsentStatus.GRANTED,
            ConsentStatus.GRANTED,
            details=CustomerDetailsInput("Ada Obi", "+234 802 555 0123", "Ada@Example.com"),
        )
    )
    return customer.id


@pytest.fixture
def services(test_db_settings, conn):
    with app(test_db_settings.model_copy(update={"db_name": TEST_DB})) as s:
        yield s


def test_bootstrap_encrypts_details_and_search_still_finds_them(services, conn):
    assert isinstance(services.store._cipher, AesGcmFieldCipher)  # never the test pass-through
    cid = _seed(services.store)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT full_name, phone, email, phone_hash, email_hash FROM contacts WHERE id = %s", (cid,)
        )
        full, phone, email, phone_hash, email_hash = cur.fetchone()
    for raw in (full, phone, email):
        assert raw.startswith("enc:v1:")
    assert "Ada" not in full and "802" not in phone and "example" not in email.lower()
    assert len(phone_hash) == 64 and len(email_hash) == 64

    c = services.get_customer().run(cid).customer
    assert (c.full_name, c.phone, c.email) == ("Ada Obi", "+234 802 555 0123", "Ada@Example.com")
    for search in ("08025550123", "+2348025550123", "ada@example.com", "ada_test", "Ada"):
        found = services.store.list_customers(CustomerFilter(search=search), 10, None)
        assert [x.id for x in found] == [cid], search
    assert services.store.list_customers(CustomerFilter(search="Obi"), 10, None) == []  # full name: encrypted


def test_withdrawal_erases_values_and_hashes(services, conn):
    cid = _seed(services.store)
    services.store.record_consent(
        ConsentChange(cid, ConsentKind.DETAILS, ConsentStatus.WITHDRAWN, ConsentStatus.WITHDRAWN)
    )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT full_name, phone, email, phone_hash, email_hash FROM contacts WHERE id = %s", (cid,)
        )
        assert cur.fetchone() == (None, None, None, None, None)


def test_encrypt_existing_converts_old_plain_rows_once(services, conn):
    plain = PostgresStore(conn)  # stores as-is, like a database from before ADR 0014
    cid = _seed(plain)
    assert services.store.encrypt_existing() == 1
    assert services.store.encrypt_existing() == 0  # idempotent
    assert services.get_customer().run(cid).customer.phone == "+234 802 555 0123"
    assert [c.id for c in services.store.list_customers(CustomerFilter(search="08025550123"), 5, None)] == [
        cid
    ]


def test_forget_also_deletes_their_dead_letters_and_reply_keys(services, conn):
    cid = _seed(services.store)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO rejected_updates (source, ref, reason, raw) VALUES "
            "('telegram', '1', 'bad', %s), ('telegram', '2', 'bad', %s)",
            (
                Jsonb({"message": {"chat": {"id": 9001}, "text": "Ada's secret"}}),
                Jsonb({"message": {"chat": {"id": 7}}}),
            ),
        )
    services.store.forget_customer(cid)
    with conn.cursor() as cur:
        cur.execute("SELECT ref FROM rejected_updates ORDER BY ref")
        assert [r[0] for r in cur.fetchall()] == ["2"]  # someone else's stays


def test_retention_purges_old_records(services, conn):
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO rejected_updates (source, ref, reason, raw, received_at) VALUES "
            "('telegram', 'old', 'bad', '{}', %s), ('telegram', 'new', 'bad', '{}', %s)",
            (NOW - timedelta(days=40), NOW),
        )
    counts = services.store.purge_expired(dead_letters_days=30, runs_days=90)
    assert counts["rejected_updates"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT ref FROM rejected_updates")
        assert [r[0] for r in cur.fetchall()] == ["new"]
