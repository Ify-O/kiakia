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
from kiakia.domain.errors import AgentFailed, AgentUnavailable, InvalidInput, NotFound, NothingToTriage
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


class TriageConversation:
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

    def run(self, conversation_id: int) -> Triage:
        if self.agent is None:
            raise AgentUnavailable("The triage agent is off (TRIAGE_AGENT=off in .env, ADR 0011).")
        detail = self.conversations.get_conversation(conversation_id)
        if detail is None:
            raise NotFound(f"Conversation {conversation_id} does not exist.")
        c = detail.summary
        latest = self.store.latest_customer_message_id(conversation_id)
        if c.status is not ConversationStatus.WAITING or c.waiting_since is None or latest is None:
            raise NothingToTriage("Nobody is waiting for a reply here, so there is nothing to triage.")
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
        self._spend_one_run(self.agent)
        decision, steps = self.agent.decide(case, CustomerTools(self.conversations, self.customers, c))
        triage = Triage(
            conversation_id=c.id,
            based_on_message_id=latest,
            decision=clean_decision(decision),
            agent=self.agent.name[:100],
            steps=steps,
            created_at=self.clock(),
        )
        self.store.save_triage(triage)
        return triage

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

    A conversation the agent failed on is not tried again until the customer writes again
    (`skip`), so one hard case can't cost an API call every few seconds.
    """

    def __init__(self, store: TriageStore, triage_one: TriageConversation):
        self.store = store
        self.triage_one = triage_one
        self.skip: dict[int, int | None] = {}  # conversation id -> latest customer message at failure

    def run(self, limit: int = 20, on_triaged: Callable[[Triage], None] | None = None) -> TriagePassStats:
        stats = TriagePassStats()
        for conversation_id in self.store.conversations_needing_triage(limit):
            latest = self.store.latest_customer_message_id(conversation_id)
            if conversation_id in self.skip and self.skip[conversation_id] == latest:
                continue
            try:
                triage = self.triage_one.run(conversation_id)
            except AgentUnavailable:
                raise  # no point trying the others: the caller waits and retries later
            except (AgentFailed, NothingToTriage, NotFound) as exc:
                # One bad conversation (or one that changed meanwhile) must not stop the others.
                stats.failed += 1
                self.skip[conversation_id] = latest
                log.warning("Couldn't triage conversation %s: %s", conversation_id, exc)
                continue
            self.skip.pop(conversation_id, None)
            stats.triaged += 1
            if on_triaged:
                on_triaged(triage)
        return stats
