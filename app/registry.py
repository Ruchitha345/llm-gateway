"""Prompt registry: versioned templates, an audit log of every promotion, and promote/rollback without a
deploy."""

from __future__ import annotations

import re
from typing import Any

import asyncpg

from app.errors import ApiError

TEMPLATE_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def version_id(name: str, version: int) -> str:
    return f"{name}@v{version}"


def render(template: str, variables: dict[str, Any]) -> str:
    """Fill {{name}} placeholders. A missing variable is an error, never a silent blank."""
    missing = sorted({m for m in TEMPLATE_VAR.findall(template) if m not in variables})
    if missing:
        raise ApiError(422, "missing_variables", f"missing prompt variables: {', '.join(missing)}")
    return TEMPLATE_VAR.sub(lambda m: str(variables[m.group(1)]), template)


class PromptRegistry:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create_version(self, name: str, template: str, actor: str) -> int:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                current = await conn.fetchval(
                    "SELECT COALESCE(MAX(version), 0) FROM prompt_versions WHERE name = $1", name
                )
                version = current + 1
                await conn.execute(
                    "INSERT INTO prompt_versions (name, version, template) VALUES ($1, $2, $3)",
                    name,
                    version,
                    template,
                )
                await self._audit(conn, name, version, "create", actor)
        return version

    async def promote(self, name: str, version: int, actor: str) -> None:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                exists = await conn.fetchval(
                    "SELECT 1 FROM prompt_versions WHERE name = $1 AND version = $2", name, version
                )
                if not exists:
                    raise ApiError(
                        404,
                        "prompt_version_not_found",
                        f"{version_id(name, version)} does not exist",
                    )
                current = await conn.fetchval(
                    "SELECT version FROM prompt_active WHERE name = $1 FOR UPDATE", name
                )
                if current == version:
                    raise ApiError(409, "already_active", f"{version_id(name, version)} is already live")
                await conn.execute(
                    """INSERT INTO prompt_active (name, version, previous_version) VALUES ($1, $2, $3)
                       ON CONFLICT (name) DO UPDATE
                       SET version = EXCLUDED.version, previous_version = prompt_active.version""",
                    name,
                    version,
                    current,
                )
                await self._audit(conn, name, version, "promote", actor)

    async def rollback(self, name: str, actor: str) -> int:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT version, previous_version FROM prompt_active WHERE name = $1 FOR UPDATE",
                    name,
                )
                if row is None or row["previous_version"] is None:
                    raise ApiError(409, "nothing_to_roll_back", f"{name} has no earlier live version")
                previous = row["previous_version"]
                await conn.execute(
                    "UPDATE prompt_active SET version = $2, previous_version = $3 WHERE name = $1",
                    name,
                    previous,
                    row["version"],
                )
                await self._audit(conn, name, previous, "rollback", actor)
        return previous

    async def active(self, name: str) -> tuple[int, str] | None:
        row = await self._pool.fetchrow(
            """SELECT pv.version, pv.template FROM prompt_active pa
               JOIN prompt_versions pv ON pv.name = pa.name AND pv.version = pa.version
               WHERE pa.name = $1""",
            name,
        )
        return (row["version"], row["template"]) if row else None

    async def template(self, name: str, version: int) -> str | None:
        return await self._pool.fetchval(
            "SELECT template FROM prompt_versions WHERE name = $1 AND version = $2", name, version
        )

    async def describe(self, name: str) -> dict[str, Any]:
        versions = await self._pool.fetch(
            "SELECT version, template, created_at FROM prompt_versions WHERE name = $1 ORDER BY version",
            name,
        )
        active = await self._pool.fetchval("SELECT version FROM prompt_active WHERE name = $1", name)
        return {
            "name": name,
            "active_version": active,
            "versions": [
                {
                    "version": r["version"],
                    "template": r["template"],
                    "created_at": r["created_at"].isoformat(),
                }
                for r in versions
            ],
        }

    async def list_names(self) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            """SELECT pv.name, COUNT(*) AS versions, pa.version AS active_version
               FROM prompt_versions pv LEFT JOIN prompt_active pa ON pa.name = pv.name
               GROUP BY pv.name, pa.version ORDER BY pv.name"""
        )
        return [dict(r) for r in rows]

    async def audit(self, name: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            """SELECT name, version, action, actor, at FROM prompt_audit
               WHERE $1::text IS NULL OR name = $1 ORDER BY id DESC LIMIT $2""",
            name,
            limit,
        )
        return [{**dict(r), "at": r["at"].isoformat()} for r in rows]

    @staticmethod
    async def _audit(conn: asyncpg.Connection, name: str, version: int, action: str, actor: str) -> None:
        await conn.execute(
            "INSERT INTO prompt_audit (name, version, action, actor) VALUES ($1, $2, $3, $4)",
            name,
            version,
            action,
            actor,
        )
