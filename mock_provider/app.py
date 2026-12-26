"""Deterministic OpenAI-compatible mock provider, used by tests, the load test and the local demo.

This is NOT a language model. It applies the refund rules the tests check, so results are reproducible.
Control endpoint POST /control makes the next N calls fail (429, 500, timeout, a 200 with an error body,
or a stream cut after the first chunk), which is how the chaos and fallback tests run.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Tomato mock provider")

_control: dict[str, Any] = {
    "mode": None,
    "remaining": 0,
    "latency_ms": int(os.environ.get("MOCK_LATENCY_MS", "0")),
    "retry_after": 1,
}

_ORDER_RE = re.compile(r"ORD-\d+")
_AMOUNT_RE = re.compile(r"₹\s?([\d,]+)")
_DAYS_RE = re.compile(r"delivered (\d+) days? ago")
_LIMIT_RE = re.compile(r"up to (\d+) INR")


@app.post("/control")
async def control(body: dict[str, Any]) -> dict[str, bool]:
    _control.update(
        mode=body.get("mode"),
        remaining=int(body.get("count", 1)),
        latency_ms=int(body.get("latency_ms", _control["latency_ms"])),
        retry_after=int(body.get("retry_after", 1)),
    )
    return {"ok": True}


def _take_failure() -> str | None:
    if _control["mode"] and _control["remaining"] > 0:
        _control["remaining"] -= 1
        return _control["mode"]
    return None


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    mode = _take_failure()
    if mode == "429":
        return JSONResponse(
            {"error": {"message": "rate limited"}},
            status_code=429,
            headers={"retry-after": str(_control["retry_after"])},
        )
    if mode == "500":
        return JSONResponse({"error": {"message": "internal failure"}}, status_code=500)
    if mode == "timeout":
        await asyncio.sleep(60)
    if mode == "error200":
        return JSONResponse({"error": {"message": "upstream overloaded", "type": "server_error"}})
    if _control["latency_ms"]:
        await asyncio.sleep(_control["latency_ms"] / 1000)
    reply = answer(body)
    if mode == "bad_content":  # a 200 whose text is not the JSON the schema asked for
        reply["choices"][0]["message"]["content"] = "Sure! Here is my answer, in prose."
    if body.get("stream"):
        return StreamingResponse(
            _sse(reply, body, cut=(mode == "stream_cut")), media_type="text/event-stream"
        )
    return JSONResponse(reply)


def answer(body: dict[str, Any]) -> dict[str, Any]:
    messages = body.get("messages", [])
    tools = body.get("tools") or []
    if tools:
        message = _agent_step(messages, {t["function"]["name"] for t in tools})
    else:
        message = {"role": "assistant", "content": _decision(messages)}
    return _completion(body, messages, message)


def _completion(
    body: dict[str, Any], messages: list[dict[str, Any]], message: dict[str, Any]
) -> dict[str, Any]:
    prompt_tokens = sum(len(str(m.get("content") or "").split()) for m in messages)
    completion_tokens = len(str(message.get("content") or "").split()) + 4 * len(
        message.get("tool_calls") or []
    )
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "model": body.get("model", "mock"),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _decision(messages: list[dict[str, Any]]) -> str:
    """Refund rules: outside the delivery window is rejected, under the limit is approved, above it escalated.

    The v1 prompt has no window rule, so it approves late refunds. That is deliberate, so the eval
    comparison has a real difference to find. The mock's numbers are synthetic and say nothing about real
    models.
    """
    system = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
    user = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
    amount_match = _AMOUNT_RE.search(user)
    days_match = _DAYS_RE.search(user)
    amount = int(amount_match.group(1).replace(",", "")) if amount_match else 0
    days = int(days_match.group(1)) if days_match else 0
    limit_match = _LIMIT_RE.search(system)
    limit = int(limit_match.group(1)) if limit_match else 5000
    checks_window = "window" in system.lower()
    if checks_window and days > 7:
        decision, reason = "reject", "outside the 7-day delivery window"
    elif amount <= limit:
        decision, reason = "approve", f"within the {limit} INR auto-approve limit"
    else:
        decision, reason = "escalate", f"above the {limit} INR auto-approve limit"
    return json.dumps({"decision": decision, "reason": reason})


def _agent_step(messages: list[dict[str, Any]], tool_names: set[str]) -> dict[str, Any]:
    """Scripted tool use for the refund agent: get_order -> check_eligibility -> issue_refund or escalate."""
    user = next((str(m.get("content")) for m in messages if m.get("role") == "user"), "")
    order_id = (_ORDER_RE.search(user) or [None])[0] or "ORD-UNKNOWN"
    last = messages[-1]
    if last.get("role") == "tool":
        result = json.loads(last.get("content") or "{}")
        if "days_since_delivery" in result:  # an order record: next, check its eligibility
            return _call("check_eligibility", {"order_id": order_id}, tool_names)
        if result.get("eligible") and result.get("auto_approve") and "issue_refund" in tool_names:
            return _call(
                "issue_refund",
                {
                    "order_id": order_id,
                    "amount_inr": result["amount_inr"],
                    "idempotency_key": f"refund-{order_id}",
                },
                tool_names,
            )
        if result.get("eligible") and not result.get("auto_approve") and "escalate_to_human" in tool_names:
            return _call(
                "escalate_to_human",
                {"order_id": order_id, "reason": "above auto-approve limit"},
                tool_names,
            )
        return {"role": "assistant", "content": f"Done: {json.dumps(result)[:200]}"}
    return _call("get_order", {"order_id": order_id}, tool_names)


def _call(name: str, arguments: dict[str, Any], tool_names: set[str]) -> dict[str, Any]:
    if name not in tool_names:
        return {"role": "assistant", "content": "I cannot use that tool here."}
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{uuid.uuid4().hex[:10]}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


async def _sse(reply: dict[str, Any], body: dict[str, Any], *, cut: bool) -> AsyncIterator[bytes]:
    model = reply["model"]
    cid = reply["id"]
    message = reply["choices"][0]["message"]
    chunks = [{"role": "assistant"}]
    if message.get("tool_calls"):
        chunks.append({"tool_calls": message["tool_calls"]})
    else:
        words = (message.get("content") or "").split(" ")
        chunks.extend({"content": (w if i == 0 else " " + w)} for i, w in enumerate(words))
    for index, delta in enumerate(chunks):
        event = {
            "id": cid,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        yield f"data: {json.dumps(event)}\n\n".encode()
        if cut and index == 0:
            raise ConnectionResetError("mock stream cut after first chunk")
        await asyncio.sleep(0)
    if body.get("stream_options", {}).get("include_usage"):
        usage_event = {
            "id": cid,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [],
            "usage": reply["usage"],
        }
        yield f"data: {json.dumps(usage_event)}\n\n".encode()
    yield b"data: [DONE]\n\n"
