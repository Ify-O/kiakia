"""Customers, consent, rights, export, and encryption of stored details (ADR 0007, 0009, 0014).

Part of PostgresStore (repository.py), split by area in review ARC-11."""

from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from kiakia.domain.errors import ConcurrentChange
from kiakia.domain.models import (
    Channel,
    ConsentChange,
    ConsentEvent,
    ConsentKind,
    ConsentStatus,
    ConversationStatus,
    Customer,
    CustomerConversation,
    CustomerDetail,
    CustomerFilter,
    ErasureSummary,
    ExportFormat,
    ExportLayout,
    MarketingContact,
    Message,
)
from kiakia.domain.ports import Keyset

from ._base import (
    _CONSENT_HISTORY,
    _CUSTOMER_BY_ID,
    _CUSTOMER_COLUMNS,
    _CUSTOMER_CONVERSATIONS,
    _CUSTOMERS_CTE,
    _ERASE_DETAILS,
    _FOLLOW_DETAILS_WITHDRAWAL,
    _INSERT_CONSENT_EVENT,
    _SET_DETAILS_CONSENT,
    _SET_DETAILS_GRANTED,
    _SET_MARKETING_CONSENT,
    IDEMPOTENCY_TTL,
    StoreBase,
    _like_pattern,
    _one,
    _text,
)


class CustomerStore(StoreBase):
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
