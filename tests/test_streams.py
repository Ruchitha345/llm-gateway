"""Streams and failure paths: abandoned streams release their budget, early client exits are billed
conservatively and traced, and a store outage is a 503 with Retry-After rather than a 500."""

import asyncio
import json

import asyncpg
import pytest
import redis.asyncio as redis_async

from app.control import authenticate
from app.gateway import ChatRequest, parse_request
from app.tracing import TRACE_STREAM, ensure_group
from tests.conftest import TEST_REDIS

USER = [{"role": "user", "content": "Summarise the order for the refund."}]


async def _budgeted_stream(harness, key_value: str, *, read_chunks: int):
    """Open a stream through the gateway and read some of it. Returns the stream and the budget key."""
    key = await authenticate(harness.pool, key_value)
    body = {"model": "auto", "stream": True, "messages": USER}
    outcome = await harness.services.gateway.handle(
        body, key, session_id="s-stream", chaos_header=None, no_cache=False
    )
    chunks = outcome.stream.__aiter__()
    for _ in range(read_chunks):
        await chunks.__anext__()
    return outcome.stream, key


async def _inr_used(harness, team_id: str) -> float:
    usage = await harness.services.limiter.usage(
        type("T", (), {"id": team_id})()  # usage() only needs the team id
    )
    return usage["inr_used"]


async def _trace_for_session(session_id: str):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    try:
        await ensure_group(client)
        entries = await client.xrange(TRACE_STREAM)
    finally:
        await client.aclose()
    for _, fields in entries:
        trace = json.loads(fields["data"])
        if trace.get("session_id") == session_id:
            return trace
    return None


async def test_an_unread_stream_is_reaped_and_billed_at_worst_case(make_harness):
    harness = await make_harness(STREAM_UNREAD_TIMEOUT_S="0.3")
    team, key_value = await harness.team(budget_inr=5.0, policy="cheapest")
    key = await authenticate(harness.pool, key_value)
    body = {"model": "auto", "stream": True, "messages": USER}
    await harness.services.gateway.handle(body, key, session_id="s-unread", chaos_header=None, no_cache=False)
    assert await _inr_used(harness, team.id) > 0  # reserved while the stream is open
    await asyncio.sleep(0.8)  # the reaper runs after the timeout
    assert await _inr_used(harness, team.id) > 0  # billed at worst case, not released to zero
    trace = await _trace_for_session("s-unread")
    assert trace is not None and trace["status"] == 499
    assert trace["error"] == "stream_not_read"


async def test_a_stream_closed_early_by_the_client_is_settled_and_traced(make_harness):
    harness = await make_harness(STREAM_UNREAD_TIMEOUT_S="30")
    team, key_value = await harness.team(budget_inr=5.0, policy="cheapest")
    stream, _ = await _budgeted_stream(harness, key_value, read_chunks=1)
    await stream.aclose()  # the client hangs up after one chunk
    assert await _inr_used(harness, team.id) > 0
    await harness.services.tracer.flush()
    trace = await _trace_for_session("s-stream")
    assert trace is not None and trace["status"] == 499


async def test_a_read_stream_is_not_reaped_even_after_the_timeout(make_harness):
    harness = await make_harness(STREAM_UNREAD_TIMEOUT_S="0.2")
    _, key_value = await harness.team(policy="cheapest")
    stream, _ = await _budgeted_stream(harness, key_value, read_chunks=1)
    await asyncio.sleep(0.5)
    rest = [chunk async for chunk in stream]
    assert rest and rest[-1].endswith(b"data: [DONE]\n\n")


async def test_store_outage_is_a_503_with_retry_after(harness, monkeypatch):
    _, key_value = await harness.team(policy="cheapest")

    async def broken_lookup(*_args, **_kwargs):
        raise asyncpg.PostgresError("connection to the control plane lost")

    monkeypatch.setattr(harness.services.registry, "active", broken_lookup)
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "hi"}],
        "prompt": {"name": "refund-triage", "variables": {"limit": 5000, "window_days": 7}},
    }
    response = await harness.chat(key_value, body)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "store_unavailable"
    assert response.headers["retry-after"] == "5"


def test_parse_request_keeps_the_stream_flag():
    parsed = parse_request({"messages": USER, "stream": True})
    assert isinstance(parsed, ChatRequest) and parsed.stream is True


@pytest.mark.parametrize("bad", [{"messages": []}, {"messages": "hi"}])
def test_parse_request_rejects_bad_messages(bad):
    from app.errors import ApiError

    with pytest.raises(ApiError):
        parse_request(bad)


async def test_a_cache_outage_serves_from_the_provider_instead(harness, monkeypatch):
    _, key_value = await harness.team(policy="cheapest")

    async def broken_lookup(*_args, **_kwargs):
        raise asyncpg.PostgresError("cache table unreachable")

    monkeypatch.setattr(harness.services.cache, "lookup", broken_lookup)
    response = await harness.chat(key_value, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-cache"] == "MISS"


async def test_the_cache_embeds_only_redacted_text(harness, monkeypatch):
    _, key_value = await harness.team(policy="cheapest")
    embedded: list[str] = []

    from app import cache as cache_module

    real_embed = cache_module.embed

    def recording_embed(text: str):
        embedded.append(text)
        return real_embed(text)

    monkeypatch.setattr(cache_module, "embed", recording_embed)
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "Call me on 9876543210 about ORD-201"}],
    }
    await harness.chat(key_value, body)
    assert embedded, "the cache should have embedded the request"
    assert all("9876543210" not in text for text in embedded)
    assert all("[PHONE_REDACTED]" in text for text in embedded)
