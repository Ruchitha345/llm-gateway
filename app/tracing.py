"""Async trace pipeline: gateway -> Redis Stream -> trace-worker -> Postgres.

The request path only calls `TracePublisher.publish`, which schedules a background task and returns.
A broken queue is logged and the trace dropped; it never changes the response.
Clients use decode_responses=True, so stream fields come back as str.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import asyncpg
import redis.asyncio as redis

log = logging.getLogger("tomato.tracing")

TRACE_STREAM = "tomato:traces"
TRACE_GROUP = "trace-writers"
TRACE_DLQ = "tomato:traces:dlq"
STALE_AFTER_MS = 60_000
COLUMNS = (
    "trace_id",
    "session_id",
    "team_id",
    "policy",
    "provider",
    "model",
    "prompt_version",
    "tokens_in",
    "tokens_out",
    "cost_inr",
    "latency_ms",
    "cache_hit",
    "fallbacks",
    "status",
    "error",
    "preview",
    "created_at",
)
INSERT_SQL = (
    f"INSERT INTO traces ({', '.join(COLUMNS)}) "
    f"VALUES ({', '.join(f'${i + 1}' for i in range(len(COLUMNS)))}) "
    "ON CONFLICT (trace_id) DO NOTHING"
)


class TracePublisher:
    def __init__(self, redis_client: redis.Redis, maxlen: int) -> None:
        self._redis = redis_client
        self._maxlen = maxlen
        self._pending: set[asyncio.Task[None]] = set()

    def publish(self, trace: dict[str, Any]) -> None:
        task = asyncio.create_task(self._send(trace))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def flush(self, timeout_s: float = 2.0) -> None:
        """Wait briefly for in-flight enqueues. Used on shutdown and in tests."""
        if self._pending:
            await asyncio.wait(list(self._pending), timeout=timeout_s)

    async def _send(self, trace: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(
                self._redis.xadd(
                    TRACE_STREAM, {"data": json.dumps(trace)}, maxlen=self._maxlen, approximate=True
                ),
                timeout=0.5,
            )
        except Exception as exc:  # noqa: BLE001 - tracing must never raise into the request path
            log.warning(
                "trace enqueue failed; trace dropped",
                extra={"trace_id": trace.get("trace_id"), "error": str(exc)},
            )


async def ensure_group(redis_client: redis.Redis) -> None:
    try:
        await redis_client.xgroup_create(TRACE_STREAM, TRACE_GROUP, id="0", mkstream=True)
    except redis.ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _to_row(trace: dict[str, Any]) -> tuple[Any, ...]:
    created = trace.get("created_at")
    created_at = datetime.fromisoformat(created) if isinstance(created, str) else datetime.now().astimezone()
    values = {
        **trace,
        "created_at": created_at,
        "cache_hit": bool(trace.get("cache_hit")),
        # Six decimals is one micro-rupee, the same precision budgets are stored at.
        "cost_inr": round(float(trace.get("cost_inr") or 0.0), 6),
    }
    return tuple(values.get(column) for column in COLUMNS)


async def _write_with_retries(
    pool: asyncpg.Pool, rows: list[tuple[Any, ...]], max_attempts: int = 3
) -> str | None:
    """Returns None on success, or the last error text after the retries run out."""
    last_error = None
    for attempt in range(max_attempts):
        try:
            await pool.executemany(INSERT_SQL, rows)
            return None
        except asyncpg.PostgresError as exc:
            last_error = str(exc)
            await asyncio.sleep(0.2 * (2**attempt))
    return last_error


async def handle_entries(
    redis_client: redis.Redis,
    pool: asyncpg.Pool,
    entries: Sequence[tuple[str, dict[str, str]]],
) -> int:
    """Write a batch of stream entries, dead-letter what cannot be written, then acknowledge all of them.

    Each entry reaches the dead-letter stream at most once: malformed entries are rejected up front, and a
    failed batch write dead-letters only the entries that parsed.
    """
    rows: list[tuple[Any, ...]] = []
    parsed_ids: set[str] = set()
    rejected: list[tuple[str, str, str]] = []  # (entry id, raw payload, reason)
    for entry_id, fields in entries:
        raw = fields.get("data", "{}")
        try:
            rows.append(_to_row(json.loads(raw)))
            parsed_ids.add(entry_id)
        except (ValueError, TypeError, KeyError):
            rejected.append((entry_id, raw, "malformed"))
    if rows:
        error = await _write_with_retries(pool, rows)
        if error is not None:
            log.error(
                "trace batch failed after retries; sending to dead-letter stream",
                extra={"error": error},
            )
            rejected.extend(
                (eid, fields.get("data", "{}"), error) for eid, fields in entries if eid in parsed_ids
            )
    for _, raw, reason in rejected:
        await redis_client.xadd(TRACE_DLQ, {"data": raw, "error": reason}, maxlen=10_000, approximate=True)
    await redis_client.xack(TRACE_STREAM, TRACE_GROUP, *[eid for eid, _ in entries])
    return len(entries)


async def process_once(
    redis_client: redis.Redis,
    pool: asyncpg.Pool,
    consumer: str,
    *,
    batch: int = 100,
    block_ms: int = 1000,
) -> int:
    """Read new entries for this consumer, then write them. Returns how many were handled."""
    response = await redis_client.xreadgroup(
        TRACE_GROUP, consumer, {TRACE_STREAM: ">"}, count=batch, block=block_ms
    )
    entries = [entry for _, items in (response or []) for entry in items]
    if not entries:
        return 0
    return await handle_entries(redis_client, pool, entries)


async def reclaim_once(redis_client: redis.Redis, pool: asyncpg.Pool, consumer: str, batch: int = 100) -> int:
    """Take over entries another worker read but never acknowledged (it crashed mid-batch)."""
    _, claimed, _ = await redis_client.xautoclaim(
        TRACE_STREAM,
        TRACE_GROUP,
        consumer,
        min_idle_time=STALE_AFTER_MS,
        start_id="0-0",
        count=batch,
    )
    if not claimed:
        return 0
    return await handle_entries(redis_client, pool, claimed)
