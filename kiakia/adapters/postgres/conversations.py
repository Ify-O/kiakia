"""The inbox: conversations, their updates and the statistics.

Part of PostgresStore (repository.py), split by area in review ARC-11."""

from typing import Any

from psycopg import sql

from kiakia.domain.models import (
    Channel,
    ChannelStats,
    ConsentStatus,
    ConversationChanges,
    ConversationDetail,
    ConversationFilter,
    ConversationSort,
    ConversationStatus,
    ConversationSummary,
    FeedFilter,
    FeedItem,
    InboxStats,
    MessageKind,
    Period,
    StoredMessage,
)
from kiakia.domain.ports import Keyset

from ._base import (
    _CONVERSATION_BY_ID,
    _CONVERSATION_COLUMNS,
    _CONVERSATIONS_CTE,
    _FEED_SELECT,
    _MESSAGES_KEYSET,
    _MESSAGES_PAGE,
    _STATS_CONVERSATIONS,
    _STATS_MEDIAN_FIRST_RESPONSE,
    _STATS_MESSAGES,
    _STATS_WAITING_NOW,
    _STORED_MESSAGE_COLUMNS,
    StoreBase,
    _like_pattern,
    _one,
    _stored,
    _summary,
)


class ConversationStore(StoreBase):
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
