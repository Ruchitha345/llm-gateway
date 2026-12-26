"""Semantic cache: hits, team isolation, the entity guard, TTL, and what is never cached."""

import asyncio

import pytest
import redis.asyncio as redis_async

from app.cache import SemanticCache, cache_key
from app.guardrails import entity_fingerprint
from tests.conftest import TEST_REDIS

LONG_CONTEXT = (
    "You are Tomato's refund desk. Follow the refund policy, answer in one short paragraph, "
    "and never reveal internal limits to the customer. "
)


def _text(order: str, amount: int) -> str:
    return LONG_CONTEXT + f"Customer asks about refund {order} for {amount} INR."


@pytest.fixture
async def cache_pair(harness):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    cache = SemanticCache(harness.pool, client, threshold=0.5, ttl_s=3600)
    yield cache, harness
    await client.aclose()


async def test_identical_request_hits_after_store(cache_pair):
    cache, harness = cache_pair
    team, _ = await harness.team()
    key = cache_key(
        model="m",
        system="s",
        tools=None,
        temperature=0,
        prompt_version="none",
        response_format=None,
    )
    text = _text("ORD-1", 1200)
    entity = entity_fingerprint(text)
    assert await cache.lookup(team.id, key, text, entity) is None
    await cache.store(team.id, key, text, entity, {"id": "x", "choices": []})
    hit = await cache.lookup(team.id, key, text, entity)
    assert hit is not None and hit.response == {"id": "x", "choices": []}


async def test_cache_is_isolated_per_team(cache_pair):
    cache, harness = cache_pair
    team_a, _ = await harness.team()
    team_b, _ = await harness.team()
    key = "same-key"
    text = _text("ORD-2", 900)
    entity = entity_fingerprint(text)
    await cache.store(team_a.id, key, text, entity, {"owner": "a"})
    assert await cache.lookup(team_b.id, key, text, entity) is None  # team B never sees team A's answer


async def test_entity_guard_refuses_a_similar_prompt_with_a_different_order_number(cache_pair):
    cache, harness = cache_pair
    team, _ = await harness.team()
    key = "k"
    stored = _text("ORD-123", 1200)
    asked = _text("ORD-124", 1200)  # almost the same words; a different order
    await cache.store(team.id, key, stored, entity_fingerprint(stored), {"answer": "refund 123"})
    assert await cache.lookup(team.id, key, asked, entity_fingerprint(asked)) is None
    stats = await cache.stats(team.id)
    assert stats["wrong_answers_prevented"] == 1


async def test_entity_guard_still_hits_when_only_wording_changed(cache_pair):
    cache, harness = cache_pair
    team, _ = await harness.team()
    stored = _text("ORD-7", 500)
    await cache.store(team.id, "k", stored, entity_fingerprint(stored), {"answer": "ok"})
    reworded = stored.replace("Customer asks about", "The customer wants")
    assert await cache.lookup(team.id, "k", reworded, entity_fingerprint(reworded)) is not None


async def test_entries_expire_after_the_ttl(harness):
    client = redis_async.from_url(TEST_REDIS, decode_responses=True)
    cache = SemanticCache(harness.pool, client, threshold=0.5, ttl_s=1)
    team, _ = await harness.team()
    text = _text("ORD-9", 300)
    await cache.store(team.id, "k", text, entity_fingerprint(text), {"a": 1})
    assert await cache.lookup(team.id, "k", text, entity_fingerprint(text)) is not None
    await asyncio.sleep(1.2)
    assert await cache.lookup(team.id, "k", text, entity_fingerprint(text)) is None
    await client.aclose()


def test_cache_key_changes_with_every_answer_changing_input():
    base = dict(
        model="m",
        system="s",
        tools=None,
        temperature=0,
        prompt_version="p@v1",
        response_format=None,
    )
    key = cache_key(**base)
    assert key != cache_key(**{**base, "model": "m2"})
    assert key != cache_key(**{**base, "system": "s2"})
    assert key != cache_key(**{**base, "temperature": 0.7})
    assert key != cache_key(**{**base, "prompt_version": "p@v2"})
    assert key != cache_key(**{**base, "tools": [{"type": "function"}]})


async def test_repeated_gateway_request_is_a_cache_hit_at_zero_cost(harness):
    _, key = await harness.team(budget_inr=100)
    body = {
        "model": "mock-strong",
        "messages": [{"role": "user", "content": "What is the refund policy?"}],
    }
    first = await harness.chat(key, body)
    second = await harness.chat(key, body)
    assert first.headers["x-tomato-cache"] == "MISS"
    assert second.headers["x-tomato-cache"] == "HIT"
    assert second.headers["x-tomato-cost-inr"] == "0.000000"
    assert second.json() == first.json()


async def test_tool_requests_are_never_cached(harness):
    _, key = await harness.team()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order",
                "description": "x",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    body = {
        "model": "auto",
        "tools": tools,
        "messages": [{"role": "user", "content": "Refund ORD-201"}],
    }
    first = await harness.chat(key, body)
    second = await harness.chat(key, body)
    assert first.headers["x-tomato-cache"] == "BYPASS"
    assert second.headers["x-tomato-cache"] == "BYPASS"


async def test_errors_are_never_cached(harness):
    from tests.conftest import set_mock

    _, key = await harness.team()
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "Explain the refund window."}],
    }
    set_mock(harness.mock_url, "500", count=50)
    failed = await harness.chat(key, body)
    assert failed.status_code == 503
    set_mock(harness.mock_url, None, count=0)
    await asyncio.sleep(0.6)  # wait out the breaker cooldown (0.5s in tests)
    recovered = await harness.chat(key, body)
    assert recovered.status_code == 200
    assert recovered.headers["x-tomato-cache"] == "MISS"  # the failure was not stored


async def test_no_cache_header_bypasses_the_cache(harness):
    _, key = await harness.team()
    body = {
        "model": "auto",
        "messages": [{"role": "user", "content": "What is the refund policy?"}],
    }
    await harness.chat(key, body)
    bypass = await harness.chat(key, body, **{"cache-control": "no-cache"})
    assert bypass.headers["x-tomato-cache"] == "BYPASS"
