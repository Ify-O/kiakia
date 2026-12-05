"""Contract tests for the triage endpoints (ADR 0011), with the offline demo agent."""

import json

import pytest
from openapi_core.testing import MockRequest, MockResponse

from tests.contract.test_api_contract import CONTRACT, SERVER, call, names

pytestmark = pytest.mark.integration


def post_triage(client, cid):
    path = f"/v1/conversations/{cid}/triage"
    response = client.post(path)
    content_type = response.headers.get("content-type", "").split(";")[0]
    CONTRACT.validate_response(
        MockRequest(SERVER, "post", path),
        MockResponse(
            response.content,
            status_code=response.status_code,
            headers=dict(response.headers),
            content_type=content_type,
        ),
    )
    return response


def conversation_id(client, name):
    data = call(client, "/v1/conversations").json()["data"]
    return next(c["id"] for c in data if c["contact"]["displayName"] == name)


def test_triage_then_read_it_back(client, sender):
    ada = conversation_id(client, "Ada Test")
    assert call(client, f"/v1/conversations/{ada}/triage").status_code == 404  # not yet

    r = post_triage(client, ada)
    assert r.status_code == 200
    body = r.json()
    assert body["priority"] == "normal" and body["category"] == "enquiry"  # "how much is the blue bag?"
    assert body["upToDate"] is True and body["agent"] == "rules"
    assert sender.sent == []  # a suggestion is never sent

    again = call(client, f"/v1/conversations/{ada}/triage")
    assert again.json() == body
    listed = call(client, "/v1/conversations", {"status": "waiting"}).json()["data"]
    assert next(c for c in listed if c["id"] == ada)["priority"] == "normal"


def test_sort_by_priority(client):
    ada, chidi = conversation_id(client, "Ada Test"), conversation_id(client, "Chidi")
    post_triage(client, ada)  # normal
    post_triage(client, chidi)  # voice note only: low
    r = call(client, "/v1/conversations", {"sort": "priority", "limit": 2})
    assert names(r) == ["Ada Test", "Chidi"]
    nxt = call(client, "/v1/conversations", {"sort": "priority", "cursor": r.json()["page"]["nextCursor"]})
    assert names(nxt) == ["100% Real_Deal"]  # not triaged yet: last


def test_answered_conversation_cannot_be_triaged(client):
    r = post_triage(client, conversation_id(client, "Bayo"))
    assert r.status_code == 409
    assert json.loads(r.content)["type"].endswith("not-waiting")


def test_unknown_conversation(client):
    assert post_triage(client, 999999).status_code == 404


def test_proposal_is_shown_then_cleared_by_the_owners_reply(client, sender, test_db_settings):
    """ADR 0013 / SEC-1: an assistant's proposal waits for the owner; sending any reply clears it."""
    from kiakia.adapters.postgres.repository import PostgresStore, connect
    from kiakia.application.proposals import ProposeReply
    from tests.conftest import TEST_DB
    from tests.contract.test_api_contract import post

    ada = conversation_id(client, "Ada Test")
    assert call(client, f"/v1/conversations/{ada}/proposal").status_code == 404
    s = test_db_settings
    with connect(s.db_host, s.db_port, s.db_user, s.db_password.get_secret_value(), TEST_DB) as conn:
        store = PostgresStore(conn)
        ProposeReply(store, store).run(ada, "Yes! Pay into 0123456789 to reserve it.")
    shown = call(client, f"/v1/conversations/{ada}/proposal")
    assert shown.status_code == 200 and shown.json()["source"] == "mcp"
    assert "asks for a payment" in shown.json()["warnings"]
    assert sender.sent == []

    gap = post(client, f"/v1/conversations/{ada}/replies", {"text": "It's [price]."}, key="gap-" + "1" * 12)
    assert gap.status_code == 422 and "[price]" in gap.json()["errors"][0]["message"]
    assert post(client, f"/v1/conversations/{ada}/replies", {"text": "Yes, it's 15,000."}).status_code == 201
    assert call(client, f"/v1/conversations/{ada}/proposal").status_code == 404


def test_discard_proposal(client, test_db_settings):
    from kiakia.adapters.postgres.repository import PostgresStore, connect
    from kiakia.application.proposals import ProposeReply
    from tests.conftest import TEST_DB

    ada = conversation_id(client, "Ada Test")
    s = test_db_settings
    with connect(s.db_host, s.db_port, s.db_user, s.db_password.get_secret_value(), TEST_DB) as conn:
        store = PostgresStore(conn)
        ProposeReply(store, store).run(ada, "Hello")
    assert client.delete(f"/v1/conversations/{ada}/proposal").status_code == 204
    assert client.delete(f"/v1/conversations/{ada}/proposal").status_code == 404
