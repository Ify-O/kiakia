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
