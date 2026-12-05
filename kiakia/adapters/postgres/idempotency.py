"""Idempotency keys for replies (ADR 0004).

Part of PostgresStore (repository.py), split by area in review ARC-11."""

from kiakia.domain.models import ClaimOutcome, IdempotencyClaim

from ._base import IDEMPOTENCY_TTL, StoreBase, _one


class IdempotencyKeys(StoreBase):
    # ---------- IdempotencyStore ----------

    def claim(self, scope: str, key: str, request_hash: str) -> IdempotencyClaim:
        with self._conn.transaction(), self._conn.cursor() as cur:
            # Sweep COMPLETED keys older than the TTL (all of them, not only this one: random UI
            # keys are never reused, so a per-key cleanup would let the table grow forever).
            # In-progress keys are kept: that reply may have reached the customer (review ERR-5).
            cur.execute(
                "DELETE FROM idempotency_keys "
                "WHERE status = 'completed' AND created_at < now() - %s::interval",
                (IDEMPOTENCY_TTL,),
            )
            # Atomic "first one wins": a concurrent identical claim waits on the primary key.
            cur.execute(
                """INSERT INTO idempotency_keys (scope, key, request_hash, status)
                   VALUES (%s, %s, %s, 'in_progress')
                   ON CONFLICT (scope, key) DO NOTHING
                   RETURNING key""",
                (scope, key, request_hash),
            )
            if cur.fetchone() is not None:
                return IdempotencyClaim(ClaimOutcome.NEW)
            cur.execute(
                "SELECT request_hash, status, message_id FROM idempotency_keys WHERE scope = %s AND key = %s",
                (scope, key),
            )
            stored_hash, status, message_id = _one(cur)
        if stored_hash != request_hash:
            return IdempotencyClaim(ClaimOutcome.MISMATCH)
        if status == "in_progress":
            return IdempotencyClaim(ClaimOutcome.IN_PROGRESS)
        return IdempotencyClaim(ClaimOutcome.REPLAY, message_id=message_id)

    def release(self, scope: str, key: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                "DELETE FROM idempotency_keys WHERE scope = %s AND key = %s AND status = 'in_progress'",
                (scope, key),
            )
