"""Control plane: teams and API keys. Keys are stored as hashes; the plaintext is returned once, at
creation."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

import asyncpg

from app.auth import digests_equal, hash_key, new_api_key
from app.routing import POLICIES

EDITABLE_FIELDS = frozenset({"name", "rpm", "budget_inr", "budget_tokens", "blocked_topics", "policy"})


@dataclass(frozen=True)
class Team:
    id: str
    name: str
    rpm: int
    budget_inr: float | None
    budget_tokens: int | None
    blocked_topics: tuple[str, ...]
    policy: str


@dataclass(frozen=True)
class AuthedKey:
    team: Team
    key_hash: str  # identifies the key for per-key rate limits; never the plaintext


def _team(row: asyncpg.Record) -> Team:
    return Team(
        id=row["id"],
        name=row["name"],
        rpm=row["rpm"],
        budget_inr=row["budget_inr"],
        budget_tokens=row["budget_tokens"],
        blocked_topics=tuple(row["blocked_topics"]),
        policy=row["policy"],
    )


def _validate_policy(policy: str) -> None:
    if policy not in POLICIES:
        raise ValueError(f"policy must be one of {', '.join(POLICIES)}")


async def create_team(
    pool: asyncpg.Pool,
    *,
    name: str,
    rpm: int = 60,
    budget_inr: float | None = None,
    budget_tokens: int | None = None,
    blocked_topics: tuple[str, ...] = (),
    policy: str = "cheapest",
) -> Team:
    _validate_policy(policy)
    if rpm < 1:
        raise ValueError("rpm must be at least 1")
    team_id = "team_" + secrets.token_hex(6)
    row = await pool.fetchrow(
        """INSERT INTO teams (id, name, rpm, budget_inr, budget_tokens, blocked_topics, policy)
           VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING *""",
        team_id,
        name,
        rpm,
        budget_inr,
        budget_tokens,
        list(blocked_topics),
        policy,
    )
    return _team(row)


async def create_key(pool: asyncpg.Pool, team_id: str, label: str = "") -> str:
    key = new_api_key()
    await pool.execute(
        "INSERT INTO api_keys (key_hash, team_id, label) VALUES ($1, $2, $3)",
        hash_key(key),
        team_id,
        label,
    )
    return key


async def authenticate(pool: asyncpg.Pool, key: str) -> AuthedKey | None:
    digest = hash_key(key)
    row = await pool.fetchrow(
        """SELECT k.key_hash, t.* FROM api_keys k JOIN teams t ON t.id = k.team_id
           WHERE k.key_hash = $1""",
        digest,
    )
    if row is None or not digests_equal(row["key_hash"], digest):
        return None
    return AuthedKey(team=_team(row), key_hash=row["key_hash"])


async def get_team(pool: asyncpg.Pool, team_id: str) -> Team | None:
    row = await pool.fetchrow("SELECT * FROM teams WHERE id = $1", team_id)
    return _team(row) if row else None


async def list_teams(pool: asyncpg.Pool) -> list[Team]:
    rows = await pool.fetch("SELECT * FROM teams ORDER BY created_at")
    return [_team(r) for r in rows]


async def update_team(pool: asyncpg.Pool, team_id: str, changes: dict[str, Any]) -> Team | None:
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise ValueError(f"cannot edit {', '.join(sorted(unknown))}")
    if "policy" in changes:
        _validate_policy(changes["policy"])
    if "rpm" in changes and changes["rpm"] < 1:
        raise ValueError("rpm must be at least 1")
    if not changes:
        return await get_team(pool, team_id)
    assignments = ", ".join(f"{field} = ${i + 2}" for i, field in enumerate(changes))
    values = list(changes.values())
    row = await pool.fetchrow(f"UPDATE teams SET {assignments} WHERE id = $1 RETURNING *", team_id, *values)
    return _team(row) if row else None


class AuthCache:
    """Keeps recent key lookups in memory so most requests skip the control-plane query.

    Entries expire after `ttl_s`, and admin edits to a team clear the whole cache, so a budget or rate
    change takes effect at once on the node that made it and within `ttl_s` on the others.
    """

    def __init__(self, ttl_s: float = 30.0, max_entries: int = 10_000) -> None:
        self._ttl = ttl_s
        self._max = max_entries
        self._items: dict[str, tuple[float, AuthedKey]] = {}

    def get(self, token_digest: str, now: float) -> AuthedKey | None:
        item = self._items.get(token_digest)
        if item is None or item[0] <= now:
            self._items.pop(token_digest, None)
            return None
        return item[1]

    def put(self, token_digest: str, key: AuthedKey, now: float) -> None:
        if len(self._items) >= self._max:
            self._items.clear()  # simple bound; refilling from the database is cheap
        self._items[token_digest] = (now + self._ttl, key)

    def clear(self) -> None:
        self._items.clear()
