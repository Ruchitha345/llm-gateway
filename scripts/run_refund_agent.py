"""Run the reference refund agent against a gateway, using a team key.

    TOMATO_API_KEY=tk_... python scripts/run_refund_agent.py https://gateway.example.com

Each scenario gets its own session id. Look the ids up in the admin console (Traces) to see every LLM
call the agent made, all of them routed through the gateway.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # make `app` importable from a checkout

from app.agent import RefundAgent  # noqa: E402

SCENARIOS = (
    ("ORD-201", "Please refund ORD-201, the mug arrived cracked."),
    ("ORD-202", "I want a refund for ORD-202, the item was damaged."),
    ("ORD-203", "Refund ORD-203 please."),
)


async def main(base_url: str, api_key: str) -> None:
    for order_id, message in SCENARIOS:
        session_id = f"demo-{order_id.lower()}-{uuid.uuid4().hex[:8]}"
        agent = RefundAgent(base_url=base_url, api_key=api_key)
        try:
            answer = await agent.resolve(message, session_id=session_id)
        finally:
            await agent.aclose()
        print(f"{order_id}  session={session_id}")
        print(f"  refunds:     {list(agent.state.refunds.values())}")
        print(f"  escalations: {agent.state.escalations}")
        print(f"  answer:      {answer}")


if __name__ == "__main__":
    key = os.environ.get("TOMATO_API_KEY")
    if not key or len(sys.argv) != 2:
        sys.exit("usage: TOMATO_API_KEY=tk_... python scripts/run_refund_agent.py <base_url>")
    asyncio.run(main(sys.argv[1].rstrip("/"), key))
