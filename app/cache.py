"""Semantic cache in pgvector: isolated per team, TTL-bounded, with an entity guard against wrong answers."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import redis.asyncio as redis

log = logging.getLogger("tomato.cache")

DIM = 256  # the hashing embedder's size; the minilm embedder uses 384
_WORD = re.compile(r"\w+")
MINILM_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
MINILM_DIM = 384

_embedder: dict[str, Any] = {"name": "hash", "model": None}


def configure_embedder(name: str) -> int:
    """Pick the embedder for the process and return its vector size. 'hash' is the default offline stand-in.
    'minilm' loads a local sentence-transformers model; it needs the optional packages in the image."""
    if name not in ("hash", "minilm"):
        raise ValueError(f"CACHE_EMBEDDER must be hash or minilm, not {name!r}")
    _embedder["name"] = name
    _embedder["model"] = None
    return DIM if name == "hash" else MINILM_DIM


def embedder_dim() -> int:
    return DIM if _embedder["name"] == "hash" else MINILM_DIM


def embed(text: str) -> list[float]:
    if _embedder["name"] == "minilm":
        return _embed_minilm(text)
    return _embed_hash(text)


def _embed_minilm(text: str) -> list[float]:
    if _embedder["model"] is None:
        from sentence_transformers import SentenceTransformer  # optional dependency

        _embedder["model"] = SentenceTransformer(MINILM_MODEL)
    vector = _embedder["model"].encode(text, normalize_embeddings=True)
    return [float(x) for x in vector]


def _embed_hash(text: str) -> list[float]:
    """Signed hashing over words and word pairs, L2-normalised.

    This is an offline, deterministic stand-in for a neural embedding model. It is good at catching
    near-duplicate prompts, and weak on paraphrase. Swap in a provider embedding for production use.
    """
    tokens = _WORD.findall(text.lower())
    features = tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:], strict=False)]
    vector = [0.0] * DIM
    for feature in features:
        digest = int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big")
        sign = -1.0 if (digest >> 32) & 1 else 1.0
        vector[digest % DIM] += sign
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"


def cache_key(
    *,
    model: str,
    system: str,
    tools: Any,
    temperature: Any,
    prompt_version: str,
    response_format: Any,
) -> str:
    """Everything that changes the answer goes in the key. Team isolation is enforced separately, by
    column."""
    material = json.dumps(
        {
            "model": model,
            "system": system,
            "tools": tools,
            "temperature": temperature,
            "prompt_version": prompt_version,
            "response_format": response_format,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CacheHit:
    response: dict[str, Any]


class SemanticCache:
    def __init__(
        self, pool: asyncpg.Pool, redis_client: redis.Redis, *, threshold: float, ttl_s: int
    ) -> None:
        self._pool = pool
        self._redis = redis_client
        self._threshold = threshold
        self._ttl_s = ttl_s

    async def lookup(self, team_id: str, key: str, text: str, entity_hash: str) -> CacheHit | None:
        """Return a hit only if similarity clears the threshold AND the numbers, IDs and dates match."""
        rows = await self._pool.fetch(
            """SELECT entity_hash, response, 1 - (embedding <=> $3::vector) AS similarity
               FROM cache_entries
               WHERE team_id = $1 AND cache_key = $2 AND expires_at > now()
               ORDER BY embedding <=> $3::vector
               LIMIT 5""",
            team_id,
            key,
            vector_literal(embed(text)),
        )
        prevented = False
        for row in rows:
            if row["similarity"] < self._threshold:
                break  # rows are ordered by distance, so nothing after this one is closer
            if row["entity_hash"] == entity_hash:
                await self._count(team_id, "hits")
                response = row["response"]
                return CacheHit(json.loads(response) if isinstance(response, str) else response)
            prevented = True  # similar wording, different order number, date or amount
        if prevented:
            await self._count(team_id, "wrong_answers_prevented")
        await self._count(team_id, "misses")
        return None

    async def store(
        self, team_id: str, key: str, text: str, entity_hash: str, response: dict[str, Any]
    ) -> None:
        """Best effort. A cache write failure must never fail the request."""
        expires = datetime.now(UTC) + timedelta(seconds=self._ttl_s)
        try:
            await self._pool.execute(
                """INSERT INTO cache_entries (team_id, cache_key, embedding, entity_hash, response,
                expires_at)
                   VALUES ($1, $2, $3::vector, $4, $5::jsonb, $6)""",
                team_id,
                key,
                vector_literal(embed(text)),
                entity_hash,
                json.dumps(response),
                expires,
            )
            await self._count(team_id, "stores")
        except (asyncpg.PostgresError, OSError) as exc:
            log.warning("cache store failed", extra={"error": str(exc)})

    async def stats(self, team_id: str) -> dict[str, Any]:
        try:
            raw = await self._redis.hgetall(f"cache:stats:{team_id}")
        except redis.RedisError:
            raw = {}
        counts = {k: int(v) for k, v in raw.items()}  # the client decodes responses to str
        lookups = counts.get("hits", 0) + counts.get("misses", 0)
        return {
            "hits": counts.get("hits", 0),
            "misses": counts.get("misses", 0),
            "stores": counts.get("stores", 0),
            "wrong_answers_prevented": counts.get("wrong_answers_prevented", 0),
            "hit_rate": round(counts.get("hits", 0) / lookups, 4) if lookups else 0.0,
        }

    async def _count(self, team_id: str, field: str) -> None:
        try:
            await self._redis.hincrby(f"cache:stats:{team_id}", field, 1)
        except redis.RedisError:
            pass
