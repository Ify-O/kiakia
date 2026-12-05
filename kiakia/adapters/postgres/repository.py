"""PostgreSQL adapter: the ONLY place in Kiakia that reads or writes the database.

Implements every storage port. One class for the app to use, put together from one part per
area (review ARC-11): messages.py, conversations.py, customers.py, idempotency.py, agents.py;
the shared SQL and helpers are in _base.py.
Uses psycopg 3, the current PostgreSQL driver for Python.

- All SQL is parameterised (%s placeholders), never built from strings.
- The connection is passed in (dependency injection), so tests can use their own.
- Connections run in autocommit mode; every write that must be all-or-nothing
  is wrapped in an explicit `with conn.transaction():` block.
"""

import psycopg

from kiakia.domain.errors import StorageUnavailable

from ._base import (
    IDEMPOTENCY_TTL,
    _connection_errors_are_storage_unavailable,
    _one,
    connect,
    connection_kwargs,
)
from .agents import AgentStore
from .conversations import ConversationStore
from .customers import CustomerStore
from .idempotency import IdempotencyKeys
from .messages import MessageStore

__all__ = ["IDEMPOTENCY_TTL", "PostgresStore", "connect", "connection_kwargs"]


@_connection_errors_are_storage_unavailable
class PostgresStore(MessageStore, ConversationStore, CustomerStore, IdempotencyKeys, AgentStore):
    """The whole store: one connection, every port."""

    # ---------- Demo mode (ADR 0008) ----------

    def reset_demo_data(self) -> None:
        """Delete ALL data, for re-seeding the demo. Refuses unless this is a *demo* database."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            name: str = _one(cur)[0]
            if not name.endswith("demo"):
                raise StorageUnavailable(f"refusing to wipe {name!r}: only a demo database may be reset")
            cur.execute(
                "TRUNCATE messages, conversations, contact_identities, contacts, sync_cursors, import_runs, "
                "rejected_updates, idempotency_keys, consent_events, privacy_log, reply_proposals "
                "RESTART IDENTITY CASCADE"
            )

    # ---------- HealthCheck ----------

    def ping(self) -> None:
        try:
            with self._conn.cursor() as cur:
                cur.execute("SELECT 1")
        except psycopg.Error as exc:
            raise StorageUnavailable("The database is not reachable.") from exc
