"""Ports: the interfaces the application depends on.

Use cases talk to these, never to Telegram or PostgreSQL directly. Adapters
implement them. That is the decoupling: swap or add an adapter and the use
cases don't change. Each port is small (interface segregation).
"""

from datetime import date, datetime
from typing import Protocol

from .models import (
    Channel,
    ConsentChange,
    ConversationChanges,
    ConversationDetail,
    ConversationFilter,
    ConversationSummary,
    Customer,
    CustomerDetail,
    CustomerFilter,
    ErasureSummary,
    ExportFormat,
    ExportLayout,
    FeedFilter,
    FeedItem,
    FetchResult,
    IdempotencyClaim,
    InboxStats,
    MarketingContact,
    Message,
    Period,
    Reject,
    ReplyProposal,
    RunStatus,
    SentMessage,
    StoredMessage,
    Table,
    Triage,
    TriageCase,
    TriageDecision,
    WaitingCustomer,
)


class MessageSource(Protocol):
    """Somewhere messages come from (Telegram now; Meta, WhatsApp later)."""

    name: str  # unique, e.g. "telegram"; also the key for its cursor

    def fetch(self, cursor: str | None, limit: int) -> FetchResult:
        """Return messages after `cursor`. Must NOT lose data if we crash before saving."""
        ...


class MessageRepository(Protocol):
    def save_messages(self, messages: list[Message]) -> int:
        """Store messages idempotently (saving the same message twice changes nothing).
        Returns how many messages were processed."""
        ...

    def waiting_customers(self) -> list[WaitingCustomer]:
        """Conversations whose last message is from the customer, oldest wait first."""
        ...


class RejectStore(Protocol):
    """Dead-letter storage: keeps records we couldn't parse, so they can be inspected or replayed."""

    def save_rejects(self, source: str, rejects: list[Reject]) -> int:
        """Store rejects idempotently (same source + ref is stored once). Returns how many were new."""
        ...


class CursorStore(Protocol):
    def get_cursor(self, source: str) -> str | None: ...

    def set_cursor(self, source: str, cursor: str) -> None: ...


class ImportRunLog(Protocol):
    def start_run(self, source: str) -> int: ...

    def finish_run(
        self, run_id: int, *, status: RunStatus, seen: int, saved: int, bad: int, error: str | None = None
    ) -> None: ...


class StatsQuery(Protocol):
    """Read-only overview numbers (kept separate from MessageRepository: interface segregation)."""

    def inbox_stats(self, period: Period) -> InboxStats: ...


# A position in a sorted list: (sort time, id). Used for keyset pagination (docs/adr/0003).
Keyset = tuple[datetime, int]


class ConversationQuery(Protocol):
    """Read side for browsing conversations (used by the API)."""

    def list_conversations(
        self, filters: ConversationFilter, limit: int, after: Keyset | None, after_rank: int | None = None
    ) -> list[ConversationSummary]:
        """Up to `limit` conversations in `filters.sort` order, strictly after `after`.
        For sort=priority, `after_rank` is the priority rank of the item `after` points to."""
        ...

    def get_conversation(self, conversation_id: int) -> ConversationDetail | None: ...

    def list_messages(self, conversation_id: int, limit: int, before: Keyset | None) -> list[StoredMessage]:
        """Up to `limit` messages, newest first, strictly older than `before`."""
        ...

    def list_feed(self, filters: FeedFilter, limit: int, before: Keyset | None) -> list[FeedItem]:
        """Messages across all conversations, newest first, strictly older than `before`."""
        ...


class ConversationUpdater(Protocol):
    def update_conversation(self, conversation_id: int, changes: ConversationChanges) -> None: ...


class HealthCheck(Protocol):
    def ping(self) -> None:
        """Raise StorageUnavailable if the storage can't be reached."""
        ...


class MessageSender(Protocol):
    """Sends a text to a customer on one channel (Telegram now; WhatsApp, Meta later)."""

    def send_text(self, external_chat_id: str, text: str) -> SentMessage:
        """Must NOT retry when it can't tell whether the message was delivered (no duplicates)."""
        ...


class ReplyStore(Protocol):
    def record_reply(
        self,
        conversation_id: int,
        external_message_id: str,
        text: str,
        sent_at: datetime,
        completes: tuple[str, str] | None = None,
    ) -> StoredMessage:
        """Store an outgoing reply; the conversation stops being 'waiting'. `completes` is the
        Idempotency-Key (scope, key) to mark completed IN THE SAME TRANSACTION, so a crash can't
        leave a stored reply with a key stuck "in progress" (ADR 0004). Any proposed reply for the
        conversation is removed in the same transaction: it has been answered."""
        ...

    def get_message(self, message_id: int) -> StoredMessage | None: ...


class IdempotencyStore(Protocol):
    """Remembers Idempotency-Keys (docs/adr/0004)."""

    def claim(self, scope: str, key: str, request_hash: str) -> IdempotencyClaim:
        """Atomically: NEW if unseen (or completed and expired), REPLAY if done with the same
        request, MISMATCH if used with a different request, IN_PROGRESS if still running or maybe
        delivered. An in-progress key never expires by itself: it may have reached the customer."""
        ...

    def release(self, scope: str, key: str) -> None:
        """Forget a key whose request failed before anything was sent, so it can be retried."""
        ...


class CustomerStore(Protocol):
    """The light customer list with recorded consent (ADR 0007)."""

    def list_customers(self, filters: CustomerFilter, limit: int, after: Keyset | None) -> list[Customer]:
        """Most recent contact first, strictly after `after` = (last contact time, id)."""
        ...

    def get_customer(self, customer_id: int) -> CustomerDetail | None: ...

    def conversation_evidence(
        self, customer_id: int, conversation_id: int
    ) -> tuple[Channel, int | None] | None:
        """The conversation's channel and latest customer message id, or None if it isn't this customer's."""
        ...

    def record_consent(self, change: ConsentChange) -> None:
        """Append the event and update the current status atomically. Declining/withdrawing
        details erases phone and email."""
        ...


class CustomerEraser(Protocol):
    def forget_customer(self, customer_id: int) -> ErasureSummary | None:
        """Delete the customer and everything about them, and log the erasure anonymously,
        in one transaction. None if there is no such customer."""
        ...


class MarketingListQuery(Protocol):
    def marketing_list(self) -> list[MarketingContact]:
        """Everyone with marketing AND details consent granted, oldest customer first."""
        ...


class PrivacyLog(Protocol):
    def log_export(self, export_format: ExportFormat, layout: ExportLayout, rows: int) -> None:
        """Record that an export happened (options and a count only, never personal data)."""
        ...


class SpreadsheetWriter(Protocol):
    media_type: str
    extension: str

    def write(self, table: Table) -> bytes: ...


class OptOutRecorder(Protocol):
    def withdraw_marketing(self, message: Message) -> bool:
        """The customer who sent `message` (e.g. "STOP") opts out of offers. True if recorded."""
        ...


# ---------- Triage agent (ADR 0011) ----------


class TriageTools(Protocol):
    """The ONLY things the agent can do: read, about ONE customer. Nothing here sends or changes data."""

    def read_messages(self, conversation_id: int, limit: int) -> str:
        """Messages of one of this customer's conversations, oldest first, as plain text.
        Raises InvalidInput for a conversation that isn't this customer's."""
        ...

    def customer_profile(self) -> str:
        """Channels, counts and conversations of this customer, as plain text (no contact details)."""
        ...


class TriageAgent(Protocol):
    name: str  # stored with each triage, e.g. "claude-opus-5-5"
    paid: bool  # True = every run costs money, so it counts against the daily budget (SEC-4)

    def decide(self, case: TriageCase, tools: TriageTools) -> tuple[TriageDecision, int]:
        """Decide priority, reason, category and a suggested reply. Returns (decision, steps).
        Raises AgentUnavailable (can't reach the model) or AgentFailed (no valid decision)."""
        ...


class TriageStore(Protocol):
    def latest_customer_message_id(self, conversation_id: int) -> int | None: ...

    def save_triage(self, triage: Triage) -> bool:
        """Store it, replacing an earlier triage, unless the stored one is based on a NEWER
        customer message (then nothing changes and it returns False)."""
        ...

    def claim_triage(self, conversation_id: int) -> bool:
        """Mark it as being triaged; False if another run holds a fresh claim (a few minutes)."""
        ...

    def release_triage(self, conversation_id: int, failed_on: int | None) -> None:
        """End the claim. `failed_on` = the customer message the agent failed on: the
        conversation then waits (1, 2, 4 … minutes, up to a day) unless the customer writes again."""
        ...

    def get_triage(self, conversation_id: int) -> Triage | None: ...

    def conversations_needing_triage(self, limit: int) -> list[int]:
        """Waiting conversations without an up-to-date triage, longest waiting first, leaving out
        those being triaged now or in their wait after a failure."""
        ...


class ProposalStore(Protocol):
    """Replies proposed by AI assistants, waiting for the owner (review SEC-1)."""

    def save_proposal(self, proposal: ReplyProposal) -> None:
        """Store it, replacing the conversation's earlier proposal."""
        ...

    def get_proposal(self, conversation_id: int) -> ReplyProposal | None: ...

    def discard_proposal(self, conversation_id: int) -> bool:
        """Delete it; False if there was none."""
        ...


class AgentBudget(Protocol):
    """How many paid agent runs are left today, shared by every process (review SEC-4)."""

    def use_run(self, agent: str, day: date, limit: int) -> bool:
        """Count one run for (agent, day) if fewer than `limit` were counted; False = budget used up."""
        ...


class FieldCipher(Protocol):
    """Encrypts personal details at rest and makes blind indexes for exact lookups (ADR 0014)."""

    def encrypt(self, field: str, value: str | None) -> str | None: ...

    def decrypt(self, field: str, value: str | None) -> str | None: ...

    def blind_index(self, kind: str, value: str | None) -> str | None:
        """A keyed hash of the normalised value ('phone' or 'email'), or None."""
        ...

    def fingerprint(self, data: str) -> str:
        """A keyed hash (HMAC) of `data`, for comparing requests without storing their text."""
        ...
