"""Paid triage runs per day, so a flood of requests can't run up the AI bill (review SEC-4).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-05
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE agent_usage (
        day   DATE    NOT NULL,
        agent TEXT    NOT NULL CHECK (char_length(agent) BETWEEN 1 AND 100),
        runs  INTEGER NOT NULL CHECK (runs >= 0),
        PRIMARY KEY (day, agent)
    );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE agent_usage;")
