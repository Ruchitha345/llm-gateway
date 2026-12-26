"""Cost arithmetic. Money is INR; budgets are stored as integer micro-rupees to avoid float drift."""

from __future__ import annotations

import math
from collections.abc import Sequence

from app.config import ProviderConfig

MICRO = 1_000_000
CHARS_PER_TOKEN = 4  # rule of thumb; used only to size reservations, never to bill


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / CHARS_PER_TOKEN))


def cost_inr(provider: ProviderConfig, tokens_in: int, tokens_out: int) -> float:
    return (tokens_in * provider.inr_per_m_in + tokens_out * provider.inr_per_m_out) / MICRO


def to_micro(inr: float) -> int:
    return math.ceil(inr * MICRO)


def worst_case_inr(candidates: Sequence[ProviderConfig], tokens_in: int, tokens_out: int) -> float:
    """Reserve against the most expensive candidate, because a fallback may land on it."""
    return max(cost_inr(p, tokens_in, tokens_out) for p in candidates)


def max_out_for_budget(candidates: Sequence[ProviderConfig], tokens_in: int, remaining_inr: float) -> int:
    """Largest completion size whose worst-case cost still fits the remaining INR budget."""
    worst_in = max(p.inr_per_m_in for p in candidates)
    worst_out = max(p.inr_per_m_out for p in candidates)
    spare = remaining_inr - tokens_in * worst_in / MICRO
    if spare <= 0:
        return 0
    if worst_out <= 0:
        return 10**9
    return math.floor(spare * MICRO / worst_out)
