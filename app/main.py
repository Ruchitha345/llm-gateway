"""FastAPI entrypoint: builds the services, wires the routes, and shuts down cleanly."""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.admin import router as admin_router
from app.auth import bearer_token, hash_key
from app.cache import SemanticCache, configure_embedder
from app.config import Settings, load_settings
from app.control import AuthCache, AuthedKey, authenticate, create_key, create_team
from app.db import create_pool, init_schema
from app.errors import ApiError, error_response
from app.gateway import Gateway
from app.golden import (
    REFUND_PROMPT_NAME,
    REFUND_PROMPT_V1,
    REFUND_PROMPT_V2,
)
from app.limits import Limiter
from app.registry import PromptRegistry
from app.services import Services
from app.tracing import TracePublisher
from app.upstream import UpstreamClient

STATIC_DIR = Path(__file__).parent / "static"


class JsonLogFormatter(logging.Formatter):
    """One JSON object per line. Trace ids travel in `extra`, so logs can be joined to traces."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(datetime.UTC).isoformat(timespec="milliseconds") + "Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key in ("trace_id", "error"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def _configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


async def _seed_prompts(registry: PromptRegistry) -> None:
    """The refund prompt exists from the first boot, so the agent and the evals work without a manual step."""
    if (
        await registry.active(REFUND_PROMPT_NAME) is None
        and await registry.template(REFUND_PROMPT_NAME, 1) is None
    ):
        await registry.create_version(REFUND_PROMPT_NAME, REFUND_PROMPT_V1, "seed")
        await registry.create_version(REFUND_PROMPT_NAME, REFUND_PROMPT_V2, "seed")
        await registry.promote(REFUND_PROMPT_NAME, 1, "seed")


async def _build_services(settings: Settings) -> Services:
    """Open every connection the gateway needs, in one place, and wire the components together."""
    pool = await create_pool(settings.database_url, settings.db_pool_max)
    cache_dim = configure_embedder(settings.cache_embedder)
    await init_schema(pool, cache_dim)
    client = redis.from_url(settings.redis_url, decode_responses=True)
    upstream = UpstreamClient(settings)
    tracer = TracePublisher(client, settings.trace_stream_maxlen)
    limiter = Limiter(client)
    cache = SemanticCache(pool, client, threshold=settings.cache_threshold, ttl_s=settings.cache_ttl_s)
    registry = PromptRegistry(pool)
    await _seed_prompts(registry)
    gateway = Gateway(
        settings=settings,
        redis_client=client,
        limiter=limiter,
        cache=cache,
        registry=registry,
        upstream=upstream,
        tracer=tracer,
        pool=pool,
    )
    auth_cache = AuthCache(ttl_s=settings.auth_cache_ttl_s)
    return Services(
        settings=settings,
        pool=pool,
        redis=client,
        limiter=limiter,
        cache=cache,
        registry=registry,
        upstream=upstream,
        tracer=tracer,
        gateway=gateway,
        auth_cache=auth_cache,
    )


async def _shutdown(services: Services) -> None:
    """Graceful shutdown: flush pending traces briefly, then close connections."""
    await services.tracer.flush()
    await services.upstream.aclose()
    await services.redis.aclose()
    await services.pool.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory. Run with: uvicorn app.main:create_app --factory"""
    settings = settings or load_settings()
    _configure_logging("INFO")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        services = await _build_services(settings)
        app.state.services = services
        try:
            yield
        finally:
            await _shutdown(services)

    app = FastAPI(title="Tomato AI Gateway", version="1.0.0", lifespan=lifespan)
    app.add_exception_handler(ApiError, _api_error)
    app.include_router(admin_router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    _register_routes(app)
    if settings.eval_hooks:
        _register_eval_hooks(app)
    return app


def _register_routes(app: FastAPI) -> None:
    @app.get("/", include_in_schema=False)
    async def console() -> FileResponse:
        return FileResponse(STATIC_DIR / "admin.html")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(request: Request) -> JSONResponse:
        checks = await _dependency_checks(request.app.state.services)
        healthy = all(value == "ok" for value in checks.values())
        return JSONResponse({"ready": healthy, "checks": checks}, status_code=200 if healthy else 503)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        services = request.app.state.services
        key = await _authenticate(request)
        body = await _read_json(request, services.settings.max_body_bytes)
        outcome = await services.gateway.handle(
            body,
            key,
            session_id=request.headers.get("x-tomato-session-id"),
            chaos_header=request.headers.get("x-tomato-chaos"),
            no_cache=request.headers.get("cache-control", "").lower() == "no-cache",
        )
        if outcome.stream is not None:
            return StreamingResponse(outcome.stream, media_type="text/event-stream", headers=outcome.headers)
        return JSONResponse(outcome.json_body, headers=outcome.headers)


async def _dependency_checks(services: Services) -> dict[str, str]:
    """Readiness reports each dependency's state. It never raises, so a probe always gets an answer."""
    checks: dict[str, str] = {}
    probes = {
        "postgres": services.pool.fetchval("SELECT 1"),
        "redis": services.redis.ping(),
    }
    for name, probe in probes.items():
        try:
            await probe
            checks[name] = "ok"
        except Exception as exc:  # noqa: BLE001 - any failure is a 'down' answer, not a 500
            checks[name] = f"down: {type(exc).__name__}"
    return checks


def _register_eval_hooks(app: FastAPI) -> None:
    """Test hooks for the automated grader. Only exist when EVAL_HOOKS=1."""

    @app.post("/api/eval/team")
    async def eval_team(request: Request) -> dict[str, str]:
        services = request.app.state.services
        payload = _eval_payload(await _read_json(request, services.settings.max_body_bytes, allow_empty=True))
        team = await create_team(
            services.pool,
            name=f"eval-{uuid.uuid4().hex[:12]}",
            rpm=payload.rpm,
            budget_inr=payload.budget_inr,
            blocked_topics=payload.blocked_topics,
        )
        return {"api_key": await create_key(services.pool, team.id, "eval-hook")}

    @app.get("/api/eval/providers")
    async def eval_providers(request: Request) -> dict[str, list[str]]:
        return {"providers": [p.name for p in request.app.state.services.settings.providers]}


@dataclass(frozen=True)
class EvalTeam:
    rpm: int
    budget_inr: float | None
    blocked_topics: tuple[str, ...]


def _eval_payload(payload: Any) -> EvalTeam:
    """Validate the grader's team request. Every bad field is a 400, never a 500."""
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_body", "body must be a JSON object")
    rpm = payload.get("rpm", 600)
    if not isinstance(rpm, int) or isinstance(rpm, bool) or rpm < 1:
        raise ApiError(400, "invalid_rpm", "rpm must be a positive integer")
    budget = payload.get("budget_inr")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int | float) or budget < 0):
        raise ApiError(400, "invalid_budget", "budget_inr must be a number of 0 or more")
    topics = payload.get("blocked_topics", [])
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise ApiError(400, "invalid_blocked_topics", "blocked_topics must be a list of strings")
    return EvalTeam(rpm, float(budget) if budget is not None else None, tuple(topics))


async def _authenticate(request: Request) -> AuthedKey:
    services = request.app.state.services
    token = bearer_token(request.headers.get("authorization"))
    if token is None:
        raise ApiError(
            401,
            "missing_api_key",
            "send Authorization: Bearer <team key>",
            error_type="authentication_error",
        )
    try:
        digest = hash_key(token)
        cached = services.auth_cache.get(digest, time.monotonic())
        key = cached or await authenticate(services.pool, token)
        if key is not None and cached is None:
            services.auth_cache.put(digest, key, time.monotonic())
    except (asyncpg.PostgresError, OSError) as exc:
        raise ApiError(
            503,
            "control_plane_unavailable",
            "team lookup is unavailable; try again",
            error_type="server_error",
            headers={"Retry-After": "5"},
        ) from exc
    if key is None:
        raise ApiError(401, "invalid_api_key", "the API key is not valid", error_type="authentication_error")
    return key


async def _read_json(request: Request, max_bytes: int, *, allow_empty: bool = False) -> Any:
    """Read the body with a size limit. Empty bodies are an error unless `allow_empty` says defaults apply."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise ApiError(413, "body_too_large", f"request body is limited to {max_bytes} bytes")
    raw = await request.body()
    if len(raw) > max_bytes:
        raise ApiError(413, "body_too_large", f"request body is limited to {max_bytes} bytes")
    if not raw.strip():
        if allow_empty:
            return {}
        raise ApiError(400, "empty_body", "the request body is empty")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ApiError(400, "invalid_json", f"request body is not valid JSON: {exc.msg}") from exc


async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
    return error_response(exc)
