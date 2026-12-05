"""Replies proposed by AI assistants, waiting for the owner (ADR 0013, review SEC-1).

An assistant connected over MCP can no longer send. It proposes a reply; the owner sees it in
Kiakia and sends it there. One row per conversation: a newer proposal replaces the older one,
sending any reply deletes it, and deleting the conversation (forget, ADR 0009) deletes it too.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE reply_proposals (
        conversation_id BIGINT      PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        text            TEXT        NOT NULL CHECK (char_length(text) BETWEEN 1 AND 4096),
        source          TEXT        NOT NULL CHECK (char_length(source) BETWEEN 1 AND 100),
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE reply_proposals;")
