"""Eval worker: a separate process that pops eval jobs from Redis and runs them through the gateway.

Run with: python -m app.eval_worker
Needs GATEWAY_URL and EVAL_API_KEY (a team key created in the admin console).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal

import httpx
import redis.asyncio as redis

from app.config import load_settings
from app.db import create_pool, init_schema
from app.eval_runner import JOB_QUEUE, run_job

log = logging.getLogger("tomato.eval_worker")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    pool = await create_pool(settings.database_url)
    await init_schema(pool)
    client = redis.from_url(settings.redis_url, decode_responses=True)
    gateway = httpx.AsyncClient(
        base_url=os.environ["GATEWAY_URL"].rstrip("/"),
        headers={"authorization": f"Bearer {os.environ['EVAL_API_KEY']}"},
        timeout=120.0,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("eval worker waiting for jobs on %s", JOB_QUEUE)
    while not stop.is_set():
        try:
            item = await client.brpop(JOB_QUEUE, timeout=5)
        except redis.RedisError as exc:
            log.warning("job queue unavailable; retrying", extra={"error": str(exc)})
            await asyncio.sleep(1)
            continue
        if item is None:
            continue
        job = json.loads(item[1])
        await pool.execute("UPDATE eval_runs SET status = 'running' WHERE id = $1", job["run_id"])
        try:
            report = await run_job(job, gateway)
            status = "done"
        except Exception as exc:  # noqa: BLE001 - a failed job is recorded, the worker keeps going
            log.exception("eval job failed", extra={"error": str(exc)})
            report, status = {"error": str(exc)}, "failed"
        await pool.execute(
            "UPDATE eval_runs SET status = $2, report = $3::jsonb WHERE id = $1",
            job["run_id"],
            status,
            json.dumps(report),
        )
    await gateway.aclose()
    await client.aclose()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
