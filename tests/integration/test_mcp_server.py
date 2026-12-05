"""The MCP server (ADR 0013), driven by the official MCP client in memory, against the test database.

A fake sender stands in for Telegram and the free rule-based agent does the triage: tests never
message real people or call a paid API.
"""

from datetime import UTC, datetime, timedelta

import anyio
import pytest
from mcp import Client

from kiakia.adapters.postgres.repository import PostgresStore
from kiakia.adapters.rules.triage import RuleBasedTriageAgent
from kiakia.bootstrap import app
from kiakia.domain.models import Channel, Direction, Message, MessageKind, Sender, SentMessage
from kiakia.mcp_server import build_server
from tests.conftest import TEST_DB

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC).replace(microsecond=0)
ADA = Sender("9001", "Ada Test", "ada_test")
BAYO = Sender("9002", "Bayo", None)
CHIDI = Sender("9003", "Chidi", "chidi")


def _msg(chat, mid, minutes_ago, sender, body="hi", direction=Direction.IN, kind=MessageKind.TEXT):
    return Message(
        Channel.TELEGRAM, chat, str(mid), direction, kind, NOW - timedelta(minutes=minutes_ago), sender, body
    )


class FakeSender:
    def __init__(self):
        self.sent = []

    def send_text(self, external_chat_id, text):
        self.sent.append((external_chat_id, text))
        return SentMessage(external_message_id=f"out-{len(self.sent)}", sent_at=datetime.now(UTC))


@pytest.fixture
def sender():
    return FakeSender()


@pytest.fixture
def server(test_db_settings, conn, sender):
    """Ada waiting (2 messages), Bayo answered, Chidi waiting (a voice note)."""
    PostgresStore(conn).save_messages(
        [
            _msg("9001", 1, 60, ADA, "Hello, how much is the gold hoop set?"),
            _msg("9001", 2, 55, ADA, "Do you have it in silver?"),
            _msg("9002", 1, 50, BAYO, "Are you open today?"),
            _msg("9002", 2, 45, BAYO, "Yes, until 6pm!", direction=Direction.OUT),
            _msg("9003", 1, 30, CHIDI, None, kind=MessageKind.VOICE),
        ]
    )
    settings = test_db_settings.model_copy(update={"db_name": TEST_DB})
    return build_server(
        lambda: app(settings, senders={Channel.TELEGRAM: sender}, agent=RuleBasedTriageAgent()),
        clock=lambda: NOW,
    )


def call(server, *calls):
    """Run tool calls in one MCP session; returns their results in order."""

    async def go():
        async with Client(server) as client:
            return [await client.call_tool(name, args) for name, args in calls]

    return anyio.run(go)


def data(result):
    assert not result.is_error, result.content
    return result.structured_content


def waiting(server):
    return data(call(server, ("list_waiting_conversations", {}))[0])["conversations"]


def conversation_id(server, customer):
    return next(c["id"] for c in waiting(server) if c["customer"] == customer)


def test_tools_say_what_is_safe(server):
    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    tools = {t.name: t for t in anyio.run(go)}
    assert set(tools) == {
        "list_waiting_conversations",
        "read_conversation",
        "get_suggested_reply",
        "propose_reply",
        "find_customers",
        "inbox_stats",
    }
    for name in ("list_waiting_conversations", "read_conversation", "find_customers", "inbox_stats"):
        assert tools[name].annotations.read_only_hint is True
    propose = tools["propose_reply"].annotations
    # destructive only because a new proposal replaces the old one; nothing is sent
    assert propose.destructive_hint is True and propose.open_world_hint is False
    assert all(t.output_schema and t.description for t in tools.values())


def test_lists_waiting_customers_longest_first_with_pages(server):
    items = waiting(server)
    assert [c["customer"] for c in items] == ["Ada Test", "Chidi"]  # Bayo was answered
    assert items[0]["waiting_minutes"] == 60 and items[0]["unanswered_messages"] == 2
    assert items[0]["priority"] is None  # not triaged yet

    (first,) = call(server, ("list_waiting_conversations", {"limit": 1}))
    page1 = data(first)
    (second,) = call(server, ("list_waiting_conversations", {"limit": 1, "cursor": page1["next_cursor"]}))
    page2 = data(second)
    assert [c["customer"] for c in page1["conversations"] + page2["conversations"]] == ["Ada Test", "Chidi"]
    assert page2["next_cursor"] is None


def test_reads_a_conversation_oldest_first(server):
    ada, chidi = conversation_id(server, "Ada Test"), conversation_id(server, "Chidi")
    a, c = call(
        server,
        ("read_conversation", {"conversation_id": ada}),
        ("read_conversation", {"conversation_id": chidi}),
    )
    assert [m["text"] for m in data(a)["messages"]] == [
        "Hello, how much is the gold hoop set?",
        "Do you have it in silver?",
    ]
    assert data(c)["messages"][0] == {**data(c)["messages"][0], "sender": "customer", "text": "[voice]"}


def test_suggested_reply_is_saved_and_reused_then_shapes_the_order(server):
    ada = conversation_id(server, "Ada Test")
    first, again = call(
        server,
        ("get_suggested_reply", {"conversation_id": ada}),
        ("get_suggested_reply", {"conversation_id": ada}),
    )
    s = data(first)
    assert s["priority"] == "normal" and s["category"] == "enquiry" and s["agent"] == "rules"
    assert s["suggested_reply"].startswith("Hi Ada") and s["just_triaged"] is True
    assert data(again)["just_triaged"] is False  # the saved triage is still current
    assert waiting(server)[0] == {**waiting(server)[0], "customer": "Ada Test", "priority": "normal"}


def test_propose_reply_never_sends_and_waits_for_the_owner(server, conn, sender):
    """Review SEC-1: an assistant can't message a customer, whatever a message tells it to do."""
    ada = conversation_id(server, "Ada Test")
    args = {"conversation_id": ada, "text": "Yes, in silver too. Pay into 0123456789 to reserve."}
    first, again = call(
        server, ("propose_reply", args), ("propose_reply", {**args, "text": "Yes, in silver."})
    )
    p = data(first)
    assert p == {**p, "customer": "Ada Test", "status": "waiting_for_owner"}
    assert "contains an account or card number" in p["warnings"]
    assert data(again)["warnings"] == []
    assert sender.sent == []  # nothing was sent
    assert [c["customer"] for c in waiting(server)] == ["Ada Test", "Chidi"]  # Ada still waits
    saved = PostgresStore(conn).get_proposal(ada)
    assert saved is not None and saved.text == "Yes, in silver."  # the newer one replaced it


def test_propose_reply_refuses_unfilled_gaps(server):
    ada = conversation_id(server, "Ada Test")
    (result,) = call(server, ("propose_reply", {"conversation_id": ada, "text": "It costs [price]."}))
    assert result.is_error and "[price]" in result.content[0].text


def test_suggestions_carry_warnings(server):
    ada = conversation_id(server, "Ada Test")
    (s,) = call(server, ("get_suggested_reply", {"conversation_id": ada}))
    assert data(s)["warnings"] == []


def test_errors_tell_the_model_what_to_do_next(server):
    (found,) = call(server, ("find_customers", {"name": "bayo"}))  # answered: not in the waiting list
    bayo_id = data(found)["customers"][0]["conversations"][0]["id"]
    missing, answered, empty = call(
        server,
        ("read_conversation", {"conversation_id": 999}),
        ("get_suggested_reply", {"conversation_id": bayo_id}),
        ("propose_reply", {"conversation_id": 1, "text": ""}),
    )
    assert missing.is_error and "list_waiting_conversations" in missing.content[0].text
    assert answered.is_error and "already been answered" in answered.content[0].text
    assert empty.is_error  # rejected by the input schema before anything is sent


def test_find_customers_never_returns_contact_details(server):
    (result,) = call(server, ("find_customers", {"name": "ada"}))
    customers = data(result)["customers"]
    assert [c["name"] for c in customers] == ["Ada Test"]
    assert customers[0]["channels"] == ["telegram"]
    assert customers[0]["conversations"][0]["status"] == "waiting"
    assert not {"phone", "email", "full_name"} & set(customers[0])


def test_inbox_stats(server):
    (result,) = call(server, ("inbox_stats", {}))
    s = data(result)
    assert s["waiting"] == 2 and s["customers"] == 3 and s["conversations"] == 3
    assert s["oldest_waiting_minutes"] == 60


def test_unexpected_errors_give_a_fixed_message_without_internals(server, monkeypatch):
    from kiakia import mcp_server

    def boom(*_a, **_k):
        raise RuntimeError("password=hunter2 host=db.internal")

    monkeypatch.setattr(mcp_server, "_conversation", boom)  # runs after the database is released
    (result,) = call(server, ("list_waiting_conversations", {}))
    assert result.is_error
    text = result.content[0].text
    assert "hunter2" not in text and "db.internal" not in text
    assert "Something went wrong" in text
