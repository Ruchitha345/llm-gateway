"""Per-key rpm, INR and token budgets, reservations, usage accounting and the Redis-down policy."""

import asyncio

import pytest
import redis.asyncio as redis_async

from app.limits import BudgetUnavailable, Limiter
from app.pricing import cost_inr, to_micro
from tests.conftest import TEST_REDIS

USER = [{"role": "user", "content": "Summarise this in a line."}]


async def test_rpm_limit_returns_429_with_retry_after(harness):
    _, key = await harness.team(rpm=2)
    first = await harness.chat(key, {"messages": USER})
    second = await harness.chat(key, {"messages": USER})
    third = await harness.chat(key, {"messages": USER})
    assert first.status_code == 200 and second.status_code == 200
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limit_exceeded"
    assert int(third.headers["retry-after"]) >= 1


async def test_tiny_budget_is_refused_with_429_and_retry_after(harness):
    _, key = await harness.team(budget_inr=0.00005)
    response = await harness.chat(key, {"messages": USER})
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "budget_exceeded"
    assert int(response.headers["retry-after"]) > 0


async def test_max_tokens_is_clamped_to_the_remaining_budget(harness):
    team, key = await harness.team(budget_inr=0.01)
    response = await harness.chat(key, {"messages": USER, "max_tokens": 100_000})
    assert response.status_code == 200  # the huge request is clamped instead of refused outright
    used = (await harness.services.limiter.usage(team))["inr_used"]
    assert 0 < used <= 0.01


async def test_usage_accounting_matches_provider_reported_tokens(harness):
    team, key = await harness.team(budget_inr=1000)
    response = await harness.chat(key, {"model": "mock-strong", "messages": USER})
    usage = response.json()["usage"]
    expected = cost_inr(
        harness.services.settings.providers[0], usage["prompt_tokens"], usage["completion_tokens"]
    )
    assert float(response.headers["x-tomato-cost-inr"]) == pytest.approx(expected, abs=1e-6)
    recorded = (await harness.services.limiter.usage(team))["inr_used"]
    assert recorded == pytest.approx(expected, abs=1e-5)


async def test_reservations_are_atomic_under_concurrency(harness):
    """Twenty concurrent reservations against room for five: exactly five may win."""
    team, _ = await harness.team(budget_inr=0.5)
    limiter = harness.services.limiter
    amount = to_micro(0.1)  # budget 0.5 INR allows five reservations of 0.1 INR
    results = await asyncio.gather(
        *[_try_reserve(limiter, team, amount) for _ in range(20)], return_exceptions=False
    )
    assert sum(results) == 5


async def _try_reserve(limiter, team, amount):
    from app.limits import BudgetExceeded

    try:
        await limiter.reserve(team, amount, 1)
        return 1
    except BudgetExceeded:
        return 0


async def test_failed_request_releases_its_reservation(harness):
    team, key = await harness.team(budget_inr=10)
    harness_mock = harness.mock_url
    from tests.conftest import set_mock

    set_mock(harness_mock, "500", count=50)
    response = await harness.chat(key, {"messages": USER})
    assert response.status_code == 503
    assert (await harness.services.limiter.usage(team))["inr_used"] == 0


async def test_rpm_fails_open_and_budget_fails_closed_when_redis_is_down(make_harness):
    harness = await make_harness(REDIS_URL="redis://127.0.0.1:1/0")
    _, unbudgeted_key = await harness.team(rpm=1)
    _, budgeted_key = await harness.team(budget_inr=5)
    first = await harness.chat(unbudgeted_key, {"messages": USER})
    second = await harness.chat(unbudgeted_key, {"messages": USER})
    assert first.status_code == 200 and second.status_code == 200  # rate limit failed open
    refused = await harness.chat(budgeted_key, {"messages": USER})
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "budget_unavailable"


async def test_budget_limiter_raises_unavailable_on_redis_errors():
    broken = redis_async.from_url("redis://127.0.0.1:1/0")
    limiter = Limiter(broken)
    from app.control import Team

    team = Team(
        id="team_x",
        name="x",
        rpm=10,
        budget_inr=5.0,
        budget_tokens=None,
        blocked_topics=(),
        policy="cheapest",
    )
    with pytest.raises(BudgetUnavailable):
        await limiter.reserve(team, 1000, 1)
    assert await limiter.check_rpm("key", 5) is None  # fails open
    await broken.aclose()


async def test_redis_test_database_is_reachable():
    client = redis_async.from_url(TEST_REDIS)
    assert await client.ping()
    await client.aclose()
