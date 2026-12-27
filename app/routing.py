"""Route policies: decide the order in which providers are tried for a request."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from app.config import ProviderConfig

POLICIES = ("cheapest", "fastest", "best")


class LatencyTracker:
    """Exponentially weighted average of successful provider latency, used by the 'fastest' policy."""

    def __init__(self, default_ms: float = 1000.0, alpha: float = 0.2) -> None:
        self._ewma: dict[str, float] = {}
        self._default = default_ms
        self._alpha = alpha

    def record(self, name: str, ms: float) -> None:
        previous = self._ewma.get(name)
        self._ewma[name] = ms if previous is None else previous + self._alpha * (ms - previous)

    def get(self, name: str) -> float:
        return self._ewma.get(name, self._default)


def order_candidates(
    providers: Sequence[ProviderConfig],
    policy: str,
    latency: LatencyTracker,
    pinned: str | None = None,
) -> list[ProviderConfig]:
    """Order providers by policy. A known model name pins its provider to the front; unknown names
    (such as "auto") leave the order to the team's policy."""
    if policy == "cheapest":
        ordered = sorted(providers, key=lambda p: (p.inr_per_m_total, -p.quality))
    elif policy == "fastest":
        ordered = sorted(providers, key=lambda p: latency.get(p.name))
    elif policy == "best":
        ordered = sorted(providers, key=lambda p: (-p.quality, p.inr_per_m_total))
    else:
        raise ValueError(f"unknown policy {policy!r}")
    if pinned is None:
        return ordered
    pin = [p for p in ordered if pinned in (p.name, p.model)]
    if not pin:
        return ordered
    return pin + [p for p in ordered if p not in pin]


def ab_bucket(session_id: str) -> int:
    """Stable 0-99 bucket for a session, so one session always stays in the same arm."""
    return int(hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8], 16) % 100


def apply_ab(
    ordered: list[ProviderConfig],
    variant: str,
    percent: float,
    session_id: str,
) -> tuple[list[ProviderConfig], str]:
    """A/B split for 'auto' requests. Returns the order and the arm: 'B' when the variant provider is
    promoted to the front for this session, 'A' for the normal policy order, '' when the split is off."""
    if not variant or percent <= 0:
        return ordered, ""
    if ab_bucket(session_id) < percent:
        front = [p for p in ordered if p.name == variant]
        if front:
            return front + [p for p in ordered if p.name != variant], "B"
    return ordered, "A"
