"""Postgres connection pool and schema. Control plane, traces, prompts, eval runs and the semantic cache live
here."""

from __future__ import annotations

import asyncpg

from app import shadow

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rpm INT NOT NULL DEFAULT 60,
    budget_inr DOUBLE PRECISION,
    budget_tokens BIGINT,
    blocked_topics TEXT[] NOT NULL DEFAULT '{}',
    policy TEXT NOT NULL DEFAULT 'cheapest',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
    key_hash TEXT PRIMARY KEY,
    team_id TEXT NOT NULL REFERENCES teams(id),
    label TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS prompt_versions (
    name TEXT NOT NULL,
    version INT NOT NULL,
    template TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);

CREATE TABLE IF NOT EXISTS prompt_active (
    name TEXT PRIMARY KEY,
    version INT NOT NULL,
    previous_version INT
);

CREATE TABLE IF NOT EXISTS prompt_audit (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    version INT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    session_id TEXT,
    team_id TEXT,
    policy TEXT,
    provider TEXT,
    model TEXT,
    prompt_version TEXT,
    tokens_in INT,
    tokens_out INT,
    cost_inr DOUBLE PRECISION,
    latency_ms INT,
    cache_hit BOOLEAN,
    fallbacks TEXT,
    status INT,
    error TEXT,
    preview TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS traces_team_time ON traces (team_id, created_at);
CREATE INDEX IF NOT EXISTS traces_session ON traces (session_id);

CREATE TABLE IF NOT EXISTS cache_entries (
    id BIGSERIAL PRIMARY KEY,
    team_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    embedding vector(__CACHE_DIM__) NOT NULL,
    entity_hash TEXT NOT NULL,
    response JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS cache_lookup ON cache_entries (team_id, cache_key);

CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    spec JSONB NOT NULL,
    report JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def create_pool(url: str, max_size: int = 20) -> asyncpg.Pool:
    return await asyncpg.create_pool(url, min_size=1, max_size=max_size, command_timeout=5)


async def init_schema(pool: asyncpg.Pool, cache_dim: int | None = None) -> None:
    """Idempotent. An advisory lock stops the gateway and the workers from racing on CREATE EXTENSION.

    If the embedder's vector size changed, the cache table is dropped and rebuilt: cached answers are
    disposable, so this is safe, and it is the one-time cost of switching embedders.
    """
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(7315)")
        try:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            current = await conn.fetchval(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = to_regclass('cache_entries') AND attname = 'embedding'"
            )
            # Only the gateway passes its embedder's size. Workers pass nothing and never drop the table.
            if cache_dim is not None and current is not None and current != f"vector({cache_dim})":
                await conn.execute("DROP TABLE cache_entries")
            await conn.execute(SCHEMA.replace("__CACHE_DIM__", str(cache_dim or 256)))
            await conn.execute(shadow.SCHEMA)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(7315)")
