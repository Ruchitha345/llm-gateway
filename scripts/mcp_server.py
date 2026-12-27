"""MCP server (bonus): lets an MCP client such as Claude Desktop call the Tomato gateway as a tool.

Speaks the MCP stdio transport (newline-delimited JSON-RPC 2.0) and needs no extra packages.
Environment:
    TOMATO_URL  gateway base URL, for example http://127.0.0.1:8000
    TOMATO_KEY  a team API key (never commit it)

Tools:
    tomato_chat    send one user message through the gateway and return the reply, provider and cost
    tomato_health  check that the gateway is up
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx

PROTOCOL_VERSION = "2024-11-05"
TOOLS = [
    {
        "name": "tomato_chat",
        "description": (
            "Send one message through the Tomato gateway and return the reply with its provider and cost."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "The user message to send"},
                "model": {"type": "string", "description": "auto (default) or a provider name"},
            },
            "required": ["message"],
        },
    },
    {
        "name": "tomato_health",
        "description": "Check that the Tomato gateway is reachable.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _base() -> str:
    return os.environ.get("TOMATO_URL", "http://127.0.0.1:8000").rstrip("/")


def call_tool(name: str, args: dict[str, Any], client: httpx.Client) -> dict[str, Any]:
    if name == "tomato_health":
        response = client.get(f"{_base()}/health", timeout=5)
        return _text(
            f"gateway status {response.status_code}: {response.text}", error=response.status_code != 200
        )
    if name == "tomato_chat":
        key = os.environ.get("TOMATO_KEY", "")
        if not key:
            return _text("TOMATO_KEY is not set", error=True)
        body = {
            "model": args.get("model") or "auto",
            "messages": [{"role": "user", "content": str(args.get("message", ""))}],
        }
        response = client.post(
            f"{_base()}/v1/chat/completions",
            json=body,
            headers={"authorization": f"Bearer {key}"},
            timeout=60,
        )
        if response.status_code != 200:
            return _text(f"gateway returned {response.status_code}: {response.text[:300]}", error=True)
        data = response.json()
        reply = data["choices"][0]["message"]["content"]
        meta = (
            f"provider={response.headers.get('x-tomato-provider')} "
            f"cost_inr={response.headers.get('x-tomato-cost-inr')} "
            f"cache={response.headers.get('x-tomato-cache')}"
        )
        return _text(f"{reply}\n\n[{meta}]")
    return _text(f"unknown tool {name}", error=True)


def _text(message: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": error}


def handle(message: dict[str, Any], client: httpx.Client) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:  # notifications (for example notifications/initialized) get no reply
        return None
    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "tomato-gateway", "version": "1.0.0"},
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") or {}
        try:
            result = call_tool(params.get("name", ""), params.get("arguments") or {}, client)
        except httpx.HTTPError as exc:
            result = _text(f"gateway unreachable: {type(exc).__name__}", error=True)
    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"no method {method}"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> None:
    with httpx.Client() as client:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                reply: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }
            else:
                reply = handle(message, client)
            if reply is not None:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
