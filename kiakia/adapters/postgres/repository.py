"""PostgreSQL adapter: the ONLY place in Kiakia that reads or writes the database.

Implements the MessageRepository, RejectStore, CursorStore, ImportRunLog, StatsQuery,
ConversationQuery, HealthCheck, ReplyStore, IdempotencyStore and TriageStore ports.
Uses psycopg 3, the current PostgreSQL driver for Python.

- All SQL is parameterised (%s placeholders), never built from strings.
- The connection is passed in (dependency injection), so tests can use their own.
- Connections run in autocommit mode; every write that must be all-or-nothing
  is wrapped in an explicit `with conn.transaction():` block.
"""

import functools
import json
from dataclasses import replace
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from kiakia.adapters.crypto.fields import UnencryptedForTests
from kiakia.domain.errors import ConcurrentChange, IdempotencyConflict, NotFound, StorageUnavailable
from kiakia.domain.models import (
    Category,
    Channel,
    ChannelStats,
    ClaimOutcome,
    ConsentChange,
    ConsentEvent,
    ConsentKind,
    ConsentStatus,
    ConversationChanges,
    ConversationDetail,
    ConversationFilter,
    ConversationSort,
    ConversationStatus,
    ConversationSummary,
    Customer,
    CustomerChannel,
    CustomerConversation,
    CustomerDetail,
    CustomerFilter,
    Direction,
    ErasureSummary,
    ExportFormat,
    ExportLayout,
    FeedFilter,
    FeedItem,
    IdempotencyClaim,
    InboxStats,
    MarketingContact,
    Message,
    MessageKind,
    Period,
    Priority,
    Reject,
    ReplyProposal,
    RunStatus,
    StoredMessage,
    Triage,
    TriageDecision,
    WaitingCustomer,
)
from kiakia.domain.ports import FieldCipher, Keyset


def connection_kwargs(host: str, port: int, user: str, password: str, dbname: str) -> dict[str, Any]:
    """How EVERY Kiakia connection is opened (single connections and the API's pool alike)."""
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "dbname": dbname,
        "connect_timeout": 5,
        "autocommit": True,
        # No single query may hang a request or the watcher for ever (review finding M4).
        "options": "-c statement_timeout=10000",
    }


def connect(host: str, port: int, user: str, password: str, dbname: str) -> psycopg.Connection:
    try:
        return psycopg.connect(**connection_kwargs(host, port, user, password, dbname))
    except psycopg.OperationalError as exc:
        # Keep the message short: it can contain host/port but never the password.
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise StorageUnavailable(f"cannot connect to PostgreSQL at {host}:{port}: {first_line}") from exc


def _connection_errors_are_storage_unavailable[T](cls: type[T]) -> type[T]:
    """Wrap every public method so a LOST CONNECTION (database restarted, network gone) raises
    our StorageUnavailable instead of a raw psycopg error. The API then answers 503 ("try again"),
    and the watcher knows to reconnect (review findings H3, M1).
    Other database errors (e.g. a CHECK constraint) are bugs, so they stay as they are (-> 500)."""
    for name, method in list(vars(cls).items()):
        if name.startswith("_") or not callable(method):
            continue

        def wrapped(*args: Any, __method: Any = method, __name: str = name, **kwargs: Any) -> Any:
            try:
                return __method(*args, **kwargs)
            except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                raise StorageUnavailable(f"database connection problem in {__name}: {first_line}") from exc

        functools.update_wrapper(wrapped, method)
        setattr(cls, name, wrapped)
    return cls


def _json_dumps(obj: Any) -> str:
    """JSON for the dead-letter table; anything exotic is stored as text rather than lost."""
    return json.dumps(obj, default=str)


def _one(cur: psycopg.Cursor) -> tuple[Any, ...]:
    """fetchone() for queries that must return a row (e.g. INSERT ... RETURNING)."""
    row = cur.fetchone()
    if row is None:
        raise StorageUnavailable("expected a row from the database but got none")
    return row


_TOUCH_INBOUND = "UPDATE conversations SET last_inbound_at = GREATEST(last_inbound_at, %s) WHERE id = %s"
_TOUCH_OUTBOUND = "UPDATE conversations SET last_outbound_at = GREATEST(last_outbound_at, %s) WHERE id = %s"

# One row per conversation with everything the inbox shows. A constant: no user input in it.
# "Fence" = the later of our last reply and the time it was marked resolved. Customer messages
# after the fence are unanswered, so a new message re-opens a resolved conversation (ADR 0006).
_CONVERSATIONS_CTE = """
WITH conv0 AS (
    SELECT cv.id, cv.channel, cv.external_chat_id, cv.created_at, cv.category, cv.resolved_at,
           ct.id AS contact_id, ct.display_name, ident.username,
           ct.details_consent, ct.marketing_consent,
           GREATEST(cv.last_inbound_at, cv.last_outbound_at) AS last_message_at,
           cv.last_outbound_at,
           unanswered.waiting_since,
           unanswered.unanswered_count,
           latest.preview,
           latest.latest_in_id,
           tr.priority AS triage_priority
    FROM conversations cv
    JOIN contacts ct ON ct.id = cv.contact_id
    LEFT JOIN LATERAL (
        SELECT ci.username FROM contact_identities ci
        WHERE ci.contact_id = ct.id AND ci.channel = cv.channel
        ORDER BY ci.id LIMIT 1
    ) ident ON true
    LEFT JOIN LATERAL (
        SELECT min(m.sent_at) AS waiting_since, count(*) AS unanswered_count
        FROM messages m
        WHERE m.conversation_id = cv.id AND m.direction = 'in'
          AND m.sent_at > coalesce(GREATEST(cv.last_outbound_at, cv.resolved_at), '-infinity')
    ) unanswered ON true
    LEFT JOIN LATERAL (
        SELECT m.id AS latest_in_id, left(coalesce(m.body, '[' || m.kind || ']'), 120) AS preview
        FROM messages m
        WHERE m.conversation_id = cv.id AND m.direction = 'in'
        ORDER BY m.sent_at DESC, m.id DESC LIMIT 1
    ) latest ON true
    -- Only an up-to-date triage counts: one based on the newest customer message (ADR 0011).
    LEFT JOIN triage_results tr
        ON tr.conversation_id = cv.id AND tr.based_on_message_id = latest.latest_in_id
),
conv AS (
    SELECT *,
           unanswered_count > 0 AS waiting,
           unanswered_count = 0 AND resolved_at IS NOT NULL
               AND (last_outbound_at IS NULL OR resolved_at >= last_outbound_at) AS resolved,
           CASE WHEN unanswered_count > 0 THEN triage_priority END AS priority,
           CASE triage_priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2
                                WHEN 'low' THEN 3 ELSE 4 END AS priority_rank
    FROM conv0
)
"""

_CONVERSATION_COLUMNS = """
SELECT id, channel, external_chat_id, contact_id, display_name, username, waiting, resolved,
       waiting_since, last_message_at, last_outbound_at, preview, unanswered_count, category,
       resolved_at, details_consent, marketing_consent, priority, created_at
FROM conv
"""

# Fixed queries built once from constants (no input ever goes into the SQL text).
_CONVERSATION_BY_ID = _CONVERSATIONS_CTE + _CONVERSATION_COLUMNS + " WHERE id = %s"
_WAITING_LIST = (
    "SELECT display_name, channel, external_chat_id, waiting_since, preview FROM conv "
    "WHERE waiting ORDER BY waiting_since ASC, id ASC"
)
_WAITING_SQL = _CONVERSATIONS_CTE + _WAITING_LIST
# Waiting, and no up-to-date triage yet, longest waiting first (ADR 0011).
# Leaves out conversations being triaged now (a claim younger than 5 minutes) and those that
# failed on this same customer message and are still in their wait (review ERR-7).
_NEEDING_TRIAGE_LIST = """
SELECT conv.id FROM conv
LEFT JOIN triage_runs r ON r.conversation_id = conv.id
WHERE conv.waiting AND conv.triage_priority IS NULL
  AND (r.claimed_at IS NULL OR r.claimed_at < now() - interval '5 minutes')
  AND NOT (r.failed_on_message_id IS NOT DISTINCT FROM conv.latest_in_id AND r.retry_after > now())
ORDER BY conv.waiting_since ASC, conv.id ASC LIMIT %s
"""
_NEEDING_TRIAGE = _CONVERSATIONS_CTE + _NEEDING_TRIAGE_LIST
_LATEST_CUSTOMER_MESSAGE = (
    "SELECT id FROM messages WHERE conversation_id = %s AND direction = 'in' "
    "ORDER BY sent_at DESC, id DESC LIMIT 1"
)
_UPSERT_TRIAGE = """
INSERT INTO triage_results (conversation_id, based_on_message_id, priority, reason, category,
                            suggested_reply, agent, steps, created_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (conversation_id) DO UPDATE SET
    based_on_message_id = EXCLUDED.based_on_message_id, priority = EXCLUDED.priority,
    reason = EXCLUDED.reason, category = EXCLUDED.category, suggested_reply = EXCLUDED.suggested_reply,
    agent = EXCLUDED.agent, steps = EXCLUDED.steps, created_at = EXCLUDED.created_at
-- Never replace a triage based on a newer customer message with an older one (review ERR-8).
WHERE triage_results.based_on_message_id <= EXCLUDED.based_on_message_id
RETURNING conversation_id
"""
# Take the conversation unless another run claimed it less than 5 minutes ago (a crashed run's
# claim simply expires).
_CLAIM_TRIAGE = """
INSERT INTO triage_runs (conversation_id, claimed_at) VALUES (%s, now())
ON CONFLICT (conversation_id) DO UPDATE SET claimed_at = now()
WHERE triage_runs.claimed_at IS NULL OR triage_runs.claimed_at < now() - interval '5 minutes'
RETURNING conversation_id
"""
_RELEASE_TRIAGE_OK = (
    "UPDATE triage_runs SET claimed_at = NULL, failed_on_message_id = NULL, failures = 0, "
    "retry_after = NULL WHERE conversation_id = %s"
)
# 1, 2, 4, 8 ... minutes, at most a day. The count restarts when it fails on a newer message.
_RELEASE_TRIAGE_FAILED = """
UPDATE triage_runs SET claimed_at = NULL,
    failures = CASE WHEN failed_on_message_id IS NOT DISTINCT FROM %(m)s THEN failures + 1 ELSE 1 END,
    failed_on_message_id = %(m)s
WHERE conversation_id = %(c)s
RETURNING failures
"""
_SET_RETRY_AFTER = (
    "UPDATE triage_runs SET retry_after = now() + make_interval(mins => %s) WHERE conversation_id = %s"
)
_TRIAGE_BY_CONVERSATION = (
    "SELECT conversation_id, based_on_message_id, priority, reason, category, suggested_reply, agent, "
    "steps, created_at FROM triage_results WHERE conversation_id = %s"
)

_STORED_MESSAGE_COLUMNS = sql.SQL(
    "id, conversation_id, direction, kind, body, media_ref IS NOT NULL, sent_at, channel"
)
_MESSAGES_PAGE = sql.SQL(
    "SELECT {cols} FROM messages WHERE conversation_id = %s{keyset} ORDER BY sent_at DESC, id DESC LIMIT %s"
)
_MESSAGES_KEYSET = sql.SQL(" AND (sent_at, id) < (%s, %s)")
_MESSAGE_BY_ID = sql.SQL("SELECT {cols} FROM messages WHERE id = %s").format(cols=_STORED_MESSAGE_COLUMNS)
_INSERT_REPLY = sql.SQL(
    """INSERT INTO messages (conversation_id, channel, external_chat_id, external_message_id,
                             direction, kind, body, sent_at)
       VALUES (%s, %s, %s, %s, 'out', 'text', %s, %s)
       ON CONFLICT (channel, external_chat_id, external_message_id)
       DO UPDATE SET body = EXCLUDED.body
       RETURNING {cols}"""
).format(cols=_STORED_MESSAGE_COLUMNS)

# All messages with their customer (the feed). Columns are qualified: m = messages.
_FEED_SELECT = sql.SQL(
    """SELECT m.id, m.conversation_id, m.direction, m.kind, m.body, m.media_ref IS NOT NULL,
              m.sent_at, m.channel, ct.id, ct.display_name, ident.username,
              ct.details_consent, ct.marketing_consent
       FROM messages m
       JOIN conversations cv ON cv.id = m.conversation_id
       JOIN contacts ct ON ct.id = cv.contact_id
       LEFT JOIN LATERAL (
           SELECT ci.username FROM contact_identities ci
           WHERE ci.contact_id = ct.id AND ci.channel = cv.channel ORDER BY ci.id LIMIT 1
       ) ident ON true"""
)

# ---- Stats for a period (ADR 0006). %(start)s / %(end)s may be NULL = open-ended. ----
_PERIOD_ON_SENT_AT = (
    "(%(start)s::timestamptz IS NULL OR sent_at >= %(start)s) "
    "AND (%(end)s::timestamptz IS NULL OR sent_at < %(end)s)"
)
_STATS_MESSAGES_SELECT = "SELECT channel, direction, kind, count(*) FROM messages WHERE "
_STATS_MESSAGES_GROUP = " GROUP BY channel, direction, kind"
_STATS_MESSAGES = _STATS_MESSAGES_SELECT + _PERIOD_ON_SENT_AT + _STATS_MESSAGES_GROUP

_STATS_CONV_SELECT = (
    "SELECT conv.channel, conv.waiting, coalesce(conv.category, 'none') FROM conv "
    "WHERE EXISTS (SELECT 1 FROM messages WHERE messages.conversation_id = conv.id "
    "AND direction = 'in' AND "
)
_CLOSE_PAREN = ")"
_STATS_CONVERSATIONS = _CONVERSATIONS_CTE + _STATS_CONV_SELECT + _PERIOD_ON_SENT_AT + _CLOSE_PAREN

_STATS_WAITING_SELECT = (
    "SELECT channel, count(*), min(waiting_since) FROM conv WHERE waiting GROUP BY channel"
)
_STATS_WAITING_NOW = _CONVERSATIONS_CTE + _STATS_WAITING_SELECT
# Median first response: messages after our k-th reply form group k; group k's first customer
# message is answered by our (k+1)-th reply. Only replies sent in the period count.
_STATS_MEDIAN_FIRST_RESPONSE = """WITH m AS (
        SELECT conversation_id, direction, sent_at,
               count(*) FILTER (WHERE direction = 'out')
                   OVER (PARTITION BY conversation_id ORDER BY sent_at, id) AS outs_so_far
        FROM messages
    ), g AS (
        SELECT conversation_id, direction, sent_at,
               CASE WHEN direction = 'out' THEN outs_so_far - 1 ELSE outs_so_far END AS grp
        FROM m
    ), turns AS (
        SELECT min(sent_at) FILTER (WHERE direction = 'in') AS first_in,
               min(sent_at) FILTER (WHERE direction = 'out') AS reply_at
        FROM g GROUP BY conversation_id, grp
    )
    SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM reply_at - first_in))
    FROM turns
    WHERE first_in IS NOT NULL AND reply_at IS NOT NULL
      AND (%(start)s::timestamptz IS NULL OR reply_at >= %(start)s)
      AND (%(end)s::timestamptz IS NULL OR reply_at < %(end)s)"""
IDEMPOTENCY_TTL = "24 hours"


# ---- Customers (ADR 0007). One row per contact with what the customer list shows. ----
_CUSTOMERS_CTE = """
WITH cust AS (
    SELECT ct.id, ct.display_name, ct.full_name, ct.phone, ct.email, ct.details_consent, ct.marketing_consent,
           ct.phone_hash, ct.email_hash,
           (SELECT cv.channel FROM conversations cv WHERE cv.contact_id = ct.id
             ORDER BY cv.created_at, cv.id LIMIT 1) AS first_channel,
           (SELECT min(m.sent_at) FROM messages m JOIN conversations cv ON cv.id = m.conversation_id
             WHERE cv.contact_id = ct.id) AS first_contact_at,
           (SELECT max(GREATEST(cv.last_inbound_at, cv.last_outbound_at)) FROM conversations cv
             WHERE cv.contact_id = ct.id) AS last_contact_at,
           (SELECT count(*) FROM conversations cv WHERE cv.contact_id = ct.id) AS conversation_count,
           (SELECT count(*) FROM conversations cv WHERE cv.contact_id = ct.id AND cv.category = 'order')
               AS order_count,
           (SELECT coalesce(json_agg(json_build_object('channel', ci.channel, 'username', ci.username)
                                     ORDER BY ci.id), '[]'::json)
              FROM contact_identities ci WHERE ci.contact_id = ct.id) AS channels,
           (SELECT string_agg(coalesce(ci.username, ''), ' ') FROM contact_identities ci
             WHERE ci.contact_id = ct.id) AS usernames
    FROM contacts ct
)
"""
_CUSTOMER_COLUMNS = """
SELECT id, display_name, full_name, phone, email, details_consent, marketing_consent, first_channel, channels,
       first_contact_at, last_contact_at, conversation_count, order_count
FROM cust WHERE last_contact_at IS NOT NULL
"""
_CUSTOMER_BY_ID = _CUSTOMERS_CTE + _CUSTOMER_COLUMNS + " AND id = %s"
_CUSTOMER_CONVERSATIONS_SELECT = (
    "SELECT id, channel, waiting, resolved, last_message_at FROM conv WHERE contact_id = %s "
    "ORDER BY last_message_at DESC, id DESC"
)
_CUSTOMER_CONVERSATIONS = _CONVERSATIONS_CTE + _CUSTOMER_CONVERSATIONS_SELECT
_CONSENT_HISTORY = (
    "SELECT id, kind, status, channel, wording, evidence_message_id, recorded_at FROM consent_events "
    "WHERE contact_id = %s ORDER BY recorded_at, id"
)
_INSERT_CONSENT_EVENT = (
    "INSERT INTO consent_events (contact_id, kind, status, channel, wording, evidence_message_id) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)
# Two fixed statements per kind: no column names are ever built from input.
_SET_DETAILS_CONSENT = "UPDATE contacts SET details_consent = %s WHERE id = %s"
_SET_DETAILS_GRANTED = (
    "UPDATE contacts SET details_consent = 'granted', full_name = coalesce(%s, full_name), "
    "phone = coalesce(%s, phone), phone_hash = coalesce(%s, phone_hash), "
    "email = coalesce(%s, email), email_hash = coalesce(%s, email_hash) WHERE id = %s"
)
_ERASE_DETAILS = (
    "UPDATE contacts SET details_consent = %s, full_name = NULL, phone = NULL, email = NULL, "
    "phone_hash = NULL, email_hash = NULL WHERE id = %s"
)
# Offers need contact details (ADR 0009): erasing details also ends a "yes" to offers.
_FOLLOW_DETAILS_WITHDRAWAL = "Automatic: details consent was declined or withdrawn (ADR 0009)"
_SET_MARKETING_CONSENT = "UPDATE contacts SET marketing_consent = %s WHERE id = %s"


def _customer(row: tuple[Any, ...]) -> Customer:
    (
        cid,
        name,
        full_name,
        phone,
        email,
        details,
        marketing,
        first_channel,
        channels,
        first_at,
        last_at,
        convs,
        orders,
    ) = row
    return Customer(
        id=cid,
        display_name=name,
        full_name=full_name,
        phone=phone,
        email=email,
        details_consent=ConsentStatus(details),
        marketing_consent=ConsentStatus(marketing),
        first_channel=Channel(first_channel),
        channels=[CustomerChannel(Channel(c["channel"]), c["username"]) for c in channels],
        first_contact_at=first_at,
        last_contact_at=last_at,
        conversation_count=convs,
        order_count=orders,
    )


def _stored(row: tuple[Any, ...]) -> StoredMessage:
    i, c, d, k, b, m, t, ch = row
    return StoredMessage(
        id=i,
        conversation_id=c,
        direction=Direction(d),
        kind=MessageKind(k),
        body=b,
        has_media=m,
        sent_at=t,
        channel=Channel(ch),
    )


def _summary(row: tuple[Any, ...]) -> ConversationSummary:
    (
        cid,
        channel,
        external_chat_id,
        contact_id,
        name,
        username,
        waiting,
        resolved,
        waiting_since,
        last_message_at,
        last_outbound_at,
        preview,
        unanswered,
        category,
        resolved_at,
        details_consent,
        marketing_consent,
        priority,
        _created,
    ) = row
    if waiting:
        status = ConversationStatus.WAITING
    elif resolved:
        status = ConversationStatus.RESOLVED
    else:
        status = ConversationStatus.ANSWERED
    return ConversationSummary(
        id=cid,
        channel=Channel(channel),
        external_chat_id=external_chat_id,
        contact_id=contact_id,
        contact_name=name,
        contact_username=username,
        status=status,
        waiting_since=waiting_since if waiting else None,
        last_message_at=last_message_at,
        last_reply_at=last_outbound_at,
        last_message_preview=preview,
        unanswered_count=unanswered,
        category=Category(category) if category else None,
        resolved_at=resolved_at,
        contact_details_consent=ConsentStatus(details_consent),
        contact_marketing_consent=ConsentStatus(marketing_consent),
        priority=Priority(priority) if priority else None,
    )


def _text(value: str | None) -> str | None:
    """PostgreSQL can't store the NUL character in text; drop it from anything we store."""
    return value.replace("\x00", "") if value is not None else None


def _like_pattern(text: str) -> str:
    """Search text as a LIKE pattern, with LIKE's own wildcards escaped (so '100%' is literal)."""
    text = text.replace("\x00", "")
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@_connection_errors_are_storage_unavailable
class PostgresStore:
    def __init__(self, conn: psycopg.Connection, cipher: FieldCipher | None = None):
        self._conn = conn
        # Encrypts full_name, phone and email (ADR 0014). bootstrap always passes the real one.
        self._cipher: FieldCipher = cipher if cipher is not None else UnencryptedForTests()

    def fingerprint(self, data: str) -> str:
        """Keyed hash for idempotency fingerprints (ADR 0014)."""
        return self._cipher.fingerprint(data)

    def _customer(self, row: tuple[Any, ...]) -> Customer:
        c = _customer(row)
        dec = self._cipher.decrypt
        return replace(
            c,
            full_name=dec("full_name", c.full_name),
            phone=dec("phone", c.phone),
            email=dec("email", c.email),
        )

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

    # ---------- ConversationQuery ----------

    def list_conversations(
        self, filters: ConversationFilter, limit: int, after: Keyset | None, after_rank: int | None = None
    ) -> list[ConversationSummary]:
        conditions: list[sql.Composable] = []
        params: list[Any] = []
        longest = filters.sort is ConversationSort.LONGEST_WAITING
        by_priority = filters.sort is ConversationSort.PRIORITY
        if filters.status is ConversationStatus.WAITING or longest or by_priority:
            conditions.append(sql.SQL("waiting"))
        elif filters.status is ConversationStatus.ANSWERED:
            conditions.append(sql.SQL("NOT waiting AND NOT resolved"))
        elif filters.status is ConversationStatus.RESOLVED:
            conditions.append(sql.SQL("resolved"))
        if filters.category is not None:
            conditions.append(sql.SQL("category = %s"))
            params.append(filters.category.value)
        elif filters.uncategorized:
            conditions.append(sql.SQL("category IS NULL"))
        if filters.period.start is not None:
            conditions.append(sql.SQL("last_message_at >= %s"))
            params.append(filters.period.start)
        if filters.period.end is not None:
            conditions.append(sql.SQL("last_message_at < %s"))
            params.append(filters.period.end)
        if filters.channel is not None:
            conditions.append(sql.SQL("channel = %s"))
            params.append(filters.channel.value)
        if filters.search:
            conditions.append(sql.SQL("(display_name ILIKE %s OR username ILIKE %s)"))
            pattern = _like_pattern(filters.search)
            params += [pattern, pattern]
        if after is not None:
            if by_priority:
                conditions.append(sql.SQL("(priority_rank, waiting_since, id) > (%s, %s, %s)"))
                params.append(after_rank)
            elif longest:
                conditions.append(sql.SQL("(waiting_since, id) > (%s, %s)"))
            else:
                conditions.append(sql.SQL("(last_message_at, id) < (%s, %s)"))
            params += [after[0], after[1]]
        if by_priority:
            order = sql.SQL("priority_rank ASC, waiting_since ASC, id ASC")
        else:
            order = sql.SQL("waiting_since ASC, id ASC" if longest else "last_message_at DESC, id DESC")
        where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions) if conditions else sql.SQL("")
        query = sql.Composed(
            [
                sql.SQL(_CONVERSATIONS_CTE + _CONVERSATION_COLUMNS),
                where,
                sql.SQL(" ORDER BY "),
                order,
                sql.SQL(" LIMIT %s"),
            ]
        )
        params.append(limit)
        with self._conn.cursor() as cur:
            cur.execute(query, params)
            return [_summary(row) for row in cur.fetchall()]

    def get_conversation(self, conversation_id: int) -> ConversationDetail | None:
        with self._conn.cursor() as cur:
            cur.execute(_CONVERSATION_BY_ID, (conversation_id,))
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute("SELECT count(*) FROM messages WHERE conversation_id = %s", (conversation_id,))
            message_count: int = _one(cur)[0]
        return ConversationDetail(summary=_summary(row), created_at=row[-1], message_count=message_count)

    def list_messages(self, conversation_id: int, limit: int, before: Keyset | None) -> list[StoredMessage]:
        params: list[Any] = [conversation_id]
        keyset: sql.Composable = sql.SQL("")
        if before is not None:
            keyset = _MESSAGES_KEYSET
            params += [before[0], before[1]]
        params.append(limit)
        with self._conn.cursor() as cur:
            cur.execute(_MESSAGES_PAGE.format(cols=_STORED_MESSAGE_COLUMNS, keyset=keyset), params)
            return [_stored(row) for row in cur.fetchall()]

    def list_feed(self, filters: FeedFilter, limit: int, before: Keyset | None) -> list[FeedItem]:
        conditions: list[sql.Composable] = []
        params: list[Any] = []
        if filters.channel is not None:
            conditions.append(sql.SQL("m.channel = %s"))
            params.append(filters.channel.value)
        if filters.direction is not None:
            conditions.append(sql.SQL("m.direction = %s"))
            params.append(filters.direction.value)
        if filters.period.start is not None:
            conditions.append(sql.SQL("m.sent_at >= %s"))
            params.append(filters.period.start)
        if filters.period.end is not None:
            conditions.append(sql.SQL("m.sent_at < %s"))
            params.append(filters.period.end)
        if before is not None:
            conditions.append(sql.SQL("(m.sent_at, m.id) < (%s, %s)"))
            params += [before[0], before[1]]
        where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions) if conditions else sql.SQL("")
        query = sql.Composed([_FEED_SELECT, where, sql.SQL(" ORDER BY m.sent_at DESC, m.id DESC LIMIT %s")])
        params.append(limit)
        with self._conn.cursor() as cur:
            cur.execute(query, params)
            return [
                FeedItem(
                    message=_stored(row[:8]),
                    contact_id=row[8],
                    contact_name=row[9],
                    contact_username=row[10],
                    contact_details_consent=ConsentStatus(row[11]),
                    contact_marketing_consent=ConsentStatus(row[12]),
                )
                for row in cur.fetchall()
            ]

    # ---------- CustomerStore + OptOutRecorder (ADR 0007) ----------

    def list_customers(self, filters: CustomerFilter, limit: int, after: Keyset | None) -> list[Customer]:
        conditions: list[sql.Composable] = []
        params: list[Any] = []
        if filters.search:
            # Names and usernames match in part. Phone and email are encrypted (ADR 0014), so they
            # match exactly, through their blind index: "08025550123" finds "+234 802 555 0123".
            pattern = _like_pattern(filters.search)
            conditions.append(
                sql.SQL("(display_name ILIKE %s OR usernames ILIKE %s OR phone_hash = %s OR email_hash = %s)")
            )
            params += [
                pattern,
                pattern,
                self._cipher.blind_index("phone", filters.search) or "",
                self._cipher.blind_index("email", filters.search) or "",
            ]
        if filters.details_consent is not None:
            conditions.append(sql.SQL("details_consent = %s"))
            params.append(filters.details_consent.value)
        if filters.marketing_consent is not None:
            conditions.append(sql.SQL("marketing_consent = %s"))
            params.append(filters.marketing_consent.value)
        if filters.channel is not None:
            conditions.append(
                sql.SQL(
                    "EXISTS (SELECT 1 FROM contact_identities ci "
                    "WHERE ci.contact_id = cust.id AND ci.channel = %s)"
                )
            )
            params.append(filters.channel.value)
        if after is not None:
            conditions.append(sql.SQL("(last_contact_at, id) < (%s, %s)"))
            params += [after[0], after[1]]
        extra = sql.SQL(" AND ") + sql.SQL(" AND ").join(conditions) if conditions else sql.SQL("")
        query = sql.Composed(
            [
                sql.SQL(_CUSTOMERS_CTE + _CUSTOMER_COLUMNS),
                extra,
                sql.SQL(" ORDER BY last_contact_at DESC, id DESC LIMIT %s"),
            ]
        )
        params.append(limit)
        with self._conn.cursor() as cur:
            cur.execute(query, params)
            return [self._customer(row) for row in cur.fetchall()]

    def get_customer(self, customer_id: int) -> CustomerDetail | None:
        with self._conn.cursor() as cur:
            cur.execute(_CUSTOMER_BY_ID, (customer_id,))
            row = cur.fetchone()
            if row is None:
                return None
            cur.execute(_CUSTOMER_CONVERSATIONS, (customer_id,))
            conversations = [
                CustomerConversation(
                    id=i,
                    channel=Channel(ch),
                    status=ConversationStatus.WAITING
                    if waiting
                    else ConversationStatus.RESOLVED
                    if resolved
                    else ConversationStatus.ANSWERED,
                    last_message_at=last,
                )
                for i, ch, waiting, resolved, last in cur.fetchall()
            ]
            cur.execute(_CONSENT_HISTORY, (customer_id,))
            history = [
                ConsentEvent(
                    id=i,
                    kind=ConsentKind(k),
                    status=ConsentStatus(st),
                    channel=Channel(ch) if ch else None,
                    wording=w,
                    evidence_message_id=ev,
                    recorded_at=at,
                )
                for i, k, st, ch, w, ev, at in cur.fetchall()
            ]
        return CustomerDetail(customer=self._customer(row), conversations=conversations, history=history)

    def conversation_evidence(
        self, customer_id: int, conversation_id: int
    ) -> tuple[Channel, int | None] | None:
        with self._conn.cursor() as cur:
            cur.execute(
                """SELECT cv.channel,
                          (SELECT m.id FROM messages m WHERE m.conversation_id = cv.id AND m.direction = 'in'
                            ORDER BY m.sent_at DESC, m.id DESC LIMIT 1)
                   FROM conversations cv WHERE cv.id = %s AND cv.contact_id = %s""",
                (conversation_id, customer_id),
            )
            row = cur.fetchone()
        return (Channel(row[0]), row[1]) if row else None

    def record_consent(self, change: ConsentChange) -> None:
        details = change.details
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "SELECT details_consent, marketing_consent FROM contacts WHERE id = %s FOR UPDATE",
                (change.customer_id,),
            )
            details_now, marketing_now = _one(cur)
            now = details_now if change.kind is ConsentKind.DETAILS else marketing_now
            if change.expected_current is not None and now != change.expected_current.value:
                # Someone else recorded a change since the caller read it: don't overwrite it.
                raise ConcurrentChange(
                    f"The customer's consent changed to {now!r} meanwhile. Reload and try again."
                )
            cur.execute(
                _INSERT_CONSENT_EVENT,
                (
                    change.customer_id,
                    change.kind.value,
                    change.status.value,
                    change.channel.value if change.channel else None,
                    _text(change.wording),
                    change.evidence_message_id,
                ),
            )
            if change.kind is ConsentKind.MARKETING:
                cur.execute(_SET_MARKETING_CONSENT, (change.new_current.value, change.customer_id))
            elif change.new_current is ConsentStatus.GRANTED:
                cur.execute(
                    _SET_DETAILS_GRANTED,
                    (
                        self._cipher.encrypt("full_name", _text(details.name) if details else None),
                        self._cipher.encrypt("phone", details.phone if details else None),
                        self._cipher.blind_index("phone", details.phone if details else None),
                        self._cipher.encrypt("email", details.email if details else None),
                        self._cipher.blind_index("email", details.email if details else None),
                        change.customer_id,
                    ),
                )
            elif change.new_current in (ConsentStatus.DECLINED, ConsentStatus.WITHDRAWN):
                # Offers first: the database never allows "offers yes, details no", even mid-transaction.
                if marketing_now == ConsentStatus.GRANTED.value:
                    cur.execute(
                        _INSERT_CONSENT_EVENT,
                        (
                            change.customer_id,
                            "marketing",
                            "withdrawn",
                            None,
                            _FOLLOW_DETAILS_WITHDRAWAL,
                            None,
                        ),
                    )
                    cur.execute(_SET_MARKETING_CONSENT, ("withdrawn", change.customer_id))
                cur.execute(_ERASE_DETAILS, (change.new_current.value, change.customer_id))
            else:
                cur.execute(_SET_DETAILS_CONSENT, (change.new_current.value, change.customer_id))

    def withdraw_marketing(self, message: Message) -> bool:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "SELECT contact_id FROM contact_identities WHERE channel = %s AND external_id = %s",
                (message.channel.value, message.sender.external_id),
            )
            row = cur.fetchone()
            if row is None:
                return False
            contact_id = row[0]
            cur.execute(
                "SELECT id FROM messages "
                "WHERE channel = %s AND external_chat_id = %s AND external_message_id = %s",
                (message.channel.value, message.external_chat_id, message.external_message_id),
            )
            evidence = cur.fetchone()
            cur.execute(
                "SELECT 1 FROM consent_events WHERE contact_id = %s AND kind = 'marketing' "
                "AND status = 'withdrawn' AND evidence_message_id IS NOT DISTINCT FROM %s",
                (contact_id, evidence[0] if evidence else None),
            )
            if cur.fetchone() is not None:
                return False  # same STOP imported twice: already recorded (idempotent)
            cur.execute(
                _INSERT_CONSENT_EVENT,
                (
                    contact_id,
                    "marketing",
                    "withdrawn",
                    message.channel.value,
                    None,
                    evidence[0] if evidence else None,
                ),
            )
            cur.execute(_SET_MARKETING_CONSENT, ("withdrawn", contact_id))
        return True

    # ---------- ConversationUpdater ----------

    def update_conversation(self, conversation_id: int, changes: ConversationChanges) -> None:
        sets: list[sql.Composable] = []
        params: list[Any] = []
        if changes.category_set:
            sets.append(sql.SQL("category = %s"))
            params.append(changes.category.value if changes.category else None)
        if changes.resolved_set:
            sets.append(sql.SQL("resolved_at = %s"))
            params.append(changes.resolved_at)
        if not sets:
            return
        params.append(conversation_id)
        query = sql.Composed(
            [sql.SQL("UPDATE conversations SET "), sql.SQL(", ").join(sets), sql.SQL(" WHERE id = %s")]
        )
        with self._conn.cursor() as cur:
            cur.execute(query, params)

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

    # ---------- Encryption of existing rows and retention (ADR 0014) ----------

    def encrypt_existing(self) -> int:
        """Encrypt details stored before ADR 0014 (idempotent: encrypted values are skipped)."""
        done = 0
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "SELECT id, full_name, phone, email FROM contacts WHERE "
                "(full_name IS NOT NULL AND full_name NOT LIKE 'enc:%%') OR "
                "(phone IS NOT NULL AND phone NOT LIKE 'enc:%%') OR "
                "(email IS NOT NULL AND email NOT LIKE 'enc:%%') "
                "FOR UPDATE"
            )
            for cid, full, phone, email in cur.fetchall():
                plain = {
                    k: self._cipher.decrypt(k, v)
                    for k, v in (("full_name", full), ("phone", phone), ("email", email))
                }
                cur.execute(
                    "UPDATE contacts SET full_name = %s, phone = %s, phone_hash = %s, "
                    "email = %s, email_hash = %s WHERE id = %s",
                    (
                        self._cipher.encrypt("full_name", plain["full_name"]),
                        self._cipher.encrypt("phone", plain["phone"]),
                        self._cipher.blind_index("phone", plain["phone"]),
                        self._cipher.encrypt("email", plain["email"]),
                        self._cipher.blind_index("email", plain["email"]),
                        cid,
                    ),
                )
                done += 1
        return done

    def purge_expired(self, dead_letters_days: int, runs_days: int) -> dict[str, int]:
        """Retention (review SEC-7): nothing personal is kept "just in case"."""
        counts: dict[str, int] = {}
        with self._conn.transaction(), self._conn.cursor() as cur:
            for table, column, days in (
                ("rejected_updates", "received_at", dead_letters_days),
                ("import_runs", "started_at", runs_days),
                ("agent_usage", "day", runs_days),
            ):
                cur.execute(
                    sql.SQL("DELETE FROM {} WHERE {} < now() - make_interval(days => %s)").format(
                        sql.Identifier(table), sql.Identifier(column)
                    ),
                    (days,),
                )
                counts[table] = cur.rowcount
            cur.execute(
                "DELETE FROM idempotency_keys "
                "WHERE status = 'completed' AND created_at < now() - %s::interval",
                (IDEMPOTENCY_TTL,),
            )
            counts["idempotency_keys"] = cur.rowcount
        return counts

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

    # ---------- Customer rights and export (ADR 0009) ----------

    def forget_customer(self, customer_id: int) -> ErasureSummary | None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute("SELECT id FROM contacts WHERE id = %s FOR UPDATE", (customer_id,))
            if cur.fetchone() is None:
                return None
            cur.execute(
                "SELECT coalesce(array_agg(DISTINCT cv.channel ORDER BY cv.channel), '{}'), "
                "count(DISTINCT cv.id), count(m.id) FROM conversations cv "
                "LEFT JOIN messages m ON m.conversation_id = cv.id "
                "WHERE cv.contact_id = %s",
                (customer_id,),
            )
            channels, conversations, messages = _one(cur)
            # Review SEC-7: also what isn't linked by a foreign key. Dead letters (updates we couldn't
            # read) may hold their name and text, so delete any that mention one of their ids; and
            # the idempotency records of replies sent to them.
            cur.execute(
                """DELETE FROM rejected_updates r USING contact_identities ci
                   WHERE ci.contact_id = %s AND jsonb_path_exists(r.raw, '$.** ? (@ == $s || @ == $n)',
                       jsonb_build_object('s', ci.external_id, 'n',
                           CASE WHEN ci.external_id ~ '^-?[0-9]{1,18}$'
                                THEN to_jsonb(ci.external_id::numeric) ELSE to_jsonb(ci.external_id) END))""",
                (customer_id,),
            )
            cur.execute(
                """DELETE FROM idempotency_keys WHERE message_id IN (
                       SELECT m.id FROM messages m JOIN conversations cv ON cv.id = m.conversation_id
                       WHERE cv.contact_id = %s)""",
                (customer_id,),
            )
            # Messages go with their conversations (ON DELETE CASCADE); identities and consent
            # events go with the contact. Conversations reference the contact without a cascade,
            # so they are deleted explicitly first.
            cur.execute("DELETE FROM conversations WHERE contact_id = %s", (customer_id,))
            cur.execute("DELETE FROM contacts WHERE id = %s", (customer_id,))
            summary = ErasureSummary([Channel(c) for c in channels], conversations, messages)
            cur.execute(
                "INSERT INTO privacy_log (action, detail) VALUES ('erasure', %s)",
                (
                    Jsonb(
                        {
                            "channels": [c.value for c in summary.channels],
                            "conversations": conversations,
                            "messages": messages,
                        }
                    ),
                ),
            )
            return summary

    def marketing_list(self) -> list[MarketingContact]:
        with self._conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    _CUSTOMERS_CTE
                    + "SELECT full_name, display_name, phone, email, first_channel, first_contact_at "
                    "FROM cust WHERE marketing_consent = 'granted' AND details_consent = 'granted' "
                    "AND first_contact_at IS NOT NULL ORDER BY first_contact_at, id"
                )
            )
            return [
                MarketingContact(
                    self._cipher.decrypt("full_name", full),
                    display,
                    self._cipher.decrypt("phone", phone),
                    self._cipher.decrypt("email", email),
                    Channel(channel),
                    first_at,
                )
                for full, display, phone, email, channel, first_at in cur.fetchall()
            ]

    def log_export(self, export_format: ExportFormat, layout: ExportLayout, rows: int) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO privacy_log (action, detail) VALUES ('export', %s)",
                (Jsonb({"format": export_format.value, "layout": layout.value, "rows": rows}),),
            )

    # ---------- HealthCheck ----------

    def ping(self) -> None:
        try:
            with self._conn.cursor() as cur:
                cur.execute("SELECT 1")
        except psycopg.Error as exc:
            raise StorageUnavailable("The database is not reachable.") from exc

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

    # ---------- StatsQuery ----------

    def inbox_stats(self, period: Period) -> InboxStats:
        """Numbers as defined in docs/adr/0006 (period counts + the situation right now)."""
        p = {"start": period.start, "end": period.end}
        msgs: dict[Channel, list[int]] = {}  # channel -> [messages, received]
        by_kind: dict[MessageKind, int] = {}
        convs: dict[Channel, list[int]] = {}  # channel -> [conversations, responded]
        by_category = {"enquiry": 0, "order": 0, "complaint": 0, "other": 0, "none": 0}
        waiting_now: dict[Channel, int] = {}
        oldest = None
        with self._conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM contacts")
            contacts: int = _one(cur)[0]
            cur.execute(_STATS_MESSAGES, p)
            for channel, direction, kind, n in cur.fetchall():
                row = msgs.setdefault(Channel(channel), [0, 0])
                row[0] += n
                row[1] += n if direction == "in" else 0
                by_kind[MessageKind(kind)] = by_kind.get(MessageKind(kind), 0) + n
            cur.execute(_STATS_CONVERSATIONS, p)
            for channel, waiting, category in cur.fetchall():
                row = convs.setdefault(Channel(channel), [0, 0])
                row[0] += 1
                row[1] += 0 if waiting else 1
                by_category[category] += 1
            cur.execute(_STATS_WAITING_NOW)
            for channel, n, since in cur.fetchall():
                waiting_now[Channel(channel)] = n
                oldest = since if oldest is None or since < oldest else oldest
            cur.execute(_STATS_MEDIAN_FIRST_RESPONSE, p)
            median = _one(cur)[0]

        def rate(c: list[int] | None) -> float | None:
            return c[1] / c[0] if c and c[0] else None

        total_convs = [sum(c[0] for c in convs.values()), sum(c[1] for c in convs.values())]
        by_channel = [
            ChannelStats(
                channel=ch,
                conversations=convs.get(ch, [0, 0])[0],
                messages=msgs.get(ch, [0, 0])[0],
                messages_received=msgs.get(ch, [0, 0])[1],
                waiting=waiting_now.get(ch, 0),
                response_rate=rate(convs.get(ch)),
            )
            for ch in Channel
            if ch in msgs or ch in convs or ch in waiting_now
        ]
        return InboxStats(
            contacts=contacts,
            conversations=total_convs[0],
            messages=sum(m[0] for m in msgs.values()),
            by_kind=by_kind,
            waiting=sum(waiting_now.values()),
            oldest_waiting_since=oldest,
            messages_received=sum(m[1] for m in msgs.values()),
            response_rate=rate(total_convs),
            median_first_response_seconds=round(median) if median is not None else None,
            by_channel=by_channel,
            by_category=by_category,
        )
