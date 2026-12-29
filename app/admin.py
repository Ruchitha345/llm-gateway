"""Admin API. Every route needs the ADMIN_TOKEN; the single-page console in app/static calls these routes."""

from __future__ import annotations

import calendar
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app import shadow
from app.auth import bearer_token, digests_equal
from app.control import create_key, create_team, get_team, list_teams, update_team
from app.errors import ApiError
from app.eval_runner import DATASETS, JOB_QUEUE
from app.golden import REFUND_PROMPT_NAME, REFUND_PROMPT_VARIABLES
from app.guardrails import redact_text
from app.services import Services

router = APIRouter(prefix="/api/admin")
KILL_TTL_DEFAULT_S = 300


def services_of(request: Request) -> Services:
    return request.app.state.services


async def require_admin(request: Request) -> None:
    # Read-only pages are public. Anything that changes state needs the admin token.
    if request.method == "GET":
        return
    expected = services_of(request).settings.admin_token
    if not expected:
        raise ApiError(
            503,
            "admin_disabled",
            "ADMIN_TOKEN is not set on this deployment",
            error_type="server_error",
        )
    supplied = (
        request.headers.get("x-admin-token") or bearer_token(request.headers.get("authorization")) or ""
    )
    if digests_equal(supplied, expected):
        return
    viewer = services_of(request).settings.viewer_token
    if viewer and request.method == "GET" and digests_equal(supplied, viewer):
        return
    raise ApiError(
        401,
        "invalid_admin_token",
        "admin token missing or wrong",
        error_type="authentication_error",
    )


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    rpm: int = Field(default=60, ge=1, le=100_000)
    budget_inr: float | None = Field(default=None, ge=0)
    budget_tokens: int | None = Field(default=None, ge=0)
    blocked_topics: list[str] = Field(default_factory=list, max_length=50)
    policy: str = "cheapest"


class TeamPatch(BaseModel):
    name: str | None = None
    rpm: int | None = Field(default=None, ge=1)
    budget_inr: float | None = Field(default=None, ge=0)
    budget_tokens: int | None = Field(default=None, ge=0)
    blocked_topics: list[str] | None = None
    policy: str | None = None


class PromptVersionIn(BaseModel):
    template: str = Field(min_length=1, max_length=20_000)


class PromoteIn(BaseModel):
    version: int = Field(ge=1)


class KillIn(BaseModel):
    seconds: int = Field(default=KILL_TTL_DEFAULT_S, ge=5, le=3600)


class RedactIn(BaseModel):
    text: str = Field(max_length=10_000)


class EvalRunIn(BaseModel):
    prompt_name: str = REFUND_PROMPT_NAME
    versions: list[int] = Field(min_length=1, max_length=5)
    models: list[str] = Field(min_length=1, max_length=5)
    variables: dict[str, Any] = Field(default_factory=dict)
    dataset: str = "refund-golden"


@router.post("/teams", dependencies=[Depends(require_admin)])
async def create_team_route(payload: TeamIn, request: Request) -> dict[str, Any]:
    services = services_of(request)
    team = await create_team(
        services.pool,
        name=payload.name,
        rpm=payload.rpm,
        budget_inr=payload.budget_inr,
        budget_tokens=payload.budget_tokens,
        blocked_topics=tuple(payload.blocked_topics),
        policy=payload.policy,
    )
    key = await create_key(services.pool, team.id, "initial")
    return {"team": _team_json(team), "api_key": key}


@router.get("/teams", dependencies=[Depends(require_admin)])
async def list_teams_route(request: Request) -> dict[str, Any]:
    services = services_of(request)
    teams = await list_teams(services.pool)
    rows = []
    for team in teams:
        rows.append({**_team_json(team), "usage": await services.limiter.usage(team)})
    return {"teams": rows}


@router.patch("/teams/{team_id}", dependencies=[Depends(require_admin)])
async def patch_team_route(team_id: str, payload: TeamPatch, request: Request) -> dict[str, Any]:
    services = services_of(request)
    changes = payload.model_dump(exclude_none=True)
    try:
        team = await update_team(services.pool, team_id, changes)
    except ValueError as exc:
        raise ApiError(400, "invalid_update", str(exc)) from exc
    if team is None:
        raise ApiError(404, "team_not_found", f"no team {team_id}")
    services.auth_cache.clear()  # new budgets and limits apply at once on this node
    return _team_json(team)


@router.post("/teams/{team_id}/keys", dependencies=[Depends(require_admin)])
async def create_key_route(team_id: str, request: Request) -> dict[str, str]:
    services = services_of(request)
    if await get_team(services.pool, team_id) is None:
        raise ApiError(404, "team_not_found", f"no team {team_id}")
    return {"api_key": await create_key(services.pool, team_id, "console")}


@router.get("/prompts", dependencies=[Depends(require_admin)])
async def list_prompts_route(request: Request) -> dict[str, Any]:
    return {"prompts": await services_of(request).registry.list_names()}


@router.get("/prompts/audit", dependencies=[Depends(require_admin)])
async def audit_route(request: Request, name: str | None = None) -> dict[str, Any]:
    return {"audit": await services_of(request).registry.audit(name)}


@router.get("/prompts/{name}", dependencies=[Depends(require_admin)])
async def describe_prompt_route(name: str, request: Request) -> dict[str, Any]:
    return await services_of(request).registry.describe(name)


@router.post("/prompts/{name}/versions", dependencies=[Depends(require_admin)])
async def create_version_route(name: str, payload: PromptVersionIn, request: Request) -> dict[str, Any]:
    version = await services_of(request).registry.create_version(name, payload.template, _actor(request))
    return {"name": name, "version": version}


@router.post("/prompts/{name}/promote", dependencies=[Depends(require_admin)])
async def promote_route(name: str, payload: PromoteIn, request: Request) -> dict[str, Any]:
    await services_of(request).registry.promote(name, payload.version, _actor(request))
    return {"name": name, "active_version": payload.version}


@router.post("/prompts/{name}/rollback", dependencies=[Depends(require_admin)])
async def rollback_route(name: str, request: Request) -> dict[str, Any]:
    version = await services_of(request).registry.rollback(name, _actor(request))
    return {"name": name, "active_version": version}


async def _hour_stats(services: Services) -> dict[str, Any]:
    row = await services.pool.fetchrow(
        """SELECT COUNT(*) AS requests,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
                  AVG(CASE WHEN status >= 500 THEN 1.0 ELSE 0.0 END) AS error_rate,
                  AVG(CASE WHEN cache_hit THEN 1.0 ELSE 0.0 END) AS cache_hit_rate
           FROM traces WHERE created_at > now() - interval '24 hours'"""
    )
    return {
        "window": "last 24 hours",
        "requests": row["requests"],
        "p50_ms": _num(row["p50_ms"]),
        "p95_ms": _num(row["p95_ms"]),
        "error_rate": _num(row["error_rate"]),
        "cache_hit_rate": _num(row["cache_hit_rate"]),
        "breakers": {name: b.snapshot() for name, b in services.gateway.breakers.items()},
        "note": "breaker states are for the gateway instance that served this request",
    }


@router.get("/overview")
async def overview_route(request: Request) -> dict[str, Any]:
    """Public, read-only overview: the same figures as the dashboard, with no token needed."""
    services = services_of(request)
    return {**await _hour_stats(services), "spend_by_team": await _spend_by_team(services)}


@router.get("/dashboard", dependencies=[Depends(require_admin)])
async def dashboard_route(request: Request) -> dict[str, Any]:
    services = services_of(request)
    return {**await _hour_stats(services), "spend_by_team": await _spend_by_team(services)}


@router.get("/pain-proof", dependencies=[Depends(require_admin)])
async def pain_proof_route(request: Request) -> dict[str, Any]:
    services = services_of(request)
    spend = await _spend_by_team(services)
    now = datetime.now(UTC)
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    total = sum(row["spend_inr"] for row in spend)
    live = await services.pool.fetch(
        """SELECT DISTINCT ON (team_id) team_id, prompt_version, created_at FROM traces
           WHERE prompt_version IS NOT NULL AND prompt_version <> 'none'
           ORDER BY team_id, created_at DESC"""
    )
    return {
        "spend_by_team": spend,
        "forecast": {
            "month_spend_inr": round(total, 4),
            "projected_month_end_inr": round(total / now.day * days_in_month, 4) if now.day else 0.0,
            "label": "estimate: linear run-rate from month-to-date spend, not a measured figure",
        },
        "live_prompt_versions": [
            {
                "team_id": r["team_id"],
                "prompt_version": r["prompt_version"],
                "since": r["created_at"].isoformat(),
            }
            for r in live
        ],
        "providers": await providers_health(services),
    }


async def _spend_by_team(services: Services) -> list[dict[str, Any]]:
    rows = await services.pool.fetch(
        """SELECT t.team_id, COALESCE(tm.name, t.team_id) AS team_name,
                  ROUND(SUM(t.cost_inr)::numeric, 6) AS spend
           FROM traces t LEFT JOIN teams tm ON tm.id = t.team_id
           WHERE t.created_at >= date_trunc('month', now())
           GROUP BY t.team_id, tm.name ORDER BY spend DESC"""
    )
    return [
        {
            "team_id": r["team_id"],
            "team_name": r["team_name"],
            "spend_inr": round(float(r["spend"]), 4),
        }
        for r in rows
    ]


async def providers_health(services: Services) -> list[dict[str, Any]]:
    """Live success rate over the last five minutes, from per-attempt counters in Redis."""
    now_minute = int(datetime.now(UTC).timestamp() // 60)
    result = []
    for provider in services.settings.providers:
        ok = fail = 0
        for minute in range(now_minute - 4, now_minute + 1):
            counts = await services.redis.hgetall(f"attempts:{provider.name}:{minute}")
            ok += int(counts.get("ok", 0))
            fail += int(counts.get("fail", 0))
        total = ok + fail
        killed = bool(await services.redis.exists(f"provider:killed:{provider.name}"))
        breaker = services.gateway.breakers[provider.name].snapshot()
        result.append(
            {
                "name": provider.name,
                "model": provider.model,
                "killed": killed,
                "breaker": breaker["state"],
                "attempts_5m": total,
                "success_rate_5m": round(ok / total, 4) if total else None,
            }
        )
    return result


@router.get("/providers", dependencies=[Depends(require_admin)])
async def providers_route(request: Request) -> dict[str, Any]:
    return {"providers": await providers_health(services_of(request))}


@router.post("/providers/{name}/kill", dependencies=[Depends(require_admin)])
async def kill_provider_route(name: str, payload: KillIn, request: Request) -> dict[str, Any]:
    services = services_of(request)
    if name not in {p.name for p in services.settings.providers}:
        raise ApiError(404, "unknown_provider", f"no provider named {name}")
    await services.redis.set(f"provider:killed:{name}", "1", ex=payload.seconds)
    return {"name": name, "killed_for_seconds": payload.seconds}


@router.delete("/providers/{name}/kill", dependencies=[Depends(require_admin)])
async def revive_provider_route(name: str, request: Request) -> dict[str, Any]:
    await services_of(request).redis.delete(f"provider:killed:{name}")
    return {"name": name, "killed": False}


@router.post("/redact", dependencies=[Depends(require_admin)])
async def redact_route(payload: RedactIn) -> dict[str, Any]:
    result = redact_text(payload.text)
    return {"redacted": result.text, "found": list(result.found)}


@router.get("/cache/{team_id}", dependencies=[Depends(require_admin)])
async def cache_stats_route(team_id: str, request: Request) -> dict[str, Any]:
    return await services_of(request).cache.stats(team_id)


@router.post("/evals/runs", dependencies=[Depends(require_admin)])
async def create_eval_run_route(payload: EvalRunIn, request: Request) -> dict[str, Any]:
    services = services_of(request)
    if payload.dataset not in DATASETS:
        raise ApiError(400, "unknown_dataset", f"datasets: {', '.join(DATASETS)}")
    for version in payload.versions:
        if await services.registry.template(payload.prompt_name, version) is None:
            raise ApiError(
                404, "prompt_version_not_found", f"{payload.prompt_name}@v{version} does not exist"
            )
    run_id = "run_" + uuid.uuid4().hex[:10]
    job = {"run_id": run_id, **payload.model_dump()}
    if not job["variables"] and payload.prompt_name == REFUND_PROMPT_NAME:
        job["variables"] = dict(REFUND_PROMPT_VARIABLES)  # the refund golden set needs these to render
    spec = json.dumps(job)
    await services.pool.execute(
        "INSERT INTO eval_runs (id, status, spec) VALUES ($1, 'queued', $2::jsonb)", run_id, spec
    )
    await services.redis.lpush(JOB_QUEUE, spec)
    return {"run_id": run_id, "status": "queued"}


@router.get("/evals/runs", dependencies=[Depends(require_admin)])
async def list_eval_runs_route(request: Request) -> dict[str, Any]:
    rows = await services_of(request).pool.fetch(
        "SELECT id, status, created_at FROM eval_runs ORDER BY created_at DESC LIMIT 50"
    )
    return {
        "runs": [
            {"id": r["id"], "status": r["status"], "created_at": r["created_at"].isoformat()} for r in rows
        ]
    }


@router.get("/evals/runs/{run_id}", dependencies=[Depends(require_admin)])
async def get_eval_run_route(run_id: str, request: Request) -> dict[str, Any]:
    row = await services_of(request).pool.fetchrow(
        "SELECT id, status, spec, report FROM eval_runs WHERE id = $1", run_id
    )
    if row is None:
        raise ApiError(404, "run_not_found", f"no eval run {run_id}")
    report = json.loads(row["report"]) if isinstance(row["report"], str) else row["report"]
    return {
        "id": row["id"],
        "status": row["status"],
        "spec": json.loads(row["spec"]) if isinstance(row["spec"], str) else row["spec"],
        "report": report,
    }


@router.post("/evals/runs/{run_id}/promote-winner", dependencies=[Depends(require_admin)])
async def promote_winner_route(run_id: str, request: Request) -> dict[str, Any]:
    services = services_of(request)
    row = await services.pool.fetchrow("SELECT status, spec, report FROM eval_runs WHERE id = $1", run_id)
    if row is None or row["status"] != "done":
        raise ApiError(409, "run_not_ready", "the run must be done before a winner can be promoted")
    report = json.loads(row["report"]) if isinstance(row["report"], str) else row["report"]
    spec = json.loads(row["spec"]) if isinstance(row["spec"], str) else row["spec"]
    winner = report.get("winner")
    if not winner:
        raise ApiError(409, "no_winner", "the run produced no winner")
    await services.registry.promote(spec["prompt_name"], int(winner["version"]), f"eval:{run_id}")
    return {"promoted": f"{spec['prompt_name']}@v{winner['version']}", "by": f"eval:{run_id}"}


@router.post("/self-test", dependencies=[Depends(require_admin)])
async def self_test_route(request: Request) -> dict[str, Any]:
    from app.selftest import run_self_test

    return {"checks": await run_self_test(request.app)}


@router.get("/shadow", dependencies=[Depends(require_admin)])
async def shadow_route(request: Request, hours: int = 24) -> dict[str, Any]:
    """Agreement and cost of the shadow candidate over the last N hours (1 to 720)."""
    services = services_of(request)
    result = await shadow.summary(services.pool, max(1, min(hours, 720)))
    result["configured_provider"] = services.settings.shadow_provider
    return result


def _actor(request: Request) -> str:
    return request.headers.get("x-actor", "admin-console")[:80]


def _team_json(team) -> dict[str, Any]:
    return {
        "id": team.id,
        "name": team.name,
        "rpm": team.rpm,
        "budget_inr": team.budget_inr,
        "budget_tokens": team.budget_tokens,
        "blocked_topics": list(team.blocked_topics),
        "policy": team.policy,
    }


def _num(value: Any) -> float | None:
    return None if value is None else round(float(value), 4)
