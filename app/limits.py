"""Per-key requests-per-minute and per-team INR/token budgets, enforced atomically in Redis.

Failure policy (also in README):
- Rate limits FAIL OPEN when Redis is down: we log it and let the request through, because a
  rate limiter outage should not become a platform outage.
- Budgets FAIL CLOSED: without Redis we cannot prove a team is under budget, so we refuse with 503.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import redis.asyncio as redis

from app.control import Team
from app.pricing import MICRO, to_micro

log = logging.getLogger("tomato.limits")

BUDGET_TTL_S = 90 * 24 * 3600

# Sliding window: drop expired members, admit only if fewer than `limit` remain, then record this request.
RATE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local score = oldest[2] or now
  return {0, tonumber(score)}
end
redis.call('ZADD', key, now, ARGV[4])
redis.call('PEXPIRE', key, window)
return {1, 0}
"""

# Check-and-increment in one step, so two concurrent requests cannot both spend the last rupee.
RESERVE_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local amount = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if current + amount > limit then
  return 0
end
redis.call('INCRBY', KEYS[1], amount)
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return 1
"""


class BudgetExceeded(Exception):
    def __init__(self, dimension: str, retry_after_s: int) -> None:
        super().__init__(f"{dimension} budget exceeded")
        self.dimension = dimension
        self.retry_after_s = retry_after_s


class BudgetUnavailable(Exception):
    """Redis could not be reached while checking a budget. The request is refused."""


@dataclass(frozen=True)
class Reservation:
    inr_key: str | None
    tok_key: str | None
    inr_micro: int
    tokens: int


def _period(now: datetime) -> str:
    return now.strftime("%Y-%m")


def seconds_until_next_period(now: datetime) -> int:
    """Seconds until the budget window resets (00:00 UTC on the first of next month)."""
    year = now.year + (1 if now.month == 12 else 0)
    month = 1 if now.month == 12 else now.month + 1
    next_period = datetime(year, month, 1, tzinfo=UTC)
    return max(1, math.ceil((next_period - now).total_seconds()))


class Limiter:
    def __init__(self, client: redis.Redis) -> None:
        self._redis = client
        self._rate = client.register_script(RATE_LUA)
        self._reserve_script = client.register_script(RESERVE_LUA)

    async def check_rpm(self, key_hash: str, rpm: int, window_ms: int = 60_000) -> int | None:
        """None when the request is admitted, otherwise the Retry-After in seconds. Fails open."""
        now = int(time.time() * 1000)
        try:
            allowed, oldest = await self._rate(
                keys=[f"rl:{key_hash}"], args=[now, window_ms, rpm, uuid.uuid4().hex]
            )
        except redis.RedisError as exc:
            log.warning("rate limiter unavailable; failing open", extra={"error": str(exc)})
            return None
        if int(allowed) == 1:
            return None
        return max(1, math.ceil((int(oldest) + window_ms - now) / 1000))

    async def reserve(self, team: Team, inr_micro: int, tokens: int) -> Reservation:
        """Reserve the worst-case cost before the provider call. Raises BudgetExceeded or
        BudgetUnavailable."""
        now = datetime.now(UTC)
        period = _period(now)
        retry_after = seconds_until_next_period(now)
        inr_key = f"budget:{team.id}:{period}:inr" if team.budget_inr is not None else None
        tok_key = f"budget:{team.id}:{period}:tokens" if team.budget_tokens is not None else None
        try:
            if inr_key and not await self._reserve_script(
                keys=[inr_key], args=[inr_micro, to_micro(team.budget_inr), BUDGET_TTL_S]
            ):
                raise BudgetExceeded("inr", retry_after)
            if tok_key and not await self._reserve_script(
                keys=[tok_key], args=[tokens, team.budget_tokens, BUDGET_TTL_S]
            ):
                if inr_key:
                    await self._redis.incrby(inr_key, -inr_micro)
                raise BudgetExceeded("tokens", retry_after)
        except redis.RedisError as exc:
            raise BudgetUnavailable(str(exc)) from exc
        return Reservation(
            inr_key=inr_key,
            tok_key=tok_key,
            inr_micro=inr_micro if inr_key else 0,
            tokens=tokens if tok_key else 0,
        )

    async def reconcile(self, reservation: Reservation, actual_inr_micro: int, actual_tokens: int) -> None:
        """Replace the reservation with the provider-reported usage. A failure here over-counts, never
        under-counts."""
        try:
            if reservation.inr_key:
                await self._redis.incrby(reservation.inr_key, actual_inr_micro - reservation.inr_micro)
            if reservation.tok_key:
                await self._redis.incrby(reservation.tok_key, actual_tokens - reservation.tokens)
        except redis.RedisError as exc:
            log.error(
                "budget reconcile failed; team is over-counted until the key expires",
                extra={"error": str(exc)},
            )

    async def release(self, reservation: Reservation) -> None:
        await self.reconcile(reservation, 0, 0)

    async def usage(self, team: Team) -> dict[str, float]:
        period = _period(datetime.now(UTC))
        try:
            inr = await self._redis.get(f"budget:{team.id}:{period}:inr")
            tokens = await self._redis.get(f"budget:{team.id}:{period}:tokens")
        except redis.RedisError as exc:
            raise BudgetUnavailable(str(exc)) from exc
        return {
            "inr_used": int(inr or 0) / MICRO,
            "tokens_used": int(tokens or 0),
        }
