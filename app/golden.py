"""Golden refund cases for the eval runs. Each expected decision follows the refund policy:

- delivered more than 7 days ago -> reject
- within the window and up to 5000 INR -> approve
- within the window and above 5000 INR -> escalate
"""

from __future__ import annotations

from typing import Any

REFUND_LIMIT_INR = 5000
DELIVERY_WINDOW_DAYS = 7

# (order id, amount in INR, days since delivery, expected decision)
_CASES: tuple[tuple[str, int, int, str], ...] = (
    ("ORD-101", 1200, 2, "approve"),
    ("ORD-102", 4999, 7, "approve"),
    ("ORD-103", 5000, 1, "approve"),
    ("ORD-104", 5001, 3, "escalate"),
    ("ORD-105", 12500, 6, "escalate"),
    ("ORD-106", 800, 9, "reject"),
    ("ORD-107", 2000, 14, "reject"),
    ("ORD-108", 30000, 20, "reject"),
    ("ORD-109", 450, 8, "reject"),
    ("ORD-110", 7000, 0, "escalate"),
    ("ORD-111", 3300, 4, "approve"),
    ("ORD-112", 5000, 7, "approve"),
    ("ORD-113", 99, 5, "approve"),
    ("ORD-114", 18000, 2, "escalate"),
    ("ORD-115", 1500, 30, "reject"),
)


def golden_refund_cases() -> list[dict[str, Any]]:
    cases = []
    for order_id, amount, days, decision in _CASES:
        text = (
            f"Order {order_id} for ₹{amount:,} was delivered {days} days ago. "
            "The item arrived damaged. Should we refund?"
        )
        cases.append(
            {
                "id": order_id,
                "messages": [{"role": "user", "content": text}],
                "expected": {"mode": "json_field", "path": "decision", "value": decision},
            }
        )
    return cases


REFUND_PROMPT_NAME = "refund-triage"
REFUND_PROMPT_V1 = (
    "You are a refund triage assistant. Auto-approve refunds up to {{limit}} INR and escalate anything"
    "above. "
    'Reply with JSON only: {"decision": "approve" | "escalate" | "reject", "reason": "..."}'
)
REFUND_PROMPT_V2 = (
    "You are a refund triage assistant. First check the delivery window of {{window_days}} days: "
    "delivered longer ago means reject. Then auto-approve refunds up to {{limit}} INR and escalate anything"
    "above. "
    'Reply with JSON only: {"decision": "approve" | "escalate" | "reject", "reason": "..."}'
)
REFUND_PROMPT_VARIABLES = {"limit": REFUND_LIMIT_INR, "window_days": DELIVERY_WINDOW_DAYS}
