"""Routing and resilience: fallback, retries, Retry-After, the circuit breaker, timeouts and streams."""

import pytest

from app.resilience import Admission, CircuitBreaker, State, backoff_delay
from app.upstream import parse_retry_after
from tests.conftest import set_mock

USER = [{"role": "user", "content": "Summarise the order."}]


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make_breaker(clock, **kw):
    params = dict(window_s=30, min_volume=3, error_rate=0.5, cooldown_s=10, clock=clock)
    params.update(kw)
    return CircuitBreaker(**params)


# ---- unit: breaker and backoff ------------------------------------------------------------


def test_breaker_stays_closed_below_minimum_volume():
    clock = FakeClock()
    breaker = make_breaker(clock)
    breaker.record(Admission.NORMAL, False)
    breaker.record(Admission.NORMAL, False)
    assert breaker.state is State.CLOSED  # two failures is not enough evidence


def test_breaker_opens_then_half_opens_then_closes_on_one_good_probe():
    clock = FakeClock()
    breaker = make_breaker(clock)
    for _ in range(3):
        breaker.record(breaker.allow(), False)
    assert breaker.state is State.OPEN
    assert breaker.allow() is Admission.DENIED  # still cooling down
    clock.now = 10.5
    probe = breaker.allow()
    assert probe is Admission.PROBE
    assert breaker.state is State.HALF_OPEN
    assert breaker.allow() is Admission.DENIED  # a second caller is refused while the probe is out
    breaker.record(probe, True)
    assert breaker.state is State.CLOSED


def test_failed_probe_reopens_the_breaker():
    clock = FakeClock()
    breaker = make_breaker(clock)
    for _ in range(3):
        breaker.record(Admission.NORMAL, False)
    clock.now = 11
    probe = breaker.allow()
    breaker.record(probe, False)
    assert breaker.state is State.OPEN
    assert breaker.allow() is Admission.DENIED


def test_a_cancelled_probe_is_released_without_a_verdict():
    clock = FakeClock()
    breaker = make_breaker(clock)
    for _ in range(3):
        breaker.record(Admission.NORMAL, False)
    clock.now = 11
    probe = breaker.allow()
    breaker.release(probe)  # the client hung up mid-probe
    assert breaker.state is State.HALF_OPEN  # no verdict: the provider is still unproven
    assert breaker.allow() is Admission.PROBE  # the next caller may probe


def test_a_normal_call_that_finishes_during_half_open_does_not_decide_the_probe():
    clock = FakeClock()
    breaker = make_breaker(clock)
    slow = breaker.allow()  # started while closed, still running when the breaker trips
    for _ in range(3):
        breaker.record(breaker.allow(), False)
    clock.now = 11
    probe = breaker.allow()
    breaker.record(slow, True)  # the old call succeeds late; it must not close the breaker
    assert breaker.state is State.HALF_OPEN
    breaker.record(probe, False)
    assert breaker.state is State.OPEN


def test_old_failures_fall_out_of_the_rolling_window():
    clock = FakeClock()
    breaker = make_breaker(clock, window_s=30)
    breaker.record(Admission.NORMAL, False)
    breaker.record(Admission.NORMAL, False)
    clock.now = 40
    breaker.record(Admission.NORMAL, False)
    assert breaker.state is State.CLOSED  # the first two are older than the window


def test_backoff_is_full_jitter_within_the_cap():
    assert backoff_delay(0, base_s=0.2, cap_s=2, rng=lambda: 1.0) == pytest.approx(0.2)
    assert backoff_delay(3, base_s=0.2, cap_s=2, rng=lambda: 1.0) == pytest.approx(1.6)
    assert backoff_delay(10, base_s=0.2, cap_s=2, rng=lambda: 1.0) == pytest.approx(2.0)
    assert backoff_delay(3, base_s=0.2, cap_s=2, rng=lambda: 0.0) == 0.0


def test_retry_after_seconds_form():
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT") is None  # HTTP-date form is not used


# ---- integration: real provider failures through the gateway -------------------------------


async def test_500_falls_back_to_the_other_provider(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "500", count=3)  # alpha, the best provider, fails every attempt
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "beta"
    assert "alpha:http_5xx" in response.headers["x-tomato-fallbacks"]


async def test_429_is_retried_on_the_same_provider_first(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "429", count=1)
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "alpha"  # the retry on alpha succeeded
    assert "alpha:http_429" in response.headers["x-tomato-fallbacks"]


async def test_error_body_with_200_is_treated_as_a_failure(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "error200", count=1)
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert "error_body" in response.headers["x-tomato-fallbacks"]


async def test_timeout_falls_back(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "timeout", count=3)
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert "alpha:timeout" in response.headers["x-tomato-fallbacks"]


async def test_chaos_header_fails_one_request_and_the_request_still_succeeds(harness):
    _, key = await harness.team(policy="best")
    response = await harness.chat(
        key, {"model": "auto", "messages": USER}, **{"x-tomato-chaos": "fail-provider=alpha"}
    )
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "beta"
    assert "alpha:chaos" in response.headers["x-tomato-fallbacks"]


async def test_chaos_does_not_trip_the_global_breaker(harness):
    _, key = await harness.team(policy="best")
    for _ in range(5):
        await harness.chat(
            key, {"model": "auto", "messages": USER}, **{"x-tomato-chaos": "fail-provider=alpha"}
        )
    assert harness.services.gateway.breakers["alpha"].state is State.CLOSED
    healthy = await harness.chat(key, {"model": "auto", "messages": USER})
    assert healthy.headers["x-tomato-provider"] == "alpha"


async def test_open_breakers_refuse_traffic_without_calling_upstream(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "500", count=50)  # the mock is shared, so both providers fail
    for _ in range(2):
        await harness.chat(key, {"model": "auto", "messages": USER})
    assert harness.services.gateway.breakers["alpha"].state is State.OPEN
    assert harness.services.gateway.breakers["beta"].state is State.OPEN
    refused = await harness.chat(key, {"model": "auto", "messages": USER})
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "all_providers_unavailable"
    assert refused.headers["retry-after"]


async def test_all_providers_down_returns_503_with_retry_after(harness):
    _, key = await harness.team()
    set_mock(harness.mock_url, "500", count=50)  # both providers share the one mock, so both fail
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "all_providers_unavailable"
    assert response.headers["retry-after"] == "5"


async def test_stream_that_dies_after_the_first_byte_ends_with_an_error_event(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "stream_cut", count=1)
    response = await harness.chat(key, {"model": "auto", "stream": True, "messages": USER})
    assert response.status_code == 200  # headers were already sent, so no fallback is possible now
    assert b"event: error" in response.content
    assert b"stream_interrupted" in response.content
    assert response.content.rstrip().endswith(b"data: [DONE]")


async def test_pre_first_byte_stream_failure_falls_back(harness):
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "500", count=3)
    response = await harness.chat(key, {"model": "auto", "stream": True, "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "beta"
    assert b"[DONE]" in response.content


async def test_retry_after_longer_than_the_cap_fails_over_immediately(make_harness):
    harness = await make_harness(RETRY_AFTER_MAX_S="0.1")
    _, key = await harness.team(policy="best")
    set_mock(harness.mock_url, "429", count=1, retry_after=30)
    response = await harness.chat(key, {"model": "auto", "messages": USER})
    assert response.status_code == 200
    assert response.headers["x-tomato-provider"] == "beta"
