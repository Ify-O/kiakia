"""Triage agent results (docs/adr/0011).

One row per conversation: the agent's latest priority, reason, category and suggested reply,
and the newest customer message it was based on (to tell whether it is still up to date).
Deleting a conversation or message (e.g. "forget this customer", ADR 0009) deletes the triage.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-05
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE triage_results (
        conversation_id     BIGINT      PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        based_on_message_id BIGINT      NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        priority            TEXT        NOT NULL CHECK (priority IN ('urgent', 'high', 'normal', 'low')),
        reason              TEXT        NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 300),
        category            TEXT        NOT NULL CHECK (category IN ('enquiry', 'order', 'complaint', 'other')),
        suggested_reply     TEXT        NOT NULL CHECK (char_length(suggested_reply) BETWEEN 1 AND 4096),
        agent               TEXT        NOT NULL CHECK (char_length(agent) BETWEEN 1 AND 100),
        steps               INTEGER     NOT NULL CHECK (steps >= 0),
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX ix_triage_results_based_on_message_id ON triage_results (based_on_message_id);
    """)


def downgrade() -> None:
    op.execute("DROP TABLE triage_results;")
