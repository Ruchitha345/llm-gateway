"""Route policies: which provider is tried first for each policy, and how a pinned model name behaves."""

import pytest

from app.config import ProviderConfig
from app.routing import LatencyTracker, order_candidates


def _provider(name: str, price_in: float, price_out: float, quality: int) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        base_url="http://unused",
        model=f"model-{name}",
        api_key="",
        inr_per_m_in=price_in,
        inr_per_m_out=price_out,
        quality=quality,
    )


@pytest.fixture
def providers():
    return [
        _provider("alpha", 50, 150, 9),  # strongest and most expensive
        _provider("beta", 10, 30, 6),  # cheapest
        _provider("gamma", 20, 60, 7),
    ]


def test_cheapest_puts_the_lowest_average_price_first(providers):
    ordered = order_candidates(providers, "cheapest", LatencyTracker())
    assert [p.name for p in ordered] == ["beta", "gamma", "alpha"]


def test_best_puts_the_highest_quality_first(providers):
    ordered = order_candidates(providers, "best", LatencyTracker())
    assert [p.name for p in ordered] == ["alpha", "gamma", "beta"]


def test_fastest_follows_observed_latency(providers):
    latency = LatencyTracker(default_ms=1000)
    latency.record("alpha", 120)
    latency.record("beta", 900)
    latency.record("gamma", 300)
    ordered = order_candidates(providers, "fastest", latency)
    assert [p.name for p in ordered] == ["alpha", "gamma", "beta"]


def test_latency_tracker_smooths_recent_samples():
    latency = LatencyTracker(default_ms=1000, alpha=0.5)
    latency.record("alpha", 100)
    latency.record("alpha", 300)
    assert latency.get("alpha") == pytest.approx(200)
    assert latency.get("never-seen") == 1000


def test_a_known_model_name_pins_its_provider_to_the_front(providers):
    ordered = order_candidates(providers, "cheapest", LatencyTracker(), pinned="model-alpha")
    assert ordered[0].name == "alpha"
    assert {p.name for p in ordered} == {"alpha", "beta", "gamma"}


def test_an_unknown_model_name_leaves_the_policy_order_alone(providers):
    ordered = order_candidates(providers, "best", LatencyTracker(), pinned="no-such-model")
    assert [p.name for p in ordered] == ["alpha", "gamma", "beta"]


def test_an_unknown_policy_is_rejected(providers):
    with pytest.raises(ValueError):
        order_candidates(providers, "random", LatencyTracker())
