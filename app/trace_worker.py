"""Trace worker: a separate process that drains the Redis stream into Postgres.

Run with: python -m app.trace_worker
It can be restarted or scaled out at any time, because the consumer group tracks what was delivered.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

import redis.asyncio as redis

from app.config import load_settings
from app.db import create_pool, init_schema
from app.tracing import ensure_group, process_once, reclaim_once

log = logging.getLogger("tomato.trace_worker")


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    )
    settings = load_settings()
    pool = await create_pool(settings.database_url)
    await init_schema(pool)
    client = redis.from_url(settings.redis_url, decode_responses=True)
    await ensure_group(client)
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("trace worker started as %s", consumer)
    tick = 0
    while not stop.is_set():
        try:
            await process_once(client, pool, consumer)
            tick += 1
            if tick % 30 == 0:
                await reclaim_once(client, pool, consumer)
        except Exception:  # noqa: BLE001 - keep the worker alive through Redis or Postgres blips
            log.exception("trace worker iteration failed; retrying")
            await asyncio.sleep(1)
    await client.aclose()
    await pool.close()
    log.info("trace worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
