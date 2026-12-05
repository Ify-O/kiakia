"""The triage agent: triage results, run claims, the daily budget, and proposals (ADR 0011, 0013).

Part of PostgresStore (repository.py), split by area in review ARC-11."""

from datetime import date

import psycopg

from kiakia.domain.errors import NotFound
from kiakia.domain.models import Category, Priority, ReplyProposal, Triage, TriageDecision

from ._base import (
    _CLAIM_TRIAGE,
    _LATEST_CUSTOMER_MESSAGE,
    _NEEDING_TRIAGE,
    _RELEASE_TRIAGE_FAILED,
    _RELEASE_TRIAGE_OK,
    _SET_RETRY_AFTER,
    _TRIAGE_BY_CONVERSATION,
    _UPSERT_TRIAGE,
    StoreBase,
    _text,
)


class AgentStore(StoreBase):
    # ---------- TriageStore (ADR 0011) ----------

    def latest_customer_message_id(self, conversation_id: int) -> int | None:
        with self._conn.cursor() as cur:
            cur.execute(_LATEST_CUSTOMER_MESSAGE, (conversation_id,))
            row = cur.fetchone()
        return int(row[0]) if row else None

    def save_triage(self, triage: Triage) -> bool:
        d = triage.decision
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(
                    _UPSERT_TRIAGE,
                    (
                        triage.conversation_id,
                        triage.based_on_message_id,
                        d.priority.value,
                        _text(d.reason),
                        d.category.value,
                        _text(d.suggested_reply),
                        triage.agent,
                        triage.steps,
                        triage.created_at,
                    ),
                )
                return cur.fetchone() is not None
        except psycopg.errors.ForeignKeyViolation:
            raise NotFound(f"Conversation {triage.conversation_id} no longer exists.") from None

    def claim_triage(self, conversation_id: int) -> bool:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(_CLAIM_TRIAGE, (conversation_id,))
                return cur.fetchone() is not None
        except psycopg.errors.ForeignKeyViolation:
            raise NotFound(f"Conversation {conversation_id} does not exist.") from None

    def release_triage(self, conversation_id: int, failed_on: int | None) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            if failed_on is None:
                cur.execute(_RELEASE_TRIAGE_OK, (conversation_id,))
                return
            cur.execute(_RELEASE_TRIAGE_FAILED, {"m": failed_on, "c": conversation_id})
            row = cur.fetchone()
            if row is not None:
                minutes = min(2 ** (int(row[0]) - 1), 1440)
                cur.execute(_SET_RETRY_AFTER, (minutes, conversation_id))

    def get_triage(self, conversation_id: int) -> Triage | None:
        with self._conn.cursor() as cur:
            cur.execute(_TRIAGE_BY_CONVERSATION, (conversation_id,))
            row = cur.fetchone()
        if row is None:
            return None
        cid, based_on, priority, reason, category, reply, agent, steps, created = row
        return Triage(
            conversation_id=cid,
            based_on_message_id=based_on,
            decision=TriageDecision(Priority(priority), reason, Category(category), reply),
            agent=agent,
            steps=steps,
            created_at=created,
        )

    def conversations_needing_triage(self, limit: int) -> list[int]:
        with self._conn.cursor() as cur:
            cur.execute(_NEEDING_TRIAGE, (limit,))
            return [int(r[0]) for r in cur.fetchall()]

    # ---------- AgentBudget (review SEC-4) ----------

    def use_run(self, agent: str, day: date, limit: int) -> bool:
        """One atomic statement, so the API and the watcher can't both take the last run."""
        if limit <= 0:
            return False
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO agent_usage (day, agent, runs) VALUES (%s, %s, 1)
                   ON CONFLICT (day, agent) DO UPDATE SET runs = agent_usage.runs + 1
                   WHERE agent_usage.runs < %s
                   RETURNING runs""",
                (day, agent[:100], limit),
            )
            return cur.fetchone() is not None

    # ---------- ProposalStore (ADR 0013) ----------

    def save_proposal(self, proposal: ReplyProposal) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO reply_proposals (conversation_id, text, source, created_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (conversation_id) DO UPDATE SET
                       text = EXCLUDED.text, source = EXCLUDED.source, created_at = EXCLUDED.created_at""",
                (proposal.conversation_id, _text(proposal.text), proposal.source, proposal.created_at),
            )

    def get_proposal(self, conversation_id: int) -> ReplyProposal | None:
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT conversation_id, text, source, created_at FROM reply_proposals "
                "WHERE conversation_id = %s",
                (conversation_id,),
            )
            row = cur.fetchone()
        return ReplyProposal(*row) if row else None

    def discard_proposal(self, conversation_id: int) -> bool:
        with self._conn.cursor() as cur:
            cur.execute("DELETE FROM reply_proposals WHERE conversation_id = %s", (conversation_id,))
            return cur.rowcount == 1
