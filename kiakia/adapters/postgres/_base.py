"""Shared by every part of the PostgreSQL store: connecting, the SQL text, row mapping, StoreBase.
The store is split by area (review ARC-11); repository.py puts the parts together.

PostgreSQL adapter: the ONLY place in Kiakia that reads or writes the database.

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
from typing import Any

import psycopg
from psycopg import sql

from kiakia.adapters.crypto.fields import UnencryptedForTests
from kiakia.domain.errors import StorageUnavailable
from kiakia.domain.models import (
    Category,
    Channel,
    ConsentStatus,
    ConversationStatus,
    ConversationSummary,
    Customer,
    CustomerChannel,
    Direction,
    MessageKind,
    Priority,
    StoredMessage,
)
from kiakia.domain.ports import FieldCipher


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
    # Every public method, including those the class gets from its parts (messages.py, ...).
    methods: dict[str, Any] = {}
    for klass in reversed(cls.__mro__):
        methods.update(vars(klass))
    for name, method in methods.items():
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


class StoreBase:
    """What every part of the store shares: the connection and the field encryption (ADR 0014)."""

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
