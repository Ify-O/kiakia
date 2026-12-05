"""Encrypt the details customers give us; blind indexes to find them (ADR 0014, review SEC-5).

- encryption_keys: data keys, each wrapped with the master key (which is never stored here).
- contacts.phone_hash / email_hash: HMAC-SHA256 of the normalised value, for exact lookups now
  that phone and email are ciphertext. Existing rows are encrypted by `kiakia.cli encrypt-data`
  (scripts/start.sh runs it), because migrations can't reach the Keychain.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-05
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE encryption_keys (
        id         SERIAL      PRIMARY KEY,
        wrapped    BYTEA       NOT NULL CHECK (octet_length(wrapped) = 60),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    ALTER TABLE contacts
        ADD COLUMN phone_hash TEXT CHECK (phone_hash ~ '^[0-9a-f]{64}$'),
        ADD COLUMN email_hash TEXT CHECK (email_hash ~ '^[0-9a-f]{64}$'),
        ADD CONSTRAINT ck_contacts_hashes_follow_values
            CHECK ((phone IS NULL) = (phone_hash IS NULL) OR phone_hash IS NULL);
    CREATE INDEX ix_contacts_phone_hash ON contacts (phone_hash) WHERE phone_hash IS NOT NULL;
    CREATE INDEX ix_contacts_email_hash ON contacts (email_hash) WHERE email_hash IS NOT NULL;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE contacts DROP CONSTRAINT ck_contacts_hashes_follow_values,
        DROP COLUMN email_hash, DROP COLUMN phone_hash;
    DROP TABLE encryption_keys;
    """)
