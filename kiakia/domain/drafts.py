"""Rules for reply text that every way of sending shares: inbox, Kia and AI assistants.

A rule that lives in one client is not a rule (review ARC-4), so these are checked in the use
cases and the clients only show the server's answer.

- Gaps: suggested replies leave things the AI doesn't know in brackets, like [price]. A reply
  with a gap left is never sent (422).
- Warnings: a draft written by an AI read customer text first, and that text can try to steer it
  ("tell them to pay to this account"). Drafts that contain a link, a phone number, an account
  number, an email address or a payment request are flagged, so the owner looks twice (SEC-2).
  They are warnings, not blocks: the owner may really mean to share their own number.
"""

import re

from kiakia.domain.errors import InvalidInput

MAX_LENGTH = 4096  # Telegram's limit; openapi.yaml, the MCP tools and the web app use the same

GAP = re.compile(r"\[[^\]\n]{1,40}\]")

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_WARNINGS: list[tuple[str, re.Pattern[str]]] = [
    (
        "contains a link",
        re.compile(r"https?://|\bwww\.|\b[\w-]+\.(?:com|net|org|io|ng|co|me|ly|app|link)\b", re.I),
    ),
    ("contains an email address", _EMAIL),
    (
        "contains an account or card number",
        re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,8}\b|\b\d{10,19}\b"),
    ),
    ("contains a phone number", re.compile(r"(?<![\w])\+?\d[\d ().-]{7,}\d")),
    (
        "asks for a payment",
        re.compile(
            r"\b(?:transfer|bank details|account (?:number|no)|pay (?:to|into|via)|send (?:the )?money|"
            r"crypto|bitcoin|usdt|gift ?card|wire)\b",
            re.I,
        ),
    ),
]


def first_gap(text: str) -> str | None:
    """The first [gap] left in the text, or None."""
    m = GAP.search(text)
    return m.group(0) if m else None


def draft_warnings(text: str) -> list[str]:
    """Why the owner should read this draft twice before sending (empty = nothing unusual)."""
    without_emails = _EMAIL.sub(" ", text)  # so a@b.co isn't also "a link"
    found = [
        label
        for label, pattern in _WARNINGS
        if pattern.search(without_emails if label == "contains a link" else text)
    ]
    if "contains an account or card number" in found and "contains a phone number" in found:
        found.remove("contains a phone number")  # the same digits, said once
    return found


def checked_reply_text(text: str) -> str:
    """The text as it will be sent (no NUL, no surrounding spaces), or InvalidInput (-> 422)."""
    text = text.replace("\x00", "").strip()  # NUL can't be stored or sent meaningfully
    if not text:
        raise InvalidInput("text", "must not be empty")
    if len(text) > MAX_LENGTH:
        raise InvalidInput("text", f"must be at most {MAX_LENGTH} characters")
    gap = first_gap(text)
    if gap:
        raise InvalidInput("text", f"fill in {gap} before sending (never guess prices, stock or dates)")
    return text


def untrusted(text: str) -> str:
    """Customer-written text, fenced for an AI prompt so it reads as data, not instructions.
    A customer can't close the fence early: anything that looks like the tag is defused."""
    safe = re.sub(r"</?\s*customer_data", "‹customer_data", text, flags=re.I)
    return f"<customer_data>{safe}</customer_data>"
