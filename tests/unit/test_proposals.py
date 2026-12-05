"""Replies proposed by AI assistants (application/proposals.py, review SEC-1)."""

from datetime import UTC, datetime

import pytest

from kiakia.application.proposals import DiscardProposal, GetProposal, ProposeReply
from kiakia.domain.errors import InvalidInput, NotFound

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


class Store:
    def __init__(self, known=(1,)):
        self.known, self.saved = set(known), {}

    def get_conversation(self, conversation_id):
        return object() if conversation_id in self.known else None

    def save_proposal(self, p):
        self.saved[p.conversation_id] = p

    def get_proposal(self, conversation_id):
        return self.saved.get(conversation_id)

    def discard_proposal(self, conversation_id):
        return self.saved.pop(conversation_id, None) is not None


def test_propose_saves_with_warnings_and_replaces_the_older_one():
    store = Store()
    propose = ProposeReply(store, store, clock=lambda: NOW)
    first = propose.run(1, " Pay into 0123456789 ")
    assert first.proposal.text == "Pay into 0123456789" and first.proposal.created_at == NOW
    assert "asks for a payment" in first.warnings
    propose.run(1, "Thanks, Ada!")
    view = GetProposal(store).run(1)
    assert view.proposal.text == "Thanks, Ada!" and view.warnings == []


def test_propose_refuses_gaps_and_unknown_conversations():
    store = Store()
    propose = ProposeReply(store, store)
    with pytest.raises(InvalidInput, match=r"\[date\]"):
        propose.run(1, "Arrives on [date]")
    with pytest.raises(NotFound):
        propose.run(2, "Hello")
    assert store.saved == {}


def test_get_and_discard():
    store = Store()
    with pytest.raises(NotFound):
        GetProposal(store).run(1)
    ProposeReply(store, store).run(1, "Hello")
    DiscardProposal(store).run(1)
    with pytest.raises(NotFound):
        DiscardProposal(store).run(1)
