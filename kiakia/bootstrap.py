"""Composition root: the ONE place that builds concrete objects and wires them together.

Entry points (the CLI and the web API) ask this module for ready-made use
cases and never import adapters themselves. Swapping Telegram for Meta, or adding
a new channel, means changing wiring here only.

Connections are opened with `with app(settings) as services:` and are ALWAYS
closed when the block ends, even if an error happens inside it. The web API instead
borrows connections from a pool (`api_pool` + `pooled_app`), so a request doesn't pay
for opening a new connection (about 55 ms) every time.
"""

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

import anthropic
import psycopg
from psycopg_pool import ConnectionPool

from kiakia.adapters.anthropic.triage_agent import ClaudeTriageAgent
from kiakia.adapters.crypto.fields import AesGcmFieldCipher
from kiakia.adapters.crypto.keys import data_keys, master_key
from kiakia.adapters.demo.sender import DemoSender
from kiakia.adapters.email.mailbox import ImapMailbox
from kiakia.adapters.email.sender import EmailSender
from kiakia.adapters.email.source import EmailSource
from kiakia.adapters.postgres.pool import borrow, open_pool
from kiakia.adapters.postgres.repository import PostgresStore, connect
from kiakia.adapters.rules.triage import RuleBasedTriageAgent
from kiakia.adapters.spreadsheet.writers import CsvWriter, XlsxWriter
from kiakia.adapters.telegram.client import TelegramClient
from kiakia.adapters.telegram.sender import TelegramSender
from kiakia.adapters.telegram.source import TelegramSource
from kiakia.application.conversations import (
    GetConversation,
    ListConversations,
    ListFeed,
    ListMessages,
    UpdateConversation,
)
from kiakia.application.customers import GetCustomer, ListCustomers, RecordConsent
from kiakia.application.import_messages import ImportMessages
from kiakia.application.privacy import ExportCustomers, ForgetCustomer
from kiakia.application.proposals import DiscardProposal, GetProposal, ProposeReply
from kiakia.application.replies import SendReply
from kiakia.application.stats import GetInboxStats
from kiakia.application.triage import GetTriage, TriageConversation, TriageWaiting
from kiakia.application.waiting import ListWaitingCustomers
from kiakia.config import ConfigError, Settings
from kiakia.domain.models import Channel, ExportFormat
from kiakia.domain.ports import MessageSender, MessageSource, SpreadsheetWriter, TriageAgent


@dataclass(frozen=True)
class Services:
    """Use cases ready to run, sharing one database connection."""

    store: PostgresStore
    settings: Settings
    senders: Mapping[Channel, MessageSender] = field(default_factory=dict)
    agent: TriageAgent | None = None  # None = triage is off (ADR 0011)

    def import_messages(self, wait_seconds: int = 0, channel: Channel = Channel.TELEGRAM) -> ImportMessages:
        if self.settings.demo_mode:
            raise ConfigError(
                "import/watch are off in demo mode: the demo database only holds fake customers (ADR 0008)."
            )
        source = message_source(self.settings, channel, wait_seconds)
        return ImportMessages(
            source=source,
            messages=self.store,
            rejects=self.store,
            cursors=self.store,
            runs=self.store,
            opt_outs=self.store,  # customers replying STOP leave the offers list (ADR 0007)
        )

    def list_waiting_customers(self) -> ListWaitingCustomers:
        return ListWaitingCustomers(self.store)

    def get_inbox_stats(self) -> GetInboxStats:
        return GetInboxStats(self.store)

    def list_conversations(self) -> ListConversations:
        return ListConversations(self.store)

    def get_conversation(self) -> GetConversation:
        return GetConversation(self.store)

    def list_messages(self) -> ListMessages:
        return ListMessages(self.store)

    def list_feed(self) -> ListFeed:
        return ListFeed(self.store)

    def update_conversation(self) -> UpdateConversation:
        return UpdateConversation(self.store, self.store)

    def send_reply(self) -> SendReply:
        return SendReply(
            conversations=self.store,
            replies=self.store,
            keys=self.store,
            senders=self.senders,
            fingerprint=self.store.fingerprint,
        )

    def propose_reply(self) -> ProposeReply:
        return ProposeReply(self.store, self.store)

    def get_proposal(self) -> GetProposal:
        return GetProposal(self.store)

    def discard_proposal(self) -> DiscardProposal:
        return DiscardProposal(self.store)

    def list_customers(self) -> ListCustomers:
        return ListCustomers(self.store)

    def get_customer(self) -> GetCustomer:
        return GetCustomer(self.store)

    def record_consent(self) -> RecordConsent:
        return RecordConsent(self.store)

    def forget_customer(self) -> ForgetCustomer:
        return ForgetCustomer(self.store)

    def export_customers(self) -> ExportCustomers:
        return ExportCustomers(customers=self.store, log=self.store, writers=SPREADSHEET_WRITERS)

    def triage_conversation(self) -> TriageConversation:
        return TriageConversation(
            conversations=self.store,
            customers=self.store,
            store=self.store,
            agent=self.agent,
            business_context=self.settings.business_context,
            budget=self.store,
            daily_limit=self.settings.triage_daily_limit,
            timezone=self.settings.business_tz,
        )

    def get_triage(self) -> GetTriage:
        return GetTriage(self.store, self.store)

    def triage_waiting(self) -> TriageWaiting:
        return TriageWaiting(self.store, self.triage_conversation())

    def check_health(self) -> None:
        """Raises StorageUnavailable if the database can't be reached."""
        self.store.ping()


def message_source(settings: Settings, channel: Channel, wait_seconds: int = 0) -> MessageSource:
    """The adapter that brings in messages from `channel`. Adding a channel = one more branch here."""
    if channel is Channel.TELEGRAM:
        token = settings.telegram_bot_token.get_secret_value()
        if not token:
            raise ConfigError("Missing setting TELEGRAM_BOT_TOKEN. Copy .env.example to .env and fill it in.")
        return TelegramSource(TelegramClient(token), wait_seconds=wait_seconds)
    if channel is Channel.EMAIL:
        if not settings.email_enabled:
            raise ConfigError("Email is not set up: fill in EMAIL_ADDRESS and EMAIL_APP_PASSWORD in .env.")
        password = settings.email_app_password.get_secret_value()
        return EmailSource(
            lambda: ImapMailbox(
                settings.email_imap_host, settings.email_imap_port, settings.email_address, password
            ),
            own_address=settings.email_address,
            wait_seconds=wait_seconds,
        )
    raise ConfigError(f"Importing from {channel.value} is not supported yet.")


SPREADSHEET_WRITERS: Mapping[ExportFormat, SpreadsheetWriter] = {
    ExportFormat.CSV: CsvWriter(),
    ExportFormat.XLSX: XlsxWriter(),
}


def default_senders(settings: Settings) -> dict[Channel, MessageSender]:
    """One sender per channel Kiakia can reply on. Telegram needs its bot token."""
    if settings.demo_mode:  # offline: nothing is ever sent to a real person (ADR 0008)
        return dict.fromkeys(Channel, DemoSender())
    senders: dict[Channel, MessageSender] = {}
    token = settings.telegram_bot_token.get_secret_value()
    if token:
        senders[Channel.TELEGRAM] = TelegramSender(TelegramClient(token))
    if settings.email_enabled:
        senders[Channel.EMAIL] = EmailSender(
            settings.email_smtp_host,
            settings.email_smtp_port,
            settings.email_address,
            settings.email_app_password.get_secret_value(),
            settings.email_display_name,
        )
    return senders


def default_agent(settings: Settings) -> TriageAgent | None:
    """The triage agent (ADR 0011), chosen by TRIAGE_AGENT:
    - demo mode: always the free rule-based agent (offline, ADR 0008)
    - auto (default): Claude if ANTHROPIC_API_KEY is set, otherwise the free rule-based agent
    - claude / rules: that one; off: none (triage returns 503)
    Building the Claude client makes no network call; a missing key shows up as a clear 503 later."""
    if settings.demo_mode:
        return RuleBasedTriageAgent(name="demo")
    key = settings.anthropic_api_key.get_secret_value()
    choice = settings.triage_agent
    if choice == "off":
        return None
    if choice == "rules" or (choice == "auto" and not key):
        return RuleBasedTriageAgent()
    client = anthropic.Anthropic(api_key=key or None, timeout=60.0, max_retries=2)
    return ClaudeTriageAgent(client, settings.triage_model, settings.triage_effort, settings.business_context)


_ciphers: dict[tuple[str, int, str], AesGcmFieldCipher] = {}
_ciphers_lock = threading.Lock()


def field_cipher(settings: Settings, conn: psycopg.Connection) -> AesGcmFieldCipher:
    """The encryption for this database (ADR 0014), built once per process: the master key comes
    from KIAKIA_MASTER_KEY or the Keychain, the data keys from the database."""
    where = (settings.db_host, settings.db_port, settings.db_name)
    with _ciphers_lock:
        if where not in _ciphers:
            kek = master_key(settings.master_key.get_secret_value())
            _ciphers[where] = AesGcmFieldCipher(data_keys(conn, kek))
        return _ciphers[where]


@contextmanager
def app(
    settings: Settings,
    senders: Mapping[Channel, MessageSender] | None = None,
    agent: TriageAgent | None = None,
    owner: bool = False,
) -> Iterator[Services]:
    """`senders` and `agent` can be replaced (e.g. by fakes in tests, so tests never message real
    customers or call a paid API). `owner=True` connects as the database owner instead of the
    least-privilege app role (only the demo reset needs it)."""
    user, password = settings.db_login(owner)
    conn = connect(settings.db_host, settings.db_port, user, password, settings.db_name)
    try:
        yield Services(
            store=PostgresStore(conn, field_cipher(settings, conn)),
            settings=settings,
            senders=default_senders(settings) if senders is None else senders,
            agent=default_agent(settings) if agent is None else agent,
        )
    finally:
        conn.close()  # W10: never leak a connection


def api_pool(settings: Settings, max_size: int = 10) -> ConnectionPool[psycopg.Connection]:
    """A connection pool for the web API or the MCP server. Close it when they stop."""
    user, password = settings.db_login()
    return open_pool(settings.db_host, settings.db_port, user, password, settings.db_name, max_size=max_size)


@contextmanager
def pooled_app(
    pool: ConnectionPool[psycopg.Connection],
    settings: Settings,
    senders: Mapping[Channel, MessageSender],
    agent: TriageAgent | None = None,
) -> Iterator[Services]:
    """Like `app`, but with a connection borrowed from `pool` and given back afterwards."""
    with borrow(pool) as conn:
        yield Services(
            store=PostgresStore(conn, field_cipher(settings, conn)),
            settings=settings,
            senders=senders,
            agent=agent,
        )
