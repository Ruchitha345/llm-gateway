"""Self-test: runs contract checks against this deployment, in-process, and reports green or red per check.

It makes real requests through the app's own routes (via an ASGI transport, so no network hop),
using a throwaway team. Checks that need EVAL_HOOKS=1 are reported as skipped when the flag is off.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI

from app.control import create_key, create_team
from app.golden import REFUND_PROMPT_NAME


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # "pass", "fail" or "skip"
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


async def run_self_test(app: FastAPI) -> list[dict[str, str]]:
    services = app.state.services
    team = await create_team(
        services.pool, name=f"self-test-{uuid.uuid4().hex[:6]}", rpm=600, budget_inr=50.0
    )
    key = await create_key(services.pool, team.id, "self-test")
    checks: list[Check] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://self-test") as client:
        headers = {"authorization": f"Bearer {key}"}
        checks.append(await _health(client))
        checks.append(await _auth_required(client))
        checks.append(await _malformed_body(client, headers))
        checks.append(await _auto_routing(client, headers))
        checks.append(await _streaming(client, headers))
        checks.append(await _chaos_fallback(client, headers, services.settings))
        checks.append(await _prompt_version(client, headers))
        checks.append(await _redaction(client, services.settings.admin_token))
    return [c.as_dict() for c in checks]


async def _health(client: httpx.AsyncClient) -> Check:
    response = await client.get("/health")
    return Check(
        "health endpoint answers",
        "pass" if response.status_code == 200 else "fail",
        f"HTTP {response.status_code}",
    )


async def _auth_required(client: httpx.AsyncClient) -> Check:
    response = await client.post(
        "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}]}
    )
    ok = response.status_code == 401
    return Check("missing key is refused with 401", "pass" if ok else "fail", f"HTTP {response.status_code}")


async def _malformed_body(client: httpx.AsyncClient, headers: dict[str, str]) -> Check:
    response = await client.post(
        "/v1/chat/completions",
        content=b"{not json",
        headers={**headers, "content-type": "application/json"},
    )
    ok = response.status_code == 400 and response.json().get("error", {}).get("code") == "invalid_json"
    return Check(
        "malformed body gets an OpenAI-style 400",
        "pass" if ok else "fail",
        f"HTTP {response.status_code}",
    )


async def _auto_routing(client: httpx.AsyncClient, headers: dict[str, str]) -> Check:
    response = await client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "Say hello in one word."}]},
        headers=headers,
    )
    provider = response.headers.get("x-tomato-provider", "none")
    ok = response.status_code == 200 and provider != "none"
    return Check(
        "model auto routes by policy",
        "pass" if ok else "fail",
        f"HTTP {response.status_code}, provider {provider}",
    )


async def _streaming(client: httpx.AsyncClient, headers: dict[str, str]) -> Check:
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "Say hi."}],
        },
        headers=headers,
    )
    ok = response.status_code == 200 and b"data: [DONE]" in response.content
    return Check("streaming ends with [DONE]", "pass" if ok else "fail", f"HTTP {response.status_code}")


async def _chaos_fallback(client: httpx.AsyncClient, headers: dict[str, str], settings: Any) -> Check:
    """Find the provider a normal request uses, then fail exactly that one and check the request still
    succeeds."""
    if not settings.eval_hooks:
        return Check("chaos header forces fallback", "skip", "EVAL_HOOKS is off on this deployment")
    body = {"model": "auto", "messages": [{"role": "user", "content": "Say ok."}]}
    normal = await client.post("/v1/chat/completions", json=body, headers=headers)
    target = normal.headers.get("x-tomato-provider", "none")
    if target == "none":
        return Check("chaos header forces fallback", "fail", "no provider served the baseline request")
    response = await client.post(
        "/v1/chat/completions",
        json=body,
        headers={**headers, "x-tomato-chaos": f"fail-provider={target}"},
    )
    served_by = response.headers.get("x-tomato-provider", "none")
    ok = (
        response.status_code == 200
        and served_by != target
        and f"{target}:chaos" in response.headers.get("x-tomato-fallbacks", "")
    )
    return Check(
        "chaos header forces fallback",
        "pass" if ok else "fail",
        f"failed {target}, HTTP {response.status_code}, served by {served_by}",
    )


async def _prompt_version(client: httpx.AsyncClient, headers: dict[str, str]) -> Check:
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "Refund ORD-1, 1200 INR, delivered 2 days ago."}],
            "prompt": {"name": REFUND_PROMPT_NAME, "variables": {"limit": 5000, "window_days": 7}},
        },
        headers=headers,
    )
    version = response.headers.get("x-tomato-prompt-version", "none")
    ok = response.status_code == 200 and version.startswith(f"{REFUND_PROMPT_NAME}@v")
    return Check("live prompt version is returned", "pass" if ok else "fail", f"version {version}")


async def _redaction(client: httpx.AsyncClient, admin_token: str) -> Check:
    if not admin_token:
        return Check("PII is redacted", "skip", "ADMIN_TOKEN is not set")
    response = await client.post(
        "/api/admin/redact",
        json={"text": "call me on +91 98765 43210"},
        headers={"x-admin-token": admin_token},
    )
    redacted = response.json().get("redacted", "")
    ok = "98765" not in redacted and "PHONE_REDACTED" in redacted
    return Check("PII is redacted", "pass" if ok else "fail", "phone number removed before the provider")
