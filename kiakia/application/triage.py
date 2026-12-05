"""Use cases for the triage agent (docs/adr/0011).

    TriageConversation  run the agent on one waiting conversation and store its suggestion
    GetTriage           the latest suggestion, and whether it is still up to date
    TriageWaiting       one pass of the background loop: triage everything that needs it

The agent only gets `CustomerTools`: read-only, and limited to the ONE customer being triaged.
Nothing here sends a message or changes a conversation: a person does that (ADR 0004 replies).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo

from kiakia.domain.drafts import MAX_LENGTH, untrusted
from kiakia.domain.errors import (
    AgentFailed,
    AgentUnavailable,
    InvalidInput,
    NotFound,
    NothingToTriage,
    TriageInProgress,
)
from kiakia.domain.models import (
    ConversationStatus,
    ConversationSummary,
    Direction,
    StoredMessage,
    Triage,
    TriageCase,
    TriageDecision,
    TriageView,
)
from kiakia.domain.ports import AgentBudget, ConversationQuery, CustomerStore, TriageAgent, TriageStore

log = logging.getLogger(__name__)

MAX_REASON = 300
MAX_MESSAGES = 50  # per read_messages call
MAX_MESSAGE_CHARS = 1500  # long emails are cut, so one message can't fill the agent's context


def _when(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _message_line(m: StoredMessage) -> str:
    who = "Customer" if m.direction is Direction.IN else "Business"
    text = (m.body or "").strip()
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS] + " […cut]"
    if m.has_media:
        text = f"[{m.kind.value}] {text}".strip()
    text = text or "[empty]"
    return f"[{_when(m.sent_at)}] {who}: {untrusted(text) if m.direction is Direction.IN else text}"


class CustomerTools:
    """TriageTools for one customer. Every method refuses anything about other customers."""

    def __init__(self, query: ConversationQuery, customers: CustomerStore, conversation: ConversationSummary):
        self.query = query
        self.customers = customers
        self.contact_id = conversation.contact_id

    def read_messages(self, conversation_id: int, limit: int) -> str:
        detail = self.query.get_conversation(conversation_id)
        if detail is None or detail.summary.contact_id != self.contact_id:
            raise InvalidInput("conversation_id", "is not one of this customer's conversations")
        limit = max(1, min(MAX_MESSAGES, limit))
        newest_first = self.query.list_messages(conversation_id, limit, None)
        if not newest_first:
            return "No messages."
        lines = [_message_line(m) for m in reversed(newest_first)]
        more = " (older messages exist)" if detail.message_count > len(newest_first) else ""
        return f"Conversation {conversation_id} on {detail.summary.channel.value}{more}:\n" + "\n".join(lines)

    def customer_profile(self) -> str:
        detail = self.customers.get_customer(self.contact_id)
        if detail is None:
            raise NotFound("This customer no longer exists.")
        c = detail.customer
        # Deliberately NOT included: full name, phone, email (ADR 0011 privacy).
        lines = [
            f"Name on their profile: {untrusted(c.display_name)}",
            f"Channels: {', '.join(ch.channel.value for ch in c.channels)}",
            f"First contact: {_when(c.first_contact_at)}",
            f"Conversations: {c.conversation_count}; orders recorded: {c.order_count}",
            f"Agreed to receive offers: {c.marketing_consent.value}",
            "Their conversations:",
        ]
        lines += [
            f"- id {cv.id} on {cv.channel.value}, {cv.status.value}, last message {_when(cv.last_message_at)}"
            for cv in detail.conversations
        ]
        return "\n".join(lines)


def clean_decision(decision: TriageDecision) -> TriageDecision:
    """Make sure what we store fits the contract, whatever the agent returned."""
    reply = decision.suggested_reply.replace("\x00", "").strip()
    reason = " ".join(decision.reason.replace("\x00", "").split())
    if not reply:
        raise AgentFailed("The agent returned an empty reply.")
    if len(reply) > MAX_LENGTH:
        raise AgentFailed(f"The agent's reply is longer than {MAX_LENGTH} characters.")
    if len(reason) > MAX_REASON:
        reason = reason[: MAX_REASON - 1] + "…"
    return replace(decision, suggested_reply=reply, reason=reason or "No reason given.")


MAX_SNAPSHOT_CONVERSATIONS = 5  # the conversation being triaged + up to 4 of the customer's others


class SnapshotTools:
    """The agent's tools, read ahead of time, so the agent's run holds NO database connection
    (review ERR-11: an 8-step AI loop used to keep one of the API's 10 connections for minutes).
    Same answers and same limits as CustomerTools, for at most 5 of the customer's chats."""

    def __init__(self, profile: str, conversations: dict[int, tuple[str, int, list[str]]]):
        self.profile = profile
        self.conversations = conversations  # id -> (channel, message count, newest 50 lines, oldest first)

    def read_messages(self, conversation_id: int, limit: int) -> str:
        if conversation_id not in self.conversations:
            raise InvalidInput("conversation_id", "is not one of this customer's conversations")
        channel, count, lines = self.conversations[conversation_id]
        if not lines:
            return "No messages."
        shown = lines[-max(1, min(MAX_MESSAGES, limit)) :]
        more = " (older messages exist)" if count > len(shown) else ""
        return f"Conversation {conversation_id} on {channel}{more}:\n" + "\n".join(shown)

    def customer_profile(self) -> str:
        return self.profile


def snapshot_tools(
    query: ConversationQuery, customers: CustomerStore, c: ConversationSummary
) -> SnapshotTools:
    detail = customers.get_customer(c.contact_id)
    if detail is None:
        raise NotFound("This customer no longer exists.")
    ids = [c.id, *[cv.id for cv in detail.conversations if cv.id != c.id][: MAX_SNAPSHOT_CONVERSATIONS - 1]]
    chats: dict[int, tuple[str, int, list[str]]] = {}
    for cid in ids:
        d = query.get_conversation(cid)
        if d is None or d.summary.contact_id != c.contact_id:
            continue
        newest_first = query.list_messages(cid, MAX_MESSAGES, None)
        chats[cid] = (
            d.summary.channel.value,
            d.message_count,
            [_message_line(m) for m in reversed(newest_first)],
        )
    return SnapshotTools(CustomerTools(query, customers, c).customer_profile(), chats)


@dataclass(frozen=True)
class PreparedTriage:
    """Everything one agent run needs, read from the database in one short step."""

    case: TriageCase
    tools: SnapshotTools
    latest_message_id: int
    agent: TriageAgent


class TriageConversation:
    """Triage one waiting conversation, in three steps so the slow middle needs no database:

        prepare  claim the conversation (one run at a time, ERR-8), spend budget, read a snapshot
        decide   the agent thinks (seconds to minutes): NO database connection held (ERR-11)
        save     store it only if it is newer than what is stored (ERR-8), release the claim

    `run` does all three on one connection (CLI watcher, MCP). The API calls them separately and
    gives its pooled connection back during `decide`. A failed run is remembered with a backoff,
    so the watcher doesn't retry it every pass, and stops blocking newer chats (ERR-7).
    """

    def __init__(
        self,
        conversations: ConversationQuery,
        customers: CustomerStore,
        store: TriageStore,
        agent: TriageAgent | None,
        business_context: str = "",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        budget: AgentBudget | None = None,
        daily_limit: int = 0,
        timezone: tzinfo = UTC,
    ):
        self.conversations = conversations
        self.customers = customers
        self.store = store
        self.agent = agent
        self.business_context = business_context
        self.clock = clock
        self.budget = budget
        self.daily_limit = daily_limit
        self.timezone = timezone

    def run(self, conversation_id: int) -> TriageView:
        prepared = self.prepare(conversation_id)
        try:
            decision, steps = self.decide(prepared)
        except BaseException as exc:
            self.fail(prepared, exc)
            raise
        return self.save(prepared, decision, steps)

    def prepare(self, conversation_id: int) -> PreparedTriage:
        if self.agent is None:
            raise AgentUnavailable("The triage agent is off (TRIAGE_AGENT=off in .env, ADR 0011).")
        detail = self.conversations.get_conversation(conversation_id)
        if detail is None:
            raise NotFound(f"Conversation {conversation_id} does not exist.")
        c = detail.summary
        latest = self.store.latest_customer_message_id(conversation_id)
        if c.status is not ConversationStatus.WAITING or c.waiting_since is None or latest is None:
            raise NothingToTriage("Nobody is waiting for a reply here, so there is nothing to triage.")
        if not self.store.claim_triage(conversation_id):
            raise TriageInProgress(
                "The agent is already working on this conversation. Try again in a moment."
            )
        try:
            self._spend_one_run(self.agent)
            tools = snapshot_tools(self.conversations, self.customers, c)
        except BaseException:
            self.store.release_triage(conversation_id, failed_on=None)
            raise
        case = TriageCase(
            conversation_id=c.id,
            channel=c.channel,
            customer_name=c.contact_name,
            waiting_since=c.waiting_since,
            unanswered_count=c.unanswered_count,
            last_message_preview=c.last_message_preview,
            now=self.clock(),
            business_context=self.business_context,
        )
        return PreparedTriage(case, tools, latest, self.agent)

    @staticmethod
    def decide(prepared: PreparedTriage) -> tuple[TriageDecision, int]:
        decision, steps = prepared.agent.decide(prepared.case, prepared.tools)
        return clean_decision(decision), steps

    def save(self, prepared: PreparedTriage, decision: TriageDecision, steps: int) -> TriageView:
        cid = prepared.case.conversation_id
        triage = Triage(
            conversation_id=cid,
            based_on_message_id=prepared.latest_message_id,
            decision=decision,
            agent=prepared.agent.name[:100],
            steps=steps,
            created_at=self.clock(),
        )
        saved = self.store.save_triage(triage)
        self.store.release_triage(cid, failed_on=None)
        if not saved:  # a newer run already stored one: show that one, not this older result
            triage = self.store.get_triage(cid) or triage
        # The customer may have written while the agent was thinking (review ERR-12).
        latest_now = self.store.latest_customer_message_id(cid)
        return TriageView(triage=triage, up_to_date=latest_now == triage.based_on_message_id)

    def fail(self, prepared: PreparedTriage, exc: BaseException) -> None:
        """Release the claim. A real agent failure is remembered, so it is retried later (with a
        growing wait) or as soon as the customer writes again, not on every pass."""
        failed_on = prepared.latest_message_id if isinstance(exc, AgentFailed) else None
        self.store.release_triage(prepared.case.conversation_id, failed_on=failed_on)

    def _spend_one_run(self, agent: TriageAgent) -> None:
        """Paid agents only run within the day's budget (review SEC-4): a flood of requests, or a
        loop, can't run up the bill. Counted before the call, so a failed run counts too."""
        if not agent.paid or self.budget is None:
            return
        today = self.clock().astimezone(self.timezone).date()
        if not self.budget.use_run(agent.name, today, self.daily_limit):
            raise AgentUnavailable(
                f"Today's triage budget ({self.daily_limit} paid runs, TRIAGE_DAILY_LIMIT) is used up. "
                "It starts again tomorrow; you can still write replies yourself."
            )


class GetTriage:
    def __init__(self, conversations: ConversationQuery, store: TriageStore):
        self.conversations = conversations
        self.store = store

    def run(self, conversation_id: int) -> TriageView:
        detail = self.conversations.get_conversation(conversation_id)
        if detail is None:
            raise NotFound(f"Conversation {conversation_id} does not exist.")
        triage = self.store.get_triage(conversation_id)
        if triage is None:
            raise NotFound(f"Conversation {conversation_id} has not been triaged yet.")
        up_to_date = (
            detail.summary.status is ConversationStatus.WAITING
            and self.store.latest_customer_message_id(conversation_id) == triage.based_on_message_id
        )
        return TriageView(triage=triage, up_to_date=up_to_date)


@dataclass
class TriagePassStats:
    triaged: int = 0
    failed: int = 0


class TriageWaiting:
    """One pass of the background loop (`kiakia triage --watch`).

    Which conversations need triage is decided in SQL (`conversations_needing_triage`): it skips
    those being triaged right now and those that failed recently (with a growing wait), so failed
    chats can't fill every pass and starve newer customers (review ERR-7).
    """

    def __init__(self, store: TriageStore, triage_one: TriageConversation):
        self.store = store
        self.triage_one = triage_one

    def run(self, limit: int = 20, on_triaged: Callable[[Triage], None] | None = None) -> TriagePassStats:
        stats = TriagePassStats()
        for conversation_id in self.store.conversations_needing_triage(limit):
            try:
                view = self.triage_one.run(conversation_id)
            except AgentUnavailable:
                raise  # no point trying the others: the caller waits and retries later
            except TriageInProgress:
                continue  # the inbox or Kia asked for it at the same moment: theirs counts
            except (AgentFailed, NothingToTriage, NotFound) as exc:
                # One bad conversation (or one that changed meanwhile) must not stop the others.
                stats.failed += 1
                log.warning("Couldn't triage conversation %s: %s", conversation_id, exc)
                continue
            stats.triaged += 1
            if on_triaged:
                on_triaged(view.triage)
        return stats
