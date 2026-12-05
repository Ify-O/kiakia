"""Use case: reply to a customer from Kiakia, safely (idempotent, docs/adr/0004).

    1. validate the text, find the conversation          (422 / 404)
    2. claim the Idempotency-Key                          (replay / 409)
    3. send through the conversation's channel            (502 / 503)
    4. store the reply AND complete the key, in one transaction

Failures:
- Definitely NOT sent (channel refused, rate limit, couldn't connect, unsupported channel):
  the key is released, so retrying with the same key is safe.
- MAYBE sent (DeliveryUnknown, e.g. a timeout after the request left): the key stays
  "in progress", so a retry gets 409 instead of a possible duplicate. The owner checks the chat.
- SENT but not stored (step 4 failed after delivery): SentNotRecorded (502 sent-not-recorded).
  The key stays "in progress" too, and the error says plainly that the customer has it.
In-progress keys never expire by themselves (review ERR-5): only the owner, by choosing to send
as new, can make another attempt (a new key).
"""

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass

from kiakia.domain.errors import (
    ChannelNotSupported,
    DeliveryUnknown,
    IdempotencyConflict,
    InvalidInput,
    NotFound,
    SentNotRecorded,
    StorageUnavailable,
)
from kiakia.domain.models import Channel, ClaimOutcome, StoredMessage
from kiakia.domain.ports import ConversationQuery, IdempotencyStore, MessageSender, ReplyStore

log = logging.getLogger(__name__)

SCOPE = "replies"
MAX_LENGTH = 4096  # Telegram's limit, also in openapi.yaml


@dataclass(frozen=True)
class ReplyResult:
    message: StoredMessage
    replayed: bool  # True = an identical earlier request; nothing was sent this time


def request_fingerprint(conversation_id: int, text: str) -> str:
    """Same conversation + same text = same request (used to detect key reuse)."""
    raw = json.dumps({"conversation": conversation_id, "text": text}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def content_key(conversation_id: int, text: str) -> str:
    """An Idempotency-Key derived from WHAT is sent, for callers that can't keep a key between
    retries (an AI assistant calling the MCP tool again, ADR 0013).

    Only the conversation and the text: nothing that changes while a retry is in flight (review
    ERR-4: including the customer's newest message made a retry after "hello??" a new send).
    So the same text to the same customer is sent once; repeating it within 24 h replays the
    first send, and after a maybe-delivered failure it stays blocked until the owner checks."""
    raw = f"{conversation_id}:{text.replace(chr(0), '').strip()}"
    return "content-" + hashlib.sha256(raw.encode()).hexdigest()[:48]


class SendReply:
    def __init__(
        self,
        conversations: ConversationQuery,
        replies: ReplyStore,
        keys: IdempotencyStore,
        senders: Mapping[Channel, MessageSender],
    ):
        self.conversations = conversations
        self.replies = replies
        self.keys = keys
        self.senders = senders

    def run(self, conversation_id: int, text: str, idempotency_key: str) -> ReplyResult:
        text = text.replace("\x00", "").strip()  # NUL can't be stored or sent meaningfully
        if not text:
            raise InvalidInput("text", "must not be empty")
        if len(text) > MAX_LENGTH:
            raise InvalidInput("text", f"must be at most {MAX_LENGTH} characters")

        detail = self.conversations.get_conversation(conversation_id)
        if detail is None:
            raise NotFound(f"Conversation {conversation_id} does not exist.")
        conversation = detail.summary

        claim = self.keys.claim(SCOPE, idempotency_key, request_fingerprint(conversation_id, text))
        if claim.outcome is ClaimOutcome.MISMATCH:
            raise IdempotencyConflict("This Idempotency-Key was already used for a different reply.")
        if claim.outcome is ClaimOutcome.IN_PROGRESS:
            raise IdempotencyConflict("A reply with this Idempotency-Key is still being processed.")
        if claim.outcome is ClaimOutcome.REPLAY:
            stored = self.replies.get_message(claim.message_id) if claim.message_id else None
            if stored is None:
                raise IdempotencyConflict(
                    "The original reply for this Idempotency-Key is no longer available."
                )
            return ReplyResult(message=stored, replayed=True)

        try:
            sender = self.senders.get(conversation.channel)
            if sender is None:
                raise ChannelNotSupported(f"Replying on {conversation.channel.value} is not supported yet.")
            sent = sender.send_text(conversation.external_chat_id, text)
        except DeliveryUnknown:
            raise  # maybe delivered: keep the key locked, so a retry can't send a duplicate
        except Exception:
            # Definitely not delivered: free the key so a retry is safe. If that fails too, keep the
            # ORIGINAL error (the key then stays locked, which is safe, just stricter).
            try:
                self.keys.release(SCOPE, idempotency_key)
            except StorageUnavailable:
                log.warning("Couldn't release Idempotency-Key after a failed send; it stays locked.")
            raise

        try:
            stored = self.replies.record_reply(
                conversation_id,
                sent.external_message_id,
                text,
                sent.sent_at,
                completes=(SCOPE, idempotency_key),
            )
        except Exception as exc:
            # The customer HAS the reply. Never let this look like "not sent" (review ERR-1).
            raise SentNotRecorded(
                "The reply reached the customer, but Kiakia couldn't save it. Don't send it again; "
                "it will show as unanswered until the customer writes."
            ) from exc
        return ReplyResult(message=stored, replayed=False)
