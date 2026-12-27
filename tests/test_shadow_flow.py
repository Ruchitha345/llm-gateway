"""End to end: a sampled request is replayed on the shadow provider and one row is stored."""

import asyncio

import pytest

from app.shadow import summary

USER = [{"role": "user", "content": "Is order ORD-201 refundable?"}]


@pytest.mark.asyncio
async def test_shadow_replay_is_stored_and_client_answer_unchanged(make_harness):
    harness = await make_harness(SHADOW_PROVIDER="alpha", SHADOW_SAMPLE="1.0")
    _, key = await harness.team()
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "beta"  # cheapest policy picks beta first
    assert response.json()["choices"][0]["message"]["content"]

    gateway = harness.services.gateway
    await asyncio.gather(*list(gateway._background))
    report = await summary(harness.pool, hours=1)
    assert report["runs"] >= 1
    assert report["shadow_provider"] == "alpha"
    assert report["primary_provider"] == "beta"


@pytest.mark.asyncio
async def test_shadow_off_when_sample_is_zero(make_harness):
    harness = await make_harness(SHADOW_PROVIDER="alpha", SHADOW_SAMPLE="0")
    _, key = await harness.team()
    before = (await summary(harness.pool, hours=1))["runs"]
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    await asyncio.gather(*list(harness.services.gateway._background))
    assert (await summary(harness.pool, hours=1))["runs"] == before
