"""RuleBasedTriageAgent: the free, offline triage agent (docs/adr/0011).

Used when there is no Anthropic key (and always in demo mode and tests): no cost, and nothing
leaves the laptop. It uses the same read-only tools as the Claude agent and returns the same kind
of decision, so the API and UI behave the same. It only looks for words and quantities, so it is
much less clever than Claude: replies are short templates with [gaps] for the owner to fill.

The rules are tuned for a wholesale seller (bulk orders from retailers), but work for any shop.
"""

import re

from kiakia.domain.models import Category, Priority, TriageCase, TriageDecision
from kiakia.domain.ports import TriageTools

# A bulk quantity, e.g. "50 pairs", "3 dozen", "200pcs", "2 cartons".
_BULK_QUANTITY = re.compile(
    r"\b\d+\s*(pcs|pieces|pairs|units|dozens?|cartons?|packs?|boxes|sets|bundles|gross)\b"
)

# (priority, category, words, reason, reply). The first rule that matches wins.
_RULES: list[tuple[Priority, Category, tuple[str, ...], str, str]] = [
    (
        Priority.URGENT,
        Category.COMPLAINT,
        (
            "refund",
            "not arrived",
            "hasn't arrived",
            "never arrived",
            "not delivered",
            "missing",
            "incomplete",
            "damaged",
            "broken",
            "wrong item",
            "wrong colour",
            "wrong color",
            "tarnish",
            "fading",
            "faded",
            "peeling",
            "fake",
            "scam",
            "angry",
            "disappointed",
            "report you",
            "still waiting",
            "where is my",
        ),
        "A problem with an order, and the customer is unhappy.",
        "Hi {name}, I'm really sorry about this. Please send me your order number and a photo of the "
        "items, and I'll check what happened right away.",
    ),
    (
        Priority.HIGH,
        Category.ORDER,
        (
            "quote",
            "quotation",
            "invoice",
            "price list",
            "pricelist",
            "catalogue",
            "catalog",
            "wholesale",
            "bulk",
            "restock",
            "minimum order",
            "moq",
            "pay",
            "account number",
            "transfer",
            "i want to buy",
            "i'll take",
            "order",
            "reserve",
            "deliver today",
            "send it",
            "how do i get",
        ),
        "A retailer is ready to buy, wants a quote, or has an order in progress.",
        "Hi {name}, thank you for your request! For that quantity the price is [price] per piece, and "
        "delivery takes [delivery date]. Shall I prepare your invoice?",
    ),
    (
        Priority.NORMAL,
        Category.ENQUIRY,
        (
            "how much",
            "price",
            "available",
            "in stock",
            "size",
            "colour",
            "color",
            "do you have",
            "deliver",
            "open",
            "?",
        ),
        "A question about products, prices or delivery.",
        "Hi {name}, thanks for asking! [answer]. How many pieces would you like? I'll send you a quote.",
    ),
]
_LOW = (
    Priority.LOW,
    Category.OTHER,
    "Nothing needs an answer soon (a thank-you, greeting or emoji).",
    "You're welcome, {name}! 😊",
)


class RuleBasedTriageAgent:
    paid = False  # free and offline: no budget needed

    def __init__(self, name: str = "rules"):
        self.name = name  # shown in the app as "by rules" (or "demo")

    def decide(self, case: TriageCase, tools: TriageTools) -> tuple[TriageDecision, int]:
        history = tools.read_messages(case.conversation_id, 20)
        # Only what the customer wrote since our last reply counts.
        unanswered = history.rsplit("Business:", 1)[-1]
        customer_text = " ".join(
            line.split("Customer:", 1)[1] for line in unanswered.splitlines() if "Customer:" in line
        ).lower()
        first_name = re.split(r"[\s@]+", case.customer_name.strip().lstrip("@"))[0] or "there"
        for priority, category, words, reason, reply in _RULES:
            bulk = priority is Priority.HIGH and _BULK_QUANTITY.search(customer_text)
            if bulk or any(w in customer_text for w in words):
                return TriageDecision(priority, reason, category, reply.format(name=first_name)), 1
        priority, category, reason, reply = _LOW
        return TriageDecision(priority, reason, category, reply.format(name=first_name)), 1
