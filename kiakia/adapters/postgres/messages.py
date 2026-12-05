"""Saving and reading messages, replies, dead letters, cursors and import runs.

Part of PostgresStore (repository.py), split by area in review ARC-11."""

from datetime import datetime

import psycopg
from psycopg.types.json import Jsonb

from kiakia.domain.errors import IdempotencyConflict, StorageUnavailable
from kiakia.domain.models import (
    Channel,
    Direction,
    Message,
    Reject,
    RunStatus,
    StoredMessage,
    WaitingCustomer,
)

from ._base import (
    _INSERT_REPLY,
    _MESSAGE_BY_ID,
    _TOUCH_INBOUND,
    _TOUCH_OUTBOUND,
    _WAITING_SQL,
    StoreBase,
    _json_dumps,
    _one,
    _stored,
    _text,
)


class MessageStore(StoreBase):
    # ---------- MessageRepository ----------

    def save_messages(self, messages: list[Message]) -> int:
        """Save a batch in ONE transaction: all or nothing. Idempotent."""
        if not messages:
            return 0
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                for m in messages:
                    contact_id = self._contact_id(cur, m)
                    conversation_id = self._conversation_id(cur, m, contact_id)
                    self._upsert_message(cur, m, conversation_id)
                    self._touch_conversation(cur, m, conversation_id)
        except psycopg.OperationalError as exc:
            raise StorageUnavailable(f"saving messages failed: {exc}") from exc
        return len(messages)

    def _contact_id(self, cur: psycopg.Cursor, m: Message) -> int:
        cur.execute(
            "SELECT contact_id FROM contact_identities WHERE channel = %s AND external_id = %s",
            (m.channel.value, m.sender.external_id),
        )
        row = cur.fetchone()
        if row:
            contact_id: int = row[0]
            # Keep the latest platform name/username. A name the customer gave us lives in
            # full_name (ADR 0009), so the two never overwrite each other.
            cur.execute(
                "UPDATE contacts SET display_name = %s WHERE id = %s",
                (_text(m.sender.display_name), contact_id),
            )
            cur.execute(
                "UPDATE contact_identities SET username = %s WHERE channel = %s AND external_id = %s",
                (_text(m.sender.username), m.channel.value, m.sender.external_id),
            )
            return contact_id
        cur.execute(
            "INSERT INTO contacts (display_name) VALUES (%s) RETURNING id", (_text(m.sender.display_name),)
        )
        new_id: int = _one(cur)[0]
        cur.execute(
            "INSERT INTO contact_identities (contact_id, channel, external_id, username) "
            "VALUES (%s, %s, %s, %s)",
            (new_id, m.channel.value, m.sender.external_id, _text(m.sender.username)),
        )
        return new_id

    def _conversation_id(self, cur: psycopg.Cursor, m: Message, contact_id: int) -> int:
        cur.execute(
            """INSERT INTO conversations (channel, external_chat_id, contact_id)
               VALUES (%s, %s, %s)
               ON CONFLICT (channel, external_chat_id) DO UPDATE SET channel = EXCLUDED.channel
               RETURNING id""",
            (m.channel.value, m.external_chat_id, contact_id),
        )
        conversation_id: int = _one(cur)[0]
        return conversation_id

    def _upsert_message(self, cur: psycopg.Cursor, m: Message, conversation_id: int) -> None:
        # Same (channel, chat, message id) = same message: update it (e.g. an edit), never duplicate.
        # Only a message going the SAME way may be updated: an imported (incoming) message must never
        # rewrite one of the business's own replies, even if a sender picks the same id on purpose
        # (email lets the sender choose its Message-ID; security review 2026-11-26).
        cur.execute(
            """INSERT INTO messages (conversation_id, channel, external_chat_id, external_message_id,
                                     direction, kind, body, media_ref, sent_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (channel, external_chat_id, external_message_id) DO UPDATE SET
                   kind = EXCLUDED.kind,
                   body = EXCLUDED.body,
                   media_ref = EXCLUDED.media_ref
               WHERE messages.direction = EXCLUDED.direction""",
            (
                conversation_id,
                m.channel.value,
                m.external_chat_id,
                m.external_message_id,
                m.direction.value,
                m.kind.value,
                _text(m.body),
                m.media_ref,
                m.sent_at,
            ),
        )

    def _touch_conversation(self, cur: psycopg.Cursor, m: Message, conversation_id: int) -> None:
        # GREATEST ignores NULL, so the first message sets it and older ones never move it back.
        # Two fixed statements: no SQL is ever built from strings.
        sql = _TOUCH_INBOUND if m.direction is Direction.IN else _TOUCH_OUTBOUND
        cur.execute(sql, (m.sent_at, conversation_id))

    def waiting_customers(self) -> list[WaitingCustomer]:
        with self._conn.cursor() as cur:
            cur.execute(_WAITING_SQL)
            rows = cur.fetchall()
        return [
            WaitingCustomer(name, Channel(channel), chat_id, since, preview)
            for name, channel, chat_id, since, preview in rows
        ]

    # ---------- ReplyStore ----------

    def record_reply(
        self,
        conversation_id: int,
        external_message_id: str,
        text: str,
        sent_at: datetime,
        completes: tuple[str, str] | None = None,
    ) -> StoredMessage:
        """Store an outgoing reply, mark the conversation as answered and (if given) complete its
        Idempotency-Key: all in ONE transaction, so they can't get out of step (ADR 0004)."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "SELECT channel, external_chat_id FROM conversations WHERE id = %s", (conversation_id,)
            )
            channel, chat_id = _one(cur)
            cur.execute(
                _INSERT_REPLY, (conversation_id, channel, chat_id, external_message_id, _text(text), sent_at)
            )
            stored = _stored(_one(cur))
            cur.execute(_TOUCH_OUTBOUND, (sent_at, conversation_id))
            cur.execute("DELETE FROM reply_proposals WHERE conversation_id = %s", (conversation_id,))
            if completes is not None:
                scope, key = completes
                cur.execute(
                    """UPDATE idempotency_keys SET status = 'completed', message_id = %s, completed_at = now()
                       WHERE scope = %s AND key = %s AND status = 'in_progress'""",
                    (stored.id, scope, key),
                )
                if cur.rowcount != 1:  # roll back: the key was never claimed, or already used
                    raise IdempotencyConflict(f"Idempotency-Key {key!r} is not in progress")
        return stored

    def get_message(self, message_id: int) -> StoredMessage | None:
        with self._conn.cursor() as cur:
            cur.execute(_MESSAGE_BY_ID, (message_id,))
            row = cur.fetchone()
        return _stored(row) if row else None

    # ---------- RejectStore (dead letter) ----------

    def save_rejects(self, source: str, rejects: list[Reject]) -> int:
        """Keep bad records with their original JSON. Same (source, ref) is stored once."""
        if not rejects:
            return 0
        new = 0
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                for r in rejects:
                    cur.execute(
                        """INSERT INTO rejected_updates (source, ref, reason, raw)
                           VALUES (%s, %s, %s, %s)
                           ON CONFLICT (source, ref) DO NOTHING""",
                        (source, r.ref, r.reason, Jsonb(r.raw, dumps=_json_dumps)),
                    )
                    new += cur.rowcount
        except psycopg.OperationalError as exc:
            raise StorageUnavailable(f"saving rejected records failed: {exc}") from exc
        return new

    # ---------- CursorStore ----------

    def get_cursor(self, source: str) -> str | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT cursor FROM sync_cursors WHERE source = %s", (source,))
            row = cur.fetchone()
        return row[0] if row else None

    def set_cursor(self, source: str, cursor: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO sync_cursors (source, cursor) VALUES (%s, %s)
                   ON CONFLICT (source) DO UPDATE SET cursor = EXCLUDED.cursor, updated_at = now()""",
                (source, cursor),
            )

    # ---------- ImportRunLog ----------

    def start_run(self, source: str) -> int:
        with self._conn.cursor() as cur:
            cur.execute("INSERT INTO import_runs (source) VALUES (%s) RETURNING id", (source,))
            run_id: int = _one(cur)[0]
            return run_id

    def finish_run(
        self, run_id: int, *, status: RunStatus, seen: int, saved: int, bad: int, error: str | None = None
    ) -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """UPDATE import_runs SET finished_at = now(), status = %s, records_seen = %s,
                          records_saved = %s, records_bad = %s, error = %s
                   WHERE id = %s""",
                (status.value, seen, saved, bad, error, run_id),
            )
