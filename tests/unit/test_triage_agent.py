"""Unit tests for the Claude triage agent loop (docs/adr/0011), with a scripted fake client.

No network, no API key: FakeClient plays Claude's part, turn by turn.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anthropic
import pytest
from anthropic import Omit

from kiakia.adapters.anthropic.triage_agent import (
    FALLBACK_BETA,
    MAX_STEPS,
    ClaudeTriageAgent,
    case_text,
    parse_decision,
)
from kiakia.domain.errors import AgentFailed, AgentUnavailable, InvalidInput
from kiakia.domain.models import Category, Channel, Priority, TriageCase

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
CASE = TriageCase(
    conversation_id=7,
    channel=Channel.TELEGRAM,
    customer_name="Ada Test",
    waiting_since=NOW - timedelta(hours=3, minutes=5),
    unanswered_count=2,
    last_message_preview="Where is my bag?",
    now=NOW,
)
SUBMIT = {
    "priority": "urgent",
    "reason": "Paid but the bag hasn't arrived.",
    "category": "complaint",
    "suggested_reply": "Hi Ada, so sorry! Let me check with the rider now.",
}


def tool_use(name, data, tool_id="tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=data, id=tool_id)


def text(t):
    return SimpleNamespace(type="text", text=t)


def turn(*blocks, stop="tool_use"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop)


class FakeClient:
    """Returns scripted responses and records every request (a copy of its messages)."""

    def __init__(self, *responses, error=None, api_key="sk-ant-test"):
        self.responses = list(responses)
        self.requests = []
        self.error = error
        self.api_key, self.auth_token, self.credentials = api_key, None, None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        kwargs = {k: v for k, v in kwargs.items() if not isinstance(v, Omit)}  # as the SDK does
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if self.error:
            raise self.error
        return self.responses.pop(0)


class FakeTools:
    def __init__(self):
        self.calls = []

    def read_messages(self, conversation_id, limit):
        self.calls.append(("read", conversation_id, limit))
        if conversation_id != 7:
            raise InvalidInput("conversation_id", "is not one of this customer's conversations")
        return "[2026-12-05 08:55 UTC] Customer: I paid 3 days ago, where is my bag?"

    def customer_profile(self):
        self.calls.append(("profile",))
        return "Conversations: 2; orders recorded: 1"


def agent(client, model="claude-opus-5-5", context=""):
    return ClaudeTriageAgent(client, model, "medium", context)


def test_reads_then_submits():
    client = FakeClient(
        turn(tool_use("read_messages", {"conversation_id": 7, "limit": 20})),
        turn(tool_use("submit_triage", SUBMIT, "tu_2")),
    )
    tools = FakeTools()
    decision, steps = agent(client).decide(CASE, tools)

    assert decision.priority is Priority.URGENT
    assert decision.category is Category.COMPLAINT
    assert steps == 2
    assert tools.calls == [("read", 7, 20)]
    # The tool result went back to Claude, matched to its tool_use id, in one user message.
    second = client.requests[1]["messages"]
    assert second[-1]["role"] == "user"
    assert second[-1]["content"][0]["tool_use_id"] == "tu_1"
    assert "where is my bag" in second[-1]["content"][0]["content"]
    assert "is_error" not in second[-1]["content"][0]


def test_parallel_tool_calls_get_all_results_in_one_message():
    client = FakeClient(
        turn(
            tool_use("read_messages", {"conversation_id": 7, "limit": 10}, "a"),
            tool_use("get_customer_profile", {}, "b"),
        ),
        turn(tool_use("submit_triage", SUBMIT, "c")),
    )
    agent(client).decide(CASE, FakeTools())
    results = client.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b"]


def test_request_shape_strict_tools_effort_cache_and_fallback():
    client = FakeClient(turn(tool_use("submit_triage", SUBMIT)))
    agent(client, context="We sell bags in Lagos.").decide(CASE, FakeTools())
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert req["output_config"] == {"effort": "medium"}
    assert all(t["strict"] for t in req["tools"])
    assert {t["name"] for t in req["tools"]} == {"read_messages", "get_customer_profile", "submit_triage"}
    assert req["betas"] == [FALLBACK_BETA] and req["fallbacks"] == "default"
    assert "We sell bags in Lagos." in req["system"][-1]["text"]
    assert req["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "tool_choice" not in req  # forcing a tool is a 400 on Opus 5.5


def test_no_fallback_for_models_that_do_not_support_it():
    client = FakeClient(turn(tool_use("submit_triage", SUBMIT)))
    agent(client, model="claude-haiku-5-5").decide(CASE, FakeTools())
    assert "fallbacks" not in client.requests[0]


def test_tool_error_is_reported_to_the_model_not_raised():
    client = FakeClient(
        turn(tool_use("read_messages", {"conversation_id": 99, "limit": 5})),
        turn(tool_use("submit_triage", SUBMIT, "tu_2")),
    )
    agent(client).decide(CASE, FakeTools())
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "not one of this customer's" in result["content"]


def test_invalid_submission_gets_a_second_chance():
    bad = {**SUBMIT, "priority": "extreme"}
    client = FakeClient(turn(tool_use("submit_triage", bad)), turn(tool_use("submit_triage", SUBMIT, "tu_2")))
    decision, steps = agent(client).decide(CASE, FakeTools())
    assert decision.priority is Priority.URGENT and steps == 2
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"] is True


def test_stopping_without_submitting_is_nudged_once_then_fails():
    ok = FakeClient(turn(text("Done."), stop="end_turn"), turn(tool_use("submit_triage", SUBMIT)))
    assert agent(ok).decide(CASE, FakeTools())[1] == 2
    assert "submit_triage" in ok.requests[1]["messages"][-1]["content"]

    never = FakeClient(turn(text("Done."), stop="end_turn"), turn(text("Still done."), stop="end_turn"))
    with pytest.raises(AgentFailed, match="without submitting"):
        agent(never).decide(CASE, FakeTools())


def test_gives_up_after_max_steps():
    reads = [
        turn(tool_use("read_messages", {"conversation_id": 7, "limit": 5}, f"t{i}")) for i in range(MAX_STEPS)
    ]
    with pytest.raises(AgentFailed, match="steps"):
        agent(FakeClient(*reads)).decide(CASE, FakeTools())


def test_refusal_fails():
    with pytest.raises(AgentFailed, match="declined"):
        agent(FakeClient(turn(stop="refusal"))).decide(CASE, FakeTools())


def test_connection_problem_means_unavailable():
    error = anthropic.APIConnectionError(request=None)  # type: ignore[arg-type]
    with pytest.raises(AgentUnavailable, match="reach"):
        agent(FakeClient(error=error)).decide(CASE, FakeTools())


def test_missing_credentials_means_unavailable_before_any_call():
    client = FakeClient(turn(tool_use("submit_triage", SUBMIT)), api_key=None)
    with pytest.raises(AgentUnavailable, match="ANTHROPIC_API_KEY"):
        agent(client).decide(CASE, FakeTools())
    assert client.requests == []  # checked up front, not by matching the SDK's error text (ARC-12)


def test_case_text_has_no_contact_details_and_says_how_long():
    t = case_text(CASE)
    assert "Conversation id: 7" in t and "3 h 5 min" in t and "Ada Test" in t


def test_parse_decision_rejects_bad_input():
    assert parse_decision(SUBMIT).suggested_reply.startswith("Hi Ada")
    for bad in ([], {**SUBMIT, "category": "spam"}, {**SUBMIT, "suggested_reply": "  "}):
        with pytest.raises(ValueError):
            parse_decision(bad)
