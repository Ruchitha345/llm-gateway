"""Shadow traffic: a sample of live requests is replayed in the background against a candidate provider.

The live answer is never changed. Each replay is compared with the answer the client received and stored
as one row, so the admin page can show how often the candidate agrees and what it would cost.
"""

from __future__ import annotations

import re
from typing import Any

import asyncpg

_WORD = re.compile(r"\w+", re.UNICODE)
AGREE_THRESHOLD = 0.6

SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_runs (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    primary_provider TEXT NOT NULL,
    shadow_provider TEXT NOT NULL,
    similarity DOUBLE PRECISION,
    agree BOOLEAN,
    shadow_latency_ms INT,
    shadow_cost_inr DOUBLE PRECISION,
    shadow_error TEXT,
    shadow_preview TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS shadow_runs_time ON shadow_runs (created_at);
"""


def similarity(a: str, b: str) -> float:
    """Jaccard overlap of the word sets, 0.0 to 1.0. Empty on both sides counts as identical."""
    left = set(_WORD.findall(a.lower()))
    right = set(_WORD.findall(b.lower()))
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


async def store_run(pool: asyncpg.Pool, row: dict[str, Any]) -> None:
    await pool.execute(
        """INSERT INTO shadow_runs (trace_id, team_id, primary_provider, shadow_provider, similarity, agree,
           shadow_latency_ms, shadow_cost_inr, shadow_error, shadow_preview)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
        row["trace_id"],
        row["team_id"],
        row["primary_provider"],
        row["shadow_provider"],
        row["similarity"],
        row["agree"],
        row["shadow_latency_ms"],
        row["shadow_cost_inr"],
        row["shadow_error"],
        row["shadow_preview"],
    )


def _round(value: Any) -> float | None:
    return None if value is None else round(float(value), 4)


async def summary(pool: asyncpg.Pool, hours: int = 24) -> dict[str, Any]:
    row = await pool.fetchrow(
        """SELECT count(*) AS runs,
                  count(*) FILTER (WHERE shadow_error IS NULL) AS ok,
                  count(*) FILTER (WHERE agree) AS agreed,
                  avg(similarity) FILTER (WHERE shadow_error IS NULL) AS avg_similarity,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY shadow_latency_ms) AS p50_ms,
                  sum(shadow_cost_inr) AS cost_inr,
                  max(shadow_provider) AS shadow_provider,
                  max(primary_provider) AS primary_provider
           FROM shadow_runs
           WHERE created_at > now() - make_interval(hours => $1)""",
        hours,
    )
    runs = int(row["runs"] or 0)
    ok = int(row["ok"] or 0)
    agreed = int(row["agreed"] or 0)
    return {
        "window_hours": hours,
        "runs": runs,
        "ok": ok,
        "errors": runs - ok,
        "agreement_rate": round(agreed / ok, 4) if ok else None,
        "avg_similarity": _round(row["avg_similarity"]),
        "shadow_p50_ms": int(row["p50_ms"]) if row["p50_ms"] is not None else None,
        "shadow_cost_inr": round(float(row["cost_inr"] or 0), 4),
        "shadow_provider": row["shadow_provider"],
        "primary_provider": row["primary_provider"],
        "agree_threshold": AGREE_THRESHOLD,
    }
