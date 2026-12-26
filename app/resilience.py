"""Circuit breaker and retry timing for provider calls."""

from __future__ import annotations

import random
import time
from collections import deque
from collections.abc import Callable
from enum import Enum, StrEnum


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class Admission(Enum):
    """What `CircuitBreaker.allow` granted. Results are recorded against this ticket, so only the
    half-open probe can close or reopen the breaker."""

    DENIED = "denied"
    NORMAL = "normal"
    PROBE = "probe"

    def __bool__(self) -> bool:
        return self is not Admission.DENIED


class CircuitBreaker:
    """Rolling error-rate breaker: closed -> open -> half-open (one probe) -> closed.

    It opens only when the window holds at least `min_volume` results and the error rate reaches
    `error_rate`, so one bad request on a quiet provider cannot trip it. Results from calls that
    started before a trip are ignored, and a cancelled probe is released without a verdict, so a
    client that hangs up never counts against the provider.
    """

    def __init__(
        self,
        *,
        window_s: float,
        min_volume: int,
        error_rate: float,
        cooldown_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window_s = window_s
        self._min_volume = min_volume
        self._error_rate = error_rate
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._events: deque[tuple[float, bool]] = deque()
        self._state = State.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> State:
        return self._state

    def allow(self) -> Admission:
        """Ask before calling the provider. In half-open state exactly one caller gets PROBE."""
        now = self._clock()
        if self._state is State.OPEN:
            if now - self._opened_at < self._cooldown_s:
                return Admission.DENIED
            self._state = State.HALF_OPEN
            self._probe_in_flight = False
        if self._state is State.HALF_OPEN:
            if self._probe_in_flight:
                return Admission.DENIED
            self._probe_in_flight = True
            return Admission.PROBE
        return Admission.NORMAL

    def record(self, admission: Admission, ok: bool) -> None:
        if admission is Admission.DENIED:
            return
        now = self._clock()
        if admission is Admission.PROBE:
            # The single probe decides: success closes the breaker, failure reopens it.
            if self._state is State.HALF_OPEN:
                self._probe_in_flight = False
                if ok:
                    self._state = State.CLOSED
                    self._events.clear()
                else:
                    self._trip(now)
            return
        if self._state is not State.CLOSED:
            return  # a normal call that finished after the breaker tripped no longer matters
        self._events.append((now, ok))
        self._prune(now)
        if len(self._events) >= self._min_volume:
            failures = sum(1 for _, good in self._events if not good)
            if failures / len(self._events) >= self._error_rate:
                self._trip(now)

    def release(self, admission: Admission) -> None:
        """Give back a probe whose call was cancelled. The breaker stays half-open for the next caller."""
        if admission is Admission.PROBE:
            self._probe_in_flight = False

    def snapshot(self) -> dict[str, object]:
        now = self._clock()
        self._prune(now)
        total = len(self._events)
        failures = sum(1 for _, good in self._events if not good)
        return {
            "state": self._state.value,
            "window_requests": total,
            "window_error_rate": round(failures / total, 3) if total else 0.0,
        }

    def _trip(self, now: float) -> None:
        self._state = State.OPEN
        self._opened_at = now
        self._probe_in_flight = False
        self._events.clear()

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0][0] > self._window_s:
            self._events.popleft()


def backoff_delay(
    attempt: int,
    *,
    base_s: float,
    cap_s: float,
    rng: Callable[[], float] = random.random,
) -> float:
    """Full jitter: uniform in [0, min(cap, base * 2^attempt)], so retries from many clients spread out."""
    return rng() * min(cap_s, base_s * (2**attempt))
