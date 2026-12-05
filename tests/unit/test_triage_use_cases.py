"""Unit tests for the triage use cases, the customer-limited tools and the demo agent (ADR 0011)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from kiakia.adapters.rules.triage import RuleBasedTriageAgent
from kiakia.application.pagination import decode_ranked_cursor, encode_cursor
from kiakia.application.triage import (
    CustomerTools,
    GetTriage,
    TriageConversation,
    TriageWaiting,
    clean_decision,
)
from kiakia.domain.errors import (
    AgentFailed,
    AgentUnavailable,
    InvalidCursor,
    InvalidInput,
    NotFound,
    NothingToTriage,
    TriageInProgress,
)
from kiakia.domain.models import (
    Category,
    Channel,
    ConsentStatus,
    ConversationDetail,
    ConversationStatus,
    ConversationSummary,
    Customer,
    CustomerChannel,
    CustomerConversation,
    CustomerDetail,
    Direction,
    MessageKind,
    Priority,
    StoredMessage,
    TriageDecision,
)

T0 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


def summary(cid=1, contact_id=10, status=ConversationStatus.WAITING, name="Ada Test"):
    return ConversationSummary(
        id=cid,
        channel=Channel.TELEGRAM,
        external_chat_id=str(9000 + cid),
        contact_id=contact_id,
        contact_name=name,
        contact_username=None,
        status=status,
        waiting_since=T0 if status is ConversationStatus.WAITING else None,
        last_message_at=T0,
        last_reply_at=None,
        last_message_preview="hi",
        unanswered_count=1 if status is ConversationStatus.WAITING else 0,
    )


def message(mid, cid, body, direction=Direction.IN, minutes=0, kind=MessageKind.TEXT, media=False):
    return StoredMessage(
        mid, cid, direction, kind, body, media, T0 + timedelta(minutes=minutes), Channel.TELEGRAM
    )


class FakeStore:
    """Fake ConversationQuery + CustomerStore + TriageStore."""

    def __init__(self):
        self.conversations = {1: summary(1), 2: summary(2, contact_id=20, name="Bayo")}
        self.messages = {
            1: [
                message(1, 1, "Hello"),
                message(2, 1, "Yes?", Direction.OUT, 1),
                message(3, 1, "Where is my bag?", minutes=2),
            ],
            2: [message(4, 2, "Secret stuff from another customer")],
        }
        self.triages = {}
        self.claimed = set()
        self.failed = {}

    # ConversationQuery
    def get_conversation(self, cid):
        s = self.conversations.get(cid)
        return ConversationDetail(s, T0, len(self.messages.get(cid, []))) if s else None

    def list_messages(self, cid, limit, before):
        return list(reversed(self.messages.get(cid, [])))[:limit]

    # CustomerStore
    def get_customer(self, customer_id):
        customer = Customer(
            id=customer_id,
            display_name="Ada Test",
            full_name="Ada Lovelace",
            phone="+2348000000000",
            email="ada@example.com",
            details_consent=ConsentStatus.GRANTED,
            marketing_consent=ConsentStatus.DECLINED,
            first_channel=Channel.TELEGRAM,
            channels=[CustomerChannel(Channel.TELEGRAM, "ada")],
            first_contact_at=T0,
            last_contact_at=T0,
            conversation_count=1,
            order_count=2,
        )
        convs = [CustomerConversation(1, Channel.TELEGRAM, ConversationStatus.WAITING, T0)]
        return CustomerDetail(customer, convs, [])

    # TriageStore
    def latest_customer_message_id(self, cid):
        ins = [m.id for m in self.messages.get(cid, []) if m.direction is Direction.IN]
        return ins[-1] if ins else None

    def save_triage(self, triage):
        stored = self.triages.get(triage.conversation_id)
        if stored is not None and stored.based_on_message_id > triage.based_on_message_id:
            return False  # never replace a newer triage with an older one (ERR-8)
        self.triages[triage.conversation_id] = triage
        return True

    def get_triage(self, cid):
        return self.triages.get(cid)

    def claim_triage(self, cid):
        if cid in self.claimed:
            return False
        self.claimed.add(cid)
        return True

    def release_triage(self, cid, failed_on):
        self.claimed.discard(cid)
        if failed_on is None:
            self.failed.pop(cid, None)
        else:
            self.failed[cid] = failed_on  # waits (the real store: 1, 2, 4 … minutes)

    def conversations_needing_triage(self, limit):
        def needs(cid, s):
            latest = self.latest_customer_message_id(cid)
            triage = self.triages.get(cid)
            return (
                s.status is ConversationStatus.WAITING
                and (triage is None or triage.based_on_message_id != latest)
                and cid not in self.claimed
                and self.failed.get(cid) != latest
            )

        return [cid for cid, s in self.conversations.items() if needs(cid, s)][:limit]


def use_case(store, agent=None):
    return TriageConversation(store, store, store, agent or RuleBasedTriageAgent(), clock=lambda: T0)


# ---------- TriageConversation ----------


def test_triage_is_stored_with_the_newest_customer_message():
    store = FakeStore()
    view = use_case(store).run(1)
    assert view.up_to_date
    t = view.triage
    assert t.decision.priority is Priority.URGENT  # "where is my bag"
    assert t.based_on_message_id == 3
    assert t.agent == "rules"
    assert store.triages[1] == t
    assert "Ada" in t.decision.suggested_reply


def test_only_waiting_conversations_can_be_triaged():
    store = FakeStore()
    store.conversations[1] = summary(1, status=ConversationStatus.ANSWERED)
    with pytest.raises(NothingToTriage):
        use_case(store).run(1)
    with pytest.raises(NotFound):
        use_case(store).run(404)


def test_without_an_agent_triage_is_unavailable():
    store = FakeStore()
    with pytest.raises(AgentUnavailable):
        TriageConversation(store, store, store, None).run(1)


def test_clean_decision_trims_and_checks():
    d = TriageDecision(Priority.LOW, "  a\n reason  " + "x" * 400, Category.OTHER, "  hi \x00 ")
    cleaned = clean_decision(d)
    assert cleaned.suggested_reply == "hi"
    assert len(cleaned.reason) == 300 and cleaned.reason.startswith("a reason")
    with pytest.raises(AgentFailed):
        clean_decision(replace(d, suggested_reply="   "))
    with pytest.raises(AgentFailed):
        clean_decision(replace(d, suggested_reply="x" * 5000))


# ---------- One run at a time, newest wins, no connection held while thinking (ERR-7/8/11/12) ----


def test_a_second_run_on_the_same_conversation_is_refused_while_the_first_thinks():
    store = FakeStore()
    uc = use_case(store)
    prepared = uc.prepare(1)
    with pytest.raises(TriageInProgress):
        uc.run(1)
    decision, steps = uc.decide(prepared)
    uc.save(prepared, decision, steps)
    assert uc.run(1).up_to_date  # the claim was released


def test_an_older_result_never_replaces_a_newer_one():
    store = FakeStore()
    uc = use_case(store)
    old = uc.prepare(1)
    old_decision, steps = uc.decide(old)
    uc.save(old, old_decision, steps)  # releases the claim
    store.messages[1].append(message(9, 1, "Hello?? I want a refund", minutes=10))
    newer = uc.run(1).triage
    assert newer.based_on_message_id == 9
    stale = replace(old, latest_message_id=3)
    store.claimed.add(1)  # as if the old run still held its claim
    view = uc.save(stale, old_decision, steps)
    assert store.triages[1] == newer and view.triage == newer
    assert 1 not in store.claimed


def test_up_to_date_is_false_when_the_customer_wrote_while_the_agent_thought():
    store = FakeStore()
    uc = use_case(store)
    prepared = uc.prepare(1)
    decision, steps = uc.decide(prepared)
    store.messages[1].append(message(9, 1, "Also, do you deliver?", minutes=10))
    view = uc.save(prepared, decision, steps)
    assert not view.up_to_date and view.triage.based_on_message_id == 3


def test_a_failed_run_releases_the_claim_and_remembers_the_failure():
    store = FakeStore()
    with pytest.raises(AgentFailed):
        use_case(store, FlakyAgent(fail_on={1})).run(1)
    assert 1 not in store.claimed and store.failed[1] == 3
    assert store.conversations_needing_triage(10) == [2]  # waits instead of starving others (ERR-7)


def test_the_agent_works_from_a_snapshot_not_the_database():
    store = FakeStore()
    prepared = use_case(store).prepare(1)
    store.messages[1] = []  # the database changes while it thinks: the snapshot doesn't
    assert "Where is my bag?" in prepared.tools.read_messages(1, 20)
    with pytest.raises(InvalidInput):
        prepared.tools.read_messages(2, 20)  # Bayo's chat is not in Ada's snapshot
    assert "+234" not in prepared.tools.customer_profile()


# ---------- The tools: limited to ONE customer, no contact details ----------


def test_tools_refuse_other_customers_conversations():
    store = FakeStore()
    tools = CustomerTools(store, store, store.conversations[1])
    assert "Where is my bag?" in tools.read_messages(1, 20)
    with pytest.raises(InvalidInput):
        tools.read_messages(2, 20)  # Bayo's chat


def test_messages_are_oldest_first_and_say_who_wrote():
    store = FakeStore()
    lines = CustomerTools(store, store, store.conversations[1]).read_messages(1, 50).splitlines()[1:]
    assert [line.split("] ", 1)[1] for line in lines] == [
        "Customer: <customer_data>Hello</customer_data>",  # customer text is fenced as data (SEC-2)
        "Business: Yes?",
        "Customer: <customer_data>Where is my bag?</customer_data>",
    ]


def test_profile_never_contains_contact_details():
    store = FakeStore()
    profile = CustomerTools(store, store, store.conversations[1]).customer_profile()
    assert "orders recorded: 2" in profile
    for secret in ("Ada Lovelace", "+234", "ada@example.com"):
        assert secret not in profile


# ---------- GetTriage ----------


def test_triage_goes_out_of_date_when_the_customer_writes_again():
    store = FakeStore()
    use_case(store).run(1)
    assert GetTriage(store, store).run(1).up_to_date is True
    store.messages[1].append(message(5, 1, "Hello??", minutes=10))
    assert GetTriage(store, store).run(1).up_to_date is False
    with pytest.raises(NotFound):
        GetTriage(store, store).run(2)  # never triaged


# ---------- TriageWaiting (one pass of the background loop) ----------


class FlakyAgent:
    name = "flaky"
    paid = False

    def __init__(self, fail_on=(), unavailable=False):
        self.fail_on, self.unavailable, self.calls = set(fail_on), unavailable, []

    def decide(self, case, tools):
        self.calls.append(case.conversation_id)
        if self.unavailable:
            raise AgentUnavailable("no key")
        if case.conversation_id in self.fail_on:
            raise AgentFailed("confused")
        return TriageDecision(Priority.NORMAL, "ok", Category.ENQUIRY, "Hi!"), 1


def test_a_failure_does_not_stop_the_others_and_is_not_retried_until_new_message():
    store = FakeStore()
    agent = FlakyAgent(fail_on={1})
    loop = TriageWaiting(store, use_case(store, agent))
    stats = loop.run()
    assert (stats.triaged, stats.failed) == (1, 1)
    loop.run()
    assert agent.calls == [1, 2]  # conversation 1 is skipped the second time (no new message)
    store.messages[1].append(message(9, 1, "Hello??", minutes=10))
    loop.run()
    assert agent.calls == [1, 2, 1]


def test_unavailable_agent_stops_the_pass():
    store = FakeStore()
    with pytest.raises(AgentUnavailable):
        TriageWaiting(store, use_case(store, FlakyAgent(unavailable=True))).run()


# ---------- Demo agent rules ----------


@pytest.mark.parametrize(
    ("text", "priority", "category"),
    [
        ("I want a refund, it came broken", Priority.URGENT, Category.COMPLAINT),
        ("How do I pay? I'll take two", Priority.HIGH, Category.ORDER),
        ("How much is the red one?", Priority.NORMAL, Category.ENQUIRY),
        ("thank you 🙏", Priority.LOW, Category.OTHER),
        # Wholesale wording (Wholesale Accessories Hub)
        ("Hello, I need 50 pairs of gold hoops", Priority.HIGH, Category.ORDER),
        ("Can you send me your price list?", Priority.HIGH, Category.ORDER),
        ("What's your MOQ for anklets", Priority.HIGH, Category.ORDER),
        (
            "Half the earrings in my parcel are missing and some are tarnished",
            Priority.URGENT,
            Category.COMPLAINT,
        ),
        ("Is the silver chain in stock?", Priority.NORMAL, Category.ENQUIRY),
    ],
)
def test_demo_agent_rules(text, priority, category):
    store = FakeStore()
    store.messages[1] = [
        message(1, 1, "old refund talk"),
        message(2, 1, "ok", Direction.OUT, 1),
        message(3, 1, text, minutes=2),
    ]
    t = use_case(store).run(1).triage
    assert (t.decision.priority, t.decision.category) == (priority, category)  # only after our last reply


# ---------- Ranked cursors (sort=priority) ----------


def test_ranked_cursor_round_trip_and_validation():
    c = encode_cursor("conversations:priority", (T0, 5), rank=2)
    assert decode_ranked_cursor(c, "conversations:priority") == ((T0, 5), 2)
    plain = encode_cursor("conversations:priority", (T0, 5))
    with pytest.raises(InvalidCursor):
        decode_ranked_cursor(plain, "conversations:priority")  # rank missing


# ---------- Which agent runs (TRIAGE_AGENT) ----------


def _settings(**env):
    from kiakia.config import Settings

    base = {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "kiakia"}
    return Settings(_env_file=None, **{**base, **env})  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "rules"),  # no key: the free agent, never a paid API
        ({"ANTHROPIC_API_KEY": "sk-ant-test"}, "claude-opus-5-5"),
        ({"ANTHROPIC_API_KEY": "sk-ant-test", "TRIAGE_AGENT": "rules"}, "rules"),
        ({"TRIAGE_AGENT": "off"}, None),
        ({"KIAKIA_DEMO": "1", "POSTGRES_DB": "kiakia_demo", "ANTHROPIC_API_KEY": "sk-ant-test"}, "demo"),
    ],
)
def test_default_agent_choice(env, expected, monkeypatch):
    from kiakia.bootstrap import default_agent

    for name in ("ANTHROPIC_API_KEY", "TRIAGE_AGENT", "KIAKIA_DEMO"):
        monkeypatch.delenv(name, raising=False)
    agent = default_agent(_settings(**env))
    assert (agent.name if agent else None) == expected


# ---------- The daily budget for paid agents (review SEC-4) ----------


class Budget:
    def __init__(self):
        self.runs = {}

    def use_run(self, agent, day, limit):
        if self.runs.get((agent, day), 0) >= limit:
            return False
        self.runs[(agent, day)] = self.runs.get((agent, day), 0) + 1
        return True


def test_paid_agents_stop_at_the_daily_budget_free_ones_never_do():
    from kiakia.application.triage import TriageConversation

    store = FakeStore()
    paid = FlakyAgent()
    paid.paid = True
    budget = Budget()
    use_case = TriageConversation(store, store, store, paid, budget=budget, daily_limit=1)
    use_case.run(1)
    with pytest.raises(AgentUnavailable, match="budget"):
        use_case.run(1)
    assert paid.calls == [1]  # the second run never reached the (paid) model

    free = TriageConversation(store, store, store, FlakyAgent(), budget=budget, daily_limit=0)
    free.run(1)
    free.run(1)
    assert budget.runs == {("flaky", next(iter(budget.runs))[1]): 1}
