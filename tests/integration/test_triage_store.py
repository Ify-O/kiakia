"""Integration tests: triage storage, priority in lists, sort=priority paging (ADR 0011)."""

from datetime import UTC, datetime, timedelta

import pytest

from kiakia.adapters.postgres.repository import PostgresStore
from kiakia.application.conversations import ListConversations
from kiakia.domain.models import (
    Category,
    Channel,
    ConversationFilter,
    ConversationSort,
    Direction,
    Message,
    MessageKind,
    Priority,
    Sender,
    Triage,
    TriageDecision,
)

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
PEOPLE = [Sender(str(9000 + i), f"Customer {i}", None) for i in range(5)]


def msg(person, mid, minutes, direction=Direction.IN):
    return Message(
        Channel.TELEGRAM,
        person.external_id,
        str(mid),
        direction,
        MessageKind.TEXT,
        T0 + timedelta(minutes=minutes),
        person,
        "hello",
    )


def triage(store, cid, priority):
    latest = store.latest_customer_message_id(cid)
    store.save_triage(
        Triage(cid, latest, TriageDecision(priority, "why", Category.ENQUIRY, "Hi!"), "demo", 1, T0)
    )


@pytest.fixture
def store(conn):
    s = PostgresStore(conn)
    # Customers 0..4 all waiting, 0 waiting longest.
    s.save_messages([msg(p, 1, i) for i, p in enumerate(PEOPLE)])
    return s


def ids_by_name(store):
    return {c.contact_name: c.id for c in store.list_conversations(ConversationFilter(), 50, None)}


def test_save_get_and_replace(store):
    cid = ids_by_name(store)["Customer 0"]
    triage(store, cid, Priority.LOW)
    triage(store, cid, Priority.URGENT)  # replaces, never duplicates
    got = store.get_triage(cid)
    assert got.decision.priority is Priority.URGENT and got.agent == "demo"
    assert store.get_triage(999) is None


def test_priority_shows_only_while_up_to_date_and_waiting(store):
    names = ids_by_name(store)
    cid = names["Customer 1"]
    triage(store, cid, Priority.HIGH)
    assert store.get_conversation(cid).summary.priority is Priority.HIGH
    store.save_messages([msg(PEOPLE[1], 2, 30)])  # the customer writes again: out of date
    assert store.get_conversation(cid).summary.priority is None
    assert cid in store.conversations_needing_triage(10)
    triage(store, cid, Priority.HIGH)
    store.save_messages([msg(PEOPLE[1], 3, 31, Direction.OUT)])  # answered: no longer shown
    assert store.get_conversation(cid).summary.priority is None


def test_needing_triage_is_waiting_without_up_to_date_triage_longest_first(store):
    names = ids_by_name(store)
    triage(store, names["Customer 0"], Priority.LOW)
    assert store.conversations_needing_triage(2) == [names["Customer 1"], names["Customer 2"]]


def test_sort_by_priority_with_paging(store):
    names = ids_by_name(store)
    triage(store, names["Customer 3"], Priority.URGENT)
    triage(store, names["Customer 1"], Priority.URGENT)
    triage(store, names["Customer 4"], Priority.HIGH)
    triage(store, names["Customer 0"], Priority.LOW)
    # Customer 2: not triaged -> last. Same priority: longest waiting first.
    expected = ["Customer 1", "Customer 3", "Customer 4", "Customer 0", "Customer 2"]
    use_case = ListConversations(store)
    filters = ConversationFilter(sort=ConversationSort.PRIORITY)
    seen, cursor = [], None
    while True:
        page = use_case.run(filters, 2, cursor)
        seen += [c.contact_name for c in page.items]
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == expected


def test_forgetting_a_customer_deletes_their_triage(store, conn):
    cid = ids_by_name(store)["Customer 0"]
    triage(store, cid, Priority.LOW)
    contact_id = store.get_conversation(cid).summary.contact_id
    store.forget_customer(contact_id)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM triage_results")
        assert cur.fetchone()[0] == 0


def test_budget_counts_runs_per_day_and_agent_and_stops_at_the_limit(conn):
    """Review SEC-4: one atomic statement, so the API and the watcher share one budget."""
    from datetime import date

    store = PostgresStore(conn)
    day, tomorrow = date(2026, 12, 5), date(2026, 12, 6)
    assert [store.use_run("claude", day, 2) for _ in range(3)] == [True, True, False]
    assert store.use_run("claude", tomorrow, 2) is True
    assert store.use_run("other-model", day, 2) is True
    assert store.use_run("claude", day, 0) is False


# ---------- One run at a time, backoff after failures, newest wins (review ERR-7, ERR-8) ----------


def test_a_claim_blocks_a_second_run_and_a_release_frees_it(store):
    cid = ids_by_name(store)["Customer 0"]
    assert store.claim_triage(cid)
    assert not store.claim_triage(cid)
    assert cid not in store.conversations_needing_triage(10)  # being triaged right now
    store.release_triage(cid, failed_on=None)
    assert store.claim_triage(cid)


def test_a_stale_claim_expires(store, conn):
    cid = ids_by_name(store)["Customer 0"]
    store.claim_triage(cid)
    with conn.cursor() as cur:  # as if that run crashed 6 minutes ago
        cur.execute("UPDATE triage_runs SET claimed_at = now() - interval '6 minutes'")
    assert cid in store.conversations_needing_triage(10)
    assert store.claim_triage(cid)


def test_a_failure_waits_longer_each_time_until_the_customer_writes_again(store, conn):
    names = ids_by_name(store)
    cid = names["Customer 0"]
    latest = store.latest_customer_message_id(cid)
    waits = []
    for _ in range(3):
        store.claim_triage(cid)
        store.release_triage(cid, failed_on=latest)
        with conn.cursor() as cur:
            cur.execute("SELECT round(extract(epoch FROM retry_after - now()) / 60) FROM triage_runs")
            waits.append(int(cur.fetchone()[0]))
    assert waits == [1, 2, 4]
    # The failed chat no longer takes a place in every pass, so newer customers get triaged.
    assert store.conversations_needing_triage(2) == [names["Customer 1"], names["Customer 2"]]
    store.save_messages([msg(PEOPLE[0], 2, 40)])  # a new message: try again straight away
    assert cid in store.conversations_needing_triage(10)


def test_an_older_result_does_not_replace_a_newer_one(store):
    cid = ids_by_name(store)["Customer 0"]
    first = store.latest_customer_message_id(cid)
    store.save_messages([msg(PEOPLE[0], 2, 40)])
    newer = store.latest_customer_message_id(cid)
    decision = TriageDecision(Priority.URGENT, "new", Category.ENQUIRY, "Hi!")
    assert store.save_triage(Triage(cid, newer, decision, "demo", 1, T0))
    old = TriageDecision(Priority.LOW, "old", Category.ENQUIRY, "Hi!")
    assert not store.save_triage(Triage(cid, first, old, "demo", 1, T0))
    assert store.get_triage(cid).decision.reason == "new"


def test_saving_for_a_deleted_conversation_is_not_found(store):
    from kiakia.domain.errors import NotFound

    decision = TriageDecision(Priority.LOW, "x", Category.ENQUIRY, "Hi!")
    with pytest.raises(NotFound):
        store.save_triage(Triage(999_999, 1, decision, "demo", 1, T0))
    with pytest.raises(NotFound):
        store.claim_triage(999_999)
