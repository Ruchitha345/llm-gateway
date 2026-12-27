"""Shadow comparison and A/B split: pure functions, no services needed."""

from app.config import ProviderConfig
from app.routing import ab_bucket, apply_ab
from app.shadow import similarity


def _p(name: str) -> ProviderConfig:
    return ProviderConfig(name, "http://x", "", name, 1.0, 1.0, 5)


def test_similarity_identical_and_disjoint():
    assert similarity("The refund is approved", "the refund is APPROVED") == 1.0
    assert similarity("alpha beta", "gamma delta") == 0.0
    assert similarity("", "") == 1.0
    assert similarity("text", "") == 0.0


def test_similarity_is_partial_for_overlap():
    score = similarity("refund approved for order", "refund approved for the order")
    assert 0.6 <= score < 1.0


def test_ab_split_off_keeps_policy_order():
    ordered = [_p("alpha"), _p("beta")]
    assert apply_ab(ordered, "", 50, "s1") == (ordered, "")
    assert apply_ab(ordered, "beta", 0, "s1") == (ordered, "")


def test_ab_split_is_sticky_and_roughly_proportional():
    ordered = [_p("alpha"), _p("beta")]
    arms = [apply_ab(ordered, "beta", 30, f"session-{i}")[1] for i in range(2000)]
    share_b = arms.count("B") / len(arms)
    assert 0.25 < share_b < 0.35
    assert apply_ab(ordered, "beta", 30, "session-7") == apply_ab(ordered, "beta", 30, "session-7")
    assert all(0 <= ab_bucket(f"s{i}") < 100 for i in range(100))


def test_variant_moves_to_front_when_bucketed_in():
    ordered = [_p("alpha"), _p("beta")]
    session = next(f"s{i}" for i in range(500) if ab_bucket(f"s{i}") < 50)
    result, arm = apply_ab(ordered, "beta", 50, session)
    assert arm == "B" and [p.name for p in result] == ["beta", "alpha"]
