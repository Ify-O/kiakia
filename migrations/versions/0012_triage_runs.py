"""Triage runs: one at a time per conversation, and a growing wait after a failure (review ERR-7, ERR-8).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-05
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE triage_runs (
        conversation_id      BIGINT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        claimed_at           TIMESTAMPTZ,
        failed_on_message_id BIGINT,
        failures             INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0),
        retry_after          TIMESTAMPTZ
    );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE triage_runs;")
