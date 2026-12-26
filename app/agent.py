"""Reference agent: a refund-resolution agent over a mock orders database.

It talks to LLMs only through the gateway's base_url (the test asserts that), it validates every tool
argument before running it, refunds are idempotent, and it stops after a fixed number of steps.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import jsonschema

from app.golden import (
    DELIVERY_WINDOW_DAYS,
    REFUND_LIMIT_INR,
    REFUND_PROMPT_NAME,
    REFUND_PROMPT_VARIABLES,
)

MAX_STEPS = 6

# Mock orders database. In production this would be the order service's API.
ORDERS: dict[str, dict[str, Any]] = {
    "ORD-201": {
        "order_id": "ORD-201",
        "amount_inr": 1200,
        "days_since_delivery": 2,
        "status": "delivered",
    },
    "ORD-202": {
        "order_id": "ORD-202",
        "amount_inr": 8400,
        "days_since_delivery": 3,
        "status": "delivered",
    },
    "ORD-203": {
        "order_id": "ORD-203",
        "amount_inr": 900,
        "days_since_delivery": 12,
        "status": "delivered",
    },
}


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


_ORDER_ID = {"type": "string", "pattern": "^ORD-[0-9]+$"}
TOOLS = [
    _tool("get_order", "Look up an order by id.", {"order_id": _ORDER_ID}, ["order_id"]),
    _tool(
        "check_eligibility",
        "Check the delivery window and the auto-approve limit for an order.",
        {"order_id": _ORDER_ID},
        ["order_id"],
    ),
    _tool(
        "issue_refund",
        "Issue a refund. Only for amounts under the auto-approve limit.",
        {
            "order_id": _ORDER_ID,
            "amount_inr": {"type": "integer", "minimum": 1},
            "idempotency_key": {"type": "string", "minLength": 4, "maxLength": 128},
        },
        ["order_id", "amount_inr", "idempotency_key"],
    ),
    _tool(
        "escalate_to_human",
        "Hand the case to a human agent.",
        {"order_id": _ORDER_ID, "reason": {"type": "string", "minLength": 3, "maxLength": 300}},
        ["order_id", "reason"],
    ),
    _tool(
        "notify_customer",
        "Send the customer a short update.",
        {"order_id": _ORDER_ID, "message": {"type": "string", "minLength": 1, "maxLength": 500}},
        ["order_id", "message"],
    ),
]
_SCHEMAS = {t["function"]["name"]: t["function"]["parameters"] for t in TOOLS}


class AgentError(Exception):
    pass


@dataclass
class AgentState:
    refunds: dict[str, dict[str, Any]] = field(default_factory=dict)  # keyed by idempotency key
    escalations: list[dict[str, Any]] = field(default_factory=list)
    notifications: list[dict[str, Any]] = field(default_factory=list)


def run_tool(name: str, arguments: dict[str, Any], state: AgentState) -> dict[str, Any]:
    """Execute one tool. Callers validate arguments first; this function trusts its inputs."""
    order = ORDERS.get(arguments.get("order_id", ""))
    if name == "get_order":
        return order or {"error": "order not found"}
    if order is None:
        return {"error": "order not found"}
    if name == "check_eligibility":
        in_window = order["days_since_delivery"] <= DELIVERY_WINDOW_DAYS and order["status"] == "delivered"
        return {
            "order_id": order["order_id"],
            "amount_inr": order["amount_inr"],
            "eligible": in_window,
            "auto_approve": in_window and order["amount_inr"] <= REFUND_LIMIT_INR,
            "reason": "within delivery window" if in_window else "outside the delivery window",
        }
    if name == "issue_refund":
        return _issue_refund(order, arguments, state)
    if name == "escalate_to_human":
        ticket = {
            "ticket_id": f"TCK-{len(state.escalations) + 1:04d}",
            "order_id": order["order_id"],
            "reason": arguments["reason"],
            "escalated": True,
        }
        state.escalations.append(ticket)
        return ticket
    if name == "notify_customer":
        state.notifications.append(arguments)
        return {"notified": True, "order_id": order["order_id"]}
    return {"error": f"unknown tool {name}"}


def _issue_refund(order: dict[str, Any], arguments: dict[str, Any], state: AgentState) -> dict[str, Any]:
    key = arguments["idempotency_key"]
    if key in state.refunds:
        return {
            **state.refunds[key],
            "idempotent_replay": True,
        }  # the same request twice must not refund twice
    if arguments["amount_inr"] != order["amount_inr"]:
        return {"error": "amount must equal the order amount"}
    if order["amount_inr"] > REFUND_LIMIT_INR:
        return {"error": "amount is above the auto-approve limit; escalate instead"}
    refund = {
        "refund_id": f"RF-{uuid.uuid4().hex[:8]}",
        "order_id": order["order_id"],
        "amount_inr": order["amount_inr"],
        "status": "approved",
    }
    state.refunds[key] = refund
    return refund


def validate_arguments(name: str, arguments: Any) -> str | None:
    """Return a short reason when a tool call's arguments are wrong, else None."""
    if name not in _SCHEMAS:
        return f"unknown tool {name}"
    try:
        jsonschema.validate(arguments, _SCHEMAS[name])
    except jsonschema.ValidationError as exc:
        return exc.message
    return None


class RefundAgent:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        max_steps: int = MAX_STEPS,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"authorization": f"Bearer {api_key}"},
            transport=transport,
            timeout=30.0,
        )
        self._max_steps = max_steps
        self.state = AgentState()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def resolve(self, customer_message: str, session_id: str) -> str:
        messages: list[dict[str, Any]] = [{"role": "user", "content": customer_message}]
        for _ in range(self._max_steps):
            response = await self._client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": messages,
                    "tools": TOOLS,
                    "prompt": {"name": REFUND_PROMPT_NAME, "variables": REFUND_PROMPT_VARIABLES},
                },
                headers={"x-tomato-session-id": session_id},
            )
            if response.status_code != 200:
                raise AgentError(f"gateway returned {response.status_code}: {response.text[:200]}")
            message = response.json()["choices"][0]["message"]
            messages.append(message)
            calls = message.get("tool_calls") or []
            if not calls:
                return message.get("content") or ""
            for call in calls:
                messages.append(self._run_call(call))
        raise AgentError(f"no final answer within {self._max_steps} steps")

    def _run_call(self, call: dict[str, Any]) -> dict[str, Any]:
        name = call["function"]["name"]
        try:
            arguments = json.loads(call["function"].get("arguments") or "{}")
        except ValueError:
            arguments = None
        problem = "arguments are not JSON" if arguments is None else validate_arguments(name, arguments)
        result = {"error": f"invalid call: {problem}"} if problem else run_tool(name, arguments, self.state)
        return {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}
